"""Contrôle de la référence du banc meeting_minutes, sans appel à un modèle."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterator

import pytest

pytestmark = pytest.mark.unit

DATA = Path(__file__).resolve().parents[1] / "bench" / "meeting_minutes" / "data"
SECTIONS = ("items", "jalons", "non_items")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\u2019", "'")).strip().lower()


@pytest.fixture(scope="module")
def reference() -> dict[str, Any]:
    path = DATA / "reference_extraction.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def transcripts() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in sorted((DATA / "reunions").glob("*.md")):
        match = re.search(r"_(m\d+)_", path.name)
        assert match, f"nom de fichier inattendu : {path.name}"
        out[match.group(1)] = path.read_text(encoding="utf-8").split("\n")
    return out


def _entries(reference: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for section in SECTIONS:
        yield from reference.get(section, [])


def test_every_quote_is_on_its_line(
    reference: dict[str, Any], transcripts: dict[str, list[str]]
) -> None:
    bad = []
    for entry in _entries(reference):
        lines = transcripts[entry["meeting"]]
        line = entry["line"]
        found = 1 <= line <= len(lines) and _norm(entry["quote"]) in _norm(
            lines[line - 1]
        )
        if not found:
            bad.append((entry["id"], entry["meeting"], line))
    assert not bad, f"citations absentes de leur ligne : {bad}"


def test_ids_are_unique(reference: dict[str, Any]) -> None:
    ids = [entry["id"] for entry in _entries(reference)]
    assert len(ids) == len(set(ids))


def test_links_point_to_earlier_entries(reference: dict[str, Any]) -> None:
    by_id = {entry["id"]: entry for entry in reference["items"]}
    for entry in reference["items"]:
        for key in ("reminder_of", "supersedes"):
            target = entry.get(key)
            if target is None:
                continue
            assert target in by_id, f"{entry['id']}.{key} -> {target} inconnu"
            assert (
                by_id[target]["meeting"] < entry["meeting"]
            ), f"{entry['id']}.{key} doit viser une réunion antérieure"


def test_every_meeting_has_a_transcript(
    reference: dict[str, Any], transcripts: dict[str, list[str]]
) -> None:
    used = {entry["meeting"] for entry in _entries(reference)}
    assert used <= set(transcripts)


def test_accepted_lines_contain_the_main_line_and_exist(
    reference: dict[str, Any], transcripts: dict[str, list[str]]
) -> None:
    for entry in reference["items"]:
        lines = entry.get("lines")
        if not lines:
            continue
        assert entry["line"] in lines, entry["id"]
        assert max(lines) <= len(transcripts[entry["meeting"]]), entry["id"]
