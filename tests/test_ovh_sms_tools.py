"""Tests for the OVH SMS tools.

Request shapes and the signature are pinned against the OVHcloud API
(``eu.api.ovh.com/1.0``): ``X-Ovh-Signature = "$1$" + sha1(AS+CK+METHOD+URL+BODY+TS)``.
httpx is mocked throughout — no network, no SMS sent.
"""

from __future__ import annotations

import hashlib
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from apowerb.tools_store.portfolio import ovh_sms


@pytest.fixture(autouse=True)
def _tool_config_keys():
    """Mark the declared settings as set by the active tool_config, as
    ``tool_env`` does around a real call; ``monkeypatch.setenv`` then plays
    the tool_config's values."""
    from apowerb.tools_store.tool_env import _config_keys

    token = _config_keys.set(frozenset(ovh_sms.TOOL_SETTINGS))
    yield
    _config_keys.reset(token)


URL_JOBS = "https://eu.api.ovh.com/1.0/sms/sms-ab12345-1/jobs"


def _resp(payload=None, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.is_error = status_code >= 400
    resp.json.return_value = payload if payload is not None else {}
    return resp


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("OVH_APPLICATION_KEY", "AK")
    monkeypatch.setenv("OVH_APPLICATION_SECRET", "AS")
    monkeypatch.setenv("OVH_CONSUMER_KEY", "CK")
    monkeypatch.setenv("OVH_SMS_SERVICE_NAME", "sms-ab12345-1")
    monkeypatch.delenv("OVH_ENDPOINT", raising=False)
    monkeypatch.setattr(ovh_sms, "_now", lambda: 1700000000)


OK = {
    "ids": [111],
    "totalCreditsRemoved": 1,
    "invalidReceivers": [],
    "validReceivers": ["+33600000001"],
}


class TestSend:
    def test_signed_request(self, creds):
        with patch("httpx.request", return_value=_resp(OK)) as req:
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "Your order is ready")
        method, url = req.call_args.args
        kwargs = req.call_args.kwargs
        assert (method, url) == ("POST", URL_JOBS)
        body = kwargs["content"].decode()
        assert json.loads(body) == {
            "message": "Your order is ready",
            "receivers": ["+33600000001"],
            "charset": "UTF-8",
            "priority": "high",
            "noStopClause": False,
            "senderForResponse": False,
        }
        h = kwargs["headers"]
        expected = (
            "$1$"
            + hashlib.sha1(
                f"AS+CK+POST+{URL_JOBS}+{body}+1700000000".encode()
            ).hexdigest()
        )
        assert h["X-Ovh-Signature"] == expected
        assert h["X-Ovh-Application"] == "AK"
        assert h["X-Ovh-Consumer"] == "CK"
        assert h["X-Ovh-Timestamp"] == "1700000000"
        assert out == {
            "status": "success",
            "sent": True,
            "job_ids": [111],
            "credits_removed": 1,
            "valid_receivers": 1,
            "invalid_receivers": 0,
        }

    def test_options(self, creds):
        with patch("httpx.request", return_value=_resp(OK)) as req:
            ovh_sms.tool_ovh_sms_send(
                ["0600000001", "+33600000002"],
                "x",
                sender_for_response=True,
                no_stop_clause=True,
                tag="orders",
            )
        body = json.loads(req.call_args.kwargs["content"])
        assert body["receivers"] == ["0600000001", "+33600000002"]
        assert body["senderForResponse"] is True
        assert body["noStopClause"] is True
        assert body["tag"] == "orders"
        assert "sender" not in body

    def test_named_sender(self, creds):
        with patch("httpx.request", return_value=_resp(OK)) as req:
            ovh_sms.tool_ovh_sms_send("+33600000001", "x", sender="SHOP")
        assert json.loads(req.call_args.kwargs["content"])["sender"] == "SHOP"

    def test_endpoint_region(self, creds, monkeypatch):
        monkeypatch.setenv("OVH_ENDPOINT", "ovh-ca")
        with patch("httpx.request", return_value=_resp(OK)) as req:
            ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert req.call_args.args[1].startswith("https://ca.api.ovh.com/1.0/")

    @pytest.mark.parametrize("number", ["", "abc", "+33 6 00", "06000000010000000000"])
    def test_bad_number_no_network(self, creds, number):
        with patch("httpx.request") as req:
            out = ovh_sms.tool_ovh_sms_send(number, "x")
        assert out["status"] == "error" and out["sent"] is False
        req.assert_not_called()

    def test_empty_message(self, creds):
        with patch("httpx.request") as req:
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "  ")
        assert out["status"] == "error"
        req.assert_not_called()

    def test_missing_credentials(self, monkeypatch):
        for k in (
            "OVH_APPLICATION_KEY",
            "OVH_APPLICATION_SECRET",
            "OVH_CONSUMER_KEY",
            "OVH_SMS_SERVICE_NAME",
        ):
            monkeypatch.delenv(k, raising=False)
        with patch("httpx.request") as req:
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert out["status"] == "error" and out["sent"] is False
        req.assert_not_called()


