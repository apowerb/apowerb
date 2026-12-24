"""A SELECT-only config runs in a read-only transaction.

``SELECT setval(...)`` or a function that writes looks like a plain read: only
the database can refuse it.
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock

import pytest

from apowerb.tools_store.portfolio import database

_PARAMS = {"DB_NAME": "shop", "DB_USER": "u", "DB_PASSWORD": "p"}


def _events(conn: MagicMock) -> list[str]:
    """What happened on the connection, in order: SQL texts and method names."""
    return [c.args[0] if c[0].endswith("execute") else c[0] for c in conn.mock_calls]


def _run_bound(monkeypatch, module: str, sql: str, **params) -> list[str]:
    """Run ``sql`` through the agent's tool on a fake connection."""
    connect = MagicMock()
    connect.return_value.cursor.return_value.fetchall.return_value = []
    if module == "pyodbc":
        # pyodbc needs a system driver, which CI does not have.
        monkeypatch.setitem(sys.modules, "pyodbc", MagicMock(connect=connect))
    else:
        monkeypatch.setattr(f"{module}.connect", connect)
    run_sql = database.make_database_tools("agent1", db_params={**_PARAMS, **params})[0]
    assert run_sql(sql)["success"] is True
    return _events(connect.return_value)


def _assert_runs_inside(events: list[str], read_only: str) -> None:
    """The query runs after the transaction opens and before it ends."""
    assert events.index(read_only) < events.index("SELECT 1") < events.index("rollback")


@pytest.mark.parametrize(
    "module,db_type,read_only",
    [
        ("psycopg2", "postgresql", "SET TRANSACTION READ ONLY"),
        ("pymysql", "mysql", "START TRANSACTION READ ONLY"),
    ],
)
def test_select_only_config_is_read_only(monkeypatch, module, db_type, read_only):
    events = _run_bound(monkeypatch, module, "SELECT 1", DB_TYPE=db_type)
    _assert_runs_inside(events, read_only)
    # No timeout is added: long reports ran before, they still do.
    assert not any("timeout" in e or "max_execution" in e for e in events)


def test_module_level_tool_is_read_only(monkeypatch):
    conn = MagicMock()
    conn.cursor.return_value.fetchall.return_value = []
    monkeypatch.setattr(database, "_get_connection", lambda: conn)
    assert database.tool_run_sql("SELECT 1")["success"] is True
    _assert_runs_inside(_events(conn), "SET TRANSACTION READ ONLY")


def test_writable_config_is_not_read_only(monkeypatch):
    events = _run_bound(
        monkeypatch, "psycopg2", "INSERT INTO t VALUES (1)", DB_ALLOWED_OPS="INSERT"
    )
    assert "commit" in events
    assert not any("READ ONLY" in e for e in events)


def test_sql_server_has_no_read_only_transaction(monkeypatch):
    events = _run_bound(monkeypatch, "pyodbc", "SELECT 1", DB_TYPE="mssql")
    assert "SELECT 1" in events
    assert not any("READ ONLY" in e for e in events)
