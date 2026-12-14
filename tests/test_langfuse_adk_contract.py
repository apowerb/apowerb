"""The Langfuse export filter, checked against the spans ADK really emits."""

import pytest
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from opentelemetry import trace
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider

from apowerb.configs import langfuse_tracing as lt


class _FakeModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="ok")]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=3, candidates_token_count=1, total_token_count=4
            ),
        )


class _Collector(SpanProcessor):
    """Records each ended span and whether Langfuse would export it."""

    def __init__(self):
        self.spans = []
        self.exported = []
        # Langfuse's default filter is replaced by "no", so only ADK rules apply.
        self._should_export = lt._export_filter(lambda span: False)

    def on_end(self, span):
        self.spans.append(span)
        if self._should_export(span):
            self.exported.append(span)


@pytest.fixture(autouse=True)
def _reset_guard(monkeypatch):
    monkeypatch.setattr(lt, "_adk_span_seen", False)
    monkeypatch.setattr(lt, "_warned", set())
    monkeypatch.setattr(lt, "_parents_of_billed_spans", set())


@pytest.fixture
def warnings(monkeypatch):
    messages = []
    monkeypatch.setattr(lt._logger, "warning", messages.append)
    return messages


def _global_provider():
    # OpenTelemetry accepts a global provider once per process: reuse it if set.
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        trace.set_tracer_provider(TracerProvider())
    return trace.get_tracer_provider()


async def _run_agent():
    agent = LlmAgent(name="contract", model=_FakeModel(model="fake-model"))
    runner = InMemoryRunner(agent=agent, app_name="contract")
    session = await runner.session_service.create_session(
        app_name="contract", user_id="u"
    )
    message = types.Content(role="user", parts=[types.Part(text="hi")])
    async for _ in runner.run_async(
        user_id="u", session_id=session.id, new_message=message
    ):
        pass


@pytest.mark.parametrize("schema", ["1", "2"], ids=["legacy", "default"])
async def test_one_generation_and_a_root_span_are_exported(
    monkeypatch, warnings, schema
):
    monkeypatch.setenv("ADK_TELEMETRY_SCHEMA_VERSION_OPT_IN", schema)
    provider = _global_provider()
    collector = _Collector()
    provider.add_span_processor(lt._CallLlmTracker())
    provider.add_span_processor(collector)

    await _run_agent()

    names = [s.name for s in collector.spans]
    assert any(n.startswith(lt._GENERATE_CONTENT) for n in names), names
    assert (lt._CALL_LLM in names) == (schema == "1"), names

    assert any(s.parent is None for s in collector.exported), "trace is orphaned"
    generations = [
        s.name
        for s in collector.exported
        if s.name == lt._CALL_LLM or s.name.startswith(lt._GENERATE_CONTENT)
    ]
    assert len(generations) == 1, generations
    assert warnings == []


async def test_guard_warns_once_when_a_call_is_exported_twice(monkeypatch, warnings):
    monkeypatch.setenv("ADK_TELEMETRY_SCHEMA_VERSION_OPT_IN", "1")
    monkeypatch.setattr(lt, "_CALL_LLM", "renamed")
    provider = _global_provider()
    provider.add_span_processor(_Collector())

    await _run_agent()
    await _run_agent()

    assert len([m for m in warnings if "two generations" in m]) == 1, warnings


def test_guard_warns_once_when_no_adk_span_was_seen(monkeypatch, warnings):
    monkeypatch.setattr(lt, "_client", object())

    lt._check_run_was_traced()
    lt._check_run_was_traced()

    assert len(warnings) == 1


def test_guard_is_silent_when_langfuse_is_off(monkeypatch, warnings):
    monkeypatch.setattr(lt, "_client", None)

    lt._check_run_was_traced()

    assert warnings == []


async def test_guard_warns_when_a_real_run_has_a_renamed_scope(monkeypatch, warnings):
    monkeypatch.setattr(lt, "_client", object())
    monkeypatch.setattr(lt, "_ADK_SCOPE", "renamed")
    monkeypatch.setattr(
        InMemoryRunner, "run_async", lt._wrap_run_async(InMemoryRunner.run_async)
    )
    monkeypatch.setattr(lt, "_enter_run_identity", lambda *args: None)
    _global_provider().add_span_processor(_Collector())

    await _run_agent()

    assert len([m for m in warnings if "renamed it" in m]) == 1, warnings
