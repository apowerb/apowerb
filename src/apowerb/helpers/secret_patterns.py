"""Shapes of secrets, shared by every feature that must keep them out of sight.

More than one feature needs the same knowledge: a bug report must not carry a
token to a GitHub issue (``apowerb.bug_reports.redaction``), and the same
shapes are what keeps a secret out of a request sent to a model provider. One
list, so a shape added for one protects the others.

Two kinds of knowledge live here:

- **Names** whose value is a secret, wherever they appear: a query string, a
  header, a JSON key, ``password=...`` in free text. An explicit list, never a
  prefix: a prefix catches too little (it misses ``pwd``) and gives the
  illusion of catching everything.
- **Shapes** of tokens recognisable without any name next to them: what is
  left in a raw error message or a pasted trace.

The shapes are deliberately coarse: a false positive costs one masked word, a
false negative costs a published secret.
"""

from __future__ import annotations

import re

# Names whose VALUE must never be kept, in a query string, a header, a JSON
# body or ``name=value`` in free text.
SENSITIVE_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "authorization",
        "client_secret",
        "code",
        "credential",
        "id_token",
        "key",
        "passwd",
        "password",
        "pwd",
        "refresh_token",
        "secret",
        "session",
        "signature",
        "token",
        "x-api-key",
    }
)

# Token shapes recognisable outside any key/value context.
TOKEN_SHAPES = (
    # JWT: three base64url segments separated by dots.
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"),
    # GitHub tokens (ghp_, gho_, ghu_, ghs_, ghr_, github_pat_).
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    # OpenAI / Anthropic keys and their cousins.
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"),
    # AWS access key id.
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # "Bearer <something long>", including when the token itself has no
    # recognisable shape.
    re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE),
)

# ``key=value`` and ``"key": "value"`` in free text. The name is captured so it
# can be kept; only the value goes.
#
# The 64-character cap keeps the scan linear in a long identifier; the
# lookbehind saves up to 64 rescans per character. A name may start after
# ``-`` or a digit: ``--password=...`` on a command line is a password.
ASSIGNMENT = re.compile(
    r"""(?<![A-Za-z_])
        (?P<key>[A-Za-z_][A-Za-z0-9_-]{0,63}) # name
        (?P<sep>\s*[=:]\s*)                  # = or :
        (?P<quote>["']?)                     # optional quote
        (?P<value>[^\s"'&,;}]{1,4096})       # value
        (?P=quote)""",
    re.VERBOSE,
)


def normalize_key(name: str) -> str:
    """A key as the lists above spell it: ``" --Password"`` -> ``"password"``."""
    return name.strip().lower().lstrip("-")


def is_sensitive_key(name: str) -> bool:
    """Whether the value held under ``name`` is a secret."""
    return normalize_key(name) in SENSITIVE_KEYS


__all__ = [
    "ASSIGNMENT",
    "SENSITIVE_KEYS",
    "TOKEN_SHAPES",
    "is_sensitive_key",
    "normalize_key",
]
