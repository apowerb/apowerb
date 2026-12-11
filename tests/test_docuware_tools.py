"""Tests for the DocuWare tools.

Request shapes are pinned against the DocuWare Platform REST API and its
official Postman collection: identity discovery, ``password`` then
``dwtoken`` grants, 28-day login token, dialog query, file download.
httpx is mocked throughout — no network, no real archive.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from apowerb.tools_store.portfolio import docuware


@pytest.fixture(autouse=True)
def _tool_config_keys():
    """Mark the declared settings as set by the active tool_config, as
    ``tool_env`` does around a real call; ``monkeypatch.setenv`` then plays
    the tool_config's values."""
    from apowerb.tools_store.tool_env import _config_keys

    token = _config_keys.set(frozenset(docuware.TOOL_SETTINGS))
    yield
    _config_keys.reset(token)


PLATFORM = "https://acme.docuware.cloud/DocuWare/Platform"
IDENTITY = "https://login-emea.docuware.cloud/abc"
TOKEN_URL = f"{IDENTITY}/connect/token"
FC = "11111111-2222-3333-4444-555555555555"
DIALOG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _resp(payload=None, status_code=200, text="", content=b""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload if payload is not None else {}
    resp.text = text
    resp.content = content
    return resp


class FakeDocuWare:
    """Routes httpx.request calls; records them."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.login_tokens = 0
        self.dwtoken_status = [200]
        self.pages: list[dict] = []
        self.download = [b"%PDF-1.7 doc"]

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if url.endswith("/Home/IdentityServiceInfo"):
            return _resp({"IdentityServiceUrl": IDENTITY})
        if url.endswith("/.well-known/openid-configuration"):
            return _resp({"token_endpoint": TOKEN_URL})
        if url == TOKEN_URL:
            grant = kw["data"]["grant_type"]
            if grant == "password":
                return _resp({"access_token": "session", "expires_in": 3600})
            status = (
                self.dwtoken_status.pop(0)
                if len(self.dwtoken_status) > 1
                else self.dwtoken_status[0]
            )
            if status != 200:
                return _resp({"error": "invalid_grant"}, status)
            return _resp(
                {"access_token": f"access-{kw['data']['token']}", "expires_in": 3600}
            )
        if url.endswith("/Organization/LoginToken"):
            self.login_tokens += 1
            return _resp(text=f'"login{self.login_tokens}"')
        if url.endswith(f"/FileCabinets/{FC}/Dialogs"):
            return _resp(
                {"Dialog": [{"Id": DIALOG, "DisplayName": "Search", "Type": "Search"}]}
            )
        if url.endswith("/FileCabinets"):
            return _resp(
                {
                    "FileCabinet": [
                        {"Id": FC, "Name": "Invoices"},
                        {"Id": "b_1111-2222", "Name": "Inbox", "IsBasket": True},
                    ]
                }
            )
        if url.endswith(f"/FileCabinets/{FC}"):
            return _resp(
                {
                    "Fields": [
                        {
                            "DBFieldName": "DOC_TYPE",
                            "DisplayName": "Type",
                            "DWFieldType": "Text",
                        }
                    ]
                }
            )
        if "/Query/DialogExpression" in url or "/Query/" in url:
            return _resp(self.pages.pop(0))
        if url.endswith("/FileDownload"):
            return _resp(content=self.download.pop(0))
        raise AssertionError(f"unexpected {method} {url}")

    def by_url(self, suffix):
        return [c for c in self.calls if c[1].endswith(suffix) or suffix in c[1]]


@pytest.fixture
def dw(monkeypatch):
    monkeypatch.setenv("DOCUWARE_URL", PLATFORM + "/")
    monkeypatch.setenv("DOCUWARE_USERNAME", "robot")
    monkeypatch.setenv("DOCUWARE_PASSWORD", "pw")
    monkeypatch.delenv("DOCUWARE_LOGIN_TOKEN", raising=False)
    monkeypatch.delenv("DOCUWARE_ORGANIZATION", raising=False)
    monkeypatch.setattr(docuware, "_safe_url", lambda url: url)
    monkeypatch.setattr(docuware, "_owner", lambda: "owner@example.com")
    docuware._TOKENS.clear()
    fake = FakeDocuWare()
    with patch("httpx.request", side_effect=fake):
        yield fake
    docuware._TOKENS.clear()


class TestAuth:
    def test_login_token_then_dwtoken(self, dw):
        out = docuware.tool_docuware_list_file_cabinets()
        assert out["status"] == "success"
        grants = [c[2]["data"]["grant_type"] for c in dw.calls if c[1] == TOKEN_URL]
        assert grants == ["password", "dwtoken"]
        lt = dw.by_url("/Organization/LoginToken")[0][2]
        assert lt["json"] == {
            "TargetProducts": ["PlatformService"],
            "Usage": "Multi",
            "Lifetime": "28.00:00:00",
        }
        assert lt["headers"]["Authorization"] == "Bearer session"
        api = dw.by_url("/FileCabinets")[0][2]["headers"]
        assert api["Authorization"] == "Bearer access-login1"
        assert api["User-Agent"]

    def test_tokens_cached_between_calls(self, dw):
        docuware.tool_docuware_list_file_cabinets()
        docuware.tool_docuware_list_file_cabinets()
        assert dw.login_tokens == 1
        assert len([c for c in dw.calls if c[1] == TOKEN_URL]) == 2

    def test_login_token_renewed_three_days_before_expiry(self, dw, monkeypatch):
        t = [1_000_000.0]
        monkeypatch.setattr(docuware, "_now", lambda: t[0])
        docuware.tool_docuware_list_file_cabinets()
        t[0] += 24 * 86400  # 24 days later: 4 days left, kept
        docuware.tool_docuware_list_file_cabinets()
        assert dw.login_tokens == 1
        t[0] += 2 * 86400  # 26 days: 2 days left, renewed
        docuware.tool_docuware_list_file_cabinets()
        assert dw.login_tokens == 2

    def test_refused_login_token_recreated_once(self, dw):
        dw.dwtoken_status = [400, 200]
        out = docuware.tool_docuware_list_file_cabinets()
        assert out["status"] == "success"
        assert dw.login_tokens == 2

    def test_given_login_token_without_password(self, dw, monkeypatch):
        monkeypatch.delenv("DOCUWARE_PASSWORD")
        monkeypatch.setenv("DOCUWARE_LOGIN_TOKEN", "given")
        out = docuware.tool_docuware_list_file_cabinets()
        assert out["status"] == "success"
        assert dw.login_tokens == 0
        assert (
            dw.by_url("/FileCabinets")[0][2]["headers"]["Authorization"]
            == "Bearer access-given"
        )

    def test_cache_separated_by_owner(self, dw, monkeypatch):
        docuware.tool_docuware_list_file_cabinets()
        monkeypatch.setattr(docuware, "_owner", lambda: "other@example.com")
        docuware.tool_docuware_list_file_cabinets()
        assert dw.login_tokens == 2

    def test_no_secret_in_results(self, dw):
        dw.dwtoken_status = [401]
        out = docuware.tool_docuware_list_file_cabinets()
        assert out["status"] == "error"
        for secret in ("pw", "login1", "session", "access-"):
            assert secret not in out["error_message"]

    def test_missing_settings(self, monkeypatch):
        monkeypatch.delenv("DOCUWARE_URL", raising=False)
        with patch("httpx.request") as req:
            out = docuware.tool_docuware_list_file_cabinets()
        assert out["status"] == "error" and "DOCUWARE_URL" in out["error_message"]
        req.assert_not_called()


class TestSsrf:
    @pytest.mark.parametrize(
        "url",
        [
            "http://acme.docuware.cloud",
            "https://127.0.0.1/DocuWare/Platform",
            "https://10.0.0.5",
        ],
    )
    def test_refused(self, monkeypatch, url):
        monkeypatch.setenv("DOCUWARE_URL", url)
        monkeypatch.setenv("DOCUWARE_LOGIN_TOKEN", "x")
        with patch("httpx.request") as req:
            out = docuware.tool_docuware_list_file_cabinets()
        assert out["status"] == "error"
        req.assert_not_called()

    def test_next_link_to_other_host_refused(self, dw):
        dw.pages = [
            {
                "Items": [{"Id": 1}],
                "Links": [{"rel": "next", "href": "https://evil.example/x"}],
            }
        ]
        out = docuware.tool_docuware_search_documents(FC, dialog_id=DIALOG)
        assert out["status"] == "error"


class TestCabinets:
    def test_lists_cabinets_and_baskets(self, dw):
        out = docuware.tool_docuware_list_file_cabinets()
        assert out["file_cabinets"] == [
            {
                "id": FC,
                "name": "Invoices",
                "dialogs": [{"id": DIALOG, "name": "Search", "type": "Search"}],
                "fields": [{"db_name": "DOC_TYPE", "label": "Type", "type": "Text"}],
            }
        ]
        assert out["baskets"] == [{"id": "b_1111-2222", "name": "Inbox"}]


class TestSearch:
    def test_query_shape_and_paging(self, dw):
        dw.pages = [
            {
                "Items": [
                    {"Id": 7, "Fields": [{"FieldName": "DOC_TYPE", "Item": "Invoice"}]}
                ],
                "Links": [
                    {
                        "rel": "next",
                        "href": f"/DocuWare/Platform/FileCabinets/{FC}/Query/Results?page=2",
                    }
                ],
            },
            {"Items": [{"Id": 8, "Fields": []}], "Links": []},
        ]
        out = docuware.tool_docuware_search_documents(
            FC, conditions={"DOC_TYPE": "Invoice"}, stored_after="2026-12-01T00:00:00"
        )
        q = dw.by_url("/Query/DialogExpression")[0]
        assert q[0] == "POST"
        assert f"dialogId={DIALOG}" in q[1]
        assert q[2]["json"] == {
            "Condition": [
                {"DBName": "DWSTOREDATETIME", "Value": ["2026-12-01T00:00:00", None]},
                {"DBName": "DOC_TYPE", "Value": ["Invoice"]},
            ],
            "Operation": "And",
            "SortOrder": [{"Field": "DWSTOREDATETIME", "Direction": "Asc"}],
        }
        assert (
            dw.calls[-1][1]
            == f"https://acme.docuware.cloud/DocuWare/Platform/FileCabinets/{FC}/Query/Results?page=2"
        )
        assert out == {
            "status": "success",
            "count": 2,
            "truncated": False,
            "documents": [
                {"id": "7", "fields": {"DOC_TYPE": "Invoice"}},
                {"id": "8", "fields": {}},
            ],
        }

    def test_max_results_truncates(self, dw):
        dw.pages = [
            {
                "Items": [{"Id": i} for i in range(5)],
                "Links": [{"rel": "next", "href": "/x"}],
            }
        ]
        out = docuware.tool_docuware_search_documents(
            FC, dialog_id=DIALOG, max_results=3
        )
        assert out["count"] == 3 and out["truncated"] is True

    def test_bad_field_name(self, dw):
        out = docuware.tool_docuware_search_documents(
            FC, conditions={"A B": "x"}, dialog_id=DIALOG
        )
        assert out["status"] == "error"

    def test_bad_cabinet_id(self, dw):
        out = docuware.tool_docuware_search_documents("../Organization")
        assert out["status"] == "error"


class TestDownload:
    def _store(self):
        return patch(
            "apowerb.core.workflow_attachments.store",
            side_effect=lambda owner, name, ct, data: {
                "name": name,
                "size": len(data),
                "content_type": ct,
                "ref": "att_" + "0" * 32,
            },
        )

    def test_pdf_original(self, dw):
        with self._store() as store:
            out = docuware.tool_docuware_download_document(FC, "42")
        call = dw.by_url("/Documents/42/FileDownload")[0][2]
        assert call["params"] == {"targetFileType": "Auto", "keepAnnotations": "false"}
        assert store.call_args.args[0] == "owner@example.com"
        assert out["status"] == "success" and out["ref"].startswith("att_")
        assert out["content_type"] == "application/pdf"
        assert "path" not in out

    def test_non_pdf_converted(self, dw):
        dw.download = [b"II*\x00tiff", b"%PDF-1.4 converted"]
        with self._store():
            out = docuware.tool_docuware_download_document(FC, "42")
        calls = dw.by_url("/Documents/42/FileDownload")
        assert [c[2]["params"]["targetFileType"] for c in calls] == ["Auto", "PDF"]
        assert out["status"] == "success"

    def test_unknown_type_refused(self, dw):
        dw.download = [b"II*\x00tiff"]
        with self._store():
            out = docuware.tool_docuware_download_document(FC, "42", as_pdf=False)
        assert out["status"] == "error"


def test_settings_declared_not_read_from_worker_env(monkeypatch):
    """Declared for the UI; without a tool_config the worker env is ignored."""
    from apowerb.tools_store.tool_env import _config_keys, tool_env

    keys = list(docuware.TOOL_SETTINGS)
    assert keys and all(k.isupper() for k in keys)
    token = _config_keys.set(frozenset())
    try:
        for key in keys:
            monkeypatch.setenv(key, "from-worker")
        assert all(docuware.config_env(k) is None for k in keys)
        with tool_env({keys[0]: "from-config"}, keys):
            assert docuware.config_env(keys[0]) == "from-config"
    finally:
        _config_keys.reset(token)


class TestCacheKey:
    CFG = {
        "url": PLATFORM,
        "username": "robot",
        "password": "pw-one",
        "login": "",
        "organization": "",
    }

    def test_distinct_passwords_get_distinct_entries(self, monkeypatch):
        monkeypatch.setattr(docuware, "_owner", lambda: "owner@example.com")
        first = docuware._cache_key(self.CFG)
        second = docuware._cache_key({**self.CFG, "password": "pw-two"})
        assert first != second
        assert first == docuware._cache_key(dict(self.CFG))

    def test_distinct_owners_get_distinct_entries(self, monkeypatch):
        monkeypatch.setattr(docuware, "_owner", lambda: "a@example.com")
        first = docuware._cache_key(self.CFG)
        monkeypatch.setattr(docuware, "_owner", lambda: "b@example.com")
        assert docuware._cache_key(self.CFG) != first

    def test_key_does_not_hash_secrets(self):
        import inspect

        assert "hashlib" not in inspect.getsource(docuware._cache_key)
