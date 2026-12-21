"""ADK callbacks that keep an agent's personal data away from its model provider.

``apowerb.core.redaction`` knows what to replace and how to bring it back;
this module decides where. Three callbacks, built once per agent when its
``guardrails_config`` turns ``redaction`` on:

- ``before_model`` redacts what is about to be sent: the instruction, every
  text, every past tool call and tool result. It runs last, after the
  callbacks that add to the request (RAG, case bank).
- ``before_tool`` restores the arguments of the tool the model calls, so the
  tool works on real values. A placeholder that stands for nothing refuses the
  call: ``[EMAIL_..]`` never reaches HubSpot or an SMTP server.
- ``after_model`` restores what the model writes -- its text, and the
  arguments of the calls it makes -- so the user reads real values and the
  stored session keeps them. It runs first, so guardrails and
  usage recording see the real text.

What is never restored: a tool's result on its way back to the model. Turning
placeholders into values there would let a prompt ask for a value encoded
(base64, reversed...) and read it back.

Two things to know about ADK (2.14):

- The request holds shallow copies of the session's parts. ``part.text`` can
  be replaced, but ``function_call.args`` and ``function_response.response``
  are the session's own objects: they are replaced by redacted copies, never
  edited, or the stored history would be redacted too.
- The arguments ``before_tool`` receives are a deep copy made for the tool:
  editing them in place reaches the tool and leaves the stored call alone.

The placeholder -> value table of a session lives in this process only
(``_MAPPINGS``): it is rebuilt from the request on every model call,
and a run's callbacks all execute in the process that runs it. Real values are
never written anywhere new.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from logging import getLogger
from typing import Any, Callable, Generic, Hashable, Iterator, Optional, TypeVar

from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmRequest, LlmResponse
from google.genai import types

from apowerb.core.redaction import (
    RedactionConfig,
    Redactor,
    StreamRestorer,
    UnknownPlaceholder,
    restore_text,
    restore_value,
    session_key,
)

logger = getLogger(__name__)

# Bounds on what one worker keeps in memory. A session pushed out between a
# model call and the tool call it asked for makes that call refused as an
# unknown placeholder; the next model call rebuilds the table from the request.
# A stream that never gets its final answer (a run cancelled mid-stream) stays
# until newer ones push it out.
_MAX_SESSIONS = 1000
_MAX_STREAMS = 1000


_K = TypeVar("_K", bound=Hashable)
_V = TypeVar("_V")


class _BoundedLru(Generic[_K, _V]):
    """A thread-safe table that drops its least recently used entry when full."""

    def __init__(self, max_size: int) -> None:
        self._max = max_size
        self._lock = threading.Lock()
        self._entries: OrderedDict[_K, _V] = OrderedDict()

    def get(self, key: _K, create: Callable[[], _V]) -> _V:
        """The entry of ``key``, created by ``create`` when there is none."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = create()
                self._entries[key] = entry
                while len(self._entries) > self._max:
                    self._entries.popitem(last=False)
            else:
                self._entries.move_to_end(key)
            return entry

    def pop(self, key: _K) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def __iter__(self) -> Iterator[_K]:
        # A copy: other threads may add or drop entries while the caller loops.
        with self._lock:
            return iter(list(self._entries))


# placeholder -> value, per session.
_MAPPINGS: _BoundedLru[str, dict[str, str]] = _BoundedLru(_MAX_SESSIONS)

# One restorer per streamed model answer, keyed by (session, invocation, agent).
_STREAMS: _BoundedLru[tuple[str, str, str], StreamRestorer] = _BoundedLru(_MAX_STREAMS)


def _mapping(session_id: str) -> dict[str, str]:
    return _MAPPINGS.get(session_id, dict)


def _session_id(context: Any) -> Optional[str]:
    session = getattr(context, "session", None)
    session_id = getattr(session, "id", None)
    return str(session_id) if session_id else None


def _server_secret() -> str:
    """``ENCRYPT_KEY``, through the accessor that refuses an empty one.

    Only a few modules may read ``encrypt_key`` itself
    (``tests/test_jwt_empty_key_rejected.py``). Placeholders derive their key
    from it with their own prefix (``session_key``), so they share nothing
    with the tokens it signs.
    """
    from apowerb.helpers.security import get_secret_key

    return get_secret_key()


def _refusal(text: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)])
    )


def _redact_part(part: types.Part, redactor: Redactor) -> None:
    """Replace the part's redactable fields; never edit what they point to."""
    if part.text:
        part.text = redactor.redact_text(part.text)
    if part.function_call is not None and part.function_call.args:
        part.function_call = part.function_call.model_copy(
            update={"args": redactor.redact_value(part.function_call.args)}
        )
    if part.function_response is not None and part.function_response.response:
        part.function_response = part.function_response.model_copy(
            update={"response": redactor.redact_value(part.function_response.response)}
        )
    # An agent with a ``code_executor``: the code it wrote, and what running
    # that code printed (a query result, a file read...).
    if part.executable_code is not None and part.executable_code.code:
        part.executable_code = part.executable_code.model_copy(
            update={"code": redactor.redact_text(part.executable_code.code)}
        )
    if part.code_execution_result is not None and part.code_execution_result.output:
        part.code_execution_result = part.code_execution_result.model_copy(
            update={"output": redactor.redact_text(part.code_execution_result.output)}
        )


class _UnknownInstructionShape(TypeError):
    """An instruction this module cannot redact: refuse, never send it as is."""


