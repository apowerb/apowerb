"""DocuWare tools — explore file cabinets, search documents, download a document.

Lets an agent or a workflow read a DocuWare Cloud (or on-premises Platform)
archive: list the file cabinets with their search dialogs and index fields,
find documents by index values and storage date, and download one as a file
that a later ``document`` node (workflow) or the agent's file tools can read.
Read only: nothing is ever written to DocuWare.

API contract
------------
DocuWare Platform REST API and the official Postman collection
(DocuWareREST_PostmanCollection, 2026-10-13), consulted 2026-12-11:

* ``GET {platform}/Home/IdentityServiceInfo`` → ``IdentityServiceUrl``;
  ``GET {identity}/.well-known/openid-configuration`` → ``token_endpoint``.
* Tokens (60 minutes) at the token endpoint, client
  ``docuware.platform.net.client``, scope ``docuware.platform``:
  ``grant_type=password`` (``username``, ``password``) or
  ``grant_type=dwtoken`` (``token`` = a *login token*).
* ``POST {platform}/Organization/LoginToken`` (Bearer, ``Accept: text/plain``)
  with ``{"TargetProducts": ["PlatformService"], "Usage": "Multi",
  "Lifetime": "28.00:00:00"}`` returns a login token valid 28 days at most
  (DocuWare KBA-36495). DocuWare Cloud offers no client-credentials grant.
* A ``User-Agent`` header is required (403 without it).
* ``GET {platform}/FileCabinets``, ``…/FileCabinets/{id}`` (``Fields``),
  ``…/FileCabinets/{id}/Dialogs`` (``Dialog``: ``Id``, ``DisplayName``,
  ``Type``).
* ``POST {platform}/FileCabinets/{id}/Query/DialogExpression?dialogId=…&count=…``
  with ``{"Condition": [{"DBName", "Value": [from, to]}], "Operation": "And",
  "SortOrder": [...]}``; ``Items`` with ``Id`` and ``Fields``
  (``FieldName``, ``Item``); next page in ``Links`` (``rel`` = ``next``).
* ``GET …/Documents/{id}/FileDownload?targetFileType=Auto|PDF&keepAnnotations=false``.

Authentication
--------------
With ``DOCUWARE_USERNAME`` and ``DOCUWARE_PASSWORD`` the tool creates a
28-day login token, keeps it in memory for the process and the owner, renews
it three days before it expires or as soon as DocuWare refuses it, and draws
60-minute tokens from it: the password is sent about once every 25 days
rather than at every call. ``DOCUWARE_LOGIN_TOKEN`` alone (no password) is
used as is. No token ever appears in a tool result or a log.

``DOCUWARE_URL`` is user-supplied: it must be https and must not resolve to a
private address (SSRF guard), and so must the identity server and token
endpoint it announces. Paging links must stay on the platform host.

The ``DOCUWARE_*`` settings are declared in ``TOOL_SETTINGS`` (surfaced as UI
settings) and read per call from the tool_config.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from logging import getLogger
from typing import Any
from urllib.parse import urljoin, urlsplit

from apowerb.tools_store.tool_env import config_env

logger = getLogger(__name__)

# Settings the ToolsStore surfaces in the UI; read per call with config_env,
# so only the tool_config's values count, never the worker's environment.
TOOL_SETTINGS: dict[str, str | None] = {
    "DOCUWARE_URL": None,
    "DOCUWARE_USERNAME": None,
    "DOCUWARE_PASSWORD": None,
    "DOCUWARE_ORGANIZATION": None,
    "DOCUWARE_LOGIN_TOKEN": None,
}

_USER_AGENT = "apowerb-docuware-tool/1.0"
_CLIENT_ID = "docuware.platform.net.client"
_SCOPE = "docuware.platform"
_HTTP_TIMEOUT_S = 60
_PAGE_SIZE = 100
_MAX_RESULTS = 1000
_MAX_FIELDS_PER_DOC = 60
_LOGIN_TOKEN_DAYS = 28
_RENEW_BEFORE_S = 3 * 24 * 3600
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # baskets: b_<guid>
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_MAGIC = (
    (b"%PDF", "application/pdf", ".pdf"),
    (b"\x89PNG", "image/png", ".png"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
)

# (owner, url, username, password, login token, organization) -> {"login", "login_expires",
# "access", "access_expires"}. Per process; never shared across owners.
_CacheKey = tuple[str, str, str, str, str, str]
_TOKENS: dict[_CacheKey, dict[str, Any]] = {}
_TOKENS_LOCK = threading.Lock()


class _ToolInputError(ValueError):
    pass


class _SourceError(Exception):
    """DocuWare unreachable or refused; the message holds no secret."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _now() -> float:
    return time.time()


