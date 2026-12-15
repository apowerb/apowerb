"""Tests for bi_datasets.tool_check_dataset_quality.

A forecast or a prediction built on duplicated rows, a half-empty column or a
target with a single value still comes back with a number, and nothing in
that number says it is wrong. These tests pin what the check reports, and,
as much, what it does not report on clean data: a check that warns about
everything is read by nobody.
"""

import contextlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import apowerb.bi.db_stores as db_stores
import apowerb.tools_store.portfolio.bi_datasets as bi_datasets
from apowerb.tools_store.portfolio.bi_datasets import _quality_report

OWNER = "owner@example.com"
OTHER = "other@example.com"


def _checks(report: dict) -> dict[tuple, str]:
    """(column, check) -> severity, for compact assertions."""
    return {(i["column"], i["check"]): i["severity"] for i in report["issues"]}


def _clean_rows() -> list[dict]:
    return [
        {"date": "2025-01-01", "region": "north", "revenue": 100},
        {"date": "2025-02-01", "region": "north", "revenue": 110},
        {"date": "2025-03-01", "region": "south", "revenue": 90},
        {"date": "2025-04-01", "region": "south", "revenue": 95},
    ]


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def test_clean_data_raises_nothing():
    """The positive control: every test below would pass against a check
    that flags everything."""
    report = _quality_report(_clean_rows())

    assert report["issues"] == []
    assert report["ready"] is True
    assert report["row_count"] == 4
    assert report["column_count"] == 3
    assert report["duplicate_rows"] == 0


def test_an_empty_dataset_is_blocking():
    report = _quality_report([])

    assert _checks(report) == {(None, "empty"): "blocking"}
    assert report["ready"] is False


def test_each_extra_copy_of_a_row_counts_as_one_duplicate():
    rows = _clean_rows() + [dict(_clean_rows()[0]), dict(_clean_rows()[0])]

    report = _quality_report(rows)

    assert report["duplicate_rows"] == 2
    assert _checks(report)[(None, "duplicate_rows")] == "warning"


def test_rows_differing_only_by_an_empty_value_are_not_merged_with_filled_ones():
    rows = [{"a": "1", "b": ""}, {"a": "1", "b": "x"}, {"a": "1", "b": None}]

    # "" and None are both missing, so rows 1 and 3 match; row 2 does not.
    assert _quality_report(rows)["duplicate_rows"] == 1


def test_missing_values_warn_from_a_fifth_of_the_column():
    rows = [{"x": str(i), "y": "" if i < 2 else "v"} for i in range(10)]

    report = _quality_report(rows)
    y = next(c for c in report["columns"] if c["name"] == "y")

    assert y["missing_count"] == 2
    assert y["missing_ratio"] == 0.2
    assert _checks(report)[("y", "missing_values")] == "warning"


def test_a_few_missing_values_stay_quiet():
    rows = [{"y": "" if i == 0 else "v" + str(i)} for i in range(10)]

    assert ("y", "missing_values") not in _checks(_quality_report(rows))


def test_an_entirely_empty_column_is_named_as_such():
    rows = [{"a": str(i), "b": ""} for i in range(5)]

    checks = _checks(_quality_report(rows))

    assert checks[("b", "empty_column")] == "warning"
    assert ("b", "missing_values") not in checks


def test_a_constant_column_is_flagged():
    rows = [{"country": "FR", "v": str(i)} for i in range(5)]

    assert _checks(_quality_report(rows))[("country", "constant")] == "warning"


def test_an_outlier_is_reported_with_the_bounds_it_broke():
    """A moderate outlier, on purpose: a far one (500 here) stays outside
    almost any fence and would not notice a wrong one."""
    rows = [{"amount": v} for v in (10, 11, 12, 13, 12, 11, 30)]

    report = _quality_report(rows)
    amount = report["columns"][0]

    # Quartiles 11 and 12.5, so the fences are 11 - 2.25 and 12.5 + 2.25.
    assert amount["outlier_bounds"] == [8.75, 14.75]
    assert amount["outlier_count"] == 1
    assert _checks(report)[("amount", "outliers")] == "warning"


def test_too_few_numbers_have_no_quartiles_and_no_outlier_verdict():
    report = _quality_report([{"amount": 1}, {"amount": 1000}, {"amount": 2}])

    assert ("amount", "outliers") not in _checks(report)
    assert report["issues"] == []


def test_only_the_columns_an_issue_names_are_detailed():
    """A tool result is paid for in tokens on every later model call: the
    statistics of a clean column tell the agent nothing to act on."""
    rows = [
        {"id": str(i), "segment": "a" if i % 2 else "b", "notes": ""} for i in range(6)
    ]

    report = _quality_report(rows)

    assert [c["name"] for c in report["columns"]] == ["notes"]
    assert report["column_count"] == 3


def test_an_all_distinct_column_reads_as_an_identifier_once_there_are_enough_rows():
    rows = [
        {"customer_id": f"C{i:03d}", "segment": "a" if i % 2 else "b"}
        for i in range(25)
    ]

    checks = _checks(_quality_report(rows))

    assert checks[("customer_id", "identifier_like")] == "info"
    assert ("segment", "identifier_like") not in checks


def test_a_small_table_is_not_suspected_of_identifiers():
    """Four distinct regions in four rows are not identifiers."""
    assert ("region", "identifier_like") not in _checks(_quality_report(_clean_rows()))


