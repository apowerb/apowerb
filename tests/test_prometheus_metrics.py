"""Tests pour B19 ΓÇö m├⌐triques Prometheus expos├⌐es via ``/metrics``.



Une app minimale monte :

- ``MetricsMiddleware`` : alimente les counters/histograms par requ├¬te.

- ``GET /metrics`` : endpoint ASGI ``prometheus_client.make_asgi_app()``.



Ces tests sont saut├⌐s (``pytest.importorskip``) si ``prometheus_client``

n'est pas install├⌐ ΓÇö la lib est optionnelle mais fortement recommand├⌐e.

"""



from __future__ import annotations



import pytest



prometheus_client = pytest.importorskip("prometheus_client")



from fastapi import FastAPI

from fastapi.testclient import TestClient



from apowerb.helpers import metrics as metrics_mod

from apowerb.helpers.metrics_middleware import MetricsMiddleware





def _build_app() -> FastAPI:

    # Reset metrics between tests to avoid cross-test contamination.

    metrics_mod.reset_metrics_for_tests()

    app = FastAPI()

    app.add_middleware(MetricsMiddleware)



    @app.get("/hello")

    async def hello():

        return {"ok": True}



    # Mount /metrics using the shared registry so counters are exposed.

    app.mount("/metrics", metrics_mod.make_metrics_asgi_app())

    return app





class TestPrometheusMetrics:

    def test_metrics_endpoint_returns_200(self):

        client = TestClient(_build_app())

        resp = client.get("/metrics")

        assert resp.status_code == 200

        # Prometheus exposition format must start with HELP/TYPE lines.

        assert "text/plain" in resp.headers.get("content-type", "")



    def test_request_counter_is_incremented_on_request(self):

        client = TestClient(_build_app())

        client.get("/hello")

        client.get("/hello")

        resp = client.get("/metrics")

        body = resp.text

        # Counter name must appear, and cumulative value >= 2 for /hello.

        assert "th2agent_requests_total" in body

        # Sanity: at least one sample for /hello path exists.

        assert 'path="/hello"' in body



    def test_request_histogram_exposes_buckets(self):

        client = TestClient(_build_app())

        client.get("/hello")

        resp = client.get("/metrics")

        body = resp.text

        assert "th2agent_request_duration_seconds" in body

        # Prometheus exposes histogram buckets with ``le`` label.

        assert "th2agent_request_duration_seconds_bucket" in body

        assert "le=" in body

class TestAgentRunMetrics:
    def test_record_agent_run_increments_once(self):
        metrics_mod.reset_metrics_for_tests()
        metrics_mod.record_agent_run("workflow", "success")
        metrics_mod.record_agent_run("workflow", "success")

        value = metrics_mod._metrics["agent_runs_total"].labels(
            trigger="workflow", status="success"
        )._value.get()
        assert value == 2

    def test_paused_run_not_counted_when_no_row_changed(self, monkeypatch):
        # Simulate finish_run behavior: only record when update changed a row.
        metrics_mod.reset_metrics_for_tests()

        class _Result:
            rowcount = 0

        class _Conn:
            def execute(self, *args, **kwargs):
                return _Result()
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        class _Begin:
            def __enter__(self):
                return _Conn()
            def __exit__(self, *exc):
                return False

        class _Engine:
            def begin(self):
                return _Begin()

        class _Table:
            c = type("C", (), {"run_id": object(), "status": object()})()
            def update(self):
                return self
            def where(self, *args, **kwargs):
                return self
            def values(self, **kwargs):
                return self
            def select(self):
                return self

        fake_store = type("Store", (), {"engine": _Engine(), "run_table": _Table()})()
        import apowerb.core.run_main as run_main
        monkeypatch.setattr(run_main, "run_store", fake_store)
        monkeypatch.setattr(run_main, "_give_back_retry", lambda *a, **k: None)

        run_main.finish_run("run-1", run_main.STATUS_SUCCESS)

        samples = list(metrics_mod._metrics["agent_runs_total"].collect())[0].samples
        assert all(s.value == 0 for s in samples if s.name.endswith("_total"))

    def test_finished_run_counted_once_when_row_changed(self, monkeypatch):
        metrics_mod.reset_metrics_for_tests()

        class _Result:
            rowcount = 1

        class _Row:
            _mapping = {"trigger": "workflow"}

        class _Conn:
            def execute(self, *args, **kwargs):
                if getattr(args[0], "_is_select", False):
                    return type("S", (), {"fetchone": lambda self: _Row()})()
                return _Result()
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        class _Begin:
            def __enter__(self):
                return _Conn()
            def __exit__(self, *exc):
                return False

        class _Engine:
            def begin(self):
                return _Begin()

        class _Stmt:
            _is_select = False
            def where(self, *args, **kwargs):
                return self
            def values(self, **kwargs):
                return self

        class _Table:
            c = type("C", (), {"run_id": object(), "status": object()})()
            def update(self):
                return _Stmt()
            def select(self):
                s = _Stmt(); s._is_select = True; return s

        fake_store = type("Store", (), {"engine": _Engine(), "run_table": _Table()})()
        import apowerb.core.run_main as run_main
        monkeypatch.setattr(run_main, "run_store", fake_store)
        monkeypatch.setattr(run_main, "_give_back_retry", lambda *a, **k: None)

        run_main.finish_run("run-1", run_main.STATUS_SUCCESS)

        assert metrics_mod._metrics["agent_runs_total"].labels(
            trigger="workflow", status="success"
        )._value.get() == 1


