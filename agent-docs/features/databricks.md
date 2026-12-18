# Databricks tools

## Purpose
An agent runs read-only SQL on a Databricks SQL warehouse and finds the tables and metric views it can read, under the instance's token or its own service principal.

## Where the code is
- `src/apowerb/tools_store/portfolio/databricks.py`; shared read-only guard and result shape in `warehouse_core.py`
- Per-call settings: `src/apowerb/tools_store/tool_env.py`
- Setting: `databricks_secret_arn_prefix` in `src/apowerb/configs/settings.py`
- Tests: `tests/test_warehouse_tools.py`

## Business rules
1. An agent whose tool_config sets `DATABRICKS_SECRET_ARN` runs under the service principal in that secret. The same variable in the instance's own environment is ignored (`_connect`).
2. Without it, the agent uses `DATABRICKS_HOST` and `DATABRICKS_TOKEN` (`_connect`).
3. A principal that cannot be used is an error, never a fallback to the token. This holds for chats and scheduled runs alike (`_principal_connection`).
4. The tool_config holds a reference, never the secret. The secret is JSON with `host`, `client_id` and `client_secret`; the host comes from it, so a config's author cannot redirect the credentials (`_read_principal`).
5. Only ARNs starting with `DATABRICKS_SECRET_ARN_PREFIX` are read; empty disables the feature (`_read_principal`).
6. The text of an AWS or token error, and the secret's content, are neither logged nor returned (`_read_principal`, `_principal_connection`).
7. Every statement an agent writes goes through `validate_read_only_sql` before anything is sent (`tool_databricks_run_query`).

## Functional edge cases
- Handled: a tool_config hides the instance's `DATABRICKS_*`, so it must also set `DATABRICKS_WAREHOUSE_ID` (`tool_env`).
- Handled: an empty page is not the end of the metric view list.
- Open: any user of the instance who knows an allowed ARN can use its principal; there is no per-owner check.
- Open: one token request and one secret read per tool call, no cache.

## Checks
`DB_SCHEMA="" uv run pytest -q tests/test_warehouse_tools.py`