def _redact_instruction(llm_request: LlmRequest, redactor: Redactor) -> None:
    config = llm_request.config
    instruction = getattr(config, "system_instruction", None) if config else None
    if instruction is None:
        return
    # ADK sets a string today; the other shapes genai accepts are covered so a
    # change upstream does not send an instruction unredacted.
    config.system_instruction = _instruction_copy(instruction, redactor)


def _instruction_copy(instruction: Any, redactor: Redactor) -> Any:
    """A redacted copy of an instruction of any shape genai accepts."""
    if isinstance(instruction, str):
        return redactor.redact_text(instruction)
    if isinstance(instruction, types.Part):
        part = instruction.model_copy()
        _redact_part(part, redactor)
        return part
    if isinstance(instruction, types.Content):
        content = instruction.model_copy()
        content.parts = [
            _instruction_copy(part, redactor) for part in instruction.parts or []
        ]
        return content
    if isinstance(instruction, list):
        return [_instruction_copy(item, redactor) for item in instruction]
    raise _UnknownInstructionShape(type(instruction).__name__)


def create_redaction_before_model_callback(
    config: RedactionConfig,
) -> Callable[..., Optional[LlmResponse]]:
    """Redact the request about to leave for the model provider."""

    def before_model_callback(
        *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> Optional[LlmResponse]:
        session_id = _session_id(callback_context)
        if session_id is None:
            # Fail closed: without a session there is no table to restore
            # from, and sending the request unredacted is what was ruled out.
            logger.error("[REDACTION] no session id: the model call is refused")
            return _refusal("Redaction is enabled but this run has no session.")
        try:
            key = session_key(_server_secret(), session_id)
        except (RuntimeError, ValueError):
            logger.error(
                "[REDACTION] ENCRYPT_KEY is missing or too short: "
                "the model call is refused"
            )
            return _refusal(
                "Redaction is enabled but the server has no ENCRYPT_KEY to derive "
                "placeholders from."
            )
        # A new model call: what an earlier stream held back (one cut short by
        # an error, with no final response) must not open this answer.
        _end_stream(_stream_key(callback_context, session_id))
        redactor = Redactor(key, config.types, _mapping(session_id))
        for content in llm_request.contents or []:
            for part in content.parts or []:
                _redact_part(part, redactor)
        try:
            _redact_instruction(llm_request, redactor)
        except _UnknownInstructionShape as shape:
            logger.error(
                "[REDACTION] instruction of shape %s cannot be redacted: "
                "the model call is refused",
                shape,
            )
            return _refusal(
                "Redaction is enabled but this agent's instruction has a shape "
                "it cannot redact."
            )
        return None

    return before_model_callback


def create_redaction_before_tool_callback() -> Callable[..., Optional[dict]]:
    """Give the tool the real values behind the placeholders the model wrote."""

    def before_tool_callback(
        *, tool: Any, args: dict, tool_context: Any
    ) -> Optional[dict]:
        session_id = _session_id(tool_context)
        mapping = _mapping(session_id) if session_id else {}
        try:
            restored = restore_value(args, mapping, strict=True)
        except UnknownPlaceholder as error:
            tool_name = getattr(tool, "name", None) or str(tool)
            logger.warning(
                "[REDACTION] %s called with %d unknown placeholder(s): refused",
                tool_name,
                len(error.placeholders),
            )
            # The shape ``_on_tool_error`` gives a failed tool (``to_agent``).
            return {
                "success": False,
                "error": (
                    f"Unknown placeholder(s) {', '.join(error.placeholders)}: they stand "
                    "for no value in this conversation. Use only placeholders that "
                    "appear in the conversation, exactly as written."
                ),
            }
        # In place: ADK hands the tool this very dict, a copy of the stored call.
        args.clear()
        args.update(restored)
        return None

    return before_tool_callback


def _stream_key(context: Any, session_id: str) -> tuple[str, str, str]:
    """One stream per model call: same session, run and agent."""
    return (
        session_id,
        str(getattr(context, "invocation_id", "")),
        str(getattr(context, "agent_name", "")),
    )


def _end_stream(key: tuple[str, str, str]) -> None:
    _STREAMS.pop(key)


def create_redaction_after_model_callback() -> Callable[..., None]:
    """Show the user, and store, the real values in what the model wrote.

    Edits the response in place and returns None, so the callbacks after it
    (guardrails, usage recording) still run, on the restored text.
    """

    def after_model_callback(
        *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> None:
        session_id = _session_id(callback_context)
        if session_id is None:
            return None
        stream_key = _stream_key(callback_context, session_id)
        if not llm_response.partial:
            # The whole answer, or an empty one (an error, a block): the
            # stream, if any, is over either way.
            _end_stream(stream_key)
        content = llm_response.content
        if content is None or not content.parts:
            return None
        mapping = _mapping(session_id)
        if llm_response.partial:
            # A chunk: a placeholder may be split with the next one.
            restorer = _STREAMS.get(stream_key, lambda: StreamRestorer(mapping))
            for part in content.parts:
                if part.text:
                    part.text = restorer.feed(part.text)
            return None
        # The whole answer: restored at once.
        for part in content.parts:
            if part.text:
                part.text = restore_text(part.text, mapping)
            # The call as stored and shown: an interactive card
            # (``request_user_input``, ``confirm_destructive``) is drawn from
            # these arguments. Lenient here: a placeholder that stands for
            # nothing stays, and ``before_tool`` refuses the call.
            if part.function_call is not None and part.function_call.args:
                part.function_call = part.function_call.model_copy(
                    update={"args": restore_value(part.function_call.args, mapping)}
                )
        return None

    return after_model_callback


__all__ = [
    "create_redaction_after_model_callback",
    "create_redaction_before_model_callback",
    "create_redaction_before_tool_callback",
]
