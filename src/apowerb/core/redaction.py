"""Personal data and secrets replaced by placeholders before a model sees them.

An agent sends its whole conversation to the model provider on every turn: the
user's words, its instruction, and everything its tools returned -- CRM
contacts, SQL rows, e-mail bodies. When the agent's ``guardrails_config``
turns redaction on, the values below are swapped for placeholders in what
leaves for the provider, and swapped back where they are needed:

- in the arguments of a tool the model calls, so ``send_email(to=[EMAIL_..])``
  still reaches the real address;
- in the text the model writes, so the user reads real values.

The stored session keeps the real values: only the copy sent to the provider
is redacted (``apowerb.core.redaction_callbacks`` wires this into ADK).

Placeholders are ``[TYPE_xxxxxxxx]``: the first 8 hex characters of an HMAC of
the value, keyed per session. The same value gets the same placeholder on
every turn and in every worker, history truncation does not renumber them,
and the provider cannot reverse one by hashing guesses.

This module is pure: no ADK, no I/O. What it detects:

- ``email``;
- ``phone``: international ``+CC`` numbers and French ``0X XX XX XX XX``
  numbers, plus any value held under a phone-like key (``phone``, ``mobile``,
  ``tel``...);
- ``iban``: the format, checked with its mod-97 checksum;
- ``card``: real card lengths and brand prefixes, checked with Luhn. A SIRET
  (14 digits) passes Luhn too, which is why no 14-digit number is a card here;
- ``secret``: the shapes shared with bug reports
  (``apowerb.helpers.secret_patterns``), and the value of ``password=...`` or
  of any credential-like key (``password``, ``db_password``, ``api_key``,
  ``access_token``...).

Names and postal addresses are not detected: that needs a language model.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from logging import getLogger
from typing import Any, Callable, Iterable, Iterator, Optional

from apowerb.helpers.secret_patterns import (
    ASSIGNMENT,
    SENSITIVE_KEYS,
    TOKEN_SHAPES,
    normalize_key,
)

logger = getLogger(__name__)

ALL_TYPES: tuple[str, ...] = ("email", "phone", "iban", "card", "secret")

HASH_CHARS = 8

# Every placeholder pattern below is built from ``ALL_TYPES``: a new type is
# added there only, and the stream cannot miss its placeholders.
_KIND_NAMES = tuple(kind.upper() for kind in ALL_TYPES)
_HEX = frozenset("0123456789abcdef")

# Any case: a model may echo ``[EMAIL_3f9a1c2b]`` as ``[EMAIL_3F9A1C2B]``,
# which must still be restored, or refused, never passed on as text.
PLACEHOLDER_RE = re.compile(
    r"\[(?:%s)_[0-9a-f]{%d}\]" % ("|".join(_KIND_NAMES), HASH_CHARS),
    re.IGNORECASE | re.ASCII,
)

# The longest placeholder (``[SECRET_xxxxxxxx]`` today): a stream holds back
# at most this many characters while it waits for a placeholder to complete.
_MAX_PLACEHOLDER_LEN = len("[_]") + max(map(len, _KIND_NAMES)) + HASH_CHARS

# Below this, a server secret is too weak to keep placeholders unguessable.
_MIN_SECRET_BYTES = 16
# Under a phone key, fewer digits than this is "N/A", "-" or an extension.
_MIN_PHONE_DIGITS = 6


def _could_start_a_placeholder(tail: str) -> bool:
    """``tail`` (from a ``[``) may become a placeholder: ``[``, ``[ema``, ``[EMAIL_3F``...

    Only the real type names, in any case: a model may change it, while
    ``[x`` or ``[note`` is released at once.
    """
    kind, underscore, digest = tail[1:].partition("_")
    kind = kind.upper()
    if not underscore:
        return any(name.startswith(kind) for name in _KIND_NAMES)
    return (
        kind in _KIND_NAMES
        and len(digest) <= HASH_CHARS
        and set(digest.lower()) <= _HEX
    )


# For an agent, a narrower list than bug reports use: in business data
# ``code`` is a product or country code, ``key`` a dictionary key, ``session``
# an id and ``signature`` an e-mail signature. Masking them would blind the
# agent without protecting a credential.
SECRET_KEYS = SENSITIVE_KEYS - {"code", "key", "session", "signature"}

# Key names ending like these hold a credential, compared once lowercased and
# stripped of everything but letters (``db_password``, ``privateKey``,
# ``X-Api-Key``...). A suffix, not a substring: ``max_tokens`` or
# ``tokens_used`` are usage counts an agent needs.
_SECRET_KEY_SUFFIXES = (
    "password",
    "passwd",
    "secret",
    "apikey",
    "privatekey",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "authtoken",
    "bearertoken",
    "credential",
    "credentials",
)

# Keys whose value is a phone number whatever its format, compared the same
# way (``workPhone``, ``phone_number``, ``Téléphone`` -> ``tlphone``...), a
# trailing plural dropped (``phones``, ``mobiles``).
_PHONE_KEYS = frozenset(
    {
        "tel",
        "mobile",
        "portable",
        "cell",
        "gsm",
        "fax",
        "telephone",
        "tlphone",
        "phonenumber",
    }
)
# Things that end in "phone" and are not one.
_NOT_PHONE_KEYS = frozenset({"headphone", "microphone", "earphone"})

# The local part accepts accented letters (``élodie@...``). The lookbehind
# holds every character the local part accepts: a match only starts at the
# beginning of a run, so a long run without ``@`` is scanned once.
_EMAIL_RE = re.compile(
    r"(?<![\w.%+-])[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])"
)

# E.164: ``+`` then 8 to 15 digits, with optional single separators. Never
# right after a word or ``-``: ``CMD-0612345678`` is an order id. A ``/`` is
# allowed before: ``0612345678/0698765432`` is two numbers.
_PHONE_INTL_RE = re.compile(r"(?<![\w+-])\+\d(?:[ .-]?\d){7,14}(?![\d])")
# French national format: 0, a non-zero digit, then four pairs.
_PHONE_FR_RE = re.compile(r"(?<![\w+-])0[1-9](?:[ .-]?\d{2}){4}(?![\d])")

_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")

_CARD_RE = re.compile(r"(?<![\d])\d(?:[ -]?\d){12,18}(?![\d])")


def _letters_only(key: str) -> str:
    """``X-Api-Key`` -> ``xapikey``: how the suffix and phone lists compare keys."""
    return re.sub(r"[^a-z]", "", key.lower())


def _is_phone_key(key: str) -> bool:
    """Whether a value held under ``key`` is a phone number."""
    normalized = _letters_only(key)
    if normalized.endswith("s"):
        normalized = normalized[:-1]
    if normalized in _NOT_PHONE_KEYS:
        return False
    return normalized in _PHONE_KEYS or normalized.endswith("phone")


def _is_secret_key(key: str) -> bool:
    """Whether a value held under ``key`` is a credential."""
    if normalize_key(key) in SECRET_KEYS:
        return True
    return _letters_only(key).endswith(_SECRET_KEY_SUFFIXES)


def _iban_is_valid(compact: str) -> bool:
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    digits = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(digits) % 97 == 1


def _luhn_is_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _card_brand_matches(digits: str) -> bool:
    """Real card lengths and prefixes only: a SIRET or an order id is not one."""
    length = len(digits)
    if digits[0] == "4":  # Visa
        return length in (13, 16, 19)
    if length == 15:  # American Express
        return digits[:2] in ("34", "37")
    if length == 16 and 51 <= int(digits[:2]) <= 55:  # Mastercard
        return True
    if length == 16 and 2221 <= int(digits[:4]) <= 2720:  # Mastercard 2-series
        return True
    if 16 <= length <= 19:
        # Discover, JCB, UnionPay.
        return (
            digits.startswith(("6011", "65", "62"))
            or 644 <= int(digits[:3]) <= 649
            or 3528 <= int(digits[:4]) <= 3589
        )
    return False


def _valid_prefix_end(
    text: str, start: int, end: int, is_valid: Callable[[str], bool]
) -> Optional[int]:
    """Where the longest valid value starting at ``start`` ends, or None.

    A match can run into what follows it: a card's expiry date
    (``4111 1111 1111 1111 12/27``) or a word after an IBAN
    (``ES91 2100 ... 1332 PAYE``). Shorter candidates are tried, but only up
    to a separator: a run of digits is never cut, so a long identifier is not
    carved into a card number.
    """
    ends = [end] + [i for i in range(end - 1, start, -1) if text[i] in " -"]
    for candidate in ends:
        if is_valid(text[start:candidate].rstrip(" -")):
            return len(text[start:candidate].rstrip(" -")) + start
    return None


def _is_iban(value: str) -> bool:
    return _iban_is_valid(value.replace(" ", ""))


def _is_card(value: str) -> bool:
    digits = re.sub(r"\D", "", value)
    return _card_brand_matches(digits) and _luhn_is_valid(digits)


@dataclass(frozen=True)
class _Span:
    start: int
    end: int
    kind: str
    value: str


def _matches(text: str, kind: str, *patterns: re.Pattern[str]) -> Iterator[_Span]:
    for pattern in patterns:
        for match in pattern.finditer(text):
            yield _Span(match.start(), match.end(), kind, match.group(0))


def _find_secrets(text: str) -> Iterator[_Span]:
    yield from _matches(text, "secret", *TOKEN_SHAPES)
    for match in ASSIGNMENT.finditer(text):
        if _is_secret_key(match.group("key")):
            yield _Span(
                match.start("value"), match.end("value"), "secret", match.group("value")
            )


def _find_checked(
    text: str, kind: str, pattern: re.Pattern[str], is_valid: Callable[[str], bool]
) -> Iterator[_Span]:
    """Matches cut back to their longest valid prefix (see ``_valid_prefix_end``)."""
    for match in pattern.finditer(text):
        end = _valid_prefix_end(text, match.start(), match.end(), is_valid)
        if end is not None:
            yield _Span(match.start(), end, kind, text[match.start() : end])


# One finder per type. The order matters when two spans start and end at the
# same place: the first one found is kept.
_FINDERS: tuple[tuple[str, Callable[[str], Iterable[_Span]]], ...] = (
    ("secret", _find_secrets),
    ("email", lambda text: _matches(text, "email", _EMAIL_RE)),
    ("iban", lambda text: _find_checked(text, "iban", _IBAN_RE, _is_iban)),
    ("card", lambda text: _find_checked(text, "card", _CARD_RE, _is_card)),
    ("phone", lambda text: _matches(text, "phone", _PHONE_INTL_RE, _PHONE_FR_RE)),
)


def _detect(text: str, types: frozenset[str]) -> list[_Span]:
    return [span for kind, find in _FINDERS if kind in types for span in find(text)]


def _without_overlaps(
    spans: list[_Span], protected: list[tuple[int, int]]
) -> list[_Span]:
    """Earliest span first, the longest when two start together.

    A span overlapping a placeholder already in the text is dropped: a text
    redacted twice comes out unchanged.

    ``protected`` comes sorted and without overlaps (``finditer``), and the
    spans are walked in order: one cursor over it is enough, where comparing
    each span with every placeholder made a long history quadratic.
    """
    kept: list[_Span] = []
    cursor = 0
    for span in sorted(spans, key=lambda s: (s.start, -(s.end - s.start))):
        while cursor < len(protected) and protected[cursor][1] <= span.start:
            cursor += 1
        if cursor < len(protected) and protected[cursor][0] < span.end:
            continue
        if kept and span.start < kept[-1].end:
            continue
        kept.append(span)
    return kept


def _canonical(kind: str, value: str) -> str:
    """The form that is hashed: two spellings of one value share a placeholder."""
    if kind == "email":
        return value.lower()
    if kind == "iban":
        return value.replace(" ", "").upper()
    if kind in ("phone", "card"):
        return re.sub(r"[^\d+]", "", value)
    return value


def session_key(secret: str | bytes, session_id: str) -> bytes:
    """The key placeholders are derived with, one per session.

    ``secret`` is a server secret: without it, the provider could hash
    guessed values and recognise them behind their placeholders.
    """
    raw = secret.encode() if isinstance(secret, str) else secret
    if len(raw) < _MIN_SECRET_BYTES:
        raise ValueError(
            f"redaction needs a server secret of at least {_MIN_SECRET_BYTES} bytes"
        )
    return hmac.new(
        raw, b"apowerb-redaction:" + session_id.encode(), hashlib.sha256
    ).digest()


def _as_text(value: Any) -> Optional[str]:
    """A scalar as the text to hide, or None when it is not one."""
    if isinstance(value, bool) or value is None:
        return None
    # A column with an empty cell comes out of pandas as floats: under a phone
    # (or secret) key, 612345678.0 is the number 612345678.
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (int, str)):
        return str(value).strip()
    return None


# Keys that tell what their value is, the secret first: ``phone_password``
# holds a password.
_KEYED_KINDS: tuple[tuple[Callable[[str], bool], str], ...] = (
    (_is_secret_key, "secret"),
    (_is_phone_key, "phone"),
)


class Redactor:
    """Replaces values by placeholders and remembers what each one stands for.

    ``mapping`` (placeholder -> original value) is what restoring needs. It is
    filled as values are met; one placeholder keeps the first spelling seen.
    Pass an existing ``mapping`` to keep filling it: the agents of one session
    share theirs, whatever types each of them redacts.
    """

    def __init__(
        self,
        key: bytes,
        types: Iterable[str] = ALL_TYPES,
        mapping: Optional[dict[str, str]] = None,
    ) -> None:
        self._key = key
        self.types = frozenset(types) & frozenset(ALL_TYPES)
        self.mapping: dict[str, str] = {} if mapping is None else mapping

    def placeholder(self, kind: str, value: str, *, exact: bool = False) -> str:
        """The placeholder of ``value``; ``exact`` hashes the spelling as it is.

        Two different values sharing 8 hex characters is rare but possible;
        restoring the wrong person's address would be worse than a longer
        search, so the next 8 characters of the digest are tried instead.
        """
        canonical = value if exact else _canonical(kind, value)
        digest = hmac.new(
            self._key, f"{kind}:{canonical}".encode(), hashlib.sha256
        ).hexdigest()
        for offset in range(0, len(digest), HASH_CHARS):
            token = f"[{kind.upper()}_{digest[offset : offset + HASH_CHARS]}]"
            known = self.mapping.get(token)
            if known is None:
                self.mapping[token] = value
                return token
            if (known if exact else _canonical(kind, known)) == canonical:
                return token
            logger.warning("[REDACTION] placeholder collision on a %s value", kind)
        raise RuntimeError("no free placeholder")  # 8 slices of one digest all taken

    def redact_text(self, text: str, *, exact: bool = False) -> str:
        if not text or not self.types:
            return text
        protected = [(m.start(), m.end()) for m in PLACEHOLDER_RE.finditer(text)]
        spans = _without_overlaps(_detect(text, self.types), protected)
        if not spans:
            return text
        # One pass: rebuilding the text at each value made a text holding many
        # (a SQL result of contacts) quadratic.
        pieces: list[str] = []
        previous = 0
        for span in spans:
            pieces.append(text[previous : span.start])
            pieces.append(self.placeholder(span.kind, span.value, exact=exact))
            previous = span.end
        pieces.append(text[previous:])
        return "".join(pieces)

    def _redact_whole(self, kind: str, value: Any) -> Optional[str]:
        """``value`` as one placeholder, or None when it is not one to hide."""
        text = _as_text(value) if kind in self.types else None
        if not text:
            return None
        if PLACEHOLDER_RE.search(text):
            # Already redacted, in whole or in part: redacting the whole again
            # would hide the placeholders it holds. Under a secret key, what
            # lies between them is hidden still: a placeholder must not shield
            # the rest of a password.
            return self._redact_between_placeholders(text) if kind == "secret" else None
        # Under a phone key, "N/A" or "-" is not a number to hide.
        if kind == "phone" and len(re.sub(r"\D", "", text)) < _MIN_PHONE_DIGITS:
            return None
        return self.placeholder(kind, text)

    def _redact_between_placeholders(self, text: str) -> Optional[str]:
        pieces: list[str] = []
        previous = 0
        for match in PLACEHOLDER_RE.finditer(text):
            pieces.append(self._secret_piece(text[previous : match.start()]))
            pieces.append(match.group(0))
            previous = match.end()
        pieces.append(self._secret_piece(text[previous:]))
        redacted = "".join(pieces)
        return None if redacted == text else redacted

    def _secret_piece(self, piece: str) -> str:
        return self.placeholder("secret", piece) if piece.strip() else piece

    def _redact_keyed(self, value: Any, key: str) -> Optional[str]:
        """``value`` as one placeholder when ``key`` tells what it is."""
        for is_kind_key, kind in _KEYED_KINDS:
            if is_kind_key(key):
                whole = self._redact_whole(kind, value)
                if whole is not None:
                    return whole
        return None

    def _redact_dict(self, value: dict) -> dict:
        # Keys are redacted with their exact spelling: ``A@X.FR`` and
        # ``a@x.fr`` as two keys of one dict must stay two keys.
        redacted = {}
        for key, item in value.items():
            if isinstance(key, str):
                # The key first: a value spelling it otherwise shares its placeholder.
                redacted_key = self.redact_text(key, exact=True)
                redacted[redacted_key] = self.redact_value(item, key)
            else:
                redacted[key] = self.redact_value(item)
        return redacted

    def redact_value(self, value: Any, key: Optional[str] = None) -> Any:
        """A redacted copy of a JSON-like value; ``key`` is the one holding it.

        The key matters: under ``phone`` any number is a phone, under
        ``password`` any string is a secret.
        """
        whole = self._redact_keyed(value, key) if key is not None else None
        if whole is not None:
            return whole
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, dict):
            return self._redact_dict(value)
        if isinstance(value, (list, tuple)):
            # A list keeps the key that holds it: ``{"phones": [...]}``.
            return [self.redact_value(item, key) for item in value]
        if isinstance(value, int) and not isinstance(value, bool):
            redacted = self.redact_text(str(value))
            return value if redacted == str(value) else redacted
        return value


class UnknownPlaceholder(ValueError):
    """A placeholder that stands for nothing this session has redacted."""

    def __init__(self, placeholders: list[str]) -> None:
        self.placeholders = placeholders
        super().__init__(", ".join(placeholders))


def restore_text(text: str, mapping: dict[str, str], *, strict: bool = False) -> str:
    """Placeholders swapped back for their values.

    ``strict``: an unknown placeholder raises instead of being left as it is.
    Tool arguments are strict, so ``[EMAIL_..]`` never reaches a real system;
    the model's text is not, a made-up placeholder there harms nobody.
    """
    unknown: list[str] = []

    def _swap(match: re.Match[str]) -> str:
        token = match.group(0)
        kind, _, digest = token[1:-1].partition("_")
        canonical = f"[{kind.upper()}_{digest.lower()}]"
        if canonical in mapping:
            return mapping[canonical]
        unknown.append(token)
        return token

    restored = PLACEHOLDER_RE.sub(_swap, text)
    if strict and unknown:
        raise UnknownPlaceholder(unknown)
    return restored


def restore_value(value: Any, mapping: dict[str, str], *, strict: bool = False) -> Any:
    """``restore_text`` through a JSON-like value; strict errors name every unknown one."""
    unknown: list[str] = []

    def _walk(item: Any) -> Any:
        if isinstance(item, str):
            try:
                return restore_text(item, mapping, strict=strict)
            except UnknownPlaceholder as error:
                unknown.extend(error.placeholders)
                return item
        if isinstance(item, dict):
            return {
                _walk(k) if isinstance(k, str) else k: _walk(v) for k, v in item.items()
            }
        if isinstance(item, list):
            return [_walk(x) for x in item]
        if isinstance(item, tuple):
            return tuple(_walk(x) for x in item)
        return item

    restored = _walk(value)
    if unknown:
        raise UnknownPlaceholder(sorted(set(unknown)))
    return restored


class StreamRestorer:
    """Restores a text that arrives in chunks.

    A placeholder can be split between two chunks (``"... [EMA"`` then
    ``"IL_3f9a1c2b] ..."``). A chunk that ends with what could be the start of
    one keeps that tail until the next chunk completes or rules it out.
    """

    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping
        self._pending = ""

    def feed(self, chunk: str) -> str:
        text = self._pending + chunk
        self._pending = ""
        start = text.rfind("[")
        if start != -1 and len(text) - start <= _MAX_PLACEHOLDER_LEN:
            if _could_start_a_placeholder(text[start:]):
                self._pending = text[start:]
                text = text[:start]
        return restore_text(text, self._mapping)

    def flush(self) -> str:
        """What is still held back, once no chunk will follow.

        The ADK callbacks never call it: the final, non-partial response
        carries the whole text and is restored at once, so nothing held back
        is lost.
        """
        text, self._pending = self._pending, ""
        return restore_text(text, self._mapping)


@dataclass(frozen=True)
class RedactionConfig:
    types: frozenset[str]


def parse_redaction_config(guardrails_config: Any) -> Optional[RedactionConfig]:
    """The ``redaction`` entry of an agent's ``guardrails_config``, or None when off.

    Fails closed: once ``redaction`` is present and not explicitly disabled, a
    malformed entry protects every type rather than none. A configuration
    mistake must never switch the protection off without a word.
    """
    if not isinstance(guardrails_config, dict):
        return None
    entry = guardrails_config.get("redaction")
    if entry is None or entry is False:
        return None
    if not isinstance(entry, dict):
        if entry is not True:
            logger.warning(
                "[REDACTION] malformed config %r: every type is redacted", entry
            )
        return RedactionConfig(frozenset(ALL_TYPES))
    if _is_disabled(entry.get("enabled", True)):
        return None
    return RedactionConfig(_parse_types(entry.get("types")))


def _is_disabled(enabled: Any) -> bool:
    """Only an explicit false turns it off; anything else keeps it on."""
    return enabled is False or (
        isinstance(enabled, str) and enabled.strip().lower() == "false"
    )


def _is_known_type(name: Any) -> bool:
    return isinstance(name, str) and name in ALL_TYPES


def _parse_types(types: Any) -> frozenset[str]:
    """The known types listed, or every type when the list is absent or useless."""
    if types is None:
        return frozenset(ALL_TYPES)
    if not isinstance(types, list):
        logger.warning("[REDACTION] malformed types %r: every type is redacted", types)
        return frozenset(ALL_TYPES)
    known = frozenset(t for t in types if _is_known_type(t))
    unknown = [t for t in types if not _is_known_type(t)]
    if unknown:
        logger.warning("[REDACTION] unknown types %r ignored", unknown)
    if not known:
        logger.warning("[REDACTION] no known type in %r: every type is redacted", types)
        return frozenset(ALL_TYPES)
    return known


__all__ = [
    "ALL_TYPES",
    "PLACEHOLDER_RE",
    "RedactionConfig",
    "Redactor",
    "StreamRestorer",
    "UnknownPlaceholder",
    "parse_redaction_config",
    "restore_text",
    "restore_value",
    "session_key",
]
