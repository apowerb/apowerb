"""Tests for the data warehouse tools (Snowflake, Databricks, BigQuery,
Redshift) and their shared read-only guard.

Request shapes are pinned against the contracts verified 2026-10-06 (see each
module docstring). httpx / boto3 / google-auth are mocked throughout — no
network, no real warehouse.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from botocore.exceptions import ClientError

from apowerb.tools_store.portfolio import (
    bigquery,
    databricks,
    redshift,
    snowflake,
    warehouse_core,
)
from apowerb.tools_store.tool_env import with_tool_config


def _resp(payload: dict | None = None, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload or {}
    resp.raise_for_status.return_value = None
    resp.text = ""
    return resp


def _http_error(status_code: int, text: str = "") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://example.test")
    response = httpx.Response(status_code, text=text, request=request)
    return httpx.HTTPStatusError("err", request=request, response=response)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    for module in (snowflake, databricks, bigquery, redshift):
        monkeypatch.setattr(module.time, "sleep", lambda _s: None)


# ═══════════════════════════ read-only guard ═══════════════════════════
class TestReadOnlyGuard:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM t",
            "  select a from t;  ",
            "WITH x AS (SELECT 1) SELECT * FROM x",
            "SHOW TABLES",
            "DESCRIBE t",
            "SELECT REPLACE(name, 'a', 'b'), updated_at FROM t",
            "SELECT * FROM t WHERE note = 'please delete; drop it'",
            "SELECT 1 -- delete later",
        ],
    )
    def test_allowed(self, sql):
        assert warehouse_core.validate_read_only_sql(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            "",
            "DELETE FROM t",
            "INSERT INTO t VALUES (1)",
            "WITH x AS (SELECT 1) DELETE FROM t",
            "SELECT 1; DROP TABLE t",
            "SELECT * FROM t; SELECT 2",
            "MERGE INTO t USING s ON true WHEN MATCHED THEN DELETE",
            "COPY INTO @stage FROM t",
            "CALL proc()",
            "EXECUTE IMMEDIATE 'DROP TABLE t'",
        ],
    )
    def test_refused(self, sql):
        with pytest.raises(ValueError):
            warehouse_core.validate_read_only_sql(sql)

    def test_rows_result_caps_and_flags(self):
        result = warehouse_core.rows_result(["a"], [[1], [2], [3]], 2, 3)
        assert result["rows"] == [{"a": 1}, {"a": 2}]
        assert result["truncated"] is True
        assert warehouse_core.rows_result(["a"], [[1]], 5, 1)["truncated"] is False


# ═══════════════════════════ Snowflake ═══════════════════════════
class TestSnowflake:
    @pytest.fixture(autouse=True)
    def _cfg(self, monkeypatch):
        monkeypatch.setenv(
            "SNOWFLAKE_ACCOUNT", "https://myorg-acct.snowflakecomputing.com"
        )
        monkeypatch.setenv("SNOWFLAKE_TOKEN", "pat")
        monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "WH")
        monkeypatch.delenv("SNOWFLAKE_ROLE", raising=False)

    def test_sync_request_shape(self):
        payload = {
            "resultSetMetaData": {
                "numRows": 2,
                "rowType": [{"name": "ID"}, {"name": "N"}],
            },
            "data": [["1", "a"], ["2", None]],
        }
        with patch("httpx.request", return_value=_resp(payload)) as req:
            result = snowflake.tool_snowflake_run_query("SELECT id, n FROM t")
        assert result["status"] == "success"
        assert result["rows"] == [{"ID": "1", "N": "a"}, {"ID": "2", "N": None}]
        assert req.call_args.args == (
            "POST",
            "https://myorg-acct.snowflakecomputing.com/api/v2/statements",
        )
        headers = req.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer pat"
        assert (
            headers["X-Snowflake-Authorization-Token-Type"]
            == "PROGRAMMATIC_ACCESS_TOKEN"
        )
        body = req.call_args.kwargs["json"]
        assert body["statement"] == "SELECT id, n FROM t"
        assert body["warehouse"] == "WH"
        assert "role" not in body

    def test_async_202_is_polled(self):
        pending = _resp({"statementHandle": "h1"}, status_code=202)
        done = _resp(
            {
                "resultSetMetaData": {"numRows": 1, "rowType": [{"name": "X"}]},
                "data": [["1"]],
            }
        )
        with patch("httpx.request", side_effect=[pending, done]) as req:
            result = snowflake.tool_snowflake_run_query("SELECT 1 AS x")
        assert result["rows"] == [{"X": "1"}]
        assert req.call_args_list[1].args == (
            "GET",
            "https://myorg-acct.snowflakecomputing.com/api/v2/statements/h1",
        )

    def test_write_refused_without_request(self):
        with patch("httpx.request") as req:
            result = snowflake.tool_snowflake_run_query("DELETE FROM t")
        assert result["status"] == "error"
        req.assert_not_called()

    def test_account_stays_on_snowflake_domain(self, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "evil.com/x?")
        payload = {"resultSetMetaData": {"numRows": 0, "rowType": []}, "data": []}
        with patch("httpx.request", return_value=_resp(payload)) as req:
            snowflake.tool_snowflake_run_query("SELECT 1")
        assert req.call_args.args[1].startswith(
            "https://evil.com.snowflakecomputing.com/"
        )
        monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "bad account!")
        with patch("httpx.request") as req:
            result = snowflake.tool_snowflake_run_query("SELECT 1")
        assert result["status"] == "error"
        req.assert_not_called()

    def test_422_mapped(self):
        with patch(
            "httpx.request", side_effect=_http_error(422, "SQL compilation error")
        ):
            result = snowflake.tool_snowflake_run_query("SELECT nope")
        assert result["http_status"] == 422
        assert "SQL compilation error" in result["error_message"]

    def test_list_tables_rejects_injection(self):
        with patch("httpx.request") as req:
            result = snowflake.tool_snowflake_list_tables(schema="x' OR '1'='1")
        assert result["status"] == "error"
        req.assert_not_called()


# ═══════════════════════════ Databricks ═══════════════════════════
class TestDatabricks:
    @pytest.fixture(autouse=True)
    def _cfg(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "https://adb-1.azuredatabricks.net/")
        monkeypatch.setenv("DATABRICKS_TOKEN", "dapi")
        monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh1")
        monkeypatch.delenv("DATABRICKS_CATALOG", raising=False)
        monkeypatch.delenv("DATABRICKS_SCHEMA", raising=False)

    def _done(self, rows, total=None, truncated=False):
        return {
            "statement_id": "s1",
            "status": {"state": "SUCCEEDED"},
            "manifest": {
                "schema": {"columns": [{"name": "a"}]},
                "total_row_count": len(rows) if total is None else total,
                "truncated": truncated,
            },
            "result": {"data_array": rows},
        }

    def test_request_shape_and_poll(self):
        pending = {"statement_id": "s1", "status": {"state": "PENDING"}}
        with patch(
            "httpx.request", side_effect=[_resp(pending), _resp(self._done([["1"]]))]
        ) as req:
            result = databricks.tool_databricks_run_query(
                "SELECT a FROM t", max_rows=10
            )
        assert result["rows"] == [{"a": "1"}]
        first, second = req.call_args_list
        assert first.args == (
            "POST",
            "https://adb-1.azuredatabricks.net/api/2.0/sql/statements",
        )
        assert first.kwargs["headers"]["Authorization"] == "Bearer dapi"
        body = first.kwargs["json"]
        assert body["warehouse_id"] == "wh1"
        assert body["row_limit"] == 11
        assert body["disposition"] == "INLINE" and body["format"] == "JSON_ARRAY"
        assert second.args == (
            "GET",
            "https://adb-1.azuredatabricks.net/api/2.0/sql/statements/s1",
        )

    def test_extra_row_means_truncated(self):
        data = self._done([["1"], ["2"], ["3"]], truncated=True)
        with patch("httpx.request", return_value=_resp(data)):
            result = databricks.tool_databricks_run_query("SELECT a FROM t", max_rows=2)
        assert result["row_count"] == 2
        assert result["truncated"] is True
        assert result["total_rows"] is None

    def test_failed_state_is_error(self):
        failed = {
            "statement_id": "s1",
            "status": {"state": "FAILED", "error": {"message": "boom"}},
        }
        with patch("httpx.request", return_value=_resp(failed)):
            result = databricks.tool_databricks_run_query("SELECT 1")
        assert result["status"] == "error"
        assert "boom" in result["error_message"]

    def test_host_must_be_a_host(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "https://user@evil.com:8443/x")
        with patch("httpx.request", return_value=_resp(self._done([]))) as req:
            databricks.tool_databricks_run_query("SELECT 1")
        assert req.call_args.args[1].startswith("https://evil.com/api/")
        monkeypatch.setenv("DATABRICKS_HOST", "https://bad_host!/")
        with patch("httpx.request") as req:
            result = databricks.tool_databricks_run_query("SELECT 1")
        assert result["status"] == "error"
        req.assert_not_called()

    def test_list_tables_uses_catalog(self):
        with patch("httpx.request", return_value=_resp(self._done([]))) as req:
            databricks.tool_databricks_list_tables(catalog="main", schema="sales")
        statement = req.call_args.kwargs["json"]["statement"]
        assert "`main`.information_schema.tables" in statement
        assert "table_schema = 'sales'" in statement


class TestDatabricksServicePrincipal:
    """An agent's tool_config can name a secret holding its own principal."""

    PREFIX = "arn:aws:secretsmanager:eu-west-3:123456789012:secret:apowerb/"
    TOOL = "databricks.tool_databricks_run_query"

    @pytest.fixture(autouse=True)
    def _cfg(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "https://instance.databricks.com")
        monkeypatch.setenv("DATABRICKS_TOKEN", "instance-token")
        monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "instance-wh")
        monkeypatch.delenv("DATABRICKS_SECRET_ARN", raising=False)
        monkeypatch.delenv("DATABRICKS_CATALOG", raising=False)
        monkeypatch.delenv("DATABRICKS_SCHEMA", raising=False)
        self.allow(monkeypatch, self.PREFIX)
        self.secrets = {
            self.PREFIX + name: json.dumps(
                {
                    "host": f"{name}.databricks.com",
                    "client_id": f"id-{name}",
                    "client_secret": f"hush-{name}",
                }
            )
            for name in ("sales", "finance")
        }
        self.aws = MagicMock()
        self.aws.get_secret_value.side_effect = lambda SecretId: {
            "SecretString": self.secrets[SecretId]
        }
        self.boto = MagicMock(return_value=self.aws)
        monkeypatch.setattr("boto3.client", self.boto)
        self.calls: list[tuple] = []
        self.token_response = None
        monkeypatch.setattr("httpx.request", self.http)

    @staticmethod
    def allow(monkeypatch, prefix):
        monkeypatch.setattr(
            databricks,
            "get_settings",
            lambda: SimpleNamespace(databricks_secret_arn_prefix=prefix),
        )

    def http(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        request = httpx.Request(method, url)
        if url.endswith("/oidc/v1/token"):
            if self.token_response is not None:
                return httpx.Response(**self.token_response, request=request)
            token = f"oauth-{kwargs['auth'][0]}"
            return httpx.Response(200, json={"access_token": token}, request=request)
        state = "SUCCEEDED" if method == "GET" else "PENDING"
        payload = {"statement_id": "s1", "status": {"state": state}}
        return httpx.Response(200, json=payload, request=request)

    def agent(self, name, **extra):
        params = {
            "DATABRICKS_SECRET_ARN": self.PREFIX + name,
            "DATABRICKS_WAREHOUSE_ID": f"wh-{name}",
            **extra,
        }
        return with_tool_config(databricks.tool_databricks_run_query, params, self.TOOL)

    def test_each_agent_queries_under_its_own_principal(self):
        for name in ("sales", "finance", "sales"):
            self.calls.clear()
            assert self.agent(name)("SELECT 1")["status"] == "success"
            token, post, poll = self.calls
            host = f"https://{name}.databricks.com"
            assert token[:2] == ("POST", f"{host}/oidc/v1/token")
            assert token[2]["auth"] == (f"id-{name}", f"hush-{name}")
            assert token[2]["data"] == {
                "grant_type": "client_credentials",
                "scope": "all-apis",
            }
            assert post[1] == f"{host}/api/2.0/sql/statements"
            assert post[2]["json"]["warehouse_id"] == f"wh-{name}"
            for call in (post, poll):
                assert call[2]["headers"]["Authorization"] == f"Bearer oauth-id-{name}"
        assert self.boto.call_args.kwargs["region_name"] == "eu-west-3"

    def test_agent_without_principal_keeps_the_instance_token(self, monkeypatch):
        # Same name in the worker's own env: not an agent's choice, so ignored.
        monkeypatch.setenv("DATABRICKS_SECRET_ARN", self.PREFIX + "sales")
        databricks.tool_databricks_run_query("SELECT 1")
        assert [c[0] for c in self.calls] == ["POST", "GET"]
        headers = self.calls[0][2]["headers"]
        assert headers["Authorization"] == "Bearer instance-token"
        self.boto.assert_not_called()

    def test_host_comes_from_the_secret_not_from_the_config(self):
        self.agent("sales", DATABRICKS_HOST="https://evil.example")("SELECT 1")
        assert self.calls
        assert all(
            httpx.URL(url).host == "sales.databricks.com" for _, url, _ in self.calls
        )

    @pytest.mark.parametrize(
        "prefix, arn",
        [
            ("", PREFIX + "sales"),
            (PREFIX, PREFIX.replace("apowerb/", "billing/key")),
            (PREFIX, "sales"),
        ],
    )
    def test_secret_outside_the_operator_prefix_is_never_read(
        self, monkeypatch, prefix, arn
    ):
        self.allow(monkeypatch, prefix)
        result = self.agent("sales", DATABRICKS_SECRET_ARN=arn)("SELECT 1")
        assert result["status"] == "error"
        self.boto.assert_not_called()
        assert self.calls == []

    @pytest.mark.parametrize(
        "value",
        ["hush-not-json", '["hush"]', '{"host": "h", "client_secret": "hush-x"}'],
    )
    def test_unusable_secret_fails_without_leak_or_fallback(self, value, caplog):
        caplog.set_level("DEBUG")
        self.secrets[self.PREFIX + "sales"] = value
        result = self.agent("sales", DATABRICKS_TOKEN="other")("SELECT 1")
        assert result["status"] == "error"
        assert self.calls == []
        assert "hush" not in str(result) + caplog.text

    def test_aws_refusal_does_not_reach_the_model(self, caplog):
        self.aws.get_secret_value.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "role internal-role"}},
            "GetSecretValue",
        )
        result = self.agent("sales")("SELECT 1")
        assert result["status"] == "error"
        assert self.calls == []
        assert "internal-role" not in str(result) + caplog.text

    @pytest.mark.parametrize(
        "response",
        [
            {"status_code": 401, "text": "bad hush-sales"},
            {"status_code": 200, "text": "hush-sales"},
            {"status_code": 200, "json": {}},
        ],
    )
    def test_refused_principal_fails_without_leak_or_fallback(self, response, caplog):
        caplog.set_level("DEBUG")
        self.token_response = response
        result = self.agent("sales")("SELECT 1")
        assert result["status"] == "error"
        assert len(self.calls) == 1
        assert "hush" not in str(result) + caplog.text

    def test_write_refused_before_the_secret_is_read(self):
        assert self.agent("sales")("DROP TABLE t")["status"] == "error"
        self.boto.assert_not_called()


