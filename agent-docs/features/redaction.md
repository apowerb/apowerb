# Redaction — personal data kept from the model provider

## Purpose
An agent configured for it sends its model provider placeholders (`[EMAIL_3f9a1c2b]`) instead of personal data and secrets; its tools and its user still see the real values.

## Where the code is
- `src/apowerb/core/redaction.py`: detection, placeholders, restoring, streaming, config parsing (pure, no ADK)
- `src/apowerb/core/redaction_callbacks.py`: the three ADK callbacks
- `src/apowerb/core/agent_helpers/agent_utils.py`: `_wire_redaction`, called in `to_agent`
- `src/apowerb/helpers/secret_patterns.py`: secret shapes, shared with bug reports
- Tests: `tests/test_redaction.py`, `tests/test_redaction_callbacks.py`

## Business rules
1. Off by default, on per agent: `guardrails_config.redaction = {"types": [...]}` (`enabled` defaults to true; `"redaction": true` also works) (`parse_redaction_config`).
2. Types: `email`, `phone`, `iban`, `card`, `secret`; all five when `types` is left out (`ALL_TYPES`).
3. Fails closed: a `redaction` entry present but malformed protects every type; only `redaction: false`/`null` or `enabled: false` (also `"false"`) turns it off (`parse_redaction_config`). A `guardrails_config` that is not a JSON object disables it, with a warning when it is not JSON at all; `""`, `"null"` and `"None"` mean no config, without a warning (`_wire_redaction`).
4. Placeholders are `[TYPE_` + 8 hex of an HMAC of the value + `]`, keyed per session from `ENCRYPT_KEY`: same value, same placeholder, on every turn and in every worker; e-mail domains are hidden too (`Redactor.placeholder`, `session_key`).
5. Detection is strict to spare business data: a phone is `+CC...` or a French `0X XX XX XX XX` not glued to a word or `-` (`CMD-0612345678` is an order id); a card has a real brand prefix and length and passes Luhn, never 14 digits (a SIRET passes Luhn); an IBAN passes mod-97 (`_detect`).
6. Keys tell what a value is: under `phone`, `mobile`, `tel`... in a tool's arguments or result, any number of 6+ digits is a phone; under `password`, `db_password`, `api_key`, `access_token`... (also in text, as `password=...` or JSON) any string is a secret. `code`, `key`, `session`, `signature` are not secret keys here, unlike bug reports: in business data they are product codes and ids (`_is_phone_key`, `_is_secret_key`, `SECRET_KEYS`, `find_assigned_secrets`).
7. What leaves is redacted, what is stored is not: `before_model` replaces the request's text, tool calls, tool results, code and instruction with redacted copies, never editing the session's own objects (`_redact_part`).
8. Tools get real values: `before_tool` restores the arguments; a placeholder that stands for nothing refuses the call with an error the model can read (`create_redaction_before_tool_callback`).
9. The user reads real values: `after_model` restores the model's text and tool-call arguments, chunk by chunk when streamed (`StreamRestorer`).
10. A tool result going back to the model is never restored: a prompt cannot get a value back by asking for it encoded (by absence: only `create_redaction_before_tool_callback` and `create_redaction_after_model_callback` restore; not tested directly).
11. Order in `to_agent`: redaction is last before the model and the tool (a guardrail refusal or a blocked tool answers first), first after the model (guardrails and usage recording read real text) (`_wire_redaction`).
12. No `ENCRYPT_KEY` (or one under 16 bytes), no session, or an instruction of a shape it cannot redact: the model call is refused, not sent unredacted, and the user sees the refusal as the answer (`create_redaction_before_model_callback`, `session_key`).

## States and transitions
None stored. The placeholder -> value table of a session lives in the worker's memory (`_MAPPINGS`, 1000 sessions), rebuilt from the request on every model call.

## Functional edge cases
- Handled: placeholder split across streamed chunks; card followed by its expiry date; IBAN followed by a word; two values sharing 8 hex characters (the next 8 are used); 1 MB tool results (linear time).
- Not covered, by decision, real data still reaches the provider:
  - the conversation title: `helpers/title_generator.py` sends the first message to the agent's model;
  - JSON repair of `output_schema` agents: `core/agent_helpers/callbacks.py` sends the broken answer back to the model;
  - mixed pipelines: redaction is per agent, and an agent without it sends the whole shared conversation; turn it on for every agent of the chain (they share one placeholder table per session);
  - images and files (`inline_data`, `file_data`): only text is redacted.
- Not detected: names, postal addresses, IPs, national phone numbers outside France written without `+CC`, a phone that lost its leading 0 in a spreadsheet (`612345678.0` in text; under a phone key it is hidden), lowercase IBANs, cards written with dots.
- Not redacted: tool names and descriptions.
- Open: a worker holding more than 1000 sessions may drop one between a model call and its tool call; the call is refused once, then the next model call rebuilds the table.

## Checks
`DB_SCHEMA="" uv run pytest -q tests/test_redaction.py tests/test_redaction_callbacks.py`
