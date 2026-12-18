"""Databricks tools — run read-only SQL, list tables and metric views.

API contract
------------
Verified against the Databricks REST reference (docs.databricks.com,
Statement Execution API), consulted 2026-10-06:

* ``POST https://<workspace-host>/api/2.0/sql/statements`` with
  ``warehouse_id``, ``statement``, ``wait_timeout`` (``"0s"`` or 5–50 s),
  ``on_wait_timeout`` (``CONTINUE``/``CANCEL``), ``disposition`` ``INLINE``,
  ``format`` ``JSON_ARRAY``, ``row_limit``, ``catalog``, ``schema``.
* Auth: a personal access token (or OAuth token) in
  ``Authorization: Bearer <token>``.
* Service principal (OAuth machine-to-machine), consulted 2026-12-15:
  ``POST https://<workspace-host>/oidc/v1/token`` with the client id and secret
  as HTTP Basic auth and the form ``grant_type=client_credentials``,
  ``scope=all-apis``. The ``access_token`` returned is valid for one hour.
* Metric views, consulted 2026-12-15: ``GET
  /api/2.1/unity-catalog/table-summaries`` returns ``full_name`` and
  ``table_type`` (``METRIC_VIEW``) for what the caller may read. Paginated: only
  a missing ``next_page_token`` marks the end.
* Response: ``statement_id``, ``status.state`` (PENDING, RUNNING, SUCCEEDED,
  FAILED, CANCELED, CLOSED), ``manifest.schema.columns[].name``,
  ``manifest.total_row_count``, ``result.data_array``. While pending, poll
  ``GET /api/2.0/sql/statements/{statement_id}``.

No driver is used (plain HTTPS through httpx), so nothing heavy is loaded in
the application pod. Queries go through the shared read-only guard.

Identity: an agent whose tool_config sets ``DATABRICKS_SECRET_ARN`` runs under
the service principal held in that AWS Secrets Manager secret, and fails if it
cannot. Any other agent uses ``DATABRICKS_TOKEN``.

``DATABRICKS_*`` settings are read at module level so the ToolsStore parameter
scanner surfaces them in the UI, and again at call time.
"""

from __future__ import annotations

import json
import os
import re
import time
from logging import getLogger
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from apowerb.configs.settings import get_settings
from apowerb.tools_store.portfolio.warehouse_core import (
    POLL_BUDGET_S,
    POLL_INTERVAL_S,
    clamp_rows,
    error_result,
    rows_result,
    validate_read_only_sql,
)
from apowerb.tools_store.tool_env import config_env

logger = getLogger(__name__)

# Read at module level so the ToolsStore scanner (regex on os.getenv) discovers
# them for the UI. Re-read at call time.
_DATABRICKS_HOST = os.getenv("DATABRICKS_HOST", "")
_DATABRICKS_TOKEN = os.getenv("DATABRICKS_TOKEN", "")
_DATABRICKS_WAREHOUSE_ID = os.getenv("DATABRICKS_WAREHOUSE_ID", "")
_DATABRICKS_CATALOG = os.getenv("DATABRICKS_CATALOG", "")
_DATABRICKS_SCHEMA = os.getenv("DATABRICKS_SCHEMA", "")
_DATABRICKS_SECRET_ARN = os.getenv("DATABRICKS_SECRET_ARN", "")

_HTTP_TIMEOUT_S = 60
_PENDING = ("PENDING", "RUNNING")
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")
_SECRET_ARN_RE = re.compile(
    r"^arn:aws[a-z-]*:secretsmanager:([a-z0-9-]+):\d{12}:secret:[\w/+=.@-]+$"
)
_AUTH_HINT = "DATABRICKS_TOKEN, or the agent's service principal"


class _Connection(NamedTuple):
    """Where one tool call goes and the identity it uses."""

    base_url: str
    token: str


def _env(name: str, *, required: bool = True) -> str:
    value = (os.environ.get(name) or "").strip()
    if required and not value:
        raise EnvironmentError(f"{name} not set")
    return value


def _base_url(raw: str) -> str:
    """Return ``https://<host>`` from a workspace URL or bare host."""
    host = urlsplit(raw if "://" in raw else f"https://{raw}").hostname or ""
    if not _HOST_RE.match(host):
        raise EnvironmentError(f"DATABRICKS_HOST is not a valid host: {raw!r}")
    return f"https://{host}"


