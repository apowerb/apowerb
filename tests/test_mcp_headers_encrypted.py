"""The headers of an agent's MCP servers hold tokens: they are stored encrypted."""

from __future__ import annotations

import json
from collections import namedtuple

import google.adk.tools.mcp_tool as adk_mcp
import pytest
from cryptography.fernet import Fernet

import apowerb.helpers.encryptor as encryptor
from apowerb.core import agent_main
from apowerb.core.agent_helpers import mcp_loader

OWNER = "u@example.com"
PLAIN = {"Authorization": "Bearer tok-SECRET-123"}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(encryptor, "fernet", Fernet(Fernet.generate_key()))


@pytest.fixture
def stored_headers():
    return {name: encryptor.encrypt_value(value) for name, value in PLAIN.items()}


def _servers(headers, transport="http"):
    return json.dumps(
        [
            {
                "name": "shop",
                "transport": transport,
                "url": "https://mcp.example.com/mcp",
                "headers": headers,
            }
        ]
    )


def _store_agent(monkeypatch, headers):
    row = {"agent_id": 1, "owner_id": OWNER, "mcp_servers": _servers(headers)}
    stored = namedtuple("Row", row)(**row)
    store = type(agent_main.agent_store)
    monkeypatch.setattr(store, "get_list_agents", lambda self, query: [stored])


def test_get_agent_gives_the_real_headers(monkeypatch, stored_headers):
    _store_agent(monkeypatch, stored_headers)

    agent = agent_main.get_agent(1, user_id=OWNER)

    assert agent["mcp_servers"][0]["headers"] == PLAIN


def test_fetch_agents_gives_the_real_headers(monkeypatch, stored_headers):
    _store_agent(monkeypatch, stored_headers)

    [agent] = agent_main.fetch_agents(OWNER)

    assert agent["mcp_servers"][0]["headers"] == PLAIN


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_running_agent_sends_the_real_headers(monkeypatch, stored_headers, transport):
    class FakeToolset:
        def __init__(self, connection_params):
            self.headers = connection_params.headers

    monkeypatch.setattr(adk_mcp, "McpToolset", FakeToolset)
    tools: list = []

    mcp_loader.load_mcp_servers(_servers(stored_headers, transport), tools)

    assert [tool.headers for tool in tools] == [PLAIN]
