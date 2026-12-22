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
from typing import Callable, Iterator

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

# The name and separator of ``name=value``, ``name: value`` and
# ``"name": "value"``, the last also as JSON held in a JSON string (``\"``).
#
# The 64-character cap keeps the scan linear in a long identifier; the
# lookbehind saves up to 64 rescans per character. A name may start after
# ``-`` or a digit: ``--password=...`` on a command line is a password.
_NAME = re.compile(
    r"""(?<![A-Za-z_])
        (?P<name>[A-Za-z_][A-Za-z0-9_-]{0,63})
        (?:\\?["'])?                         # end of a quoted name
        \s*[=:]\s*""",
    re.VERBOSE,
)

# What may stand before a name that follows another: a quote, dashes.
_NAME_LEAD = re.compile(r"""(?:\\?["'])?-*""")

# A value in quotes goes up to the closing one, spaces included.
_QUOTED_VALUE = re.compile(
    r"""(?P<quote>\\?["'])
        (?P<value>(?:(?!(?P=quote))(?:\\.|[^\\\n])){1,4096})
        (?P=quote)""",
    re.VERBOSE,
)

# Any other value is one word, also after a quote that never closes (a text
# cut short). The brackets of a JSON object or list are not a value.
_BARE_VALUE = re.compile(
    r"""(?:\\?["'])?
        (?!\\["'] | [\[\]{}]+(?:[\s"'\\&,;]|$))
        (?P<value>[^\s"'&,;}]{1,4096})""",
    re.VERBOSE,
)


def find_assigned_secrets(
    text: str, is_secret_name: Callable[[str], bool]
) -> Iterator[tuple[int, int]]:
    """Where the values held under a secret name start and end, in order.

    A value is read only once its name is known to be secret: in
    ``ERROR: password=...``, ``ERROR`` must not take ``password=...`` as its
    value and hide it.
    """
    end = 0
    for name in _NAME.finditer(text):
        # ``password=ab=cd``: ``ab`` is part of the value, not a name.
        if name.start() < end or not is_secret_name(name.group("name")):
            continue
        # ``password: api_key: ...``: ``api_key:`` is the next secret name,
        # not this one's value, even quoted or behind dashes
        # (``'api_key':``, ``--password=``). Taking it would mask the name and
        # let the secret after it through; the next round masks that one.
        following = _NAME.match(text, _NAME_LEAD.match(text, name.end()).end())
        if following is not None and is_secret_name(following.group("name")):
            continue
        value = _QUOTED_VALUE.match(text, name.end()) or _BARE_VALUE.match(
            text, name.end()
        )
        if value is not None:
            end = value.end("value")
            yield value.span("value")


def normalize_key(name: str) -> str:
    """A key as the lists above spell it: ``" --Password"`` -> ``"password"``."""
    return name.strip().lower().lstrip("-")


def is_sensitive_key(name: str) -> bool:
    """Whether the value held under ``name`` is a secret."""
    return normalize_key(name) in SENSITIVE_KEYS


__all__ = [
    "SENSITIVE_KEYS",
    "TOKEN_SHAPES",
    "find_assigned_secrets",
    "is_sensitive_key",
    "normalize_key",
]