def _read_principal(arn: str) -> dict[str, str]:
    """Read ``host``, ``client_id`` and ``client_secret`` from Secrets Manager.

    The secret is read with the instance's AWS identity, so the operator says
    which ones an agent may name. The host is part of the secret: taken from the
    tool_config, it would let its author send the credentials anywhere.

    Errors never carry AWS's text or the secret's content: they reach the model.
    """
    prefix = get_settings().databricks_secret_arn_prefix.strip()
    match = _SECRET_ARN_RE.match(arn)
    if not prefix or not match or not arn.startswith(prefix):
        raise EnvironmentError(
            "DATABRICKS_SECRET_ARN is not a secret this instance allows "
            "(see DATABRICKS_SECRET_ARN_PREFIX)."
        )
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        client = boto3.client("secretsmanager", region_name=match.group(1))
        raw = client.get_secret_value(SecretId=arn).get("SecretString") or ""
    except (BotoCoreError, ClientError) as exc:
        logger.warning("[DATABRICKS] secret not read: %s", type(exc).__name__)
        raise EnvironmentError(
            "The agent's Databricks secret could not be read."
        ) from None
    try:
        secret = json.loads(raw)
    except ValueError:
        secret = None
    principal = {}
    for key in ("host", "client_id", "client_secret"):
        value = secret.get(key) if isinstance(secret, dict) else None
        if not isinstance(value, str) or not value.strip():
            raise EnvironmentError(
                "The agent's Databricks secret must be a JSON object with "
                "`host`, `client_id` and `client_secret`."
            )
        principal[key] = value.strip()
    return principal


def _principal_connection(arn: str) -> _Connection:
    """Exchange the agent's service principal for a short-lived token."""
    import httpx

    principal = _read_principal(arn)
    base_url = _base_url(principal["host"])
    try:
        resp = httpx.request(
            "POST",
            f"{base_url}/oidc/v1/token",
            auth=(principal["client_id"], principal["client_secret"]),
            data={"grant_type": "client_credentials", "scope": "all-apis"},
            timeout=_HTTP_TIMEOUT_S,
        )
        resp.raise_for_status()
        token = resp.json()["access_token"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("[DATABRICKS] OAuth token refused: %s", type(exc).__name__)
        raise EnvironmentError(
            "Databricks did not issue a token for the agent's service principal."
        ) from None
    return _Connection(base_url, token)


def _connect() -> _Connection:
    """Resolve the identity of this call, once per tool call.

    Only a tool_config can name a principal. Nothing is cached, so a token never
    outlives the call or reaches another agent.
    """
    arn = (config_env("DATABRICKS_SECRET_ARN") or "").strip()
    if arn:
        return _principal_connection(arn)
    return _Connection(_base_url(_env("DATABRICKS_HOST")), _env("DATABRICKS_TOKEN"))


def _request(
    conn: _Connection,
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
) -> dict:
    import httpx

    resp = httpx.request(
        method,
        f"{conn.base_url}{path}",
        headers={
            "Authorization": f"Bearer {conn.token}",
            "Content-Type": "application/json",
        },
        json=json_body,
        params=params,
        timeout=_HTTP_TIMEOUT_S,
    )
    resp.raise_for_status()
    return resp.json()


def _execute(statement: str, max_rows: int) -> dict:
    body: dict[str, Any] = {
        "warehouse_id": _env("DATABRICKS_WAREHOUSE_ID"),
        "statement": statement,
        "wait_timeout": "30s",
        "on_wait_timeout": "CONTINUE",
        "disposition": "INLINE",
        "format": "JSON_ARRAY",
        # One extra row tells us whether the result was cut.
        "row_limit": max_rows + 1,
    }
    for key in ("catalog", "schema"):
        value = _env(f"DATABRICKS_{key.upper()}", required=False)
        if value:
            body[key] = value

    conn = _connect()
    data = _request(conn, "POST", "/api/2.0/sql/statements", json_body=body)
    deadline = time.monotonic() + POLL_BUDGET_S
    while (data.get("status") or {}).get("state") in _PENDING:
        statement_id = data.get("statement_id")
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Databricks statement {statement_id} still running after "
                f"{POLL_BUDGET_S}s."
            )
        time.sleep(POLL_INTERVAL_S)
        data = _request(conn, "GET", f"/api/2.0/sql/statements/{statement_id}")

    status = data.get("status") or {}
    if status.get("state") != "SUCCEEDED":
        message = (status.get("error") or {}).get("message") or ""
        raise ValueError(
            f"Databricks statement {status.get('state')}: {message}".strip()
        )
    return data


def _to_rows(data: dict, max_rows: int) -> dict:
    manifest = data.get("manifest") or {}
    columns = [
        c.get("name") for c in (manifest.get("schema") or {}).get("columns") or []
    ]
    rows = (data.get("result") or {}).get("data_array") or []
    total = manifest.get("total_row_count")
    if manifest.get("truncated") and total is not None and total <= len(rows):
        total = None  # total of the truncated result, not of the query
    return rows_result(columns, rows, max_rows, total)


