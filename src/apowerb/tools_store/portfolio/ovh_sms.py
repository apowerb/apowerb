"""OVHcloud SMS tools — send an SMS and read the remaining credits.

Lets an agent or a workflow text a customer through the user's OVHcloud SMS
account ("your order is ready for pickup", an appointment reminder...).

API contract
------------
OVHcloud API, consulted 2026-12-11:

* Endpoints: ``ovh-eu`` → ``https://eu.api.ovh.com/1.0`` (default),
  ``ovh-ca`` → ``https://ca.api.ovh.com/1.0``, ``ovh-us`` →
  ``https://api.us.ovhcloud.com/1.0``.
* Signed requests: headers ``X-Ovh-Application`` (application key),
  ``X-Ovh-Consumer`` (consumer key), ``X-Ovh-Timestamp`` (Unix time) and
  ``X-Ovh-Signature = "$1$" + sha1(AS + "+" + CK + "+" + METHOD + "+" + URL +
  "+" + BODY + "+" + TS)``. Create the consumer key with rights on
  ``/sms/*`` only.
* ``POST /sms/{serviceName}/jobs``: ``message``, ``receivers``, ``charset``,
  ``priority``, ``sender`` or ``senderForResponse``, ``noStopClause``,
  ``tag``; answers ``ids``, ``totalCreditsRemoved``, ``validReceivers``,
  ``invalidReceivers``.
* ``GET /sms/{serviceName}``: ``creditsLeft``.

A send is not idempotent. When nothing left (connection refused, error
status, every receiver invalid) the result has ``sent: false`` and may be
retried. When the SMS may have left (time-out after the request was sent,
unreadable answer) the status is ``uncertain`` with ``retry: false``: retrying
could text the customer twice. Results never echo phone numbers or keys.

Commercial SMS must keep the STOP clause (``no_stop_clause`` defaults to
False); drop it only for service messages.

The ``OVH_*`` settings are declared in ``TOOL_SETTINGS`` (surfaced as UI
settings) and read per call from the tool_config.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from logging import getLogger
from typing import Any

from apowerb.tools_store.tool_env import config_env

logger = getLogger(__name__)

# Settings the ToolsStore surfaces in the UI; read per call with config_env,
# so only the tool_config's values count, never the worker's environment.
TOOL_SETTINGS: dict[str, str | None] = {
    "OVH_ENDPOINT": "ovh-eu",
    "OVH_APPLICATION_KEY": None,
    "OVH_APPLICATION_SECRET": None,
    "OVH_CONSUMER_KEY": None,
    "OVH_SMS_SERVICE_NAME": None,
}

_ENDPOINTS = {
    "ovh-eu": "https://eu.api.ovh.com/1.0",
    "ovh-ca": "https://ca.api.ovh.com/1.0",
    "ovh-us": "https://api.us.ovhcloud.com/1.0",
}
_HTTP_TIMEOUT_S = 30
_MAX_RECEIVERS = 100
_MAX_MESSAGE_CHARS = 1600
_PRIORITIES = ("high", "medium", "low", "veryLow")
_NUMBER_RE = re.compile(r"^\+?[0-9]{6,15}$")
_SERVICE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class _ToolInputError(ValueError):
    pass


def _now() -> int:
    return int(time.time())


def _settings() -> tuple[str, str, str, str, str]:
    """(base URL, application key, application secret, consumer key, service)."""
    endpoint = (config_env("OVH_ENDPOINT") or "ovh-eu").strip().lower()
    base = _ENDPOINTS.get(endpoint)
    if base is None:
        raise _ToolInputError(f"OVH_ENDPOINT must be one of {', '.join(_ENDPOINTS)}.")
    names = (
        "OVH_APPLICATION_KEY",
        "OVH_APPLICATION_SECRET",
        "OVH_CONSUMER_KEY",
        "OVH_SMS_SERVICE_NAME",
    )
    values = [config_env(n) or "" for n in names]
    missing = [n for n, v in zip(names, values) if not v]
    if missing:
        raise EnvironmentError(f"{', '.join(missing)} not set")
    if not _SERVICE_RE.match(values[3]):
        raise _ToolInputError("OVH_SMS_SERVICE_NAME is not a valid SMS service name.")
    return base, values[0], values[1], values[2], values[3]


def _signed_request(method: str, path: str, body: dict | None = None):
    import httpx

    base, ak, as_, ck, service = _settings()
    url = f"{base}/sms/{service}{path}"
    content = json.dumps(body, ensure_ascii=False) if body is not None else ""
    ts = _now()
    signature = (
        "$1$"
        + hashlib.sha1(f"{as_}+{ck}+{method}+{url}+{content}+{ts}".encode()).hexdigest()
    )
    headers = {
        "Content-Type": "application/json",
        "X-Ovh-Application": ak,
        "X-Ovh-Consumer": ck,
        "X-Ovh-Timestamp": str(ts),
        "X-Ovh-Signature": signature,
    }
    return httpx.request(
        method,
        url,
        headers=headers,
        content=content.encode() if content else None,
        timeout=_HTTP_TIMEOUT_S,
    ), service


def _not_sent(message: str, **extra: Any) -> dict:
    return {
        "status": "error",
        "sent": False,
        "retry": True,
        "error_message": message,
        **extra,
    }


def _uncertain(message: str) -> dict:
    return {
        "status": "uncertain",
        "sent": None,
        "retry": False,
        "error_message": f"{message} The SMS may have been sent: do not retry, check the OVH SMS history.",
    }


def tool_ovh_sms_send(
    receivers: list[str] | str,
    message: str,
    sender: str | None = None,
    sender_for_response: bool = False,
    no_stop_clause: bool = False,
    priority: str = "high",
    tag: str | None = None,
) -> dict:
    """Send an SMS through the OVHcloud SMS account.

    Args:
        receivers (list[str]): Phone numbers, international format preferred
            (+33612345678). A single number may be given as a string.
        message (str): The text to send.
        sender (str): A sender name registered on the OVH SMS account.
            Optional; default is the account's default sender.
        sender_for_response (bool): Send from a short number the customer can
            reply to (replaces ``sender``). Default: False.
        no_stop_clause (bool): Omit the STOP clause. Only for service
            messages, never for marketing. Default: False.
        priority (str): "high", "medium", "low" or "veryLow". Default: "high".
        tag (str): A label to find the job in the OVH history. Optional.

    Returns:
        dict: ``status`` "success" with ``job_ids``, ``credits_removed``,
        ``valid_receivers`` and ``invalid_receivers`` (counts). ``status``
        "error" with ``sent: false`` means nothing was sent (safe to retry);
        ``status`` "uncertain" means it may have been sent: do not retry.
    """
    import httpx

    try:
        numbers = [receivers] if isinstance(receivers, str) else list(receivers or [])
        if not numbers or len(numbers) > _MAX_RECEIVERS:
            raise _ToolInputError(f"Give 1 to {_MAX_RECEIVERS} receivers.")
        if not all(isinstance(n, str) and _NUMBER_RE.match(n) for n in numbers):
            raise _ToolInputError(
                "Each receiver must be a phone number (digits, optional leading +)."
            )
        if not isinstance(message, str) or not message.strip():
            raise _ToolInputError("`message` is required.")
        if len(message) > _MAX_MESSAGE_CHARS:
            raise _ToolInputError(
                f"`message` is longer than {_MAX_MESSAGE_CHARS} characters."
            )
        if priority not in _PRIORITIES:
            raise _ToolInputError(
                f"`priority` must be one of {', '.join(_PRIORITIES)}."
            )
        body: dict[str, Any] = {
            "message": message,
            "receivers": numbers,
            "charset": "UTF-8",
            "priority": priority,
            "noStopClause": bool(no_stop_clause),
            "senderForResponse": bool(sender_for_response),
        }
        if sender and not sender_for_response:
            body["sender"] = sender
        if tag:
            body["tag"] = tag[:20]
        resp, _ = _signed_request("POST", "/jobs", body)
    except (EnvironmentError, _ToolInputError) as exc:
        return _not_sent(str(exc))
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        return _not_sent(f"Could not reach the OVH API ({type(exc).__name__}).")
    except httpx.TimeoutException as exc:
        logger.warning("[OVH_SMS] %s after the request was sent", type(exc).__name__)
        return _uncertain(f"OVH API timed out ({type(exc).__name__}).")
    except httpx.HTTPError as exc:
        return _not_sent(f"Request to the OVH API failed ({type(exc).__name__}).")

    if resp.is_error:
        logger.warning("[OVH_SMS] HTTP %s", resp.status_code)
        hint = (
            " Check the OVH keys and their /sms/* rights."
            if resp.status_code in (401, 403)
            else ""
        )
        return _not_sent(
            f"OVH API error (HTTP {resp.status_code}).{hint}",
            http_status=resp.status_code,
        )
    try:
        answer = resp.json()
        job_ids = list(answer.get("ids") or [])
        credits = answer.get("totalCreditsRemoved")
        valid = len(answer.get("validReceivers") or [])
        invalid = len(answer.get("invalidReceivers") or [])
    except (ValueError, AttributeError, TypeError):
        return _uncertain("Unreadable answer from the OVH API.")
    if not job_ids:
        return _not_sent(
            "No SMS sent: OVH rejected every receiver.",
            retry=False,
            valid_receivers=valid,
            invalid_receivers=invalid,
        )
    return {
        "status": "success",
        "sent": True,
        "job_ids": job_ids,
        "credits_removed": credits,
        "valid_receivers": valid,
        "invalid_receivers": invalid,
    }


def tool_ovh_sms_credits() -> dict:
    """Remaining SMS credits of the OVHcloud SMS account.

    Optional: keys created with the send right only get ``status``
    "unavailable" here, which does not prevent sending.

    Returns:
        dict: ``status`` "success" with ``service`` and ``credits_left``,
        "unavailable" (keys not allowed to read the account) or "error".
    """
    import httpx

    try:
        resp, service = _signed_request("GET", "")
    except (EnvironmentError, _ToolInputError) as exc:
        return {"status": "error", "error_message": str(exc)}
    except httpx.HTTPError as exc:
        return {
            "status": "error",
            "error_message": f"Request to the OVH API failed ({type(exc).__name__}).",
        }
    if resp.status_code in (401, 403):
        # A consumer key limited to POST /sms/*/jobs (enough to send) cannot
        # read the account: report it as unavailable, not as a failure.
        return {
            "status": "unavailable",
            "http_status": resp.status_code,
            "error_message": "The OVH keys may not read the SMS account (sending can still work).",
        }
    if resp.is_error:
        return {
            "status": "error",
            "http_status": resp.status_code,
            "error_message": f"OVH API error (HTTP {resp.status_code}).",
        }
    try:
        credits = resp.json().get("creditsLeft")
    except (ValueError, AttributeError):
        return {
            "status": "error",
            "error_message": "Unreadable answer from the OVH API.",
        }
    return {"status": "success", "service": service, "credits_left": credits}
