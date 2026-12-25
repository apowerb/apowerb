"""``tool_load_and_query_data`` queries its dataset and nothing else.

The agent's SQL runs in DuckDB, which can open any file the server can:
``SELECT content FROM read_text('/etc/passwd')`` returned the file, and
``COPY ... TO`` wrote one. Only the download from S3 is replaced here; the
query runs in the real DuckDB.
"""

from __future__ import annotations

import pandas as pd
import pytest

from apowerb.tools_store.portfolio import data_handler

_MARKER = "not-in-the-dataset"


@pytest.fixture
def query(tmp_path, monkeypatch):
    """Run the tool on an ``orders`` dataset; ``{dir}`` is a server folder."""
    dataset = tmp_path / "orders.parquet"
    pd.DataFrame({"id": [1, 2], "total": [100, 200]}).to_parquet(dataset)
    (tmp_path / "other.txt").write_text(_MARKER)
    (tmp_path / "other.csv").write_text(f"word\n{_MARKER}\n")
    # DuckDB's default temp folder, relative to the working directory.
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".tmp").mkdir()
    (tmp_path / ".tmp" / "other.txt").write_text(_MARKER)
    monkeypatch.setattr(
        data_handler,
        "tool_data_loader",
        lambda data_table: {"success": True, "raw_data_file": str(dataset)},
    )

    def run(sql: str, table_name: str = "orders") -> dict:
        folder = tmp_path.as_posix()
        return data_handler.tool_load_and_query_data(
            table_name.replace("{dir}", folder), sql.replace("{dir}", folder)
        )

    return run


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT content FROM read_text('{dir}/other.txt')",
        "SELECT * FROM read_csv_auto('{dir}/other.csv')",
        "SELECT * FROM '{dir}/other.csv'",
        "SELECT file FROM glob('{dir}/*')",
        "SELECT content FROM read_text('.tmp/other.txt')",
        "SELECT file FROM glob('.tmp/*')",
        "SET enable_external_access = true; SELECT * FROM '{dir}/other.csv'",
    ],
)
def test_a_query_cannot_read_a_server_file(query, sql):
    result = query(sql)

    assert result["success"] is False, result
    assert _MARKER not in str(result)


@pytest.mark.parametrize(
    "sql",
    [
        "COPY (SELECT 1) TO '{dir}/new.csv'",
        "SELECT 1; COPY (SELECT 1) TO '{dir}/new.csv'",
        "ATTACH '{dir}/new.csv' AS other",
    ],
)
def test_a_query_cannot_write_a_server_file(query, tmp_path, sql):
    result = query(sql)

    assert result["success"] is False, result
    assert not (tmp_path / "new.csv").exists()


def test_a_table_name_cannot_write_a_server_file(query, tmp_path):
    query(
        "SELECT 1", table_name="t AS SELECT 1; COPY (SELECT 1) TO '{dir}/new.csv'; --"
    )

    assert not (tmp_path / "new.csv").exists()


@pytest.mark.parametrize("sql", ["SELECT 1; SELECT 2", "DELETE FROM orders"])
def test_only_a_single_read_query_is_accepted(query, sql):
    assert query(sql)["success"] is False


@pytest.mark.parametrize(
    ("sql", "row_count"),
    [
        ("SELECT * FROM orders", 2),
        ("SELECT * FROM orders;", 2),
        ("WITH big AS (SELECT * FROM orders WHERE total > 100) SELECT * FROM big", 1),
        ("DESCRIBE orders", 2),
        ("SUMMARIZE orders", 2),
    ],
)
def test_the_dataset_can_still_be_queried(query, sql, row_count):
    result = query(sql)

    assert result["success"] is True, result
    assert result["row_count"] == row_count


def test_a_refused_pivot_says_how_to_write_it(query):
    result = query("PIVOT orders ON id USING sum(total)")

    assert result["success"] is False
    assert "IN (" in result["message"]
    assert query("PIVOT orders ON id IN (1, 2) USING sum(total)")["success"] is True


def test_a_dataset_name_can_contain_a_hyphen(query):
    assert query('SELECT * FROM "my-orders"', table_name="my-orders")["row_count"] == 2


def test_a_dataset_path_can_contain_a_quote(tmp_path):
    dataset = tmp_path / "it's.csv"
    dataset.write_text("id\n1\n")

    with data_handler.DataHandler(dataset) as handler:
        handler.load_dataset("orders")
        assert len(handler.query("SELECT * FROM orders")) == 1
