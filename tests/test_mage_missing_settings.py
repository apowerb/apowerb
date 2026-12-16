"""A Mage client that cannot be built is an orchestrator that cannot be asked.

`MageAPIClient.__init__` refused a missing `base_url` or `api_key` with a
`ValueError`. That happened while the client was being built, before
`ask_orchestrator` could classify anything, and no route catches `ValueError`:
a deployment that set `BASE_URL` but left `API_KEY` empty answered every
scheduler route with a bare 500 and no body (#95).

The client now raises `OrchestratorUnavailable(unreachable=False)`, the same
exception the routes already turn into their 503, with a message that names
the setting to fill in.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apowerb.auth.dependencies import get_current_user
from apowerb.configs.settings import Settings
from apowerb.routers import scheduler as scheduler_router_mod
from apowerb.scheduler import mage as mage_mod
from apowerb.scheduler.th2etl_client import OrchestratorUnavailable


def _settings(**overrides) -> Settings:
    base = dict(
        working_mode="development",
        encrypt_key="k" * 32,
        rag_webhook_secret="a-real-secret-value",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _fresh_singletons():
    """`MageAPIClient` and the orchestrator are module-level singletons: a
    client built by another test must not answer for this one."""
    with (
        patch.object(mage_mod.MageAPIClient, "_instance", None),
        patch.object(mage_mod, "_orchestrator_instance", None),
    ):
        yield


@pytest.mark.parametrize(
    "overrides,named",
    [
        ({"base_url": "http://mage.internal:6789", "api_key": ""}, "API_KEY"),
        ({"base_url": "", "api_key": "a-key"}, "BASE_URL"),
    ],
    ids=["empty API_KEY", "empty BASE_URL"],
)
def test_a_missing_setting_is_an_orchestrator_that_cannot_be_asked(overrides, named):
    with patch.object(mage_mod, "settings", _settings(**overrides)):
        with pytest.raises(OrchestratorUnavailable) as caught:
            mage_mod.MageAPIClient()

    # The orchestrator was never called: nothing was unreachable, the
    # installation is incomplete.
    assert caught.value.unreachable is False
    assert named in str(caught.value)


def test_a_complete_configuration_still_builds_the_client():
    """A positive control: the guard must not refuse a client it can build."""
    cfg = _settings(base_url="http://mage.internal:6789", api_key="a-key")
    with patch.object(mage_mod, "settings", cfg):
        client = mage_mod.MageAPIClient()

    assert client.base_url == "http://mage.internal:6789"
    assert client.api_key == "a-key"


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(scheduler_router_mod.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: type(
        "U", (), {"email": "someone@example.test"}
    )()
    return TestClient(app, raise_server_exceptions=False)


def test_an_empty_api_key_answers_503_naming_the_setting(client):
    """The case from #95, end to end through the real `get_orchestrator`:
    `BASE_URL` set, `API_KEY` left empty."""
    cfg = _settings(base_url="http://mage.internal:6789", api_key="")
    with (
        patch.object(mage_mod, "settings", cfg),
        patch.object(scheduler_router_mod, "get_settings", lambda: cfg),
    ):
        response = client.get("/api/pipelines")

    assert response.status_code == 503
    assert "API_KEY" in response.json()["detail"]
