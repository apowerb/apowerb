"""Accès aux jeux de données importés (BI) et à la base de l'agent, limité à
son propriétaire.

Dans le style de ``business_intelligence.py`` : ``_run_async``, ``_get_session``,
``_agent_owner`` sont dupliqués ici plutôt que partagés, pour éviter un
couplage inter-modules (même choix que ``dataset_router._resolve_path_from_id``).
"""

from __future__ import annotations

import asyncio
import contextvars
import contextlib
import csv
import hashlib
import io
import os
import re
import uuid
import threading
from datetime import date, datetime
from decimal import Decimal
from logging import getLogger
from typing import Any

from apowerb.configs.paths import agent_upload_dir
from apowerb.helpers.tabular_loader import TabularLoadError, load_tabular
from apowerb.schema.forecast_schema import MAX_DATA_ROWS

logger = getLogger(__name__)

# Message unique, qu'un jeu appartienne à quelqu'un d'autre ou n'existe pas :
# ne jamais révéler l'existence d'un jeu de données d'un autre propriétaire.
_NOT_FOUND_MESSAGE = "Jeu de données introuvable."

_MAX_LIST_RESULTS = 50
# Même plafond que la prévision (schema/forecast_schema.py).
_DESCRIBE_ROW_CAP = MAX_DATA_ROWS
_MAX_DISTINCT = 1000
_TYPE_INFERENCE_THRESHOLD = 0.9

