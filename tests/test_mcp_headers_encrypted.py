"""The headers of an agent's MCP servers hold tokens: they are stored encrypted."""

from __future__ import annotations

import json
from collections import namedtuple

import google.adk.tools.mcp_tool as adk_mcp
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

import apowerb.helpers.encryptor as encryptor
from apowerb.core import agent_main, agent_seeds
from apowerb.core.agent_helpers import mcp_loader
from apowerb.schema.agent_schema import AgentCreateSchema
from tests.test_agent_revisions import _sqlite_engine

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


@pytest.fixture
def database(monkeypatch):
    """The real store on SQLite, without the module written for each agent."""
    store = agent_main.agent_store
    monkeypatch.setattr(store, "engine", _sqlite_engine())
    store.metadata.create_all(store.engine)
    monkeypatch.setattr(agent_main, "create_agent_module", lambda **kwargs: None)
    return store


def _agent(headers):
    agent = AgentCreateSchema(
        agent_name="reporter",
        agent_model="gemini-2.5-flash",
        agent_type="llm",
        agent_description="Reports on the shop",
        agent_instruction="Answer from the tools",
        mcp_servers=json.loads(_servers(headers)),
    )
    # The router adds them.
    return agent.model_copy(
        update={"owner_id": OWNER, "organization_id": "example.com"}
    )


def _column(store):
    with store.engine.begin() as connection:
        return connection.execute(select(store.agent_table.c.mcp_servers)).scalar_one()


def test_new_agent_is_saved_with_encrypted_headers(database):
    agent_main.register_agent(_agent(PLAIN))

    assert "tok-SECRET-123" not in _column(database)
    [server] = agent_main.get_agent(1, user_id=OWNER)["mcp_servers"]
    assert server["headers"] == PLAIN


def test_changed_headers_are_saved_encrypted(database):
    agent_main.register_agent(_agent({}))

    agent_main.update_agent(1, _agent(PLAIN), user_id=OWNER)

    assert "tok-SECRET-123" not in _column(database)
    [server] = agent_main.get_agent(1, user_id=OWNER)["mcp_servers"]
    assert server["headers"] == PLAIN


def test_headers_survive_a_save_without_change(database):
    """The page sends back what it was given: it must not be encrypted twice."""
    agent_main.register_agent(_agent(PLAIN))
    [server] = agent_main.get_agent(1, user_id=OWNER)["mcp_servers"]

    agent_main.update_agent(1, _agent(server["headers"]), user_id=OWNER)

    [server] = agent_main.get_agent(1, user_id=OWNER)["mcp_servers"]
    assert server["headers"] == PLAIN


@pytest.fixture
def exported(database, monkeypatch):
    """The files that an export writes, without S3."""
    files: dict = {}
    monkeypatch.setattr(type(database), "create_table", lambda self: None)
    monkeypatch.setattr(agent_seeds, "AgentStore", lambda: database)
    monkeypatch.setattr(agent_seeds, "_s3_write_yaml", files.__setitem__)
    monkeypatch.setattr(agent_seeds, "create_agent_module", lambda **kwargs: None)
    return files


def _seed(headers):
    return {
        "agent_id": 1,
        "agent_name": "reporter",
        "agent_model": "gemini-2.5-flash",
        "owner_id": OWNER,
        "mcp_servers": json.loads(_servers(headers)),
    }


def test_export_hides_every_header(database, exported):
    """A header can hold a token under any name."""
    headers = {**PLAIN, "X-Shop": "tok-SECRET-456"}
    agent_main.register_agent(_agent(headers))

    agent_seeds.export_agents(OWNER)

    [seed] = exported.values()
    assert "tok-SECRET" not in json.dumps(seed)
    assert set(seed["mcp_servers"][0]["headers"]) == set(headers)


def test_imported_headers_are_saved_encrypted(database, exported):
    agent_seeds._insert_agent_with_id(_seed(PLAIN), database)

    assert "tok-SECRET-123" not in _column(database)
    [server] = agent_main.get_agent(1, user_id=OWNER)["mcp_servers"]
    assert server["headers"] == PLAIN


def test_hidden_headers_are_not_imported(database, exported):
    """Otherwise the agent would send the mask to the server as its token."""
    headers = {**PLAIN, "X-Shop": agent_seeds.REDACTED}

    agent_seeds._insert_agent_with_id(_seed(headers), database)

    [server] = agent_main.get_agent(1, user_id=OWNER)["mcp_servers"]
    assert server["headers"] == PLAIN
