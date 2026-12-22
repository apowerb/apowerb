"""What an agent sends its model provider holds no personal data, once asked.

These tests hold the guarantees of ``apowerb.core.redaction``:

- each type is found, and its look-alikes are not (a SIRET passes Luhn like a
  card, an order id looks like a phone);
- a value keeps the same placeholder across calls, and two sessions do not
  share placeholders;
- restoring gives back the exact value, and refuses a placeholder that stands
  for nothing when the result is about to reach a real system;
- a placeholder split across streamed chunks is restored whole;
- a malformed configuration protects more, never less.

Test values are public test data (card test numbers, the IBAN example of
French banks, the INSEE example SIRET) or fake: none belongs to anyone.
"""

import time

import pytest

from apowerb.core.redaction import (
    ALL_TYPES,
    PLACEHOLDER_RE,
    Redactor,
    StreamRestorer,
    UnknownPlaceholder,
    parse_redaction_config,
    restore_text,
    restore_value,
    session_key,
)

KEY = session_key("server-secret-for-tests", "session_1")


def _redactor(types=ALL_TYPES) -> Redactor:
    return Redactor(KEY, types)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind, value",
    [
        ("email", "marie.dupont@acme.fr"),
        ("email", "first+tag@sub.example.co.uk"),
        ("phone", "+33 6 12 34 56 78"),
        ("phone", "+14155552671"),
        ("phone", "06 12 34 56 78"),
        ("phone", "06.12.34.56.78"),
        ("phone", "0612345678"),
        ("iban", "FR7630006000011234567890189"),
        ("iban", "FR76 3000 6000 0112 3456 7890 189"),
        ("card", "4111111111111111"),
        ("card", "4111 1111 1111 1111"),
        ("card", "378282246310005"),
        ("card", "5555-5555-5555-4444"),
        ("secret", "ghp_" + "x" * 24),
        ("secret", "sk-" + "x" * 24),
    ],
)
def test_each_type_is_replaced_by_its_placeholder(kind, value):
    redacted = _redactor().redact_text(f"value: {value} end")
    assert value not in redacted
    assert f"[{kind.upper()}_" in redacted
    assert redacted.startswith("value: ") and redacted.endswith(" end")


@pytest.mark.parametrize(
    "text",
    [
        "SIRET 73282932000074",  # passes Luhn, 14 digits: not a card
        "SIREN 732829320",
        "order CMD-0612345678",  # prefixed id, not a phone
        "invoice 2026-12-21 for 1234567.89 EUR",
        "FR7630006000011234567890188",  # IBAN with a wrong checksum
        "4111111111111112",  # fails Luhn
        "version 1.2.3, port 8080, user@localhost",
    ],
)
def test_look_alikes_are_left_alone(text):
    assert _redactor().redact_text(text) == text


def test_only_the_configured_types_are_replaced():
    text = "marie@acme.fr / 06 12 34 56 78"
    redacted = _redactor(["email"]).redact_text(text)
    assert "marie@acme.fr" not in redacted
    assert "06 12 34 56 78" in redacted


def test_a_password_assignment_loses_its_value_but_keeps_its_name():
    redacted = _redactor().redact_text("connect with password=hunter2xyz please")
    assert "hunter2xyz" not in redacted
    assert "password=[SECRET_" in redacted


def test_a_password_given_as_a_command_line_option_is_hidden():
    redacted = _redactor().redact_text("mysql --password=hunter2xyz -h db")
    assert "hunter2xyz" not in redacted
    assert "--password=[SECRET_" in redacted


@pytest.mark.parametrize(
    "text",
    [
        "ERROR: password=hunter2xyz",
        "url=https://h/?token=hunter2xyz",
        "--env=DB_PASSWORD=hunter2xyz",
        '{"db_password": "hunter2xyz"}',
        '{"password": "a \\"quoted\\" hunter2xyz"}',
        'password="hunter2xyz',
        "ValueError: password: secret: hunter2xyz",
        "missing field 'password': api_key: hunter2xyz",
        'password: "api_key": "hunter2xyz"',
    ],
    ids=[
        "log-level",
        "url",
        "nested-option",
        "json",
        "escaped-quotes",
        "cut-short",
        "secret-name-after-another",
        "quoted-name-then-another",
        "quoted-name-after-another",
    ],
)
def test_a_secret_is_found_wherever_its_name_stands(text):
    redactor = _redactor()
    redacted = redactor.redact_text(text)
    assert "hunter2xyz" not in redacted
    assert redactor.redact_text(redacted) == redacted
    assert restore_text(redacted, redactor.mapping) == text


def test_a_secret_holding_an_equals_sign_is_hidden_whole():
    redactor = _redactor()
    redactor.redact_text("password=ab=cd")
    assert list(redactor.mapping.values()) == ["ab=cd"]