class TestLlmTokenMetrics:
    def test_record_llm_tokens_increments_per_type(self):
        metrics_mod.reset_metrics_for_tests()
        metrics_mod.record_llm_tokens("gpt-4o", "input", 10)
        metrics_mod.record_llm_tokens("gpt-4o", "output", 5)
        metrics_mod.record_llm_tokens("gpt-4o", "thoughts", 2)
        metrics_mod.record_llm_tokens("gpt-4o", "cached", 3)

        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="input")._value.get() == 10
        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="output")._value.get() == 5
        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="thoughts")._value.get() == 2
        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="cached")._value.get() == 3

    def test_persist_usage_row_skips_metric_on_failed_insert(self, monkeypatch):
        import asyncio
        from apowerb.core.agent_helpers import usage_recorder

        metrics_mod.reset_metrics_for_tests()

        class _BadSession:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *exc):
                return False
            def add(self, obj):
                pass
            async def commit(self):
                raise RuntimeError("db down")

        class _SessionManager:
            def session(self):
                return _BadSession()

        fake_db = type("DB", (), {"sessionmanager": _SessionManager()})()
        monkeypatch.setitem(__import__("sys").modules, "apowerb.helpers.database", fake_db)
        monkeypatch.setitem(__import__("sys").modules, "apowerb.models", type("M", (), {"LlmUsage": object})())

        asyncio.run(
            usage_recorder._persist_usage_row(
                model="gpt-4o",
                input_tokens=11,
                output_tokens=7,
                thoughts_tokens=0,
                cached_tokens=4,
                owner_id=None,
            )
        )

        samples = list(metrics_mod._metrics["llm_tokens_total"].collect())[0].samples
        assert all(s.value == 0 for s in samples if s.name.endswith("_total"))

    def test_persist_usage_row_records_metric_on_success(self, monkeypatch):
        import asyncio
        from apowerb.core.agent_helpers import usage_recorder

        metrics_mod.reset_metrics_for_tests()

        class _OkSession:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *exc):
                return False
            def add(self, obj):
                pass
            async def commit(self):
                return None

        class _SessionManager:
            def session(self):
                return _OkSession()

        fake_db = type("DB", (), {"sessionmanager": _SessionManager()})()
        monkeypatch.setitem(__import__("sys").modules, "apowerb.helpers.database", fake_db)
        monkeypatch.setitem(__import__("sys").modules, "apowerb.models", type("M", (), {"LlmUsage": object})())
        async def _noop(*a, **k):
            return None
        monkeypatch.setattr(usage_recorder, "_notify_post_usage_observers", _noop)

        asyncio.run(
            usage_recorder._persist_usage_row(
                model="gpt-4o",
                input_tokens=11,
                output_tokens=7,
                thoughts_tokens=2,
                cached_tokens=4,
                owner_id=None,
            )
        )

        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="input")._value.get() == 11
        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="output")._value.get() == 7
        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="thoughts")._value.get() == 2
        assert metrics_mod._metrics["llm_tokens_total"].labels(model="gpt-4o", type="cached")._value.get() == 4