# ---------------------------------------------------------------------------
# The target
# ---------------------------------------------------------------------------


def test_a_target_with_a_single_value_is_blocking():
    rows = [{"x": str(i), "churn": "no"} for i in range(5)]

    report = _quality_report(rows, target_var="churn")

    assert _checks(report)[("churn", "target_constant")] == "blocking"
    assert report["ready"] is False


def test_an_empty_target_is_blocking():
    rows = [{"x": str(i), "churn": ""} for i in range(5)]

    report = _quality_report(rows, target_var="churn")

    assert _checks(report)[("churn", "target_empty")] == "blocking"
    assert report["ready"] is False


def test_rows_without_a_target_value_are_counted():
    rows = [
        {"x": str(i), "churn": "" if i == 0 else ("yes" if i % 2 else "no")}
        for i in range(10)
    ]

    report = _quality_report(rows, target_var="churn")

    assert report["target"]["missing_count"] == 1
    assert _checks(report)[("churn", "target_missing")] == "warning"
    assert report["ready"] is True


def test_a_rare_class_is_reported_with_its_share():
    rows = [{"x": str(i), "fraud": 1 if i < 3 else 0} for i in range(50)]

    report = _quality_report(rows, target_var="fraud")

    assert report["target"]["classes"] == {"0": 47, "1": 3}
    assert report["target"]["minority_share"] == 0.06
    assert _checks(report)[("fraud", "class_imbalance")] == "warning"


def test_balanced_classes_stay_quiet():
    rows = [{"x": str(i), "fraud": i % 2} for i in range(50)]

    report = _quality_report(rows, target_var="fraud")

    assert report["target"]["minority_share"] == 0.5
    assert ("fraud", "class_imbalance") not in _checks(report)


def test_a_continuous_target_is_not_read_as_classes():
    """Twelve monthly amounts are a quantity to forecast, not twelve classes
    each one twelfth of the rows."""
    rows = [{"month": str(i), "revenue": 100.5 + i * 3.25} for i in range(12)]

    report = _quality_report(rows, target_var="revenue")

    assert "classes" not in report["target"]
    assert ("revenue", "class_imbalance") not in _checks(report)


def test_the_target_is_never_suspected_of_being_an_identifier():
    rows = [{"revenue": 100.5 + i} for i in range(25)]

    report = _quality_report(rows, target_var="revenue")

    assert ("revenue", "identifier_like") not in _checks(report)


# ---------------------------------------------------------------------------
# The tool: owner scope, loading, unknown target
# ---------------------------------------------------------------------------

_CSV = (
    "date,region,revenue\n"
    "2025-01-01,north,100\n"
    "2025-02-01,north,110\n"
    "2025-02-01,north,110\n"
    "2025-03-01,south,90\n"
)

_ROWS: dict[str, SimpleNamespace] = {}


class _FakeDataStore:
    def __init__(self, db, owner=None):
        self._owner = owner

    async def get(self, file_id):
        row = _ROWS.get(file_id)
        if row is None or (self._owner and row.owner != self._owner):
            return None
        return row


def _register(file_id: str, owner: str) -> None:
    _ROWS[file_id] = SimpleNamespace(
        id=file_id,
        owner=owner,
        name="sales.csv",
        type="data",
        created_at=datetime.now(timezone.utc),
        config={
            "s3_key": f"bi/data/x/{file_id}.csv",
            "columns": ["date", "region", "revenue"],
        },
    )


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    _ROWS.clear()

    @contextlib.asynccontextmanager
    async def no_db():
        yield None

    monkeypatch.setattr(bi_datasets, "_get_session", no_db)
    monkeypatch.setattr(db_stores, "DatabaseDataStore", _FakeDataStore)
    monkeypatch.setattr(
        "apowerb.bi.data._bi_storage.read_file", lambda key: _CSV.encode()
    )
    monkeypatch.setenv("AGENT_OWNER", OWNER)


def test_the_tool_checks_the_owners_dataset():
    _register("ds1", OWNER)

    result = bi_datasets.tool_check_dataset_quality(dataset_id="ds1")

    assert result["success"] is True
    assert result["name"] == "sales.csv"
    assert result["row_count"] == 4
    assert result["duplicate_rows"] == 1
    assert result["truncated"] is False
    assert result["ready"] is True


def test_another_owners_dataset_gets_the_same_answer_as_a_missing_one():
    missing = bi_datasets.tool_check_dataset_quality(dataset_id="nope")
    _register("ds1", OTHER)
    foreign = bi_datasets.tool_check_dataset_quality(dataset_id="ds1")

    assert missing["success"] is False
    assert missing["error"] == foreign["error"]


def test_an_unknown_target_names_the_columns_that_exist():
    _register("ds1", OWNER)

    result = bi_datasets.tool_check_dataset_quality(
        dataset_id="ds1", target_var="sales"
    )

    assert result["success"] is False
    assert "'sales'" in result["error"]
    assert "date, region, revenue" in result["error"]


def test_no_owner_context_is_an_error(monkeypatch):
    monkeypatch.delenv("AGENT_OWNER", raising=False)

    result = bi_datasets.tool_check_dataset_quality(dataset_id="ds1")

    assert result["success"] is False
