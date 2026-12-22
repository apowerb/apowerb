"""An agent with redaction on: the model never sees the data, the tools and the user do.

Most tests run a real ADK ``Runner`` with a fake model that records every
request it receives, so what is asserted is what would have left for the
provider -- not what a callback returned in isolation. The fake model answers
the way a real one would: it copies the placeholder it was shown into a tool
call, then into its reply.

The values are fake, and the server secret is a test one.
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.models import LlmRequest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import Field

from apowerb.core import redaction_callbacks
from apowerb.core.agent_helpers.agent_utils import _wire_redaction
from apowerb.core.guardrails import create_before_tool_callback
from apowerb.core.redaction import PLACEHOLDER_RE, RedactionConfig, ALL_TYPES
from apowerb.core.redaction_callbacks import (
    _BoundedLru,
    create_redaction_after_model_callback,
    create_redaction_before_model_callback,
    create_redaction_before_tool_callback,
)

EMAIL = "marie.dupont@acme.fr"
IBAN = "FR7630006000011234567890189"
BOSS = "boss@acme.fr"


_REAL_SERVER_SECRET = redaction_callbacks._server_secret


@pytest.fixture(autouse=True)
def _server_secret(monkeypatch):
    monkeypatch.setattr(
        redaction_callbacks, "_server_secret", lambda: "server-secret-for-tests"
    )


@pytest.fixture(autouse=True)
def _fresh_tables(monkeypatch):
    # The module keeps its tables for the life of the process: each test gets
    # its own, so none depends on what an earlier one left behind.
    monkeypatch.setattr(redaction_callbacks, "_MAPPINGS", _BoundedLru(10))
    monkeypatch.setattr(redaction_callbacks, "_STREAMS", _BoundedLru(10))


def _request_text(llm_request) -> str:
    """Everything a provider would receive, as one string."""
    dumped = [c.model_dump_json() for c in llm_request.contents or []]
    instruction = getattr(llm_request.config, "system_instruction", None)
    return "\n".join(dumped) + "\n" + str(instruction)


class FakeModel(BaseLlm):
    """Calls ``send_email`` with the first e-mail placeholder it sees, then replies."""

    model: str = "fake"
    seen: list[str] = Field(default_factory=list)
    calls: int = 0
    stream_reply: bool = False

    async def generate_content_async(self, llm_request, stream: bool = False):
        self.calls += 1
        text = _request_text(llm_request)
        self.seen.append(text)
        placeholder = next(
            (
                m.group(0)
                for m in PLACEHOLDER_RE.finditer(text)
                if "EMAIL" in m.group(0)
            ),
            "[EMAIL_00000000]",
        )
        if self.calls == 1:
            part = types.Part(
                function_call=types.FunctionCall(
                    name="send_email", args={"to": placeholder}
                )
            )
            yield LlmResponse(content=types.Content(role="model", parts=[part]))
            return
        reply = f"Sent to {placeholder}."
        if self.stream_reply:
            # The placeholder split across chunks, as a provider may stream it.
            cut = len("Sent to [EMA")
            for chunk in (reply[:cut], reply[cut:]):
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text=chunk)]),
                    partial=True,
                )
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=reply)])
        )


async def _run(*, instruction="Help the user.", stream=False, types_=ALL_TYPES):
    sent_to: list[str] = []

    def send_email(to: str) -> dict:
        """Send an e-mail."""
        sent_to.append(to)
        return {"status": "sent", "to": to, "iban_on_file": IBAN}

    before_model, after_model, before_tool = _wire_redaction(
        {"redaction": {"enabled": True, "types": list(types_)}},
        "agent",
        None,
        None,
        None,
    )
    model = FakeModel(seen=[], stream_reply=stream)
    agent = LlmAgent(
        name="agent",
        model=model,
        instruction=instruction,
        tools=[send_email],
        before_model_callback=before_model,
        after_model_callback=after_model,
        before_tool_callback=before_tool,
    )
    sessions = InMemorySessionService()
    session_id = f"s-{uuid.uuid4()}"
    await sessions.create_session(app_name="a", user_id="u", session_id=session_id)
    runner = Runner(agent=agent, app_name="a", session_service=sessions)
    message = types.Content(
        role="user", parts=[types.Part(text=f"Write to {EMAIL}, IBAN {IBAN}")]
    )
    run_config = RunConfig(
        streaming_mode=StreamingMode.SSE if stream else StreamingMode.NONE
    )
    events = [
        ev
        async for ev in runner.run_async(
            user_id="u",
            session_id=session_id,
            new_message=message,
            run_config=run_config,
        )
    ]
    session = await sessions.get_session(
        app_name="a", user_id="u", session_id=session_id
    )
    return model, sent_to, events, session


def _texts(events, *, partial):
    return [
        p.text
        for ev in events
        if bool(ev.partial) is partial
        for p in (ev.content.parts if ev.content else [])
        if p.text
    ]


# ---------------------------------------------------------------------------
# Through the real ADK runner
# ---------------------------------------------------------------------------


async def test_the_model_never_sees_the_values_the_tool_and_user_do():
    model, sent_to, events, _ = await _run(instruction=f"Report to {BOSS}.")
    assert model.calls == 2
    for request in model.seen:
        assert EMAIL not in request
        assert IBAN not in request
        assert BOSS not in request
    # The tool result, sent back on the second call, is redacted too.
    assert "[IBAN_" in model.seen[1]
    assert sent_to == [EMAIL]
    assert _texts(events, partial=False) == [f"Sent to {EMAIL}."]


async def test_the_stored_session_keeps_the_real_values():
    _, _, _, session = await _run()
    stored = "\n".join(ev.model_dump_json() for ev in session.events)
    # The user's message and the tool's result, as they happened.
    assert EMAIL in stored and IBAN in stored
    # The model's own answer, restored before it was stored.
    assert f"Sent to {EMAIL}." in stored


async def test_a_streamed_placeholder_split_across_chunks_reaches_the_user_whole():
    _, _, events, _ = await _run(stream=True)
    assert "".join(_texts(events, partial=True)) == f"Sent to {EMAIL}."
    assert _texts(events, partial=False) == [f"Sent to {EMAIL}."]


async def test_types_left_out_of_the_config_are_sent_as_they_are():
    model, _, _, _ = await _run(types_=["email"])
    assert EMAIL not in model.seen[0]
    assert IBAN in model.seen[0]


# ---------------------------------------------------------------------------
# The callbacks on their own
# ---------------------------------------------------------------------------


def _context(session_id="s-unit", invocation_id="i-1"):
    return SimpleNamespace(
        session=SimpleNamespace(id=session_id),
        invocation_id=invocation_id,
        agent_name="agent",
    )


def _chunk(text, partial=True):
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        partial=partial,
    )


@pytest.mark.parametrize("ending", ["empty final response", "next model call"])
def test_a_stream_cut_short_leaves_nothing_for_the_next_one(ending):
    # A stream held back "[EMA" (a placeholder may be split), then ended with
    # an error or a block: no final text. The next answer must not start with
    # the leftover.
    context = _context(session_id=f"s-cut-{ending}")
    after = create_redaction_after_model_callback()
    after(callback_context=context, llm_response=_chunk("see [EMA"))
    if ending == "empty final response":
        after(
            callback_context=context,
            llm_response=LlmResponse(content=None, partial=False),
        )
    else:
        create_redaction_before_model_callback(RedactionConfig(frozenset(ALL_TYPES)))(
            callback_context=context,
            llm_request=LlmRequest(contents=[]),
        )
    hello = _chunk("Hello")
    after(callback_context=context, llm_response=hello)
    assert hello.content.parts[0].text == "Hello"


def test_session_objects_shared_with_the_request_are_never_edited():
    # ADK copies each part, but not the args and responses they point to
    # (``_copy_content_for_request``). The parts below play the session's.
    stored = [
        types.Part(
            function_call=types.FunctionCall(name="send_email", args={"to": EMAIL})
        ),
        types.Part(
            function_response=types.FunctionResponse(
                name="send_email", response={"result": {"email": EMAIL}}
            )
        ),
    ]
    request = LlmRequest(
        contents=[types.Content(role="model", parts=[p.model_copy() for p in stored])]
    )
    # The request's parts do share the session's objects, as in ADK.
    assert request.contents[0].parts[0].function_call is stored[0].function_call
    callback = create_redaction_before_model_callback(
        RedactionConfig(frozenset(ALL_TYPES))
    )
    assert callback(callback_context=_context(), llm_request=request) is None
    assert EMAIL not in _request_text(request)
    assert stored[0].function_call.args == {"to": EMAIL}
    assert stored[1].function_response.response == {"result": {"email": EMAIL}}


def test_a_tool_called_with_an_unknown_placeholder_does_not_run():
    callback = create_redaction_before_tool_callback()
    args = {"to": "[EMAIL_00000000]"}
    result = callback(
        tool=SimpleNamespace(name="send_email"),
        args=args,
        tool_context=_context("s-unknown"),
    )
    assert result is not None and "[EMAIL_00000000]" in result["error"]
    # The shape a failed tool gives the model (``_on_tool_error``).
    assert result["success"] is False
    assert args == {"to": "[EMAIL_00000000]"}


def test_without_a_server_secret_the_model_call_is_refused(monkeypatch):
    monkeypatch.setattr(redaction_callbacks, "_server_secret", lambda: "")
    request = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part(text=EMAIL)])]
    )
    callback = create_redaction_before_model_callback(
        RedactionConfig(frozenset(ALL_TYPES))
    )
    refusal = callback(callback_context=_context(), llm_request=request)
    assert refusal is not None and "ENCRYPT_KEY" in refusal.content.parts[0].text


def test_an_empty_encrypt_key_refuses_the_model_call(monkeypatch):
    from apowerb.configs.settings import get_settings

    # The real accessor, not the test secret of the autouse fixture.
    monkeypatch.setattr(
        redaction_callbacks, "_server_secret", _REAL_SERVER_SECRET, raising=True
    )
    monkeypatch.setattr(get_settings(), "encrypt_key", "", raising=False)
    request = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part(text=EMAIL)])]
    )
    callback = create_redaction_before_model_callback(
        RedactionConfig(frozenset(ALL_TYPES))
    )
    refusal = callback(callback_context=_context(), llm_request=request)
    assert refusal is not None and "ENCRYPT_KEY" in refusal.content.parts[0].text


def test_without_a_session_the_model_call_is_refused():
    request = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part(text=EMAIL)])]
    )
    callback = create_redaction_before_model_callback(
        RedactionConfig(frozenset(ALL_TYPES))
    )
    refusal = callback(
        callback_context=SimpleNamespace(session=None), llm_request=request
    )
    assert refusal is not None


def test_restoring_the_answer_lets_the_callbacks_after_it_run():
    # Restored in place and None returned: ADK stops at the first callback
    # that returns something, and guardrails and usage recording come after.
    context = _context()
    request = LlmRequest(
        contents=[types.Content(role="user", parts=[types.Part(text=EMAIL)])]
    )
    create_redaction_before_model_callback(RedactionConfig(frozenset(ALL_TYPES)))(
        callback_context=context, llm_request=request
    )
    placeholder = PLACEHOLDER_RE.search(_request_text(request)).group(0)
    response = LlmResponse(
        content=types.Content(
            role="model", parts=[types.Part(text=f"Sent to {placeholder}.")]
        )
    )
    callback = create_redaction_after_model_callback()
    assert callback(callback_context=context, llm_response=response) is None
    assert response.content.parts[0].text == f"Sent to {EMAIL}."


def test_the_tables_drop_their_least_recently_used_entry_when_full():
    table = _BoundedLru(2)
    table.get("a", dict)["x"] = "kept"
    table.get("b", dict)
    table.get("a", dict)  # "a" used again: "b" is now the oldest
    table.get("c", dict)
    assert list(table) == ["a", "c"]
    assert table.get("a", dict) == {"x": "kept"}
    table.pop("a")
    table.pop("missing")
    assert list(table) == ["c"]


def test_a_stream_in_use_is_not_the_one_dropped_when_the_table_is_full():
    # Ten streams fit (``_fresh_tables``). The oldest is still being written:
    # what it holds back must reach its user.
    after = create_redaction_after_model_callback()
    oldest = _context(invocation_id="i-oldest")
    after(callback_context=oldest, llm_response=_chunk("see [EMA"))
    for n in range(9):
        after(
            callback_context=_context(invocation_id=f"i-{n}"), llm_response=_chunk("[")
        )
    after(callback_context=oldest, llm_response=_chunk("IL_"))
    after(callback_context=_context(invocation_id="i-new"), llm_response=_chunk("["))
    end = _chunk("x")
    after(callback_context=oldest, llm_response=end)
    assert end.content.parts[0].text == "[EMAIL_x"


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def _before(**_):
    return None


def _after(**_):
    return None


@pytest.mark.parametrize(
    "config",
    [None, {}, {"blocked_tools": ["x"]}, {"redaction": {"enabled": False}}, "not json"],
)
def test_agents_without_redaction_keep_their_callbacks_untouched(config):
    assert _wire_redaction(config, "a", _before, _after, None) == (
        _before,
        _after,
        None,
    )


@pytest.mark.parametrize("config", ["None", "null", ""])
def test_a_config_stored_as_empty_text_is_no_config_and_no_warning(config, caplog):
    # The other readers of ``guardrails_config`` in ``to_agent`` take these
    # for "nothing set": so must redaction, without a false alarm.
    caplog.set_level("WARNING")
    assert _wire_redaction(config, "a", _before, _after, None) == (
        _before,
        _after,
        None,
    )
    assert "not JSON" not in caplog.text


@pytest.mark.parametrize("config", ["not json", "{broken"])
def test_a_config_that_is_not_json_is_reported(config, caplog):
    caplog.set_level("WARNING")
    _wire_redaction(config, "a", _before, _after, None)
    assert "not JSON" in caplog.text


def test_redaction_runs_last_before_the_model_and_the_tool_first_after_the_model():
    blocked = create_before_tool_callback({"blocked_tools": ["delete_all"]})
    before_model, after_model, before_tool = _wire_redaction(
        '{"redaction": {"enabled": true}}', "a", [_before], _after, blocked
    )
    assert before_model[0] is _before and _is_redaction(before_model[1])
    assert _is_redaction(after_model[0]) and after_model[1] is _after
    # A blocked tool is refused before its arguments are restored.
    assert before_tool[0] is blocked and _is_redaction(before_tool[1])


def _is_redaction(callback) -> bool:
    return callback.__module__ == redaction_callbacks.__name__


# ---------------------------------------------------------------------------
# What the model writes, and parts other than text
# ---------------------------------------------------------------------------


async def test_the_stored_tool_call_shows_the_real_values():
    # Interactive cards (request_user_input...) are drawn from the stored call.
    _, _, _, session = await _run()
    calls = [
        p.function_call
        for ev in session.events
        for p in (ev.content.parts if ev.content else [])
        if p.function_call
    ]
    assert [c.args for c in calls] == [{"to": EMAIL}]


async def test_a_streamed_answer_leaves_nothing_behind():
    _, _, _, session = await _run(stream=True)
    assert not [key for key in redaction_callbacks._STREAMS if key[0] == session.id]


def test_code_and_its_output_are_redacted():
    request = LlmRequest(
        contents=[
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        executable_code=types.ExecutableCode(
                            code=f"send('{EMAIL}')", language="PYTHON"
                        )
                    ),
                    types.Part(
                        code_execution_result=types.CodeExecutionResult(
                            outcome="OUTCOME_OK", output=f"row: {EMAIL}"
                        )
                    ),
                ],
            )
        ]
    )
    callback = create_redaction_before_model_callback(
        RedactionConfig(frozenset(ALL_TYPES))
    )
    callback(callback_context=_context(), llm_request=request)
    assert EMAIL not in _request_text(request)


@pytest.mark.parametrize(
    "instruction",
    [
        f"Report to {BOSS}.",
        types.Part(text=f"Report to {BOSS}."),
        types.Content(role="system", parts=[types.Part(text=f"Report to {BOSS}.")]),
        [f"Report to {BOSS}.", types.Part(text=BOSS)],
    ],
)
def test_every_shape_of_instruction_is_redacted(instruction):
    request = LlmRequest(
        config=types.GenerateContentConfig(system_instruction=instruction)
    )
    callback = create_redaction_before_model_callback(
        RedactionConfig(frozenset(ALL_TYPES))
    )
    callback(callback_context=_context(), llm_request=request)
    assert BOSS not in str(request.config.system_instruction)


@pytest.mark.parametrize(
    "instruction",
    [
        {"parts": [{"text": f"Report to {BOSS}."}]},
        [f"Report to {BOSS}.", {"text": BOSS}],
    ],
)
def test_an_instruction_of_an_unknown_shape_refuses_the_model_call(instruction):
    # Not a shape it can redact: refused, rather than sent as it is.
    request = LlmRequest(config=types.GenerateContentConfig())
    request.config.system_instruction = instruction  # past validation
    callback = create_redaction_before_model_callback(
        RedactionConfig(frozenset(ALL_TYPES))
    )
    refusal = callback(callback_context=_context(), llm_request=request)
    assert refusal is not None
    assert BOSS not in refusal.content.parts[0].text


# ---------------------------------------------------------------------------
# Through to_agent, with the rest of its chain
# ---------------------------------------------------------------------------


OWNER = "redaction@example.com"


def _agent_through_to_agent(monkeypatch, guardrails: dict):
    from apowerb.core.agent_helpers import agent_utils, extras_loader

    row = {
        "agent_id": 4343,
        "agent_name": "Redacted",
        "agent_model": "gemini/gemini-2.5-flash",
        "agent_model_params": "{}",
        "agent_description": "",
        "agent_instruction": f"Report to {BOSS}.",
        "agent_tools": "[]",
        "agent_type": "base",
        "sub_agents": "[]",
        "owner_id": OWNER,
        "organization_id": "test",
        "project_id": "test",
        "memory_enabled": "false",
        "artifacts_enabled": "false",
        "mcp_servers": None,
        "guardrails_config": json.dumps(guardrails),
    }
    monkeypatch.setattr(extras_loader, "_owner_category_params", lambda *a, **k: {})
    monkeypatch.setattr(
        agent_utils, "get_agent_details", lambda agent_id, **_: dict(row)
    )
    return agent_utils.to_agent("agent4343")


class _RecordingLlm(BaseLlm):
    seen: list[str] = Field(default_factory=list)

    async def generate_content_async(self, llm_request, stream=False):
        self.seen.append(_request_text(llm_request))
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="noted")])
        )


async def _run_agent(agent, text: str) -> str:
    sessions = InMemorySessionService()
    session_id = f"s-{uuid.uuid4()}"
    await sessions.create_session(app_name="t", user_id=OWNER, session_id=session_id)
    runner = Runner(app_name="t", agent=agent, session_service=sessions)
    message = types.Content(role="user", parts=[types.Part(text=text)])
    out = []
    async for ev in runner.run_async(
        user_id=OWNER, session_id=session_id, new_message=message
    ):
        if ev.content and ev.content.parts:
            out += [p.text for p in ev.content.parts if p.text]
    return " ".join(out)


async def test_to_agent_wires_redaction_into_its_whole_chain(monkeypatch):
    agent = _agent_through_to_agent(monkeypatch, {"redaction": {"enabled": True}})
    agent.model = llm = _RecordingLlm(model="fake")
    await _run_agent(agent, f"My email is {EMAIL}, IBAN {IBAN}")
    assert len(llm.seen) == 1
    for value in (EMAIL, IBAN, BOSS):
        assert value not in llm.seen[0]


async def test_a_blocking_guardrail_still_answers_before_redaction(monkeypatch):
    agent = _agent_through_to_agent(
        monkeypatch, {"blocked_terms": ["forbidden"], "redaction": {"enabled": True}}
    )
    agent.model = llm = _RecordingLlm(model="fake")
    text = await _run_agent(agent, f"forbidden: {EMAIL}")
    assert llm.seen == []
    assert "not allowed by the guardrail policy" in text