def _owner() -> str:
    from apowerb.core.invocation_context import get_agent_owner, get_current_invoker

    return get_current_invoker() or get_agent_owner("") or ""


def _safe_url(url: str) -> str:
    """``url`` if https and not internal, else _ToolInputError."""
    from fastapi import HTTPException

    from apowerb.routers.rag.validators import _validate_url_not_internal

    if urlsplit(url).scheme != "https":
        raise _ToolInputError("DocuWare URLs must use https.")
    try:
        return _validate_url_not_internal(url)
    except HTTPException as exc:
        raise _ToolInputError(f"DocuWare URL refused: {exc.detail}") from None


def _settings() -> dict[str, str]:
    url = (config_env("DOCUWARE_URL") or "").strip().rstrip("/")
    if not url:
        raise EnvironmentError("DOCUWARE_URL not set")
    username = config_env("DOCUWARE_USERNAME") or ""
    password = config_env("DOCUWARE_PASSWORD") or ""
    login = config_env("DOCUWARE_LOGIN_TOKEN") or ""
    if not (username and password) and not login:
        raise EnvironmentError(
            "Set DOCUWARE_USERNAME and DOCUWARE_PASSWORD, or DOCUWARE_LOGIN_TOKEN"
        )
    return {
        "url": _safe_url(url),
        "username": username,
        "password": password,
        "organization": config_env("DOCUWARE_ORGANIZATION") or "",
        "login": login,
    }


def _http(method: str, url: str, *, headers: dict | None = None, **kwargs: Any):
    import httpx

    all_headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    all_headers.update(headers or {})
    try:
        resp = httpx.request(
            method, url, headers=all_headers, timeout=_HTTP_TIMEOUT_S, **kwargs
        )
    except httpx.HTTPError as exc:
        raise _SourceError(f"DocuWare unreachable ({type(exc).__name__}).") from None
    if resp.status_code >= 400:
        raise _SourceError(
            f"DocuWare answered HTTP {resp.status_code} ({urlsplit(url).path}).",
            status=resp.status_code,
        )
    return resp


def _json(resp: Any) -> Any:
    try:
        return resp.json()
    except ValueError:
        raise _SourceError("Unreadable answer from DocuWare.") from None


def _token_endpoint(platform: str) -> str:
    info = _json(_http("GET", f"{platform}/Home/IdentityServiceInfo"))
    identity = (info.get("IdentityServiceUrl") or "").rstrip("/")
    if not identity:
        raise _SourceError("DocuWare identity server not found.")
    oidc = _json(
        _http("GET", f"{_safe_url(identity)}/.well-known/openid-configuration")
    )
    endpoint = oidc.get("token_endpoint") or ""
    if not endpoint:
        raise _SourceError("DocuWare token endpoint not found.")
    return _safe_url(endpoint)


def _grant(platform: str, form: dict[str, str]) -> dict:
    data = _json(_http("POST", _token_endpoint(platform), data=form))
    if not isinstance(data, dict) or not data.get("access_token"):
        raise _SourceError("DocuWare returned no access token.")
    return data


def _password_form(cfg: dict[str, str]) -> dict[str, str]:
    form = {
        "grant_type": "password",
        "client_id": _CLIENT_ID,
        "scope": _SCOPE,
        "username": cfg["username"],
        "password": cfg["password"],
    }
    if cfg["organization"]:
        form["organization"] = cfg["organization"]
    return form


def _dwtoken_form(login: str) -> dict[str, str]:
    return {
        "grant_type": "dwtoken",
        "client_id": _CLIENT_ID,
        "scope": _SCOPE,
        "token": login,
    }