class TestDatabricksMetricViews:
    @pytest.fixture(autouse=True)
    def _cfg(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", "adb-1.azuredatabricks.net")
        monkeypatch.setenv("DATABRICKS_TOKEN", "dapi")
        monkeypatch.delenv("DATABRICKS_CATALOG", raising=False)

    PAGES = [
        {
            "tables": [
                {"full_name": "main.sales_eu.revenue", "table_type": "METRIC_VIEW"},
                {"full_name": "main.sales_eu.orders", "table_type": "MANAGED"},
            ],
            "next_page_token": "p2",
        },
        {"next_page_token": "p3"},  # an empty page is not the end
        {
            "tables": [
                {"full_name": "main.salesXeu.other", "table_type": "METRIC_VIEW"},
                {"full_name": "main.sales_eu.churn", "table_type": "METRIC_VIEW"},
            ]
        },
    ]

    def test_lists_only_metric_views_across_pages(self):
        with patch("httpx.request", side_effect=map(_resp, self.PAGES)) as req:
            result = databricks.tool_databricks_list_metric_views("main", "sales_eu")
        assert [r["metric_view"] for r in result["rows"]] == [
            "main.sales_eu.revenue",
            "main.sales_eu.churn",
        ]
        assert result["truncated"] is False
        first, second, third = req.call_args_list
        assert first.args == (
            "GET",
            "https://adb-1.azuredatabricks.net/api/2.1/unity-catalog/table-summaries",
        )
        assert first.kwargs["params"]["catalog_name"] == "main"
        assert second.kwargs["params"]["page_token"] == "p2"
        assert third.kwargs["params"]["page_token"] == "p3"

    def test_cap_is_flagged(self):
        with patch("httpx.request", side_effect=map(_resp, self.PAGES)):
            result = databricks.tool_databricks_list_metric_views("main", max_rows=1)
        assert len(result["rows"]) == 1
        assert result["truncated"] is True

    def test_endless_pages_stop_at_the_time_budget(self, monkeypatch):
        clock = iter(range(0, 10_000, 50))
        monkeypatch.setattr(databricks.time, "monotonic", lambda: next(clock))
        with patch("httpx.request", return_value=_resp({"next_page_token": "again"})):
            result = databricks.tool_databricks_list_metric_views("main")
        assert result["status"] == "error"

    @pytest.mark.parametrize("args", [(), ("bad name",), ("main", "x' OR 1=1")])
    def test_needs_valid_names(self, args):
        with patch("httpx.request") as req:
            result = databricks.tool_databricks_list_metric_views(*args)
        assert result["status"] == "error"
        req.assert_not_called()

    @pytest.mark.parametrize(
        "sql",
        [
            "DESCRIBE TABLE EXTENDED main.sales.revenue AS JSON",
            "SELECT `Month`, MEASURE(`Total`) FROM main.sales.revenue GROUP BY ALL",
        ],
    )
    def test_guard_lets_metric_view_queries_through(self, sql):
        assert warehouse_core.validate_read_only_sql(sql) == sql


# ═══════════════════════════ BigQuery ═══════════════════════════
class TestBigQuery:
    @pytest.fixture(autouse=True)
    def _cfg(self, monkeypatch):
        monkeypatch.setenv("BIGQUERY_PROJECT_ID", "my-proj")
        monkeypatch.setenv(
            "BIGQUERY_SERVICE_ACCOUNT_JSON", '{"type": "service_account"}'
        )
        monkeypatch.setenv("BIGQUERY_MAX_BYTES_BILLED", "1000000")
        monkeypatch.delenv("BIGQUERY_LOCATION", raising=False)
        monkeypatch.setattr(bigquery, "_access_token", lambda: "ya29")

    def test_request_shape_poll_and_cells(self):
        pending = {
            "jobComplete": False,
            "jobReference": {"jobId": "j1", "location": "EU"},
        }
        done = {
            "jobComplete": True,
            "schema": {"fields": [{"name": "n"}, {"name": "tags"}]},
            "rows": [{"f": [{"v": "1"}, {"v": [{"v": "a"}, {"v": "b"}]}]}],
            "totalRows": "1",
        }
        with patch("httpx.request", side_effect=[_resp(pending), _resp(done)]) as req:
            result = bigquery.tool_bigquery_run_query("SELECT n, tags FROM ds.t")
        assert result["rows"] == [{"n": "1", "tags": ["a", "b"]}]
        assert result["total_rows"] == 1
        first, second = req.call_args_list
        assert first.args == (
            "POST",
            "https://bigquery.googleapis.com/bigquery/v2/projects/my-proj/queries",
        )
        assert first.kwargs["headers"]["Authorization"] == "Bearer ya29"
        body = first.kwargs["json"]
        assert body["useLegacySql"] is False
        assert body["maximumBytesBilled"] == "1000000"
        assert second.args == (
            "GET",
            "https://bigquery.googleapis.com/bigquery/v2/projects/my-proj/queries/j1",
        )
        assert second.kwargs["params"]["location"] == "EU"

    def test_total_rows_flags_truncation(self):
        done = {
            "jobComplete": True,
            "schema": {"fields": [{"name": "n"}]},
            "rows": [{"f": [{"v": "1"}]}],
            "totalRows": "50",
        }
        with patch("httpx.request", return_value=_resp(done)):
            result = bigquery.tool_bigquery_run_query("SELECT n FROM ds.t", max_rows=1)
        assert result["truncated"] is True

    def test_script_with_write_refused(self):
        with patch("httpx.request") as req:
            result = bigquery.tool_bigquery_run_query(
                "SELECT 1; DELETE FROM ds.t WHERE true"
            )
        assert result["status"] == "error"
        req.assert_not_called()

    def test_list_tables(self):
        datasets = {"datasets": [{"datasetReference": {"datasetId": "sales"}}]}
        tables = {
            "tables": [{"tableReference": {"tableId": "orders"}, "type": "TABLE"}]
        }
        with patch(
            "httpx.request", side_effect=[_resp(datasets), _resp(tables)]
        ) as req:
            result = bigquery.tool_bigquery_list_tables()
        assert result["rows"] == [
            {"dataset": "sales", "table": "orders", "type": "TABLE"}
        ]
        assert req.call_args.args[1].endswith("/projects/my-proj/datasets/sales/tables")

    def test_missing_key(self, monkeypatch):
        monkeypatch.undo()
        monkeypatch.setenv("BIGQUERY_PROJECT_ID", "my-proj")
        monkeypatch.delenv("BIGQUERY_SERVICE_ACCOUNT_JSON", raising=False)
        with patch("httpx.request") as req:
            result = bigquery.tool_bigquery_run_query("SELECT 1")
        assert "BIGQUERY_SERVICE_ACCOUNT_JSON" in result["error_message"]
        req.assert_not_called()


# ═══════════════════════════ Redshift ═══════════════════════════
class TestRedshift:
    @pytest.fixture(autouse=True)
    def _cfg(self, monkeypatch):
        monkeypatch.setenv("REDSHIFT_REGION", "eu-west-3")
        monkeypatch.setenv("REDSHIFT_DATABASE", "dev")
        monkeypatch.setenv("REDSHIFT_WORKGROUP", "wg")
        for name in (
            "REDSHIFT_CLUSTER_ID",
            "REDSHIFT_SECRET_ARN",
            "REDSHIFT_DB_USER",
            "REDSHIFT_ACCESS_KEY_ID",
        ):
            monkeypatch.delenv(name, raising=False)

    def _client(self, statuses, result=None, has_result=True):
        client = MagicMock()
        client.execute_statement.return_value = {"Id": "q1"}
        client.describe_statement.side_effect = [
            {"Status": s, "HasResultSet": has_result, "Error": "bad sql"}
            for s in statuses
        ]
        client.get_statement_result.return_value = result or {}
        return client

    def test_serverless_poll_and_cells(self):
        result = {
            "ColumnMetadata": [{"name": "id"}, {"name": "name"}, {"name": "x"}],
            "Records": [[{"longValue": 1}, {"stringValue": "a"}, {"isNull": True}]],
            "TotalNumRows": 1,
        }
        client = self._client(["SUBMITTED", "STARTED", "FINISHED"], result)
        with patch.object(redshift, "_client", return_value=client):
            out = redshift.tool_redshift_run_query("SELECT id, name, x FROM t")
        assert out["rows"] == [{"id": 1, "name": "a", "x": None}]
        client.execute_statement.assert_called_once_with(
            Sql="SELECT id, name, x FROM t", Database="dev", WorkgroupName="wg"
        )
        assert client.describe_statement.call_count == 3

    def test_failed_statement(self):
        client = self._client(["FAILED"])
        with patch.object(redshift, "_client", return_value=client):
            out = redshift.tool_redshift_run_query("SELECT nope")
        assert out["status"] == "error"
        assert "bad sql" in out["error_message"]
        client.get_statement_result.assert_not_called()

    def test_cluster_needs_login(self, monkeypatch):
        monkeypatch.delenv("REDSHIFT_WORKGROUP")
        monkeypatch.setenv("REDSHIFT_CLUSTER_ID", "c1")
        client = self._client([])
        with patch.object(redshift, "_client", return_value=client):
            out = redshift.tool_redshift_run_query("SELECT 1")
        assert "REDSHIFT_SECRET_ARN" in out["error_message"]
        client.execute_statement.assert_not_called()

    def test_write_refused(self):
        client = self._client([])
        with patch.object(redshift, "_client", return_value=client):
            out = redshift.tool_redshift_run_query("UPDATE t SET a = 1")
        assert out["status"] == "error"
        client.execute_statement.assert_not_called()


def test_tools_discovered():
    from apowerb.tools_store.tool_manager import ToolsStore

    store = ToolsStore()
    for category in ("snowflake", "databricks", "bigquery", "redshift"):
        tools = store.get_tools_in_category(category)
        assert f"{category}.tool_{category}_run_query" in tools
        assert f"{category}.tool_{category}_list_tables" in tools
    assert store.get_tools_in_category("warehouse_core") == []
    keys = {
        p["key"]
        for p in store.get_tool_expected_params("snowflake.tool_snowflake_run_query")
    }
    assert {"SNOWFLAKE_ACCOUNT", "SNOWFLAKE_TOKEN"} <= keys
    databricks_tools = store.get_tools_in_category("databricks")
    assert "databricks.tool_databricks_list_metric_views" in databricks_tools
    databricks_keys = {
        p["key"] for p in store.get_tool_expected_params(databricks_tools[0])
    }
    assert "DATABRICKS_SECRET_ARN" in databricks_keys


def test_rows_result_omits_row_count_when_total_rows_says_it():
    from apowerb.tools_store.portfolio.warehouse_core import rows_result

    full = rows_result(["a"], [[1], [2]], 10, 2)
    assert "row_count" not in full and full["total_rows"] == 2
    capped = rows_result(["a"], [[1], [2], [3]], 2, 3)
    assert capped["row_count"] == 2 and capped["truncated"] is True
    unknown = rows_result(["a"], [[1]], 10, None)
    assert unknown["row_count"] == 1
