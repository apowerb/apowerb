"""Client for Jev, TypeSafe's decision model (typed questions -> probabilities).

Jev does not write text: it answers typed questions about a ``state`` with
calibrated probabilities (``noul`` = yes/no, ``choice`` = one of N labels).
It is reached through OpenRouter (``/api/alpha/decisions``), TypeSafe's own API
(``/v1/systemone``), or a self-hosted server speaking the same ``/v1/systemone``
contract (``JEV_TRANSPORT=custom``). All three take the same body
``{model, state, questions}`` and return ``{answers, usage}``.

Configured server-side only (``JEV_API_KEY``, ``JEV_TRANSPORT``, ``JEV_BASE_URL``,
``JEV_MODEL``, ``JEV_TIMEOUT_S``): an agent never sees nor passes the key. Error
messages are built without the key, even when the provider echoes it back.
``JEV_API_KEY`` is optional for a ``custom`` server, which may run without auth.

This module deliberately has no other apowerb imports besides ``get_settings``,
so it can be unit-tested with ``requests`` mocked in isolation.
"""

from __future__ import annotations

import logging
from typing import Any

import requests

from apowerb.configs.settings import get_settings

logger = logging.getLogger(__name__)

# transport -> (base URL + path, default model)
_TRANSPORTS: dict[str, tuple[str, str]] = {
    "openrouter": ("https://openrouter.ai/api/alpha/decisions", "typesafe/jev-1.13"),
    "typesafe": ("https://api.typesafe.ai/v1/systemone", "jev-1.13.0"),
}
_CUSTOM_TRANSPORT = "custom"
_SYSTEMONE_PATH = "/v1/systemone"
# A self-hosted server serves the TypeSafe contract, so it pins the same model
# name unless JEV_MODEL overrides it.
_CUSTOM_DEFAULT_MODEL = "jev-1.13.0"
_DEFAULT_TIMEOUT_S = 30.0
# Provider errors that mean "fix the configuration or the account", relayed
# to the agent with an actionable message instead of a generic outage.
_API_ERROR_MESSAGES = {
    401: "Clé Jev refusée par le fournisseur : vérifier JEV_API_KEY et JEV_TRANSPORT.",
    402: "Crédit Jev épuisé sur le compte du fournisseur.",
    403: "Clé Jev sans accès au modèle demandé : vérifier JEV_MODEL et les droits de la clé.",
    429: "Trop de requêtes Jev : limite du fournisseur atteinte, réessayer plus tard.",
}


class JevNotConfigured(RuntimeError):
    """No key, or an unknown transport — Jev is off on this server."""


class JevAPIError(RuntimeError):
    """The provider refused the call (401/402/403/429).

    ``user_message`` is safe to show to an agent or a user: it never carries
    the key nor the provider's raw body.
    """

    def __init__(self, status_code: int, user_message: str):
        self.status_code = status_code
        self.user_message = user_message
        super().__init__(f"Jev answered {status_code}: {user_message}")


class JevUnavailable(RuntimeError):
    """Jev could not be reached, or answered something unusable."""


def _build_custom_url(raw_url: str) -> str:
    """Turn ``JEV_BASE_URL`` into the ``/v1/systemone`` endpoint to POST to.

    A self-hosted server may be configured as either its bare origin
    (``http://localhost:8080``) or the full endpoint; both work. The scheme is
    required so a typo fails at configuration time rather than as a confusing
    request error.
    """
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        raise JevNotConfigured(
            "JEV_TRANSPORT=custom demande JEV_BASE_URL (ex. http://localhost:8080)."
        )
    if not url.startswith(("http://", "https://")):
        raise JevNotConfigured(
            f"JEV_BASE_URL doit commencer par http:// ou https://, reçu {url!r}."
        )
    if any(c.isspace() for c in url):
        raise JevNotConfigured("JEV_BASE_URL ne doit contenir aucun espace.")
    host = url.split("://", 1)[1].split("/", 1)[0]
    if not host:
        raise JevNotConfigured(f"JEV_BASE_URL n'indique aucun hôte : {url!r}.")
    if not url.endswith(_SYSTEMONE_PATH):
        url += _SYSTEMONE_PATH
    return url


