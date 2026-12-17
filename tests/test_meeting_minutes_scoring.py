"""Banc meeting_minutes : le score compte-t-il ce qu'il annonce ? Aucun appel à un modèle."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PATH = Path(__file__).resolve().parents[1] / "bench" / "meeting_minutes" / "bench.py"
_SPEC = importlib.util.spec_from_file_location("meeting_minutes_bench", _PATH)
assert _SPEC and _SPEC.loader
bench = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bench)

REFERENCE = bench.load_reference()
MEETINGS = bench.load_meetings()


def _total(
    outputs: dict[str, Any] | None, *, only: str | None = None
) -> dict[str, Any]:
    counts = bench.empty_counts()
    for mid in MEETINGS:
        produced = outputs if outputs is None else outputs.get(mid, {"items": []})
        for key, value in bench.score_meeting(
            mid, REFERENCE, MEETINGS[mid], produced
        ).items():
            counts[key] += value
    return bench.summarize(counts, [1.0])


def _as_output(entry: dict[str, Any], **changes: Any) -> dict[str, Any]:
    item = {
        "kind": entry.get("kind", "action"),
        "line": entry["line"],
        "quote": entry["quote"],
        "label": entry["label"],
        "owners": entry.get("owners", []),
        "due": entry.get("due"),
    }
    item.update(changes)
    return item


def _perfect() -> dict[str, Any]:
    return {
        mid: {
            "items": [_as_output(r) for r in REFERENCE["items"] if r["meeting"] == mid],
            "jalons": [
                {"date": j["date"]} for j in REFERENCE["jalons"] if j["meeting"] == mid
            ],
        }
        for mid in MEETINGS
    }


def test_perfect_answer_scores_full() -> None:
    summary = _total(_perfect())
    assert summary["recall_principal"] == 1.0
    assert summary["recall_mineure"] == 1.0
    assert summary["precision"] == 1.0
    assert summary["trap_rate"] == 0.0
    assert summary["owner_accuracy"] == 1.0
    assert summary["due_accuracy"] == 1.0
    assert summary["jalon_recall"] == 1.0


def test_returning_only_traps_scores_zero_and_hits_every_trap() -> None:
    outputs = {
        mid: {
            "items": [
                _as_output(t, kind="action")
                for t in REFERENCE["non_items"]
                if t["meeting"] == mid
            ]
        }
        for mid in MEETINGS
    }
    summary = _total(outputs)
    assert summary["recall_principal"] == 0.0
    assert summary["precision"] == 0.0
    assert summary["trap_rate"] == 1.0


def test_invalid_json_counts_as_a_miss() -> None:
    summary = _total(None)
    assert summary["invalid_json_rate"] == 1.0
    assert summary["recall_principal"] == 0.0


def test_a_wrong_owner_or_due_is_counted_on_matched_items_only() -> None:
    outputs = _perfect()
    action = next(r for r in REFERENCE["items"] if r["id"] == "A01")
    items = outputs[action["meeting"]]["items"]
    index = next(i for i, it in enumerate(items) if it["line"] == action["line"])
    items[index] = _as_output(action, owners=["Quelqu'un D'autre"], due="2030-01-01")
    summary = _total(outputs)
    assert summary["recall_principal"] == 1.0
    assert summary["owner_accuracy"] < 1.0
    assert summary["due_accuracy"] < 1.0


def test_first_name_alone_resolves_to_the_participant() -> None:
    outputs = _perfect()
    action = next(r for r in REFERENCE["items"] if r["id"] == "A01")
    items = outputs[action["meeting"]]["items"]
    index = next(i for i, it in enumerate(items) if it["line"] == action["line"])
    items[index] = _as_output(action, owners=["Samir"])
    assert _total(outputs)["owner_accuracy"] == 1.0


def test_the_wrong_line_with_the_right_quote_still_matches() -> None:
    outputs = _perfect()
    action = next(r for r in REFERENCE["items"] if r["id"] == "A01")
    items = outputs[action["meeting"]]["items"]
    index = next(i for i, it in enumerate(items) if it["line"] == action["line"])
    items[index] = _as_output(action, line=action["line"] + 3)
    assert _total(outputs)["recall_principal"] == 1.0


def test_a_decision_is_not_matched_to_an_action() -> None:
    outputs = _perfect()
    action = next(r for r in REFERENCE["items"] if r["id"] == "A01")
    items = outputs[action["meeting"]]["items"]
    index = next(i for i, it in enumerate(items) if it["line"] == action["line"])
    items[index] = _as_output(action, kind="decision")
    assert _total(outputs)["recall_principal"] < 1.0


def test_parse_json_tolerates_text_around_the_object() -> None:
    assert bench.parse_json('Voici :\n```json\n{"items": []}\n```') == {"items": []}
    assert bench.parse_json("pas de json") is None
    assert bench.parse_json("[1, 2]") is None


def test_prompt_numbers_every_line_like_the_reference() -> None:
    mid = "m02"
    prompt = bench.build_prompt(mid, MEETINGS[mid], REFERENCE)
    for number, text in enumerate(MEETINGS[mid]["lines"], 1):
        assert f"[{mid}:{number}] {text}" in prompt


def test_prompt_does_not_leak_the_answer_key() -> None:
    prompt = bench.build_prompt("m02", MEETINGS["m02"], REFERENCE)
    for trap in REFERENCE["non_items"]:
        assert trap["why"] not in prompt


def test_scripted_answer_is_deterministic_and_valid_json() -> None:
    first = bench.scripted_answer("m04", REFERENCE, 0)
    assert first == bench.scripted_answer("m04", REFERENCE, 0)
    assert isinstance(json.loads(first)["items"], list)


def test_dev_and_eval_splits_do_not_overlap() -> None:
    assert set(bench.DEV) <= set(MEETINGS)
    assert len(set(MEETINGS) - set(bench.DEV)) == 12


def _replace_item(outputs: dict[str, Any], ref_id: str, **changes: Any) -> None:
    entry = next(r for r in REFERENCE["items"] if r["id"] == ref_id)
    items = outputs[entry["meeting"]]["items"]
    index = next(i for i, it in enumerate(items) if it["line"] == entry["line"])
    items[index] = _as_output(entry, **changes)


def test_an_order_answered_on_the_next_line_matches_either_line() -> None:
    outputs = _perfect()
    entry = next(r for r in REFERENCE["items"] if r["id"] == "A19")
    assert entry["lines"] == [entry["line"], entry["line"] + 1]
    _replace_item(
        outputs,
        "A19",
        line=entry["line"] + 1,
        quote="Je leur écris aujourd'hui",
        label="Relancer Moulex",
    )
    assert _total(outputs)["recall_principal"] == 1.0


def test_a_twin_of_a_found_action_is_ignored_not_counted_as_invented() -> None:
    outputs = _perfect()
    entry = next(r for r in REFERENCE["items"] if r["id"] == "A36")
    twin = _as_output(
        entry,
        line=entry["line"] + 1,
        quote="Je prépare le message",
        label="Préparer le message",
    )
    outputs[entry["meeting"]]["items"].append(twin)
    summary = _total(outputs)
    assert summary["precision"] == 1.0
    assert summary["duplicates"] == 1


def test_a_second_item_on_an_unrelated_line_is_still_invented() -> None:
    outputs = _perfect()
    entry = next(r for r in REFERENCE["items"] if r["id"] == "A36")
    stray = _as_output(
        entry, line=entry["line"] + 3, quote="rien à voir", label="autre chose"
    )
    outputs[entry["meeting"]]["items"].append(stray)
    summary = _total(outputs)
    assert summary["precision"] < 1.0
    assert summary["duplicates"] == 0