def test_json_text_keeps_its_shape():
    # An object under a secret name is not a value: its brace must stay.
    text = '{"token": {"count": 5}, "password": "", "code": "FR"}'
    assert _redactor().redact_text(text) == text


def test_business_codes_are_not_mistaken_for_secrets():
    data = {"code": "FR", "key": "name", "session": "s-42", "signature": "Best, Marie"}
    assert _redactor().redact_value(data) == data


def test_keys_tell_what_a_value_is():
    redacted = _redactor().redact_value(
        {"workPhone": "555 0100 22", "password": "plain words", "mobile": "N/A"}
    )
    assert redacted["workPhone"].startswith("[PHONE_")
    assert redacted["password"].startswith("[SECRET_")
    assert redacted["mobile"] == "N/A"


def test_a_phone_read_as_a_decimal_by_pandas_is_still_hidden():
    # A phone column with an empty cell comes out of pandas as floats.
    redactor = _redactor()
    redacted = redactor.redact_value({"phone": 612345678.0, "mobile": None})
    assert redacted["phone"] == redactor.redact_value({"phone": 612345678})["phone"]
    assert redacted["phone"].startswith("[PHONE_")
    assert redactor.redact_value({"phone": 12.5}) == {"phone": 12.5}


def test_a_placeholder_does_not_shield_the_rest_of_a_secret():
    # A placeholder in a password must not leave the text around it in clear.
    redactor = _redactor()
    redacted = redactor.redact_value({"password": "[SECRET_deadbeef]hunter2 x"})
    assert "hunter2" not in redacted["password"]
    assert redacted["password"].startswith("[SECRET_deadbeef][SECRET_")
    assert restore_value(redacted, redactor.mapping) == {
        "password": "[SECRET_deadbeef]hunter2 x"
    }
    # Already redacted, it stays as it is.
    assert redactor.redact_value(redacted) == redacted


def test_nested_tool_results_are_walked_and_not_mutated():
    result = {
        "contacts": [
            {"email": "a@acme.fr", "phone": 33612345678, "id": 7, "vip": True}
        ],
        "by_email": {"b@acme.fr": {"total": 3}},
    }
    redacted = _redactor().redact_value(result)
    contact = redacted["contacts"][0]
    assert contact["email"].startswith("[EMAIL_")
    assert contact["phone"].startswith("[PHONE_")
    assert contact["id"] == 7 and contact["vip"] is True
    assert all(k.startswith("[EMAIL_") for k in redacted["by_email"])
    assert result["contacts"][0]["email"] == "a@acme.fr"


# ---------------------------------------------------------------------------
# Placeholders
# ---------------------------------------------------------------------------


def test_a_value_keeps_its_placeholder_across_calls_and_spellings():
    redactor = _redactor()
    first = redactor.redact_text("Marie.Dupont@Acme.fr")
    assert redactor.redact_text("marie.dupont@acme.fr") == first
    assert _redactor().redact_text("06 12 34 56 78") == _redactor().redact_text(
        "0612345678"
    )


def test_two_sessions_do_not_share_placeholders():
    other = Redactor(session_key("server-secret-for-tests", "session_2"))
    assert other.redact_text("marie@acme.fr") != _redactor().redact_text(
        "marie@acme.fr"
    )


def test_placeholders_have_eight_hex_characters():
    token = _redactor().redact_text("marie@acme.fr")
    assert PLACEHOLDER_RE.fullmatch(token)
    assert len(token) == len("[EMAIL_]") + 8


def test_redacting_twice_changes_nothing():
    redactor = _redactor()
    once = redactor.redact_text("write to marie@acme.fr or call +33 6 12 34 56 78")
    assert redactor.redact_text(once) == once
    assert redactor.redact_value({"phone": once}) == {"phone": once}


# ---------------------------------------------------------------------------
# Restoring
# ---------------------------------------------------------------------------


def test_restoring_gives_back_the_exact_values():
    redactor = _redactor()
    original = {
        "to": "marie@acme.fr",
        "body": "IBAN FR76 3000 6000 0112 3456 7890 189, merci",
    }
    redacted = redactor.redact_value(original)
    assert restore_value(redacted, redactor.mapping, strict=True) == original


def test_strict_restoring_refuses_a_placeholder_that_stands_for_nothing():
    redactor = _redactor()
    known = redactor.redact_text("marie@acme.fr")
    with pytest.raises(UnknownPlaceholder) as error:
        restore_value(
            {"to": "[EMAIL_00000000]", "cc": known}, redactor.mapping, strict=True
        )
    assert error.value.placeholders == ["[EMAIL_00000000]"]