def _new_login_token(cfg: dict[str, str], entry: dict[str, Any]) -> str:
    session = _grant(cfg["url"], _password_form(cfg))["access_token"]
    resp = _http(
        "POST",
        f"{cfg['url']}/Organization/LoginToken",
        headers={"Authorization": f"Bearer {session}", "Accept": "text/plain"},
        json={
            "TargetProducts": ["PlatformService"],
            "Usage": "Multi",
            "Lifetime": f"{_LOGIN_TOKEN_DAYS}.00:00:00",
        },
    )
    login = resp.text.strip().strip('"')
    if not login:
        raise _SourceError("DocuWare returned no login token.")
    entry["login"] = login
    entry["login_expires"] = _now() + _LOGIN_TOKEN_DAYS * 24 * 3600
    return login


def _cache_key(cfg: dict[str, str]) -> _CacheKey:
    # In-process key only: never logged, persisted or sent anywhere.
    return (
        _owner(),
        cfg["url"],
        cfg["username"],
        cfg["password"],
        cfg["login"],
        cfg["organization"],
    )


def _access_token(cfg: dict[str, str], *, refresh: bool = False) -> str:
    """A valid 60-minute token, drawn from the (cached) login token."""
    with _TOKENS_LOCK:
        entry = _TOKENS.setdefault(_cache_key(cfg), {})
        now = _now()
        if not refresh and entry.get("access") and now < entry.get("access_expires", 0):
            return entry["access"]
        has_password = bool(cfg["username"] and cfg["password"])
        if has_password:
            login = entry.get("login") or ""
            if not login or now > entry.get("login_expires", 0) - _RENEW_BEFORE_S:
                login = _new_login_token(cfg, entry)
        else:
            login = cfg["login"]
        try:
            data = _grant(cfg["url"], _dwtoken_form(login))
        except _SourceError as exc:
            if exc.status != 400 or not has_password:
                raise
            # Login token revoked or expired early: one fresh one, once.
            data = _grant(cfg["url"], _dwtoken_form(_new_login_token(cfg, entry)))
        entry["access"] = data["access_token"]
        entry["access_expires"] = now + max(int(data.get("expires_in", 3600)) - 60, 0)
        return entry["access"]


def _api(cfg: dict[str, str], method: str, path_or_url: str, **kwargs: Any):
    """Authenticated call on the platform host; one retry on 401."""
    url = path_or_url if "://" in path_or_url else f"{cfg['url']}{path_or_url}"
    if urlsplit(url).netloc != urlsplit(cfg["url"]).netloc:
        raise _SourceError("DocuWare link points to another host.")
    headers = dict(kwargs.pop("headers", None) or {})
    for attempt in (1, 2):
        headers["Authorization"] = f"Bearer {_access_token(cfg, refresh=attempt == 2)}"
        try:
            return _http(method, url, headers=headers, **kwargs)
        except _SourceError as exc:
            if exc.status == 401 and attempt == 1:
                continue
            raise
    raise AssertionError("unreachable")


def _error_result(exc: Exception) -> dict:
    if isinstance(exc, (EnvironmentError, _ToolInputError)):
        return {"status": "error", "error_message": str(exc)}
    if isinstance(exc, _SourceError):
        logger.warning("[DOCUWARE] %s", exc)
        out: dict[str, Any] = {"status": "error", "error_message": str(exc)}
        if exc.status:
            out["http_status"] = exc.status
            if exc.status in (400, 401, 403):
                out["error_message"] += " Check DOCUWARE_URL and the credentials."
        return out
    logger.warning("[DOCUWARE] unexpected failure: %s", type(exc).__name__)
    return {
        "status": "error",
        "error_message": f"DocuWare call failed ({type(exc).__name__}).",
    }


def _check_id(value: Any, name: str) -> str:
    if not isinstance(value, (str, int)) or not _ID_RE.match(str(value).strip()):
        raise _ToolInputError(f"`{name}` is not a valid DocuWare id: {value!r}")
    return str(value).strip()


