"""Trello tools — read boards, lists, cards and list moves; create, move, archive cards.

Lets an agent or a workflow use Trello boards as a work queue: list the lists
and cards of a board, follow which cards changed list since a date (to react
to a card dragged to "Done", for instance), and create, move or archive cards.

API contract
------------
Trello REST API (``https://api.trello.com/1``), consulted 2026-12-11:

* Auth: an API key and a user token. They are sent in the
  ``Authorization: OAuth oauth_consumer_key="<key>", oauth_token="<token>"``
  header rather than the ``key``/``token`` query parameters, so they never
  appear in a URL (httpx request logs, error messages).
* ``GET /boards/{id}/lists?filter=open|all`` and ``GET /boards/{id}/cards``,
  ``GET /lists/{id}/cards`` (``filter=open|all``).
* ``GET /boards/{id}/actions?filter=updateCard:idList&since=…&limit=…``: list
  moves, each with ``data.card``, ``data.listBefore``, ``data.listAfter``
  (``limit`` ≤ 1000).
* ``POST /cards`` (``idList``, ``name``, ``desc``, ``pos``, ``due``),
  ``PUT /cards/{id}`` (``idList`` to move, ``closed=true`` to archive).
* Rate limit: 300 requests per 10 s per key, 100 per 10 s per token.

``TRELLO_API_KEY`` and ``TRELLO_API_TOKEN`` are declared in ``TOOL_SETTINGS``
(surfaced as UI settings) and read per call from the tool_config.
"""

from __future__ import annotations

import re
from logging import getLogger
from typing import Any

from apowerb.tools_store.tool_env import config_env

logger = getLogger(__name__)

# Settings the ToolsStore surfaces in the UI; read per call with config_env,
# so only the tool_config's values count, never the worker's environment.
TOOL_SETTINGS: dict[str, str | None] = {
    "TRELLO_API_KEY": None,
    "TRELLO_API_TOKEN": None,
}

_BASE_URL = "https://api.trello.com/1"
_HTTP_TIMEOUT_S = 30
_ACTIONS_LIMIT_MAX = 1000  # Trello's documented maximum for /actions.
_POSITIONS = ("top", "bottom")
# Trello ids are 24 hex characters, short links 8; only the charset is enforced
# here, so a value can never change the request path.
_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")


class _ToolInputError(ValueError):
    """Invalid argument: reported to the caller, nothing sent."""


def _auth_header() -> str:
    key = config_env("TRELLO_API_KEY") or ""
    token = config_env("TRELLO_API_TOKEN") or ""
    if not key or not token:
        raise EnvironmentError("TRELLO_API_KEY and TRELLO_API_TOKEN must be set")
    return f'OAuth oauth_consumer_key="{key}", oauth_token="{token}"'


def _trello_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value.strip()):
        raise _ToolInputError(f"`{name}` is not a valid Trello id: {value!r}")
    return value.strip()


def _request(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    data: dict | None = None,
) -> Any:
    """Call the Trello API and return the parsed JSON.

    Raises EnvironmentError (missing credentials), _HttpStatus (error status)
    or httpx transport errors.
    """
    import httpx

    resp = httpx.request(
        method,
        f"{_BASE_URL}{path}",
        headers={"Authorization": _auth_header(), "Accept": "application/json"},
        params=params,
        data=data,
        timeout=_HTTP_TIMEOUT_S,
    )
    if resp.is_error:
        raise _HttpStatus(resp.status_code)
    return resp.json()


class _HttpStatus(Exception):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


def _error_result(exc: Exception) -> dict:
    """Map an exception to the tool's error dict.

    Transport errors are reported by type only: their text may quote a URL,
    and nothing that could carry a credential leaves this module.
    """
    if isinstance(exc, (EnvironmentError, _ToolInputError)):
        return {"status": "error", "error_message": str(exc)}
    if isinstance(exc, _HttpStatus):
        code = exc.code
        if code in (401, 403):
            hint = ": check TRELLO_API_KEY and TRELLO_API_TOKEN."
        elif code == 404:
            hint = ": not found, or not visible to this token."
        elif code == 429:
            hint = ": rate limited, retry later."
        else:
            hint = "."
        logger.warning("[TRELLO] HTTP %s", code)
        return {
            "status": "error",
            "http_status": code,
            "error_message": f"Trello error (HTTP {code}){hint}",
        }
    logger.warning("[TRELLO] request failed: %s", type(exc).__name__)
    return {
        "status": "error",
        "error_message": f"Request to Trello failed ({type(exc).__name__}).",
    }


def _card(card: dict) -> dict:
    return {
        "id": card.get("id"),
        "name": card.get("name"),
        "description": card.get("desc", ""),
        "list_id": card.get("idList"),
        "closed": bool(card.get("closed")),
        "due": card.get("due"),
        "last_activity": card.get("dateLastActivity"),
        "url": card.get("shortUrl") or card.get("url"),
        "labels": [
            lb.get("name") or lb.get("color") for lb in card.get("labels") or []
        ],
    }


def tool_trello_list_lists(board_id: str, include_closed: bool = False) -> dict:
    """List the lists (columns) of a Trello board.

    Args:
        board_id (str): The board id (24 hex characters) or short link.
        include_closed (bool): Also return archived lists. Default: False.

    Returns:
        dict: ``status`` "success" with ``count`` and ``lists`` (``id``,
        ``name``, ``closed``), or ``status`` "error" with ``error_message``.
    """
    try:
        board = _trello_id(board_id, "board_id")
        data = _request(
            "GET",
            f"/boards/{board}/lists",
            params={"filter": "all" if include_closed else "open"},
        )
    except Exception as exc:  # noqa: BLE001 — mapped to a structured error dict
        return _error_result(exc)
    lists = [
        {
            "id": lst.get("id"),
            "name": lst.get("name"),
            "closed": bool(lst.get("closed")),
        }
        for lst in data or []
    ]
    return {"status": "success", "count": len(lists), "lists": lists}


