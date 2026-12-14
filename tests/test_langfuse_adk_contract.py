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
            content=types.Content(role="model", parts=[types.Part(text="ok")])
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
async def test_one_generation_and_a_root_span_are_exported(monkeypatch, schema):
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