def tool_docuware_list_file_cabinets() -> dict:
    """List the DocuWare file cabinets and baskets this account can see.

    For each file cabinet: its dialogs (pass a search dialog as ``dialog_id``
    to ``tool_docuware_search_documents``) and its index fields (database
    name, label, type) to filter on. Baskets (documents not filed yet) are
    listed apart.

    Returns:
        dict: ``status`` "success" with ``file_cabinets`` (``id``, ``name``,
        ``dialogs``, ``fields``) and ``baskets`` (``id``, ``name``), or
        ``status`` "error" with ``error_message``.
    """
    try:
        cfg = _settings()
        cabinets, baskets = [], []
        for fc in _json(_api(cfg, "GET", "/FileCabinets")).get("FileCabinet") or []:
            fc_id = _check_id(fc.get("Id"), "file cabinet id")
            if fc.get("IsBasket"):
                baskets.append({"id": fc_id, "name": fc.get("Name", "")})
                continue
            detail = _json(_api(cfg, "GET", f"/FileCabinets/{fc_id}"))
            dialogs = (
                _json(_api(cfg, "GET", f"/FileCabinets/{fc_id}/Dialogs")).get("Dialog")
                or []
            )
            cabinets.append(
                {
                    "id": fc_id,
                    "name": fc.get("Name", ""),
                    "dialogs": [
                        {
                            "id": d.get("Id"),
                            "name": d.get("DisplayName"),
                            "type": d.get("Type"),
                        }
                        for d in dialogs
                    ],
                    "fields": [
                        {
                            "db_name": f.get("DBFieldName"),
                            "label": f.get("DisplayName"),
                            "type": f.get("DWFieldType"),
                        }
                        for f in detail.get("Fields") or []
                    ],
                }
            )
    except Exception as exc:  # noqa: BLE001 — mapped to a structured error dict
        return _error_result(exc)
    return {"status": "success", "file_cabinets": cabinets, "baskets": baskets}


def _search_dialog(cfg: dict[str, str], cabinet: str) -> str:
    dialogs = (
        _json(_api(cfg, "GET", f"/FileCabinets/{cabinet}/Dialogs")).get("Dialog") or []
    )
    for d in dialogs:
        if str(d.get("Type", "")).lower() == "search" and d.get("Id"):
            return _check_id(d["Id"], "dialog id")
    raise _ToolInputError("This file cabinet has no search dialog; pass `dialog_id`.")


def _fields_of(item: dict) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for f in item.get("Fields") or []:
        name = f.get("FieldName")
        if not name or (f.get("SystemField") and name != "DWSTOREDATETIME"):
            continue
        fields[name] = f.get("Item")
        if len(fields) >= _MAX_FIELDS_PER_DOC:
            break
    return fields


def tool_docuware_search_documents(
    file_cabinet_id: str,
    conditions: dict[str, str] | None = None,
    stored_after: str | None = None,
    stored_within_days: int | None = None,
    dialog_id: str | None = None,
    max_results: int = 100,
) -> dict:
    """Search documents in a DocuWare file cabinet, oldest stored first.

    Args:
        file_cabinet_id (str): The file cabinet (see
            ``tool_docuware_list_file_cabinets``).
        conditions (dict): Index field database names to values, all of which
            must match, e.g. ``{"DOCUMENT_TYPE": "Invoice"}``. Optional.
        stored_after (str): Only documents stored after this ISO 8601 date or
            date-time. Optional.
        stored_within_days (int): Only documents stored in the last N days.
            Optional; ignored when ``stored_after`` is given.
        dialog_id (str): The search dialog to use. Optional; default is the
            file cabinet's first search dialog.
        max_results (int): Maximum documents to return (1–1000). Default: 100.

    Returns:
        dict: ``status`` "success" with ``count``, ``truncated`` and
        ``documents`` (``id`` and ``fields``: index values by field name), or
        ``status`` "error" with ``error_message``.
    """
    try:
        cfg = _settings()
        cabinet = _check_id(file_cabinet_id, "file_cabinet_id")
        limit = max(1, min(int(max_results), _MAX_RESULTS))
        clauses: list[dict] = []
        since = stored_after
        if not since and stored_within_days:
            since = time.strftime(
                "%Y-%m-%dT%H:%M:%S",
                time.gmtime(_now() - int(stored_within_days) * 86400),
            )
        if since:
            clauses.append({"DBName": "DWSTOREDATETIME", "Value": [since, None]})
        for name, value in (conditions or {}).items():
            if not _DB_NAME_RE.match(str(name)):
                raise _ToolInputError(f"Invalid field name in `conditions`: {name!r}")
            clauses.append({"DBName": name, "Value": [str(value)]})
        dialog = (
            _check_id(dialog_id, "dialog_id")
            if dialog_id
            else _search_dialog(cfg, cabinet)
        )
        body = {
            "Condition": clauses,
            "Operation": "And",
            "SortOrder": [{"Field": "DWSTOREDATETIME", "Direction": "Asc"}],
        }
        page = _json(
            _api(
                cfg,
                "POST",
                f"/FileCabinets/{cabinet}/Query/DialogExpression"
                f"?dialogId={dialog}&count={min(_PAGE_SIZE, limit)}",
                json=body,
            )
        )
        documents: list[dict] = []
        truncated = False
        while True:
            for item in page.get("Items") or []:
                if "Id" not in item:
                    continue
                if len(documents) >= limit:
                    truncated = True
                    break
                documents.append({"id": str(item["Id"]), "fields": _fields_of(item)})
            nxt = next(
                (
                    lk.get("href")
                    for lk in page.get("Links") or []
                    if lk.get("rel") == "next"
                ),
                None,
            )
            if truncated or not nxt:
                break
            if len(documents) >= limit:
                truncated = True
                break
            page = _json(_api(cfg, "GET", urljoin(cfg["url"] + "/", nxt)))
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    return {
        "status": "success",
        "count": len(documents),
        "truncated": truncated,
        "documents": documents,
    }


