"""A Mage that was configured but left without its key answers 503, not 500 (#95).

`MageAPIClient.__init__` refused to build without `BASE_URL` or `API_KEY` by
raising `ValueError`. That happens when `get_orchestrator()` first builds the
client, before any call that `ask_orchestrator` could classify, so no route
translated it: the caller got a bare 500 with no body, on every request,
since `get_orchestrator()` only keeps the instance once construction succeeds.

The state is a plausible one: an empty environment variable reads as unset,
so `BASE_URL` set and `API_KEY=` left empty is exactly what a half-finished
`.env` produces.

These tests go through the real `get_orchestrator()` and the real client
constructor, and only replace the settings. Patching `get_orchestrator` or the
client away would prove the handlers and leave the bug where it was.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apowerb.auth.dependencies import get_current_user
from apowerb.bi import refresh_router
from apowerb.bi.dashboards.core import Dashboard
from apowerb.bi.dependencies import get_dashboard_service
from apowerb.configs.settings import Settings
from apowerb.routers import scheduler as scheduler_router
from apowerb.scheduler import mage as mage_mod
from apowerb.scheduler.mage import MageAPIClient
from apowerb.scheduler.th2etl_client import OrchestratorUnavailable


def _settings(**overrides) -> Settings:
    base = dict(
        working_mode="development",
        encrypt_key="k" * 32,
        rag_webhook_secret="a-real-secret-value",
        orchestrator="mage",
        base_url="http://mage.example.test:6789",
        api_key="",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def cfg(monkeypatch):
    """`BASE_URL` set, `API_KEY` empty, and no client built yet."""
    cfg = _settings()
    monkeypatch.setattr(mage_mod, "settings", cfg)
    monkeypatch.setattr(MageAPIClient, "_instance", None)
    monkeypatch.setattr(mage_mod, "_orchestrator_instance", None)
    return cfg


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides,missing",
    [({"api_key": ""}, "API_KEY"), ({"base_url": ""}, "BASE_URL")],
    ids=["api_key", "base_url"],
)
def test_a_missing_setting_is_an_orchestrator_outage_naming_it(
    monkeypatch, overrides, missing
):
    monkeypatch.setattr(mage_mod, "settings", _settings(**overrides))
    monkeypatch.setattr(MageAPIClient, "_instance", None)

    with pytest.raises(OrchestratorUnavailable) as caught:
        MageAPIClient()

    assert missing in str(caught.value)
    # The orchestrator was never asked anything: it did not fail to answer.
    assert caught.value.unreachable is False


def test_a_complete_configuration_still_builds_the_client(monkeypatch):
    """Positive control: refusing to build unconditionally would satisfy the
    test above."""
    monkeypatch.setattr(mage_mod, "settings", _settings(api_key="a-real-mage-key"))
    monkeypatch.setattr(MageAPIClient, "_instance", None)

    assert MageAPIClient().api_key == "a-real-mage-key"


# ---------------------------------------------------------------------------
# The scheduler router, which builds the client through its proxy
# ---------------------------------------------------------------------------


@pytest.fixture
def scheduler_client():
    app = FastAPI()
    app.include_router(scheduler_router.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: type(
        "U", (), {"email": "someone@example.test"}
    )()
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("url", ["/api/pipelines", "/api/pipelines/agents/schedules"])
def test_scheduler_routes_answer_503_naming_the_missing_key(cfg, scheduler_client, url):
    with (
        patch.object(scheduler_router, "get_settings", lambda: cfg),
        patch.object(scheduler_router, "_get_user_agent_ids", lambda _user_id: {"75"}),
    ):
        got = scheduler_client.get(url)

    assert got.status_code == 503, got.text
    assert "API_KEY" in got.json()["detail"]


# ---------------------------------------------------------------------------
# The dashboard refresh router, which called get_orchestrator() outside its try
# ---------------------------------------------------------------------------


@pytest.fixture
def refresh_client():
    dashboard = Dashboard.create(title="Sales", description="", slug="sales")
    svc = AsyncMock()
    svc.get = AsyncMock(return_value=dashboard)

    user = MagicMock()
    user.email = "someone@example.test"

    async def _user():
        return user

    async def _svc():
        return svc

    app = FastAPI()
    app.include_router(refresh_router.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_dashboard_service] = _svc
    return TestClient(app, raise_server_exceptions=False), dashboard.id


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_refresh_routes_answer_503_naming_the_missing_key(cfg, refresh_client, method):
    client, dashboard_id = refresh_client
    base = f"/api/v1/dashboards/{dashboard_id}/schedules"
    url = base if method == "GET" else f"{base}/sched-1"
    with (
        patch.object(refresh_router, "get_settings", lambda: cfg),
        patch.object(refresh_router, "fetch_agents", return_value=[{"agent_id": 75}]),
    ):
        got = client.request(method, url)

    assert got.status_code == 503, got.text
    assert "API_KEY" in got.json()["detail"]


def test_the_failure_is_not_cached_so_fixing_the_key_is_enough(
    cfg, scheduler_client, monkeypatch
):
    """`get_orchestrator()` keeps the instance only once construction succeeds.
    That is what made the 500 repeat on every request, and it is also what lets
    an operator who sets the key recover without a restart. Keep the second."""
    with patch.object(scheduler_router, "get_settings", lambda: cfg):
        assert scheduler_client.get("/api/pipelines").status_code == 503
    assert mage_mod._orchestrator_instance is None

    monkeypatch.setattr(mage_mod, "settings", _settings(api_key="a-real-mage-key"))
    assert mage_mod.get_orchestrator().client.api_key == "a-real-mage-key"
