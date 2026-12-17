"""Tests for the Trello tools.

Request shapes are pinned against the Trello REST API (api.trello.com/1):
key and token travel in the ``Authorization: OAuth ...`` header, never in the
URL, so neither appears in httpx logs nor in error messages.
httpx is mocked throughout — no network, no real board.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from apowerb.tools_store.portfolio import trello


@pytest.fixture(autouse=True)
def _tool_config_keys():
    """Mark the declared settings as set by the active tool_config, as
    ``tool_env`` does around a real call; ``monkeypatch.setenv`` then plays
    the tool_config's values."""
    from apowerb.tools_store.tool_env import _config_keys

    token = _config_keys.set(frozenset(trello.TOOL_SETTINGS))
    yield
    _config_keys.reset(token)


KEY = "k" * 32
TOKEN = "t" * 64


def _resp(payload=None, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.is_error = status_code >= 400
    resp.json.return_value = payload if payload is not None else {}
    resp.text = ""
    return resp


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("TRELLO_API_KEY", KEY)
    monkeypatch.setenv("TRELLO_API_TOKEN", TOKEN)


def _call(mock: MagicMock) -> tuple[str, str, dict]:
    args, kwargs = mock.call_args
    return args[0], args[1], kwargs


class TestConfig:
    def test_missing_credentials_no_network(self, monkeypatch):
        monkeypatch.delenv("TRELLO_API_KEY", raising=False)
        monkeypatch.delenv("TRELLO_API_TOKEN", raising=False)
        with patch("httpx.request") as req:
            out = trello.tool_trello_list_lists("board1")
        assert out["status"] == "error"
        assert "TRELLO_API_KEY" in out["error_message"]
        req.assert_not_called()

    def test_auth_in_header_not_in_url(self, creds):
        with patch("httpx.request", return_value=_resp([])) as req:
            trello.tool_trello_list_lists("board1")
        method, url, kwargs = _call(req)
        assert method == "GET"
        assert url == "https://api.trello.com/1/boards/board1/lists"
        auth = kwargs["headers"]["Authorization"]
        assert auth == f'OAuth oauth_consumer_key="{KEY}", oauth_token="{TOKEN}"'
        assert KEY not in url and TOKEN not in url
        assert "key" not in (kwargs.get("params") or {})
        assert "token" not in (kwargs.get("params") or {})

    def test_error_never_leaks_credentials(self, creds):
        boom = httpx.ConnectError(f"failed https://x/?key={KEY}&token={TOKEN}")
        with patch("httpx.request", side_effect=boom):
            out = trello.tool_trello_list_cards(board_id="board1")
        assert out["status"] == "error"
        assert KEY not in str(out) and TOKEN not in str(out)

    def test_http_error_status(self, creds):
        with patch("httpx.request", return_value=_resp({}, 401)):
            out = trello.tool_trello_list_lists("board1")
        assert out == {
            "status": "error",
            "http_status": 401,
            "error_message": "Trello error (HTTP 401): check TRELLO_API_KEY and TRELLO_API_TOKEN.",
        }

    def test_rejects_bad_id(self, creds):
        with patch("httpx.request") as req:
            out = trello.tool_trello_list_lists("../members/me")
        assert out["status"] == "error"
        req.assert_not_called()


class TestRead:
    def test_list_lists_open_by_default(self, creds):
        payload = [{"id": "l1", "name": "A faire", "closed": False, "pos": 1}]
        with patch("httpx.request", return_value=_resp(payload)) as req:
            out = trello.tool_trello_list_lists("board1")
        assert _call(req)[2]["params"] == {"filter": "open"}
        assert out == {
            "status": "success",
            "count": 1,
            "lists": [{"id": "l1", "name": "A faire", "closed": False}],
        }

    def test_list_lists_include_closed(self, creds):
        with patch("httpx.request", return_value=_resp([])) as req:
            trello.tool_trello_list_lists("board1", include_closed=True)
        assert _call(req)[2]["params"] == {"filter": "all"}

    def test_list_cards_of_board(self, creds):
        payload = [
            {
                "id": "c1",
                "name": "Order 42",
                "desc": "details",
                "idList": "l1",
                "closed": False,
                "due": None,
                "dateLastActivity": "2026-12-01T10:00:00.000Z",
                "shortUrl": "https://trello.com/c/abc",
                "labels": [{"name": "urgent", "color": "red"}],
            }
        ]
        with patch("httpx.request", return_value=_resp(payload)) as req:
            out = trello.tool_trello_list_cards(board_id="board1")
        _, url, kwargs = _call(req)
        assert url == "https://api.trello.com/1/boards/board1/cards"
        assert kwargs["params"] == {"filter": "open"}
        assert out["count"] == 1
        assert out["cards"][0] == {
            "id": "c1",
            "name": "Order 42",
            "description": "details",
            "list_id": "l1",
            "closed": False,
            "due": None,
            "last_activity": "2026-12-01T10:00:00.000Z",
            "url": "https://trello.com/c/abc",
            "labels": ["urgent"],
        }

    def test_list_cards_of_list(self, creds):
        with patch("httpx.request", return_value=_resp([])) as req:
            trello.tool_trello_list_cards(list_id="l1")
        assert _call(req)[1] == "https://api.trello.com/1/lists/l1/cards"

    def test_list_cards_needs_exactly_one_scope(self, creds):
        with patch("httpx.request") as req:
            assert trello.tool_trello_list_cards()["status"] == "error"
            out = trello.tool_trello_list_cards(board_id="b", list_id="l")
        assert out["status"] == "error"
        req.assert_not_called()

    def test_card_moves(self, creds):
        payload = [
            {
                "date": "2026-12-02T08:00:00.000Z",
                "data": {
                    "card": {"id": "c1", "name": "Order 42"},
                    "listBefore": {"id": "l1", "name": "To do"},
                    "listAfter": {"id": "l2", "name": "Done"},
                },
                "memberCreator": {"fullName": "Alex"},
            },
            # a card update that is not a list move is skipped
            {"date": "2026-12-02T09:00:00.000Z", "data": {"card": {"id": "c2"}}},
        ]
        with patch("httpx.request", return_value=_resp(payload)) as req:
            out = trello.tool_trello_card_moves("board1", since="2026-12-01T00:00:00Z")
        _, url, kwargs = _call(req)
        assert url == "https://api.trello.com/1/boards/board1/actions"
        assert kwargs["params"] == {
            "filter": "updateCard:idList",
            "since": "2026-12-01T00:00:00Z",
            "limit": 1000,
        }
        assert out == {
            "status": "success",
            "count": 1,
            "moves": [
                {
                    "card_id": "c1",
                    "card_name": "Order 42",
                    "from_list": "To do",
                    "to_list": "Done",
                    "from_list_id": "l1",
                    "to_list_id": "l2",
                    "date": "2026-12-02T08:00:00.000Z",
                    "by": "Alex",
                }
            ],
        }

    def test_card_moves_limit_bounded(self, creds):
        with patch("httpx.request", return_value=_resp([])) as req:
            trello.tool_trello_card_moves("board1", limit=5000)
        assert _call(req)[2]["params"]["limit"] == 1000


class TestWrite:
    def test_create_card(self, creds):
        with patch(
            "httpx.request", return_value=_resp({"id": "c9", "shortUrl": "u"})
        ) as req:
            out = trello.tool_trello_create_card("l1", "Order 43", description="d")
        method, url, kwargs = _call(req)
        assert (method, url) == ("POST", "https://api.trello.com/1/cards")
        assert kwargs["data"] == {
            "idList": "l1",
            "name": "Order 43",
            "desc": "d",
            "pos": "top",
        }
        assert out == {"status": "success", "card_id": "c9", "url": "u"}

    def test_create_card_with_due_and_bottom(self, creds):
        with patch("httpx.request", return_value=_resp({"id": "c9"})) as req:
            trello.tool_trello_create_card(
                "l1", "x", position="bottom", due="2026-12-24T12:00:00Z"
            )
        data = _call(req)[2]["data"]
        assert data["pos"] == "bottom" and data["due"] == "2026-12-24T12:00:00Z"

    def test_create_card_requires_name(self, creds):
        with patch("httpx.request") as req:
            out = trello.tool_trello_create_card("l1", "  ")
        assert out["status"] == "error"
        req.assert_not_called()

    def test_create_card_rejects_bad_position(self, creds):
        with patch("httpx.request") as req:
            out = trello.tool_trello_create_card("l1", "x", position="middle")
        assert out["status"] == "error"
        req.assert_not_called()

    def test_move_card(self, creds):
        with patch(
            "httpx.request", return_value=_resp({"id": "c1", "idList": "l2"})
        ) as req:
            out = trello.tool_trello_move_card("c1", "l2")
        method, url, kwargs = _call(req)
        assert (method, url) == ("PUT", "https://api.trello.com/1/cards/c1")
        assert kwargs["data"] == {"idList": "l2"}
        assert out == {"status": "success", "card_id": "c1", "list_id": "l2"}

    def test_archive_card(self, creds):
        with patch(
            "httpx.request", return_value=_resp({"id": "c1", "closed": True})
        ) as req:
            out = trello.tool_trello_archive_card("c1")
        method, url, kwargs = _call(req)
        assert (method, url) == ("PUT", "https://api.trello.com/1/cards/c1")
        assert kwargs["data"] == {"closed": "true"}
        assert out == {"status": "success", "card_id": "c1", "closed": True}


def test_settings_declared_not_read_from_worker_env(monkeypatch):
    """Declared for the UI; without a tool_config the worker env is ignored."""
    from apowerb.tools_store.tool_env import _config_keys, tool_env

    keys = list(trello.TOOL_SETTINGS)
    assert keys and all(k.isupper() for k in keys)
    token = _config_keys.set(frozenset())
    try:
        for key in keys:
            monkeypatch.setenv(key, "from-worker")
        assert all(trello.config_env(k) is None for k in keys)
        with tool_env({keys[0]: "from-config"}, keys):
            assert trello.config_env(keys[0]) == "from-config"
    finally:
        _config_keys.reset(token)
