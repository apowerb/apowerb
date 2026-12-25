"""``tool_db`` only accepts a table name, never a piece of SQL.

The name goes straight into ``SELECT * FROM {table_name}``: with
``orders; UPDATE orders SET total = 0; COMMIT; --`` a SELECT-only config wrote
to the database. Anything other than a name is refused before connecting.
"""

from __future__ import annotations

import psycopg2
import pytest

from apowerb.tools_store.portfolio import database
from apowerb.tools_store.tool_env import tool_env

_PARAMS = {
    "DB_TYPE": "postgresql",
    "DB_NAME": "demo",
    "DB_USER": "reader",
    "DB_PASSWORD": "x",
    "DB_ALLOWED_OPS": "SELECT",
}


class _FakeConnection:
    """Connection and cursor in one, recording the queries it receives."""

    def __init__(self):
        self.queries: list[str] = []

    def cursor(self, cursor_factory=None):
        return self

    def execute(self, sql, params=None):
        self.queries.append(sql)

    def fetchall(self):
        return [{"id": 1}]

    def close(self):
        pass


@pytest.fixture
def connections(monkeypatch):
    opened: list[_FakeConnection] = []

    def connect(**kwargs):
        opened.append(_FakeConnection())
        return opened[-1]

    monkeypatch.setattr(psycopg2, "connect", connect)
    return opened


@pytest.fixture(params=["env", "bound"])
def tool_db(request):
    """Both versions of the tool: the module-level one and the per-agent one."""
    if request.param == "bound":
        tools = database.make_database_tools("agent-test", db_params=_PARAMS)
        yield next(t for t in tools if t.__name__.startswith("tool_db"))
    else:
        with tool_env(_PARAMS):
            yield database.tool_db


@pytest.mark.parametrize(
    "table_name",
    [
        "orders; UPDATE orders SET total = 0; COMMIT; --",
        "orders UPDATE orders SET total = 0",  # SQL Server needs no semicolon
        "orders, customers",
        "orders --",
        "(SELECT setval('orders_id_seq', 1)) AS x",
        "orders\n",
        "",
        None,  # a workflow template can render to null or a number
        123,
    ],
)
def test_anything_but_a_table_name_is_refused_before_connecting(
    tool_db, connections, table_name
):
    result = tool_db(table_name)

    assert result["success"] is False, result
    assert "table name" in result["error"]
    assert connections == []


@pytest.mark.parametrize("table_name", ["orders", "sales.orders", "mydb.dbo.orders"])
def test_a_plain_table_name_is_read(tool_db, connections, table_name):
    result = tool_db(table_name)

    assert result["success"] is True, result
    assert result["data"] == [{"id": 1}]
    assert connections[0].queries == [f"SELECT * FROM {table_name} LIMIT %s"]