_DATE_FORMATS = (
    ("%Y-%m-%d", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("%d/%m/%Y", re.compile(r"^\d{2}/\d{2}/\d{4}$")),
    ("%Y-%m", re.compile(r"^\d{4}-\d{2}$")),
)


def _run_async(coro):
    """Run an async coroutine from sync context (ADK tools are sync)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        result = None
        exception = None

        def _run():
            nonlocal result, exception
            try:
                result = asyncio.run(coro)
            except Exception as e:
                exception = e

        # A new thread starts with an empty context: run in a copy of ours so
        # the coroutine sees the invocation's agent identity (ContextVars).
        t = threading.Thread(target=contextvars.copy_context().run, args=(_run,))
        t.start()
        t.join(timeout=30)
        if t.is_alive():
            raise TimeoutError(
                "_run_async: coroutine did not complete within 30 seconds"
            )
        if exception:
            raise exception
        return result
    else:
        return asyncio.run(coro)


@contextlib.asynccontextmanager
async def _get_session():
    """Create a standalone async DB session for use inside tools (see
    business_intelligence._get_session for the full rationale)."""
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from sqlalchemy.orm import sessionmaker as sa_sessionmaker

    from apowerb.helpers.database_connection import DBConfig

    db_url = DBConfig().get_db_url()

    engine = create_async_engine(
        db_url,
        connect_args={"server_settings": {"jit": "off"}},
        pool_pre_ping=True,
    )
    SessionLocal = sa_sessionmaker(
        autocommit=False, bind=engine, class_=AsyncSession
    )
    session = SessionLocal()
    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
        await engine.dispose()


def _agent_owner() -> str:
    """Return the owner email of the running agent (per-invocation)."""
    from apowerb.core.invocation_context import get_agent_owner
    return get_agent_owner()


# ---------------------------------------------------------------------------
# Date parsing / type inference
# ---------------------------------------------------------------------------


def _parse_date(value: str) -> date | None:
    v = value.strip()
    for fmt, pattern in _DATE_FORMATS:
        if pattern.match(v):
            try:
                parsed = datetime.strptime(v, fmt).date()
            except ValueError:
                return None
            if fmt == "%Y-%m":
                parsed = parsed.replace(day=1)
            return parsed
    return None


def _infer_column_type(non_empty_values: list[str]) -> str:
    if not non_empty_values:
        return "text"
    date_hits = sum(1 for v in non_empty_values if _parse_date(v) is not None)
    if date_hits / len(non_empty_values) >= _TYPE_INFERENCE_THRESHOLD:
        return "date"
    number_hits = 0
    for v in non_empty_values:
        try:
            float(v)
            number_hits += 1
        except ValueError:
            continue
    if number_hits / len(non_empty_values) >= _TYPE_INFERENCE_THRESHOLD:
        return "number"
    return "text"


def _suggested_frequency(distinct_dates: list[date]) -> str | None:
    if len(distinct_dates) < 2:
        return None
    ordered = sorted(distinct_dates)
    gaps = [(b - a).days for a, b in zip(ordered, ordered[1:]) if (b - a).days > 0]
    if not gaps:
        return None
    gaps.sort()
    mid = len(gaps) // 2
    median = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2
    if median <= 3:
        return "day"
    if median <= 10:
        return "week"
    if median <= 45:
        return "month"
    if median <= 120:
        return "quarter"
    return "year"


def _describe_columns(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    columns = list(rows[0].keys())
    described = []
    for col in columns:
        raw_values = [r.get(col) for r in rows]
        non_empty = [str(v) for v in raw_values if v is not None and str(v).strip() != ""]
        col_type = _infer_column_type(non_empty)
        distinct = len({str(v) for v in non_empty})
        entry: dict[str, Any] = {
            "name": col,
            "type": col_type,
            "non_null_count": len(non_empty),
            "distinct_count": min(distinct, _MAX_DISTINCT),
        }
        if col_type == "number":
            numbers = [float(v) for v in non_empty]
            if numbers:
                entry["min"] = min(numbers)
                entry["max"] = max(numbers)
        elif col_type == "date":
            parsed = [_parse_date(v) for v in non_empty]
            parsed = [p for p in parsed if p is not None]
            if parsed:
                entry["min"] = min(parsed).isoformat()
                entry["max"] = max(parsed).isoformat()
                entry["suggested_frequency"] = _suggested_frequency(list({p for p in parsed}))
        described.append(entry)
    return described


# ---------------------------------------------------------------------------
# CSV loading (owner-scoped, capped, never silently truncated)
# ---------------------------------------------------------------------------


async def _get_owned_dataset_row(dataset_id: str, owner: str):
    from apowerb.bi.db_stores import DatabaseDataStore

    async with _get_session() as db:
        store = DatabaseDataStore(db, owner=owner)
        return await store.get(dataset_id)


def _parse_csv_rows(text: str, limit: int) -> tuple[list[dict[str, Any]], bool]:
    from apowerb.bi.data.csv_executor import _auto_cast

    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        delim = dialect.delimiter
    except csv.Error:
        delim = ","

    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    rows: list[dict[str, Any]] = []
    truncated = False
    for i, raw_row in enumerate(reader):
        if i < limit:
            rows.append({k: _auto_cast(v) for k, v in raw_row.items()})
        else:
            truncated = True
            break
    return rows, truncated


async def _load_owned_dataset_rows(dataset_id: str, owner: str, limit: int) -> dict:
    """Lecture limitée au propriétaire, plafonnée à ``limit`` lignes.

    Renvoie ``{"success": False, "error": ...}`` si le jeu n'existe pas ou
    appartient à quelqu'un d'autre (même message dans les deux cas). Sinon
    ``{"success": True, "rows": [...], "truncated": bool, "columns": [...],
    "name": str}`` — ``truncated`` n'est JAMAIS silencieux : c'est à
    l'appelant (l'outil de prévision) de refuser de continuer si True.
    """
    # Un store sans propriétaire ne filtre rien : un owner vide ne lit rien.
    if not owner:
        return {"success": False, "error": _NOT_FOUND_MESSAGE}
    row = await _get_owned_dataset_row(dataset_id, owner)
    if row is None:
        return {"success": False, "error": _NOT_FOUND_MESSAGE}

    config = row.config or {}
    s3_key = config.get("s3_key")
    if not s3_key:
        return {"success": False, "error": _NOT_FOUND_MESSAGE}

    from apowerb.bi.data._bi_storage import read_file

    csv_bytes = read_file(s3_key)
    if csv_bytes is None:
        return {"success": False, "error": _NOT_FOUND_MESSAGE}

    text = csv_bytes.decode("utf-8-sig", errors="replace")
    rows, truncated = _parse_csv_rows(text, limit)
    columns = config.get("columns") or (list(rows[0].keys()) if rows else [])

    return {
        "success": True,
        "rows": rows,
        "truncated": truncated,
        "columns": columns,
        "name": row.name,
    }


# Nom sous lequel la requête d'un agent voit le jeu de données.
DATASET_TABLE = "dataset"


def _dataset_frame(rows: list[dict[str, Any]]):
    """Lignes CSV en DataFrame ; les colonnes de dates deviennent des dates,
    pour que ``date_trunc('month', order_date)`` marche sans CAST, même au
    format jj/mm/aaaa."""
    import pandas as pd

    frame = pd.DataFrame(rows)
    for col in frame.columns:
        values = [None if v is None or str(v).strip() == "" else str(v) for v in frame[col]]
        parsed = [_parse_date(v) if v is not None else None for v in values]
        # Every filled value must parse: a partial match would turn the
        # others into NULL and silently drop them from the totals.
        if any(v is not None for v in values) and all(
            (p is not None) == (v is not None) for p, v in zip(parsed, values)
        ):
            frame[col] = pd.to_datetime(parsed)
    return frame


def _dataset_query_hint(frame, columns: list) -> str:
    """Comment écrire la requête : nom de la table, colonnes et leur type."""
    import pandas as pd

    def kind(col):
        if col not in frame.columns:
            return "texte"
        if pd.api.types.is_datetime64_any_dtype(frame[col]):
            return "date"
        return "nombre" if pd.api.types.is_numeric_dtype(frame[col]) else "texte"

    described = ", ".join(f"{c} ({kind(c)})" for c in columns)
    return (
        f"La table du jeu de données s'appelle « {DATASET_TABLE} » : écrire un seul SELECT "
        f"… FROM {DATASET_TABLE}. Colonnes : {described}. Une date restée en texte se "
        "convertit avec CAST(col AS DATE) ou strptime(col, '%d/%m/%Y %H:%M')."
    )


async def _query_owned_dataset(dataset_id: str, sql: str, owner: str) -> dict:
    """Exécute un SELECT sur un jeu de données de ``owner``, exposé comme la
    table ``dataset``, dans le DuckDB isolé des tableaux de bord (ni fichier
    ni réseau). Renvoie ``{"success": True, "rows": [...], "columns": [...]}``
    ou une erreur qui dit comment écrire la requête."""
    from apowerb.bi.spec.duck import SqlRunner, to_python
    from apowerb.bi.spec.errors import SpecError
    from apowerb.bi.spec.sql_guard import check_query

    loaded = await _load_owned_dataset_rows(dataset_id, owner, MAX_DATA_ROWS)
    if not loaded["success"]:
        return loaded
    if loaded["truncated"]:
        return {"success": False, "error": (
            f"Le jeu de données dépasse {MAX_DATA_ROWS} lignes : il ne peut pas être agrégé ici."
        )}
    frame = _dataset_frame(loaded["rows"])
    try:
        cleaned = check_query(sql, "Requête")
        with SqlRunner(max_rows=MAX_DATA_ROWS) as runner:
            result = runner.run(cleaned, {DATASET_TABLE: frame})
    except SpecError as exc:
        return {"success": False, "error": f"{exc} {_dataset_query_hint(frame, loaded['columns'])}"}
    columns = [str(c) for c in result.columns]
    rows = [{c: to_python(v) for c, v in zip(columns, values)} for values in result.itertuples(index=False)]
    return {"success": True, "rows": rows, "columns": columns}


# ---------------------------------------------------------------------------
# Pièce jointe du chat (file_id) : lecture limitée à l'agent et à son propriétaire
# ---------------------------------------------------------------------------


def _is_s3_storage() -> bool:
    from apowerb.configs.artifact_service_config import is_s3_artifact_storage_configured
    from apowerb.configs.settings import get_settings

    return is_s3_artifact_storage_configured(get_settings())


def _agent_record_owner(agent_id: str) -> str | None:
    from apowerb.core.agent_helpers import get_agent_details

    return get_agent_details(int(agent_id)).get("owner_id")


def _attachment_not_found(name: str, available: list[str]) -> dict:
    listing = f" Fichiers disponibles : {', '.join(available)}." if available else ""
    return {"success": False, "error": f"Fichier joint introuvable : « {name} ».{listing}"}


def _resolve_attachment(file_id: str, owner: str) -> tuple[dict | None, dict | None]:
    """``(pièce, None)`` ou ``(None, erreur)``.

    ``file_id`` est le nom de fichier de ``[Uploaded files: …]``, rangé sous
    ``uploads/agent{id}/``. Deux gardes : le nom est un simple nom de fichier
    (aucun chemin), et le dossier est celui de l'agent racine de l'invocation
    dont le propriétaire est ``owner`` — un sous-agent d'un autre propriétaire
    ne lit pas les fichiers de l'agent racine.
    """
    from apowerb.core.invocation_context import get_root_agent_id

    if not owner:
        return None, {"success": False, "error": "Aucun contexte propriétaire (agent hors contexte BI)."}
    root = get_root_agent_id()
    if not root.isdigit():
        return None, {"success": False, "error": "Aucun agent actif : pièce jointe inaccessible."}

    name = (file_id or "").strip()
    if not name or name in {".", ".."} or name != os.path.basename(name) or "\\" in name:
        return None, {"success": False, "error": "Nom de fichier joint invalide : indiquez le nom tel qu'affiché dans [Uploaded files: …]."}

    try:
        folder_owner = _agent_record_owner(root)
    except Exception:
        logger.exception("[BI_DATASETS] agent owner lookup failed")
        folder_owner = None
    if not folder_owner or str(folder_owner).lower() != owner.lower():
        return None, _attachment_not_found(name, [])

    folder = f"agent{root}"
    if _is_s3_storage():
        from apowerb.artifacts.file_lookup import read_file_and_names

        content, available = read_file_and_names(folder, name)
    else:
        base = agent_upload_dir(root).resolve()
        path = (base / name).resolve()
        if path.parent == base and path.is_file():
            content, available = path.read_bytes(), []
        else:
            content = None
            available = sorted(p.name for p in base.iterdir() if p.is_file()) if base.is_dir() else []
    if content is None:
        return None, _attachment_not_found(name, available)
    return {"name": name, "folder": folder, "content": content}, None


def _load_uploaded_file_rows(file_id: str, owner: str, limit: int, sheet: str | None = None) -> dict:
    """Pendant de ``_load_owned_dataset_rows`` pour une pièce jointe du chat.

    Même forme de retour. ``truncated`` vaut toujours False : un fichier au-delà
    de ``limit`` lignes est refusé par le chargeur, pas tronqué.
    """
    attachment, error = _resolve_attachment(file_id, owner)
    if error:
        return error
    try:
        data = load_tabular(attachment["content"], attachment["name"], sheet=sheet, max_rows=limit)
    except TabularLoadError as exc:
        return {"success": False, "error": str(exc)}
    return {
        "success": True,
        "rows": data.rows,
        "truncated": False,
        "columns": data.columns,
        "name": attachment["name"],
        "sheet": data.sheet,
    }


async def _materialize_uploaded_file_dataset(
    file_id: str,
    owner: str,
    organization_id: str,
    project_id: str,
    sheet: str | None = None,
) -> dict:
    """Range la pièce jointe comme jeu de données BI de ``owner`` (CSV), pour
    qu'un graphique de prévision puisse la relire à l'affichage.

    Idempotent : l'identifiant du jeu dérive du propriétaire, de la portée, du
    fichier, de la feuille et du contenu (SHA-256). Relancer sur le même
    fichier réutilise le jeu ; un contenu modifié en crée un nouveau.
    """
    from sqlalchemy.exc import IntegrityError

    from apowerb.bi.data._bi_storage import read_file
    from apowerb.bi.data.tabular_import import store_tabular_as_csv
    from apowerb.bi.db_stores import DatabaseDataStore

    attachment, error = _resolve_attachment(file_id, owner)
    if error:
        return error
    try:
        data = load_tabular(attachment["content"], attachment["name"], sheet=sheet)
    except TabularLoadError as exc:
        return {"success": False, "error": str(exc)}

    digest = hashlib.sha256(attachment["content"]).hexdigest()
    dataset_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        "|".join([owner.lower(), organization_id, project_id, attachment["folder"],
                  attachment["name"], data.sheet or "", digest]),
    ))
    label = attachment["name"][:200] + (f" [{data.sheet}]" if data.sheet and sheet else "")
    display_name = f"{label} #{digest[:8]}"
    provenance = {
        "source": "chat_attachment",
        "source_file": attachment["name"],
        "source_sheet": data.sheet,
        "source_sha256": digest,
    }

    summary = {"name": display_name, "columns": data.columns, "row_count": len(data.rows)}

    async with _get_session() as db:
        store = DatabaseDataStore(db, owner=owner)
        existing = await store.get(dataset_id)
        if existing is not None:
            key = (existing.config or {}).get("s3_key")
            if key and read_file(key) is not None:
                return {"success": True, "dataset_id": dataset_id, "reused": True, **summary}
        try:
            await store_tabular_as_csv(
                store, organization_id=organization_id, project_id=project_id,
                file_id=dataset_id, name=display_name, data=data,
                uploaded_by=owner, extra_metadata=provenance,
            )
        except IntegrityError:
            # Fiche supprimée (soft delete) qui occupe encore l'identifiant ou le nom.
            dataset_id = str(uuid.uuid4())
            await store_tabular_as_csv(
                store, organization_id=organization_id, project_id=project_id,
                file_id=dataset_id, name=f"{display_name}-{dataset_id[:4]}", data=data,
                uploaded_by=owner, extra_metadata=provenance,
            )
    return {"success": True, "dataset_id": dataset_id, "reused": False, **summary}


def validate_forecast_columns(
    columns: list[str], date_var: str, target_var: str, group_var: str = ""
) -> str | None:
    """Colonne inconnue ⇒ message listant les colonnes disponibles, sinon None."""
    missing = [c for c in (date_var, target_var, group_var or None) if c and c not in columns]
    if not missing:
        return None
    return (
        f"Colonne(s) inconnue(s) : {', '.join(missing)}. "
        f"Colonnes disponibles : {', '.join(columns)}"
    )


# ---------------------------------------------------------------------------
# Agent database connection (owner-scoped tool_config, never the process DB_*)
# ---------------------------------------------------------------------------

_NO_CONNECTION_MESSAGE = (
    "Aucune connexion base de données configurée pour cet agent : "
    "ajoutez-lui un outil base de données (tool_config) pour lire une source SQL."
)


def _agent_db_connection(owner: str | None = None) -> tuple[str, str] | None:
    """``(tool_config_id, owner)`` of the running agent's database tool, or None.

    The agent calling the tool is looked at first, then the run's root agent,
    then the root's sub-agents, level by level: in a multi-agent run the root
    is often an orchestrator while the database is attached to the sub-agent
    that runs the SQL. The tool_config is looked up for ``owner`` (default:
    the root agent's owner), which also admits ``system`` configs; a foreign
    tenant's config is never found. Never falls back to the process ``DB_*``
    variables, which point at the platform's own database.
    """
    from apowerb.core.agent_helpers import get_agent_details
    from apowerb.core.agent_main import _parse_string_list
    from apowerb.core.invocation_context import get_current_agent_id, get_root_agent_id
    from apowerb.tools_store.tools_helpers import load_tool_config_params, normalize_db_params

    root = get_root_agent_id()
    if not root:
        return None
    lookup_owner = owner or get_agent_details(int(root)).get("owner_id") or _agent_owner()
    if not lookup_owner:
        return None

    def db_config_of(details: dict) -> str | None:
        # Same rule as the agent binding its SQL tools: the first tool_config
        # whose params name a database, whatever tool it was saved for
        # (text_to_sql stores DB_* keys under "text_to_sql", the BI picker
        # lowercase keys).
        for tool in _parse_string_list(details.get("agent_tools")):
            if isinstance(tool, str) and tool.startswith("tool_config"):
                _, params = load_tool_config_params(tool, owner_id=lookup_owner)
                if params and normalize_db_params(params).get("DB_NAME"):
                    return tool
        return None

    seen: set[str] = set()
    queue = [get_current_agent_id(), root]
    while queue and len(seen) < 20:
        agent_id = str(queue.pop(0) or "").removeprefix("agent")
        if not agent_id.isdigit() or agent_id in seen:
            continue
        seen.add(agent_id)
        try:
            details = get_agent_details(int(agent_id))
        except Exception:  # a deleted sub-agent must not hide the others
            logger.warning("[BI_DATASETS] agent %s not loaded for its connection", agent_id)
            continue
        found = db_config_of(details)
        if found:
            return found, lookup_owner
        queue.extend(_parse_string_list(details.get("sub_agents")))
    return None

def _jsonable(value: Any) -> Any:
    """Database value -> JSON value, in the form the CSV path already yields."""
    if isinstance(value, datetime):
        if value.time() == datetime.min.time() and value.tzinfo is None:
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


async def _load_agent_sql_rows(sql: str, owner: str, limit: int) -> dict:
    """Run ``sql`` on the agent's database connection, capped at ``limit`` rows.

    Same shape as ``_load_owned_dataset_rows``: ``{"success": False, "error"}``
    or ``{"success": True, "rows", "truncated", "columns"}``, rows made
    JSON-safe. ``truncated`` is never silent: the caller decides.
    """
    if not owner:
        return {"success": False, "error": "No owner context."}
    try:
        connection = _agent_db_connection(owner)
    except Exception:
        logger.exception("[BI_DATASETS] agent database connection lookup failed")
        return {"success": False, "error": "Lecture de la connexion base de l'agent impossible."}
    if connection is None:
        return {"success": False, "error": _NO_CONNECTION_MESSAGE}
    config_id, config_owner = connection

    from apowerb.bi.charts.core import DataSource
    from apowerb.bi.data.db_executor import DatabaseQueryExecutor

    executor = DatabaseQueryExecutor(config_id, owner_id=config_owner, max_rows=limit + 1)
    try:
        raw = await executor.run(DataSource(query=sql, connection_config_id=config_id, limit=None))
    except (RuntimeError, ValueError) as exc:
        return {"success": False, "error": f"La requête SQL a échoué : {exc}"}
    rows = [{k: _jsonable(v) for k, v in r.items()} for r in raw[:limit]]
    return {
        "success": True,
        "rows": rows,
        "truncated": len(raw) > limit,
        "columns": list(rows[0].keys()) if rows else [],
        "connection_config_id": config_id,
    }


# ---------------------------------------------------------------------------
# Agent tools (ADK function-calling interface)
# ---------------------------------------------------------------------------


async def _async_list_datasets(owner: str) -> dict:
    from apowerb.bi.db_stores import DatabaseDataStore

    async with _get_session() as db:
        store = DatabaseDataStore(db, owner=owner)
        rows, _total = await store.list(page=1, page_size=_MAX_LIST_RESULTS)

    datasets = []
    for row in rows:
        config = row.config or {}
        datasets.append({
            "dataset_id": row.id,
            "name": row.name,
            "row_count": config.get("row_count"),
            "columns": config.get("columns") or [],
            "created_at": row.created_at.isoformat() if row.created_at else None,
        })
    return {"success": True, "datasets": datasets}


def tool_list_datasets(folder_name: str = "") -> dict:
    """Lists the CSV datasets imported by this agent's owner.

    Args:
        folder_name: Agent folder name (injected automatically).

    Returns:
        dict with success status and a list of datasets (dataset_id, name,
        row_count, columns, created_at), most recent first, capped at 50.
    """
    owner = _agent_owner()
    if not owner:
        return {"success": False, "error": "No owner context."}
    try:
        return _run_async(_async_list_datasets(owner))
    except Exception as e:
        logger.exception("[BI_DATASETS] tool_list_datasets failed")
        return {"success": False, "error": str(e)}


async def _async_describe_dataset(dataset_id: str, owner: str) -> dict:
    loaded = await _load_owned_dataset_rows(dataset_id, owner, _DESCRIBE_ROW_CAP)
    if not loaded["success"]:
        return loaded

    rows = loaded["rows"]
    return {
        "success": True,
        "dataset_id": dataset_id,
        "name": loaded["name"],
        "columns": _describe_columns(rows),
        "sample_rows": rows[:5],
        # True : statistiques calculées sur les premières lignes seulement.
        "truncated": loaded["truncated"],
    }


def tool_describe_dataset(dataset_id: str, folder_name: str = "") -> dict:
    """Describes a dataset's columns: inferred type, non-null/distinct
    counts, min/max, and — for date columns — a suggested forecast
    frequency, plus 5 sample rows.

    Use this before choosing date_var/target_var/group_var for a forecast:
    it lets the agent pick real columns instead of guessing.

    Args:
        dataset_id:  The dataset_id (UUID) returned by tool_list_datasets.
        folder_name: Agent folder name (injected automatically).

    Returns:
        dict with success status; on success, columns (list of
        {name, type, non_null_count, distinct_count, min, max,
        suggested_frequency}), sample_rows (up to 5) and truncated (True
        when the stats cover only the first 100000 rows). On failure, the
        same "not found" message whether the dataset belongs to someone
        else or does not exist.
    """
    owner = _agent_owner()
    if not owner:
        return {"success": False, "error": "No owner context."}
    try:
        return _run_async(_async_describe_dataset(dataset_id, owner))
    except Exception as e:
        logger.exception("[BI_DATASETS] tool_describe_dataset failed")
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Data quality check
# ---------------------------------------------------------------------------

# A column missing more than this share of its values is worth a warning: a
# forecast or a model trained on it rests on the rows that happen to be filled.
_MISSING_WARN_RATIO = 0.2
# Tukey's fences: a value beyond 1.5 interquartile ranges from the quartiles.
_IQR_FACTOR = 1.5
_MIN_VALUES_FOR_OUTLIERS = 4
# A target with at most this many distinct values is read as classes.
_MAX_TARGET_CLASSES = 20
# Below this share, the rarest class is too thin for a model to learn it.
_MINORITY_WARN_SHARE = 0.1
# An all-distinct column only reads as an identifier past a handful of rows.
_MIN_ROWS_FOR_IDENTIFIER = 20


def _is_missing(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def _outlier_bounds(numbers: list[float]) -> tuple[float, float] | None:
    """Tukey's fences, or None when there are too few values to have quartiles."""
    import statistics

    if len(numbers) < _MIN_VALUES_FOR_OUTLIERS:
        return None
    q1, _median, q3 = statistics.quantiles(numbers, n=4, method="inclusive")
    spread = (q3 - q1) * _IQR_FACTOR
    return q1 - spread, q3 + spread


def _reads_as_classes(values: list[str], counts: dict[str, int]) -> bool:
    """A target to classify rather than a quantity: few distinct values, and
    either text or whole numbers (0/1, ratings). Revenue with 15 distinct
    amounts is still a quantity, because its values are not whole."""
    if len(counts) > _MAX_TARGET_CLASSES:
        return False
    if _infer_column_type(values) != "number":
        return True
    try:
        return all(float(v).is_integer() for v in values)
    except ValueError:
        return True


def _issue(
    column: str | None, check: str, severity: str, message: str
) -> dict[str, Any]:
    return {"column": column, "check": check, "severity": severity, "message": message}


def _quality_report(rows: list[dict[str, Any]], target_var: str = "") -> dict[str, Any]:
    """Data quality checks on loaded rows, before anyone builds on them.

    Every finding is an entry of ``issues`` with a ``severity``:
      * ``blocking`` -- nothing sensible can be built: no rows, or a target
        that is empty or holds a single value;
      * ``warning``  -- results will be skewed unless the user knows:
        duplicates, heavy missing values, constant columns, outliers, thin
        classes in the target;
      * ``info``     -- worth knowing when choosing columns, such as a column
        that looks like an identifier and should not be used as a feature.

    ``ready`` is true when no issue is blocking. The report never changes
    the data: deciding what to drop or fix is the user's call.
    """
    issues: list[dict[str, Any]] = []
    columns = list(rows[0].keys()) if rows else []
    row_count = len(rows)

    if not rows:
        issues.append(_issue(None, "empty", "blocking", "The dataset has no rows."))

    seen: set[tuple[str, ...]] = set()
    duplicate_rows = 0
    for row in rows:
        key = tuple("" if _is_missing(row.get(c)) else str(row.get(c)) for c in columns)
        if key in seen:
            duplicate_rows += 1
        else:
            seen.add(key)
    if duplicate_rows:
        issues.append(
            _issue(
                None,
                "duplicate_rows",
                "warning",
                f"{duplicate_rows} row(s) repeat an earlier row exactly; they count "
                "twice in any total, average or model.",
            )
        )

    reports = []
    for col in columns:
        non_empty = [str(r.get(col)) for r in rows if not _is_missing(r.get(col))]
        missing = row_count - len(non_empty)
        col_type = _infer_column_type(non_empty)
        distinct = len(set(non_empty))
        entry: dict[str, Any] = {
            "name": col,
            "type": col_type,
            "missing_count": missing,
            "missing_ratio": round(missing / row_count, 4) if row_count else 0.0,
            "distinct_count": min(distinct, _MAX_DISTINCT),
        }

        if row_count and not non_empty:
            issues.append(
                _issue(col, "empty_column", "warning", "The column is entirely empty.")
            )
        elif entry["missing_ratio"] >= _MISSING_WARN_RATIO:
            issues.append(
                _issue(
                    col,
                    "missing_values",
                    "warning",
                    f"{entry['missing_ratio']:.0%} of the values are missing.",
                )
            )
        if distinct == 1 and row_count > 1:
            issues.append(
                _issue(
                    col,
                    "constant",
                    "warning",
                    "The column holds a single value: it carries no information.",
                )
            )
        if (
            row_count >= _MIN_ROWS_FOR_IDENTIFIER
            and distinct == row_count
            and col_type in ("text", "number")
            and col != target_var
        ):
            issues.append(
                _issue(
                    col,
                    "identifier_like",
                    "info",
                    "Every value is distinct: this looks like an identifier, not a "
                    "feature to model on.",
                )
            )

        if col_type == "number":
            numbers = []
            for v in non_empty:
                try:
                    numbers.append(float(v))
                except ValueError:
                    continue
            bounds = _outlier_bounds(numbers)
            if bounds is not None:
                low, high = bounds
                outliers = sum(1 for n in numbers if n < low or n > high)
                entry["outlier_count"] = outliers
                entry["outlier_bounds"] = [round(low, 6), round(high, 6)]
                if outliers:
                    issues.append(
                        _issue(
                            col,
                            "outliers",
                            "warning",
                            f"{outliers} value(s) fall outside [{low:g}, {high:g}] "
                            "(1.5 interquartile ranges beyond the quartiles).",
                        )
                    )
        reports.append(entry)

    target: dict[str, Any] | None = None
    if target_var:
        values = [
            str(r.get(target_var)) for r in rows if not _is_missing(r.get(target_var))
        ]
        counts: dict[str, int] = {}
        for v in values:
            counts[v] = counts.get(v, 0) + 1
        target = {
            "name": target_var,
            "missing_count": row_count - len(values),
            "distinct_count": len(counts),
        }
        if not values:
            issues.append(
                _issue(
                    target_var,
                    "target_empty",
                    "blocking",
                    "The target column has no value to learn from.",
                )
            )
        elif len(counts) == 1:
            issues.append(
                _issue(
                    target_var,
                    "target_constant",
                    "blocking",
                    "The target holds a single value: there is nothing to predict.",
                )
            )
        else:
            if target["missing_count"]:
                issues.append(
                    _issue(
                        target_var,
                        "target_missing",
                        "warning",
                        f"{target['missing_count']} row(s) have no target value and "
                        "cannot be used for training.",
                    )
                )
            if _reads_as_classes(values, counts):
                ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
                target["classes"] = dict(ordered)
                minority_share = ordered[-1][1] / len(values)
                target["minority_share"] = round(minority_share, 4)
                if minority_share < _MINORITY_WARN_SHARE:
                    issues.append(
                        _issue(
                            target_var,
                            "class_imbalance",
                            "warning",
                            f"The rarest class ({ordered[-1][0]!r}) is only "
                            f"{minority_share:.1%} of the rows: a model can reach "
                            "a high accuracy while never predicting it.",
                        )
                    )

    flagged = {i["column"] for i in issues}
    return {
        "row_count": row_count,
        "column_count": len(columns),
        "duplicate_rows": duplicate_rows,
        # Only the columns an issue names: a tool result is paid for in
        # tokens on every later model call, and a clean column's statistics
        # tell the agent nothing it needs to act on.
        "columns": [r for r in reports if r["name"] in flagged],
        "target": target,
        "issues": issues,
        "ready": not any(i["severity"] == "blocking" for i in issues),
    }


async def _async_check_dataset_quality(
    dataset_id: str, target_var: str, owner: str
) -> dict:
    loaded = await _load_owned_dataset_rows(dataset_id, owner, _DESCRIBE_ROW_CAP)
    if not loaded["success"]:
        return loaded

    rows = loaded["rows"]
    if target_var and rows and target_var not in rows[0]:
        return {
            "success": False,
            "error": f"Unknown target column {target_var!r}. "
            f"Available columns: {', '.join(rows[0].keys())}.",
        }
    return {
        "success": True,
        "dataset_id": dataset_id,
        "name": loaded["name"],
        **_quality_report(rows, target_var),
        # True: the checks cover only the first rows of the dataset.
        "truncated": loaded["truncated"],
    }


def tool_check_dataset_quality(
    dataset_id: str, target_var: str = "", folder_name: str = ""
) -> dict:
    """Checks whether a dataset is fit to analyse, forecast or model on,
    before any result is built from it.

    Reports duplicate rows, missing values per column, constant and empty
    columns, outliers in numeric columns (beyond 1.5 interquartile ranges)
    and columns that look like identifiers. With ``target_var``, it also
    checks the column to predict: missing values, a single value, and, for
    classes, how rare the rarest one is.

    Use it after tool_describe_dataset and before a forecast or a
    prediction, and tell the user about every blocking issue and warning.
    It never modifies the data.

    Args:
        dataset_id:  The dataset_id (UUID) returned by tool_list_datasets.
        target_var:  Optional. The column the user wants to forecast or
            predict.
        folder_name: Agent folder name (injected automatically).

    Returns:
        dict with success status; on success, row_count, column_count,
        duplicate_rows, columns (only the columns an issue names: list of
        {name, type, missing_count, missing_ratio, distinct_count, and for
        numbers outlier_count and outlier_bounds}), target (null without target_var; else
        missing_count, distinct_count, and for classes classes and
        minority_share), issues (list of {column, check, severity, message},
        severity being "blocking", "warning" or "info"), ready (False when
        an issue is blocking) and truncated (True when the checks cover only
        the first 100000 rows). On failure, the same "not found" message
        whether the dataset belongs to someone else or does not exist, or
        the list of columns when target_var is not one of them.
    """
    owner = _agent_owner()
    if not owner:
        return {"success": False, "error": "No owner context."}
    try:
        return _run_async(_async_check_dataset_quality(dataset_id, target_var, owner))
    except Exception as e:
        logger.exception("[BI_DATASETS] tool_check_dataset_quality failed")
        return {"success": False, "error": str(e)}


async def _async_describe_sql(sql: str, owner: str) -> dict:
    loaded = await _load_agent_sql_rows(sql, owner, _DESCRIBE_ROW_CAP)
    if not loaded["success"]:
        return loaded
    rows = loaded["rows"]
    return {
        "success": True,
        "columns": _describe_columns(rows),
        "sample_rows": rows[:5],
        # True : statistiques calculées sur les premières lignes seulement.
        "truncated": loaded["truncated"],
    }


def tool_describe_sql(sql: str, folder_name: str = "") -> dict:
    """Describes the columns a SELECT query returns on this agent's database
    connection: inferred type, non-null/distinct counts, min/max, and — for
    date columns — a suggested forecast frequency, plus 5 sample rows.

    Use it before tool_create_forecast_chart(sql=...) to pick real
    date_var/target_var/group_var columns. Write the query with
    tool_text_to_sql rather than guessing the schema. Only a single SELECT
    is accepted (a query starting with WITH is refused).

    Args:
        sql:         A single SELECT query returning the historical rows.
        folder_name: Agent folder name (injected automatically).

    Returns:
        dict with success status; on success, columns (list of
        {name, type, non_null_count, distinct_count, min, max,
        suggested_frequency}), sample_rows (up to 5) and truncated (True
        when the stats cover only the first 100000 rows). On failure, an
        error: no database connection on this agent, or the query failed.
    """
    owner = _agent_owner()
    if not owner:
        return {"success": False, "error": "No owner context."}
    try:
        return _run_async(_async_describe_sql(sql, owner))
    except Exception as e:
        logger.exception("[BI_DATASETS] tool_describe_sql failed")
        return {"success": False, "error": str(e)}