class JevClient:
    """Synchronous HTTP client for Jev decisions."""

    def __init__(
        self,
        api_key: str | None = None,
        transport: str | None = None,
        model: str | None = None,
        timeout_s: float | None = None,
        base_url: str | None = None,
    ) -> None:
        # get_settings() only when something is left to the server config, so
        # tests that pass every argument never build a real Settings(). A
        # custom transport also needs JEV_BASE_URL unless the caller passed it.
        needs_settings = (
            api_key is None or transport is None or model is None or timeout_s is None
        )
        if (
            not needs_settings
            and transport is not None
            and transport.strip().lower() == _CUSTOM_TRANSPORT
            and base_url is None
        ):
            needs_settings = True
        settings = get_settings() if needs_settings else None

        if settings is None:
            key = api_key or ""
            name = (transport or "").strip().lower()
            chosen_model = model or ""
            timeout = timeout_s
        else:
            key = api_key if api_key is not None else (settings.jev_api_key or "")
            name = (
                (transport if transport is not None else settings.jev_transport or "")
                .strip()
                .lower()
            )
            chosen_model = model if model is not None else (settings.jev_model or "")
            timeout = timeout_s if timeout_s is not None else settings.jev_timeout_s

        if name not in _TRANSPORTS and name != _CUSTOM_TRANSPORT:
            raise JevNotConfigured(
                f"JEV_TRANSPORT inconnu : {name!r} "
                f"(attendu : {', '.join(sorted((*_TRANSPORTS, _CUSTOM_TRANSPORT)))})."
            )
        if not key.strip() and name != _CUSTOM_TRANSPORT:
            raise JevNotConfigured(
                "Jev n'est pas configuré sur ce serveur (JEV_API_KEY absente)."
            )
        self._key = key.strip()
        if name == _CUSTOM_TRANSPORT:
            configured_url = (
                base_url
                if base_url is not None
                else (settings.jev_base_url if settings is not None else "")
            )
            self.url = _build_custom_url(configured_url or "")
            default_model = _CUSTOM_DEFAULT_MODEL
        else:
            self.url, default_model = _TRANSPORTS[name]
        self.model = chosen_model.strip() or default_model
        self.timeout_s = float(_DEFAULT_TIMEOUT_S if timeout is None else timeout)
        if self.timeout_s <= 0:
            raise JevNotConfigured(
                f"JEV_TIMEOUT_S doit être positif, reçu {self.timeout_s:g}."
            )

    def _scrub(self, text: str) -> str:
        # str.replace("", "***") would put *** between every character; a
        # custom server without a key has nothing to scrub.
        if not self._key:
            return text
        return text.replace(self._key, "***")

    def decide(
        self, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Any]:
        """Ask ``questions`` about ``state``; return Jev's ``{answers, usage}``."""
        body = {"model": self.model, "state": state, "questions": questions}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        try:
            response = requests.post(
                self.url, json=body, headers=headers, timeout=self.timeout_s
            )
        except requests.RequestException as exc:
            raise JevUnavailable(
                self._scrub(f"Jev injoignable ({type(exc).__name__}) : {exc}")
            ) from None

        if response.status_code in _API_ERROR_MESSAGES:
            raise JevAPIError(
                response.status_code, _API_ERROR_MESSAGES[response.status_code]
            )
        if response.status_code >= 400:
            raise JevUnavailable(f"Jev a répondu {response.status_code}.")
        try:
            payload = response.json()
        except ValueError:
            raise JevUnavailable(
                "Jev a renvoyé une réponse illisible (pas du JSON)."
            ) from None
        if not isinstance(payload, dict) or not isinstance(
            payload.get("answers"), dict
        ):
            raise JevUnavailable("Jev a renvoyé une réponse sans « answers ».")
        return payload