def _save_for_agent(name: str, data: bytes) -> str | None:
    """Also save under the agent's uploads folder when an agent calls."""
    from apowerb.core.invocation_context import get_root_agent_id

    agent_id = get_root_agent_id("")
    if not agent_id:
        return None
    from apowerb.configs.paths import uploads_dir

    folder = uploads_dir() / f"agent{agent_id}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return str(path.resolve())


def tool_docuware_download_document(
    file_cabinet_id: str, document_id: str, as_pdf: bool = True
) -> dict:
    """Download one DocuWare document as a file.

    In a workflow, a ``document`` node reads the result's ``ref``
    (``files: "{{node.ref}}"``). Called by an agent, the file is also saved
    in the agent's files (``path``).

    Args:
        file_cabinet_id (str): The file cabinet holding the document.
        document_id (str): The document id (from a search).
        as_pdf (bool): If the original is not a PDF (scanned image...), ask
            DocuWare for a PDF conversion. Default: True.

    Returns:
        dict: ``status`` "success" with ``ref``, ``name``, ``size``,
        ``content_type``, ``sha256`` (and ``path`` for an agent), or
        ``status`` "error" with ``error_message``.
    """
    try:
        cfg = _settings()
        cabinet = _check_id(file_cabinet_id, "file_cabinet_id")
        doc = _check_id(document_id, "document_id")
        owner = _owner()
        if not owner:
            raise _ToolInputError(
                "No owner identity for this call; cannot store the file."
            )
        url = f"/FileCabinets/{cabinet}/Documents/{doc}/FileDownload"
        params = {"targetFileType": "Auto", "keepAnnotations": "false"}
        data = _api(cfg, "GET", url, params=params, headers={"Accept": "*/*"}).content
        if as_pdf and not data.startswith(b"%PDF"):
            params = {**params, "targetFileType": "PDF"}
            data = _api(
                cfg, "GET", url, params=params, headers={"Accept": "*/*"}
            ).content
        kind = next((m for m in _MAGIC if data.startswith(m[0])), None)
        if kind is None:
            raise _SourceError(
                "DocuWare returned a file that is not a PDF, PNG or JPEG."
            )
        _, content_type, ext = kind
        from apowerb.core import workflow_attachments

        stored = workflow_attachments.store(
            owner, f"docuware-{doc}{ext}", content_type, data
        )
        result = {
            "status": "success",
            "ref": stored["ref"],
            "name": stored["name"],
            "size": stored["size"],
            "content_type": content_type,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        path = _save_for_agent(stored["name"], data)
        if path:
            result["path"] = path
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    return result