@pytest.mark.parametrize("rewrite", [str.upper, str.lower])
def test_a_placeholder_rewritten_in_another_case_is_still_a_placeholder(rewrite):
    # A model may echo [EMAIL_3f9a1c2b] as [EMAIL_3F9A1C2B]: the tool must get
    # the real value, and an unknown one must still be refused, never passed on.
    redactor = _redactor()
    token = redactor.redact_text("marie@acme.fr")
    assert restore_value({"to": rewrite(token)}, redactor.mapping, strict=True) == {
        "to": "marie@acme.fr"
    }
    with pytest.raises(UnknownPlaceholder):
        restore_value({"to": rewrite("[EMAIL_0000abcd]")}, {}, strict=True)
    stream = StreamRestorer(redactor.mapping)
    cut = len(token) - 2  # the first chunk holds rewritten hex
    out = stream.feed("to " + rewrite(token)[:cut]) + stream.feed(rewrite(token)[cut:])
    assert out == "to marie@acme.fr"


def test_strict_restoring_walks_lists():
    # send_email(to=[...]): a placeholder in a list must not reach the tool.
    redactor = _redactor()
    token = redactor.redact_text("marie@acme.fr")
    assert restore_value({"to": [token]}, redactor.mapping, strict=True) == {
        "to": ["marie@acme.fr"]
    }
    with pytest.raises(UnknownPlaceholder) as error:
        restore_value(
            {"to": [token, "[EMAIL_00000000]"]}, redactor.mapping, strict=True
        )
    assert error.value.placeholders == ["[EMAIL_00000000]"]


def test_lenient_restoring_leaves_an_unknown_placeholder_as_it_is():
    assert restore_text("see [EMAIL_00000000]", {}) == "see [EMAIL_00000000]"


def test_only_exact_placeholders_are_restored():
    redactor = _redactor()
    token = redactor.redact_text("marie@acme.fr")
    tampered = token.replace("[", "[ ").lower()
    assert restore_text(tampered, redactor.mapping) == tampered


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cut", range(1, 16))
def test_a_placeholder_split_across_chunks_is_restored_whole(cut):
    redactor = _redactor()
    text = "Sent to " + redactor.redact_text("marie@acme.fr") + " today."
    split_at = len("Sent to ") + cut
    stream = StreamRestorer(redactor.mapping)
    out = stream.feed(text[:split_at]) + stream.feed(text[split_at:]) + stream.flush()
    assert out == "Sent to marie@acme.fr today."


def test_a_bracket_that_is_not_a_placeholder_is_released():
    stream = StreamRestorer({})
    assert stream.feed("see [") == "see "
    assert stream.feed("note] here") == "[note] here"
    assert stream.feed("end [x") == "end [x"
    assert stream.flush() == ""


def test_flush_releases_what_was_held_back():
    stream = StreamRestorer({})
    assert stream.feed("tail [EMA") == "tail "
    assert stream.flush() == "[EMA"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        None,
        {},
        {"blocked_terms": ["x"]},
        {"redaction": None},
        {"redaction": False},
        {"redaction": {"enabled": False}},
        {"redaction": {"enabled": "false"}},
    ],
)
def test_redaction_is_off_unless_asked(config):
    assert parse_redaction_config(config) is None


def test_the_configured_types_are_kept():
    config = parse_redaction_config(
        {"redaction": {"enabled": True, "types": ["email", "iban"]}}
    )
    assert config is not None and config.types == {"email", "iban"}


@pytest.mark.parametrize(
    "entry",
    [
        True,
        "yes",
        {"enabled": True},
        {},
        {"types": "email"},
        {"types": ["names"]},
        {"types": [{"a": 1}]},
        {"types": [["email"]]},
    ],
)
def test_a_malformed_or_partial_config_protects_every_type(entry):
    config = parse_redaction_config({"redaction": entry})
    assert config is not None and config.types == set(ALL_TYPES)


def test_unknown_types_are_dropped_and_known_ones_kept():
    config = parse_redaction_config({"redaction": {"types": ["email", "names"]}})
    assert config is not None and config.types == {"email"}


# ---------------------------------------------------------------------------
# Values next to other text, other spellings, and long inputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, value",
    [
        ("card 4111 1111 1111 1111 12/27", "4111 1111 1111 1111"),
        ("card 4111-1111-1111-1111-123", "4111-1111-1111-1111"),
        ("ES91 2100 0418 4502 0005 1332 PAYE", "ES91 2100 0418 4502 0005 1332"),
        ("ES9121000418450200051332 1234", "ES9121000418450200051332"),
    ],
)
def test_a_value_followed_by_more_text_is_still_found(text, value):
    redacted = _redactor().redact_text(text)
    assert value not in redacted
    assert PLACEHOLDER_RE.search(redacted)


def test_a_long_digit_run_is_not_carved_into_a_card():
    # 19 digits whose 16-digit prefix passes Visa and Luhn: one identifier.
    assert _redactor().redact_text("tracking 4111111111111111999") == (
        "tracking 4111111111111111999"
    )