class TestSendFailures:
    """``sent: False`` = nothing left, safe to retry; ``uncertain`` = never retry."""

    def test_connect_error_not_sent(self, creds):
        with patch("httpx.request", side_effect=httpx.ConnectError("x")):
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert (
            out["status"] == "error" and out["sent"] is False and out["retry"] is True
        )

    def test_http_error_not_sent(self, creds):
        with patch("httpx.request", return_value=_resp({"message": "x"}, 403)):
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert out["status"] == "error" and out["sent"] is False
        assert out["http_status"] == 403

    def test_read_timeout_uncertain(self, creds):
        with patch("httpx.request", side_effect=httpx.ReadTimeout("x")):
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert out["status"] == "uncertain" and out["retry"] is False

    def test_unreadable_answer_uncertain(self, creds):
        resp = _resp()
        resp.json.side_effect = ValueError("not json")
        with patch("httpx.request", return_value=resp):
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert out["status"] == "uncertain" and out["retry"] is False

    def test_invalid_receivers_counted(self, creds):
        answer = {
            "ids": [],
            "totalCreditsRemoved": 0,
            "invalidReceivers": ["+33600000001"],
            "validReceivers": [],
        }
        with patch("httpx.request", return_value=_resp(answer)):
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert out["status"] == "error" and out["sent"] is False
        assert out["invalid_receivers"] == 1

    def test_errors_never_echo_numbers(self, creds):
        with patch("httpx.request", side_effect=httpx.ConnectError("+33600000001")):
            out = ovh_sms.tool_ovh_sms_send("+33600000001", "x")
        assert "+33600000001" not in str(out)


class TestCredits:
    def test_credits_left(self, creds):
        with patch(
            "httpx.request",
            return_value=_resp({"creditsLeft": 42.5, "name": "sms-ab12345-1"}),
        ) as req:
            out = ovh_sms.tool_ovh_sms_credits()
        method, url = req.call_args.args
        assert (method, url) == ("GET", "https://eu.api.ovh.com/1.0/sms/sms-ab12345-1")
        assert req.call_args.kwargs["headers"]["X-Ovh-Signature"].startswith("$1$")
        assert out == {
            "status": "success",
            "service": "sms-ab12345-1",
            "credits_left": 42.5,
        }

    def test_not_granted_is_unavailable(self, creds):
        with patch(
            "httpx.request",
            return_value=_resp({"message": "This call has not been granted"}, 403),
        ):
            out = ovh_sms.tool_ovh_sms_credits()
        assert out["status"] == "unavailable" and out["http_status"] == 403


def test_settings_declared_not_read_from_worker_env(monkeypatch):
    """Declared for the UI; without a tool_config the worker env is ignored."""
    from apowerb.tools_store.tool_env import _config_keys, tool_env

    keys = list(ovh_sms.TOOL_SETTINGS)
    assert keys and all(k.isupper() for k in keys)
    token = _config_keys.set(frozenset())
    try:
        for key in keys:
            monkeypatch.setenv(key, "from-worker")
        assert all(ovh_sms.config_env(k) is None for k in keys)
        with tool_env({keys[0]: "from-config"}, keys):
            assert ovh_sms.config_env(keys[0]) == "from-config"
    finally:
        _config_keys.reset(token)