def tool_trello_list_cards(
    board_id: str | None = None,
    list_id: str | None = None,
    include_closed: bool = False,
) -> dict:
    """List the cards of a Trello board or of one list.

    Args:
        board_id (str): The board whose cards to list. Give this OR list_id.
        list_id (str): The list whose cards to list. Give this OR board_id.
        include_closed (bool): Also return archived cards. Default: False.

    Returns:
        dict: ``status`` "success" with ``count`` and ``cards`` (``id``,
        ``name``, ``description``, ``list_id``, ``closed``, ``due``,
        ``last_activity``, ``url``, ``labels``), or ``status`` "error".
    """
    try:
        if bool(board_id) == bool(list_id):
            raise _ToolInputError("Give exactly one of `board_id` or `list_id`.")
        if board_id:
            path = f"/boards/{_trello_id(board_id, 'board_id')}/cards"
        else:
            path = f"/lists/{_trello_id(list_id, 'list_id')}/cards"
        data = _request(
            "GET", path, params={"filter": "all" if include_closed else "open"}
        )
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    cards = [_card(c) for c in data or []]
    return {"status": "success", "count": len(cards), "cards": cards}


def tool_trello_card_moves(
    board_id: str, since: str | None = None, limit: int = 1000
) -> dict:
    """Cards of a board that changed list, newest first.

    Args:
        board_id (str): The board to read the history of.
        since (str): ISO 8601 date-time; only moves after it. Optional.
        limit (int): Maximum moves to return (1–1000). Default: 1000.

    Returns:
        dict: ``status`` "success" with ``count`` and ``moves`` (``card_id``,
        ``card_name``, ``from_list``, ``to_list``, ``from_list_id``,
        ``to_list_id``, ``date``, ``by``), or ``status`` "error".
    """
    try:
        board = _trello_id(board_id, "board_id")
        params: dict[str, Any] = {"filter": "updateCard:idList"}
        if since:
            params["since"] = since
        params["limit"] = max(1, min(int(limit), _ACTIONS_LIMIT_MAX))
        data = _request("GET", f"/boards/{board}/actions", params=params)
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    moves = []
    for action in data or []:
        d = action.get("data") or {}
        before, after, card = (
            d.get("listBefore"),
            d.get("listAfter"),
            d.get("card") or {},
        )
        if not before or not after:
            continue
        moves.append(
            {
                "card_id": card.get("id"),
                "card_name": card.get("name", ""),
                "from_list": before.get("name"),
                "to_list": after.get("name"),
                "from_list_id": before.get("id"),
                "to_list_id": after.get("id"),
                "date": action.get("date"),
                "by": (action.get("memberCreator") or {}).get("fullName"),
            }
        )
    return {"status": "success", "count": len(moves), "moves": moves}


def tool_trello_create_card(
    list_id: str,
    name: str,
    description: str = "",
    position: str = "top",
    due: str | None = None,
) -> dict:
    """Create a card in a Trello list.

    Args:
        list_id (str): The list to add the card to.
        name (str): The card title.
        description (str): The card description (Markdown). Optional.
        position (str): "top" or "bottom" of the list. Default: "top".
        due (str): Due date, ISO 8601. Optional.

    Returns:
        dict: ``status`` "success" with ``card_id`` and ``url``, or
        ``status`` "error" with ``error_message``.
    """
    try:
        lst = _trello_id(list_id, "list_id")
        if not isinstance(name, str) or not name.strip():
            raise _ToolInputError("`name` is required.")
        if position not in _POSITIONS:
            raise _ToolInputError("`position` must be 'top' or 'bottom'.")
        data = {
            "idList": lst,
            "name": name.strip(),
            "desc": description or "",
            "pos": position,
        }
        if due:
            data["due"] = due
        card = _request("POST", "/cards", data=data)
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    return {"status": "success", "card_id": card.get("id"), "url": card.get("shortUrl")}


def tool_trello_move_card(card_id: str, list_id: str) -> dict:
    """Move a Trello card to another list (of the same or another board).

    Args:
        card_id (str): The card to move.
        list_id (str): The destination list.

    Returns:
        dict: ``status`` "success" with ``card_id`` and ``list_id``, or
        ``status`` "error" with ``error_message``.
    """
    try:
        card = _trello_id(card_id, "card_id")
        lst = _trello_id(list_id, "list_id")
        data = _request("PUT", f"/cards/{card}", data={"idList": lst})
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    return {
        "status": "success",
        "card_id": data.get("id"),
        "list_id": data.get("idList"),
    }


def tool_trello_archive_card(card_id: str) -> dict:
    """Archive (close) a Trello card. It can be restored from the board's archive.

    Args:
        card_id (str): The card to archive.

    Returns:
        dict: ``status`` "success" with ``card_id`` and ``closed``, or
        ``status`` "error" with ``error_message``.
    """
    try:
        card = _trello_id(card_id, "card_id")
        data = _request("PUT", f"/cards/{card}", data={"closed": "true"})
    except Exception as exc:  # noqa: BLE001
        return _error_result(exc)
    return {
        "status": "success",
        "card_id": data.get("id"),
        "closed": bool(data.get("closed")),
    }