def tool_databricks_run_query(sql: str, max_rows: int = 100) -> dict:
    """Run a read-only SQL query on a Databricks SQL warehouse.

    Only single SELECT / WITH / SHOW / DESCRIBE / EXPLAIN statements are
    accepted.

    On a metric view, ``SELECT *`` is not supported: name the dimensions and
    wrap each measure in ``MEASURE()``, e.g. ``SELECT `Month`, MEASURE(`Revenue`)
    FROM main.sales.revenue GROUP BY ALL``.

    Args:
        sql (str): The query. Required.
        max_rows (int): Maximum rows to return (1–1000). Default: 100.

    Returns:
        dict: On success, ``status`` "success" with ``columns``, ``rows`` (list
        of dicts), ``row_count``, ``total_rows`` and ``truncated``. On failure,
        ``status`` "error" with ``error_message``.
    """
    cap = clamp_rows(max_rows)
    try:
        statement = validate_read_only_sql(sql)
        data = _execute(statement, cap)
    except Exception as exc:  # noqa: BLE001 — mapped to a structured error dict
        return error_result(exc, "Databricks", _AUTH_HINT, logger)
    return _to_rows(data, cap)


def tool_databricks_list_tables(
    catalog: str | None = None, schema: str | None = None, max_rows: int = 500
) -> dict:
    """List the tables of a Databricks catalog (Unity Catalog).

    Args:
        catalog (str): Catalog to list. Defaults to DATABRICKS_CATALOG, or the
            warehouse's current catalog.
        schema (str): Restrict to this schema. Optional.
        max_rows (int): Maximum tables to return (1–1000). Default: 500.

    Returns:
        dict: Same shape as ``tool_databricks_run_query``, one row per table
        (``table_catalog``, ``table_schema``, ``table_name``, ``table_type``).
    """
    catalog = (catalog or _env("DATABRICKS_CATALOG", required=False)).strip()
    schema = (schema or "").strip()
    if (catalog and not _NAME_RE.match(catalog)) or (
        schema and not _NAME_RE.match(schema)
    ):
        return {
            "status": "error",
            "error_message": "Invalid `catalog` or `schema` name.",
        }
    source = (
        f"`{catalog}`.information_schema.tables"
        if catalog
        else "information_schema.tables"
    )
    sql = (
        "SELECT table_catalog, table_schema, table_name, table_type "
        f"FROM {source} WHERE table_schema <> 'information_schema'"
    )
    if schema:
        sql += f" AND table_schema = '{schema}'"
    sql += " ORDER BY table_schema, table_name"
    cap = clamp_rows(max_rows)
    try:
        data = _execute(sql, cap)
    except Exception as exc:  # noqa: BLE001 — mapped to a structured error dict
        return error_result(exc, "Databricks", _AUTH_HINT, logger)
    return _to_rows(data, cap)


def tool_databricks_list_metric_views(
    catalog: str | None = None, schema: str | None = None, max_rows: int = 100
) -> dict:
    """List the Databricks metric views (governed metrics) you can read.

    Prefer them to raw tables when one covers the question. To see the
    dimensions and measures of a view, run ``DESCRIBE TABLE EXTENDED
    <metric_view> AS JSON`` with ``tool_databricks_run_query``: measures are the
    columns with ``is_measure`` true.

    Args:
        catalog (str): Catalog to search. Required unless DATABRICKS_CATALOG is
            set.
        schema (str): Restrict to this schema. Optional.
        max_rows (int): Maximum metric views to return (1–1000). Default: 100.

    Returns:
        dict: Same shape as ``tool_databricks_run_query``, one row per view
        (``metric_view``, its full name).
    """
    catalog = (catalog or _env("DATABRICKS_CATALOG", required=False)).strip()
    schema = (schema or "").strip()
    if not _NAME_RE.match(catalog) or (schema and not _NAME_RE.match(schema)):
        return {
            "status": "error",
            "error_message": "A valid `catalog` is required, and `schema` must "
            "be a valid name.",
        }
    params: dict[str, Any] = {"catalog_name": catalog}
    if schema:
        params["schema_name_pattern"] = schema
    # The pattern is a SQL LIKE, where "_" matches any character.
    parent = f"{catalog}.{schema}.".lower() if schema else f"{catalog}.".lower()
    cap = clamp_rows(max_rows)
    names: list[str] = []
    try:
        conn = _connect()
        deadline = time.monotonic() + POLL_BUDGET_S
        while True:
            data = _request(
                conn, "GET", "/api/2.1/unity-catalog/table-summaries", params=params
            )
            names += [
                table["full_name"]
                for table in data.get("tables") or []
                if table.get("table_type") == "METRIC_VIEW"
                and table.get("full_name", "").lower().startswith(parent)
            ]
            page_token = data.get("next_page_token")
            # One extra name tells us whether the list was cut.
            if not page_token or len(names) > cap:
                break
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"Listing metric views took more than {POLL_BUDGET_S}s; "
                    "pass a `schema`."
                )
            params = {**params, "page_token": page_token}
    except Exception as exc:  # noqa: BLE001 — mapped to a structured error dict
        return error_result(exc, "Databricks", _AUTH_HINT, logger)
    total = None if page_token else len(names)
    return rows_result(["metric_view"], [[name] for name in names], cap, total)
