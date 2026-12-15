"""A missing orchestrator setting is a configuration problem, not a bare 500 (#95).

`MageAPIClient.__init__` checked `base_url` and `api_key` before any HTTP call
and raised `ValueError` when one was empty. That happened while
`get_orchestrator()` was building the client, so before `ask_orchestrator`
could classify anything, and no route caught it: a deployment that set
`BASE_URL` but left `API_KEY` empty got a 500 with no body, on every request,
because the failed construction was never cached and was retried each time.

The clients now raise `OrchestratorUnavailable(unreachable=False)` instead,
the exception every route already turns into a 503, with a message naming the
setting to fill in. These tests drive the real `get_orchestrator()` (only the
settings are replaced), so they cover the construction path itself and not a
stand-in for it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apowerb.auth.dependencies import get_current_user
from apowerb.configs.settings import Settings
from apowerb.routers import scheduler as scheduler_router_mod
from apowerb.scheduler import mage as mage_mod
from apowerb.scheduler.mage import MageAPIClient
from apowerb.scheduler.th2etl_client import OrchestratorUnavailable, Th2etlAPIClient


def _settings(**overrides) -> Settings:
    base = dict(
        working_mode="development",
        encrypt_key="k" * 32,
        rag_webhook_secret="a-real-secret-value",
    )
    base.update(overrides)
    return Settings(**base)


# The deployment the issue describes: the address is set, the key is empty.
KEY_LEFT_EMPTY = dict(base_url="http://mage.internal:6789", api_key="")


@pytest.fixture(autouse=True)
def _fresh_singletons(monkeypatch):
    """Both the client and the orchestrator are process-wide singletons. Reset
    them so each test builds its own, from the settings it patched in."""
    monkeypatch.setattr(MageAPIClient, "_instance", None)
    monkeypatch.setattr(mage_mod, "_orchestrator_instance", None)


# ---------------------------------------------------------------------------
# The clients
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides,setting",
    [
        (KEY_LEFT_EMPTY, "API_KEY"),
        (dict(base_url="", api_key="a-real-mage-key"), "BASE_URL"),
    ],
    ids=["api_key empty", "base_url empty"],
)
def test_mage_client_reports_a_missing_setting_as_a_configuration_problem(
    overrides, setting
):
    with patch.object(mage_mod, "settings", _settings(**overrides)):
        with pytest.raises(OrchestratorUnavailable) as raised:
            MageAPIClient()
    assert raised.value.unreachable is False
    assert setting in str(raised.value)


def test_th2etl_client_reports_a_missing_url_as_a_configuration_problem():
    with pytest.raises(OrchestratorUnavailable) as raised:
        Th2etlAPIClient("")
    assert raised.value.unreachable is False
    assert "TH2ETL_BASE_URL" in str(raised.value)


def test_a_complete_mage_configuration_still_builds_a_client():
    """The positive control: raising unconditionally would pass the tests
    above."""
    cfg = _settings(base_url="http://mage.internal:6789", api_key="a-real-mage-key")
    with patch.object(mage_mod, "settings", cfg):
        client = MageAPIClient()
    assert client.api_key == "a-real-mage-key"


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


@pytest.fixture
def scheduler_client():
    app = FastAPI()
    app.include_router(scheduler_router_mod.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: type(
        "U", (), {"email": "someone@example.test"}
    )()
    return TestClient(app, raise_server_exceptions=False)


def test_listing_pipelines_with_an_empty_api_key_answers_503_naming_the_setting(
    scheduler_client,
):
    cfg = _settings(**KEY_LEFT_EMPTY)
    with (
        patch.object(mage_mod, "settings", cfg),
        patch.object(scheduler_router_mod, "get_settings", lambda: cfg),
    ):
        got = scheduler_client.get("/api/pipelines")
    assert got.status_code == 503, got.text
    assert "API_KEY" in got.json()["detail"]


def test_the_answer_is_the_same_on_the_next_request(scheduler_client):
    """The failed construction is not cached, so every request builds the
    client again. Each of them must get the 503, not only the first."""
    cfg = _settings(**KEY_LEFT_EMPTY)
    with (
        patch.object(mage_mod, "settings", cfg),
        patch.object(scheduler_router_mod, "get_settings", lambda: cfg),
    ):
        statuses = [
            scheduler_client.get("/api/pipelines").status_code for _ in range(2)
        ]
    assert statuses == [503, 503]


@pytest.fixture
def dashboard_client():
    from apowerb.bi.dependencies import get_dashboard_service
    from apowerb.bi.refresh_router import router as refresh_router

    app = FastAPI()
    app.include_router(refresh_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: type(
        "U", (), {"email": "someone@example.test"}
    )()
    app.dependency_overrides[get_dashboard_service] = lambda: AsyncMock()
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "method,url",
    [
        ("GET", "/api/v1/dashboards/d1/schedules"),
        ("DELETE", "/api/v1/dashboards/d1/schedules/1"),
    ],
    ids=["list", "delete"],
)
def test_dashboard_schedule_routes_answer_503_when_a_setting_is_missing(
    dashboard_client, method, url
):
    """These two routes called `get_orchestrator()` above their `try`, so the
    construction failure escaped the 503 handler that sits right below it."""
    import apowerb.bi.refresh_router as bi

    cfg = _settings(**KEY_LEFT_EMPTY)
    with (
        patch.object(mage_mod, "settings", cfg),
        patch.object(bi, "get_settings", lambda: cfg),
        patch.object(bi, "fetch_agents", lambda _email: []),
    ):
        got = dashboard_client.request(method, url)
    assert got.status_code == 503, got.text
    assert "API_KEY" in got.text