@pytest.mark.parametrize(
    "text, value",
    [
        ("contact élodie@acme.fr", "élodie@acme.fr"),
        ("from andré.dupont@acme.fr", "andré.dupont@acme.fr"),
        ("0612345678/0698765432", "0698765432"),
    ],
)
def test_accented_emails_and_slash_separated_phones_are_found(text, value):
    assert value not in _redactor().redact_text(text)


@pytest.mark.parametrize(
    "key", ["db_password", "private_key", "userPassword", "X-Api-Key", "access_token"]
)
def test_credential_like_keys_hide_their_value(key):
    assert _redactor().redact_value({key: "plain words"})[key].startswith("[SECRET_")


@pytest.mark.parametrize(
    "key", ["max_tokens", "tokens_used", "headphone", "microphone"]
)
def test_keys_that_only_look_sensitive_are_left_alone(key):
    assert _redactor().redact_value({key: "1234567890"}) == {key: "1234567890"}


def test_a_list_keeps_the_key_that_holds_it():
    redacted = _redactor().redact_value(
        {"phones": ["555 0100 22", "555 0100 23"], "password": ["hunter2"]}
    )
    assert all(p.startswith("[PHONE_") for p in redacted["phones"])
    assert redacted["password"][0].startswith("[SECRET_")


def test_two_spellings_as_dict_keys_stay_two_keys():
    redactor = _redactor()
    redacted = redactor.redact_value({"a@acme.fr": 1, "A@ACME.FR": 2})
    assert len(redacted) == 2
    assert restore_value(redacted, redactor.mapping, strict=True) == {
        "a@acme.fr": 1,
        "A@ACME.FR": 2,
    }


def test_a_key_and_its_value_in_two_spellings_share_one_placeholder():
    redactor = _redactor()
    redacted = redactor.redact_value({"marie@acme.fr": "Marie@Acme.fr"})
    assert list(redacted) == list(redacted.values())


def test_a_placeholder_collision_never_restores_the_wrong_value():
    redactor = _redactor()
    taken = redactor.redact_text("marie@acme.fr")
    # Pretend another value already holds that placeholder.
    redactor.mapping[taken] = "someone.else@acme.fr"
    second = redactor.redact_text("marie@acme.fr")
    assert second != taken
    assert restore_text(second, redactor.mapping) == "marie@acme.fr"


def test_a_short_server_secret_is_refused():
    with pytest.raises(ValueError):
        session_key("", "session_1")


_MEGABYTE_INPUTS = {
    "letters": "a" * 1_000_000,
    "percent-signs": "%" * 1_000_000,
    "spaced-digits": "1 " * 500_000,
    "at-signs": "@" * 1_000_000,
    "brackets": "[" * 1_000_000,
    "long-key-names": ("password" * 10 + " ") * 10_000,
    "dashed-names": "a-" * 500_000,
    "names-and-digits": "a1" * 500_000,
    "assignments": "a:" * 500_000,
    "secret-names": "password:" * 110_000,
    "open-quotes": "password=\"'" * 90_000,
    "names-then-spaces": ("a-" * 32 + " " * 4000) * 250,
}


# A quadratic scan of a megabyte takes hours; a few seconds is a loose bound
# that still tells them apart on a slow CI runner.
@pytest.mark.parametrize("text", _MEGABYTE_INPUTS.values(), ids=_MEGABYTE_INPUTS.keys())
def test_a_megabyte_of_adversarial_text_is_redacted_in_linear_time(text):
    started = time.perf_counter()
    _redactor().redact_text(text)
    assert time.perf_counter() - started < 5.0


def test_a_value_right_after_a_placeholder_is_still_redacted():
    # A placeholder ending where a value starts: the value is not inside it.
    assert "marie" not in _redactor().redact_text("[EMAIL_deadbeef]marie@acme.fr")


def test_a_value_reaching_into_a_placeholder_is_left_alone():
    # Redacting this again must change nothing: the secret ends inside the
    # placeholder already there.
    text = "0612345678password=api_key=password=[SECRET_00000000] "
    redactor = _redactor()
    once = redactor.redact_text(text)
    assert redactor.redact_text(once) == once


def test_a_megabyte_full_of_values_is_redacted_in_linear_time():
    # A SQL result of 60,000 contacts: each replacement must not rebuild the
    # whole text, nor each match be compared with every placeholder already
    # in it -- the history is redacted again on every model call.
    text = " ".join(f"user{i}@acme.fr" for i in range(60_000))
    redactor = _redactor()
    started = time.perf_counter()
    once = redactor.redact_text(text)
    redactor.redact_text(once + " " + text)
    assert time.perf_counter() - started < 5.0
    assert "@acme.fr" not in once
    assert len(redactor.mapping) == 60_000
