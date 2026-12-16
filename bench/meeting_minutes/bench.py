"""Banc de l'extraction de comptes rendus : quel modèle retrouve décisions et actions ?

Un modèle est Go si, sur les 12 réunions d'évaluation, il atteint à la fois :
rappel des éléments principaux >= 85 %, précision >= 80 %, pièges déclenchés
<= 10 %, bon responsable >= 90 % des actions retrouvées et latence p95 < 15 s
(seuils fixés avant le premier passage, voir README.md).

Les 20 réunions sont fictives. La correction (``data/reference_extraction.json``)
est écrite à la main, sans modèle, et figée avant tout appel. Le modèle renvoie
chaque élément avec sa réunion, sa ligne et une citation recopiée : l'appariement
se fait sur la ligne ou sur le recouvrement de la citation, sans juge LLM.

Séparation stricte : le prompt se règle sur les réunions de développement
(``--split dev``, le défaut). Le verdict ne vient que de ``--split eval``.

Avec ``--model scripted``, le « modèle » rend la correction avec un peu de bruit :
il prouve la tuyauterie et le calcul des scores, JAMAIS la qualité d'un modèle.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import math
import random
import re
import statistics
import sys
import time
import os
import unicodedata
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
TODAY = dt.datetime.now(dt.UTC).date().isoformat()
DATA = HERE / "data"

DEV = ("m02", "m04", "m06", "m09", "m12", "m14", "m16", "m18")
PROMPT_VERSION = "v3"  # v1 : premier jet ; v2 : règles tirées de dev ; v3 : voir README

# Seuils du README, fixés avant le premier passage.
GO = {
    "recall_principal": 0.85,
    "precision": 0.80,
    "trap_rate": 0.10,  # plafond
    "owner_accuracy": 0.90,
    "p95_latency_s": 15.0,  # plafond
}
LEVEL = {"principale": "principal", "mineure": "mineure"}
MATCH_OVERLAP = 0.6  # part des mots de la citation de référence retrouvée

SYSTEM = (
    "Tu extrais les décisions et les actions d'un compte rendu de réunion. "
    "Tu réponds uniquement par un objet JSON valide, sans texte autour."
)

PROMPT = """Voici la transcription d'une réunion. Chaque ligne commence par son repère [réunion:ligne].

Définitions :
- décision : {decision}
- action : {action}
Règles :
- Ne retiens que ce qui est ferme : pas une intention vague, pas l'annonce d'une
  décision future, pas une proposition refusée, pas un maintien provisoire ou
  sous réserve.
- Retenir une option et en écarter une autre sont deux décisions distinctes, même
  dites dans la même phrase : un élément par choix.
- Les engagements courts comptent dès qu'une personne nommée s'engage, même sans
  échéance.
- Un changement de date officielle d'un jalon (T1, SOP...) se note dans « jalons ».
  S'il résulte d'une décision formelle prise en réunion, il se note aussi dans
  « items » comme décision ; sinon, jamais dans « items ». Une date simplement
  confirmée, ou la date d'une prochaine réunion, n'est ni un jalon ni une décision.
- Résous les dates relatives (« vendredi », « la semaine du 7 ») à partir de la
  date de la réunion.
- Utilise le nom complet des personnes tel qu'il figure dans la liste des
  participants.

Réponds avec ce JSON :
{{
  "items": [
    {{"kind": "decision" ou "action", "line": numéro de ligne, "quote": "citation recopiée mot pour mot",
      "label": "formulation courte", "owners": ["nom complet"] (actions seulement),
      "due": "AAAA-MM-JJ" ou null}}
  ],
  "jalons": [
    {{"label": "nom du jalon", "date": "AAAA-MM-JJ", "line": numéro de ligne, "quote": "citation"}}
  ]
}}
Les jalons sont les changements de date officielle d'un jalon du projet (T1, SOP...).

Transcription :
{transcript}
"""


# --------------------------------------------------------------------------- #
# Données
# --------------------------------------------------------------------------- #


def load_reference() -> dict[str, Any]:
    path = DATA / "reference_extraction.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_meetings() -> dict[str, dict[str, Any]]:
    meetings: dict[str, dict[str, Any]] = {}
    for path in sorted((DATA / "reunions").glob("*.md")):
        match = re.search(r"_(m\d+)_", path.name)
        if not match:
            continue
        mid = match.group(1)
        lines = path.read_text(encoding="utf-8").rstrip("\n").split("\n")
        header = {}
        for line in lines:
            head = re.match(r"# (\w+): (.*)", line)
            if head:
                header[head.group(1)] = head.group(2)
        meetings[mid] = {
            "lines": lines,
            "date": header.get("date", ""),
            "participants": [
                p.strip()
                for p in header.get("participants", "").split(",")
                if p.strip()
            ],
        }
    return meetings


def numbered(mid: str, lines: list[str]) -> str:
    return "\n".join(f"[{mid}:{n}] {line}" for n, line in enumerate(lines, 1))


def build_prompt(mid: str, meeting: dict[str, Any], reference: dict[str, Any]) -> str:
    defs = reference["definitions"]
    return PROMPT.format(
        decision=defs["decision"],
        action=defs["action"],
        transcript=numbered(mid, meeting["lines"]),
    )


# --------------------------------------------------------------------------- #
# Appariement et score (aucun appel à un modèle)
# --------------------------------------------------------------------------- #


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("’", "'"))
    return text.encode("ascii", "ignore").decode().lower()


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{2,}", _fold(text)))


def _overlap(candidate: str, reference: str) -> float:
    """Part des mots de ``reference`` que l'on retrouve dans ``candidate``."""
    ref = _tokens(reference)
    return len(ref & _tokens(candidate)) / len(ref) if ref else 0.0


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _affinity(item: dict[str, Any], ref: dict[str, Any]) -> float | None:
    """Force du lien entre un élément du modèle et une entrée de référence.

    ``lines`` liste les lignes acceptées quand une action tient sur un ordre et
    sur la réponse de la personne en charge (sinon, seulement ``line``).
    """
    same_line = _as_int(item.get("line")) in (ref.get("lines") or [ref["line"]])
    overlap = _overlap(str(item.get("quote", "")), ref["quote"])
    if not (same_line or overlap >= MATCH_OVERLAP):
        return None
    label = _overlap(str(item.get("label", "")), ref.get("label", ""))
    return (0.5 if same_line else 0.0) + overlap + 0.5 * label


def _resolve(name: str, participants: list[str]) -> str:
    """Ramène « Marc » ou « Delattre » au nom complet quand c'est sans ambiguïté."""
    tokens = _tokens(name)
    hits = [p for p in participants if tokens and tokens <= _tokens(p)]
    return _fold(hits[0]) if len(hits) == 1 else _fold(name).strip()


def _owners(raw: Any, participants: list[str]) -> set[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return set()
    return {_resolve(str(o), participants) for o in raw if str(o).strip()}


def empty_counts() -> dict[str, int]:
    keys = (
        "returned", "matched", "ref_total",
        "principal_total", "principal_found", "mineure_total", "mineure_found",
        "traps_total", "traps_hit", "owner_n", "owner_ok", "due_n", "due_ok",
        "jalon_total", "jalon_found", "jalon_spurious", "invalid_json", "calls",
        "duplicates",
    )  # fmt: skip
    return dict.fromkeys(keys, 0)


def score_meeting(
    mid: str,
    reference: dict[str, Any],
    meeting: dict[str, Any],
    produced: dict[str, Any] | None,
) -> dict[str, int]:
    """Compte ce que le modèle a retrouvé dans une réunion. ``produced`` est son JSON."""
    counts = empty_counts()
    counts["calls"] = 1
    refs = [r for r in reference["items"] if r["meeting"] == mid]
    traps = [t for t in reference["non_items"] if t["meeting"] == mid]
    jalons = [j for j in reference["jalons"] if j["meeting"] == mid]
    counts["ref_total"] = len(refs)
    counts["traps_total"] = len(traps)
    counts["jalon_total"] = len(jalons)
    for ref in refs:
        counts[f"{LEVEL[ref['importance']]}_total"] += 1

    if produced is None:
        counts["invalid_json"] = 1
        return counts

    items = [i for i in produced.get("items") or [] if isinstance(i, dict)]
    counts["returned"] = len(items)

    pairs = []
    for ri, ref in enumerate(refs):
        for mi, item in enumerate(items):
            if item.get("kind") != ref["kind"]:
                continue
            strength = _affinity(item, ref)
            if strength is not None:
                pairs.append((strength, ri, mi))
    used_refs: set[int] = set()
    used_items: set[int] = set()
    for _, ri, mi in sorted(pairs, reverse=True):
        if ri in used_refs or mi in used_items:
            continue
        used_refs.add(ri)
        used_items.add(mi)
        ref, item = refs[ri], items[mi]
        counts["matched"] += 1
        counts[f"{LEVEL[ref['importance']]}_found"] += 1
        if ref["kind"] == "action":
            counts["owner_n"] += 1
            wanted = _owners(ref["owners"], meeting["participants"])
            if _owners(item.get("owners"), meeting["participants"]) == wanted:
                counts["owner_ok"] += 1
            if ref.get("due"):
                counts["due_n"] += 1
                if item.get("due") == ref["due"]:
                    counts["due_ok"] += 1

    # Un élément en plus qui vise une action déjà retrouvée est un doublon : il ne
    # compte ni comme trouvaille ni comme invention.
    leftovers = []
    for mi, item in enumerate(items):
        if mi in used_items:
            continue
        twin = any(
            item.get("kind") == refs[ri]["kind"]
            and _affinity(item, refs[ri]) is not None
            for ri in used_refs
        )
        if twin:
            counts["duplicates"] += 1
        else:
            leftovers.append(item)
    counts["returned"] -= counts["duplicates"]
    for trap in traps:
        if any(_affinity(item, trap) is not None for item in leftovers):
            counts["traps_hit"] += 1

    produced_jalons = [j for j in produced.get("jalons") or [] if isinstance(j, dict)]
    ref_dates = {j["date"] for j in jalons}
    for jalon in jalons:
        if any(j.get("date") == jalon["date"] for j in produced_jalons):
            counts["jalon_found"] += 1
    counts["jalon_spurious"] = sum(
        1 for j in produced_jalons if j.get("date") not in ref_dates
    )
    return counts


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def summarize(counts: dict[str, int], latencies: list[float]) -> dict[str, Any]:
    lat = sorted(latencies)
    p95 = lat[max(0, math.ceil(0.95 * len(lat)) - 1)] if lat else None
    return {
        "recall_principal": _ratio(
            counts["principal_found"], counts["principal_total"]
        ),
        "recall_mineure": _ratio(counts["mineure_found"], counts["mineure_total"]),
        "precision": _ratio(counts["matched"], counts["returned"]),
        "trap_rate": _ratio(counts["traps_hit"], counts["traps_total"]),
        "owner_accuracy": _ratio(counts["owner_ok"], counts["owner_n"]),
        "due_accuracy": _ratio(counts["due_ok"], counts["due_n"]),
        "jalon_recall": _ratio(counts["jalon_found"], counts["jalon_total"]),
        "jalon_spurious_per_call": _ratio(counts["jalon_spurious"], counts["calls"]),
        "invalid_json_rate": _ratio(counts["invalid_json"], counts["calls"]),
        "duplicates": counts["duplicates"],
        "median_latency_s": round(statistics.median(lat), 2) if lat else None,
        "p95_latency_s": round(p95, 2) if p95 is not None else None,
    }


def verdict(summary: dict[str, Any]) -> dict[str, bool]:
    def at_least(key: str) -> bool:
        return summary[key] is not None and summary[key] >= GO[key]

    def at_most(key: str) -> bool:
        return summary[key] is not None and summary[key] <= GO[key]

    return {
        "recall_principal": at_least("recall_principal"),
        "precision": at_least("precision"),
        "trap_rate": at_most("trap_rate"),
        "owner_accuracy": at_least("owner_accuracy"),
        "p95_latency_s": at_most("p95_latency_s"),
    }


# --------------------------------------------------------------------------- #
# Modèles
# --------------------------------------------------------------------------- #


def parse_json(text: str) -> dict[str, Any] | None:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def scripted_answer(mid: str, reference: dict[str, Any], seed: int) -> str:
    """Rend la correction avec du bruit : plomberie seulement, ne mesure rien."""
    rnd = random.Random(f"{seed}-{mid}")
    items: list[dict[str, Any]] = []
    for ref in reference["items"]:
        if ref["meeting"] != mid:
            continue
        if rnd.random() < (0.4 if ref["importance"] == "mineure" else 0.08):
            continue  # oubli
        owners = ref.get("owners") or []
        if ref["kind"] == "action" and rnd.random() < 0.1:
            owners = ["Personne Inconnue"]
        items.append(
            {"kind": ref["kind"], "line": ref["line"], "quote": ref["quote"],
             "label": ref["label"], "owners": owners, "due": ref.get("due")}
        )  # fmt: skip
    for trap in reference["non_items"]:
        if trap["meeting"] == mid and rnd.random() < 0.3:
            items.append(
                {"kind": "decision", "line": trap["line"], "quote": trap["quote"],
                 "label": trap["label"], "owners": [], "due": None}
            )  # fmt: skip
    jalons = [
        {"label": j["label"], "date": j["date"], "line": j["line"], "quote": j["quote"]}
        for j in reference["jalons"]
        if j["meeting"] == mid
    ]
    return json.dumps({"items": items, "jalons": jalons}, ensure_ascii=False)


def _cost_usd(model: str, tokens_in: int, tokens_out: int) -> float | None:
    import litellm

    try:
        prompt, completion = litellm.cost_per_token(
            model=model, prompt_tokens=tokens_in, completion_tokens=tokens_out
        )
        return float(prompt + completion)
    except Exception:  # noqa: BLE001 - modèle absent de la grille de litellm
        return None


async def ask_model(model: str, prompt: str, timeout: float) -> dict[str, Any]:
    import litellm

    litellm.drop_params = True  # certains modèles refusent temperature=0
    started = time.perf_counter()
    try:
        response = await litellm.acompletion(
            model=model,
            messages=[
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - un échec compte comme un raté, latence comprise
        return {"text": "", "error": type(exc).__name__, "latency_s": time.perf_counter() - started,
                "tokens_in": 0, "tokens_out": 0, "cost_usd": None}  # fmt: skip
    usage = getattr(response, "usage", None)
    tokens_in = int(getattr(usage, "prompt_tokens", 0) or 0)
    tokens_out = int(getattr(usage, "completion_tokens", 0) or 0)
    return {
        "text": response.choices[0].message.content or "",
        "error": None,
        "latency_s": time.perf_counter() - started,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": _cost_usd(model, tokens_in, tokens_out),
    }


REPLI = "n'ai pas reussi a formuler"  # message de secours d'apowerb (tour vide)


def _post(url: str, data: bytes, headers: dict[str, str], timeout: float) -> str:
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return response.read().decode("utf-8")


def agent_settings() -> tuple[str, str, str]:
    base = os.environ.get("APOWERB_URL", "http://localhost:8000").rstrip("/")
    email = os.environ.get("APOWERB_EMAIL", "")
    password = os.environ.get("APOWERB_PASSWORD", "")
    if not (email and password):
        raise SystemExit(
            "--agent demande APOWERB_EMAIL et APOWERB_PASSWORD (et APOWERB_URL)"
        )
    return base, email, password


def agent_login(base: str, email: str, password: str, timeout: float) -> str:
    form = urllib.parse.urlencode({"username": email, "password": password}).encode()
    header = {"Content-Type": "application/x-www-form-urlencoded"}
    return str(
        json.loads(_post(f"{base}/api/auth/token", form, header, timeout))[
            "access_token"
        ]
    )


def ask_agent(
    base: str,
    token: str,
    email: str,
    agent: str,
    prompt: str,
    timeout: float,
    model: str,
) -> dict[str, Any]:
    """Même prompt que pour le modèle seul, mais envoyé à un agent apowerb."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    ident = {
        "agent_name": agent,
        "user_id": email,
        "session_id": f"bench-{uuid.uuid4().hex[:12]}",
    }
    failed = {"text": "", "latency_s": 0.0, "tokens_in": 0, "tokens_out": 0,
              "thought_tokens": 0, "cost_usd": None}  # fmt: skip
    started = time.perf_counter()
    try:
        _post(f"{base}/api/adk/sessions", json.dumps(ident).encode(), headers, timeout)
        started = time.perf_counter()
        body = {**ident, "streaming": False,
                "new_message": {"role": "user", "parts": [{"text": prompt}]}}  # fmt: skip
        raw = _post(
            f"{base}/api/adk/run_sse", json.dumps(body).encode(), headers, timeout
        )
    except Exception as exc:  # noqa: BLE001 - un échec compte comme un raté, latence comprise
        return {
            **failed,
            "error": type(exc).__name__,
            "latency_s": time.perf_counter() - started,
        }
    latency = time.perf_counter() - started
    texts: list[str] = []
    usage: dict[str, Any] = {}
    error = None
    for line in raw.splitlines():
        if not line.startswith("data: ") or line[6:].strip() == "[DONE]":
            continue
        try:
            event = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            usage = event.get("usageMetadata") or usage
            error = error or event.get("error")
            for part in (event.get("content") or {}).get("parts", []):
                if part.get("text") and not part.get("thought"):
                    texts.append(part["text"])
    text = "".join(texts)
    if error or not text.strip() or REPLI in text:
        error = "erreur_agent" if error else "tour_vide"
    tokens_in = int(usage.get("promptTokenCount", 0) or 0)
    tokens_out = int(usage.get("candidatesTokenCount", 0) or 0)
    return {"text": "" if error else text, "error": error, "latency_s": latency,
            "tokens_in": tokens_in, "tokens_out": tokens_out,
            "thought_tokens": int(usage.get("thoughtsTokenCount", 0) or 0),
            "cost_usd": _cost_usd(model, tokens_in, tokens_out)}  # fmt: skip


async def run(
    args: argparse.Namespace, reference: dict, meetings: dict
) -> dict[str, Any]:
    ids = sorted(m for m in meetings if (m in DEV) == (args.split == "dev"))
    if args.split == "all":
        ids = sorted(meetings)
    semaphore = asyncio.Semaphore(args.concurrency)
    counts = empty_counts()
    latencies: list[float] = []
    calls: list[dict[str, Any]] = []
    token = ""
    if args.agent:
        base, email, password = agent_settings()
        try:
            token = await asyncio.to_thread(
                agent_login, base, email, password, args.timeout
            )
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                f"connexion à apowerb impossible ({type(exc).__name__}) : {base}"
            ) from exc

    async def one(mid: str, repeat: int) -> None:
        async with semaphore:
            answer: dict[str, Any]
            if args.model == "scripted":
                answer = {"text": scripted_answer(mid, reference, repeat), "error": None,
                          "latency_s": 0.0, "tokens_in": 0, "tokens_out": 0, "cost_usd": None}  # fmt: skip
            else:
                prompt = build_prompt(mid, meetings[mid], reference)
                if args.agent:
                    answer = await asyncio.to_thread(
                        ask_agent,
                        base,
                        token,
                        email,
                        args.agent,
                        prompt,
                        args.timeout,
                        args.model,
                    )
                else:
                    answer = await ask_model(args.model, prompt, args.timeout)
        produced = parse_json(answer["text"])
        for key, value in score_meeting(
            mid, reference, meetings[mid], produced
        ).items():
            counts[key] += value
        latencies.append(answer["latency_s"])
        calls.append({"meeting": mid, "repeat": repeat, "error": answer["error"],
                      "latency_s": round(answer["latency_s"], 2), "tokens_in": answer["tokens_in"],
                      "tokens_out": answer["tokens_out"], "cost_usd": answer["cost_usd"],
                      "thought_tokens": answer.get("thought_tokens"),
                      "output": produced})  # fmt: skip

    await asyncio.gather(*(one(m, r) for r in range(args.repeats) for m in ids))
    costs = [c["cost_usd"] for c in calls if c["cost_usd"] is not None]
    summary = summarize(counts, latencies)
    summary["tokens_in_per_meeting"] = round(
        statistics.mean(c["tokens_in"] for c in calls)
    )
    summary["tokens_out_per_meeting"] = round(
        statistics.mean(c["tokens_out"] for c in calls)
    )
    summary["thought_tokens_per_meeting"] = round(
        statistics.mean(c["thought_tokens"] or 0 for c in calls)
    )
    summary["cost_usd_per_meeting"] = (
        round(statistics.mean(costs), 6) if costs else None
    )
    return {"meetings": ids, "counts": counts, "summary": summary, "calls": calls}


# --------------------------------------------------------------------------- #
# Rapport
# --------------------------------------------------------------------------- #


def _pct(value: float | None) -> str:
    return "n/d" if value is None else f"{value * 100:.1f} %"


def render(args: argparse.Namespace, result: dict[str, Any]) -> str:
    s = result["summary"]
    lines = [
        f"# Extraction de comptes rendus : {args.model}"
        + (f" via l'agent apowerb « {args.agent} »" if args.agent else ""),
        "",
        (
            f"- Séparation : `{args.split}` ({len(result['meetings'])} réunions : "
            f"{', '.join(result['meetings'])}), {args.repeats} passage(s) chacune."
        ),
        f"- Date du run : {TODAY}. Prompt : {PROMPT_VERSION}.",
    ]
    if args.agent:
        lines.append(
            "- Même prompt que le modèle seul, envoyé par `POST /api/adk/run_sse` à un agent "
            "sans outils. Les réglages de l'agent (raisonnement, instructions ajoutées par "
            "apowerb, température) sont ceux du produit."
        )
    if args.model == "scripted":
        lines.append(
            "- **Modèle scripté : ces chiffres prouvent la tuyauterie, pas un modèle.**"
        )
    lines += [
        "",
        "| Mesure | Résultat | Seuil |",
        "|---|---|---|",
        f"| Rappel des éléments principaux | {_pct(s['recall_principal'])} | ≥ 85 % |",
        f"| Précision | {_pct(s['precision'])} | ≥ 80 % |",
        f"| Pièges déclenchés | {_pct(s['trap_rate'])} | ≤ 10 % |",
        f"| Bon responsable (actions retrouvées) | {_pct(s['owner_accuracy'])} | ≥ 90 % |",
        f"| Latence p95 par réunion | {s['p95_latency_s']} s | < 15 s |",
        "",
        (
            f"Pour mémoire : rappel des éléments mineurs {_pct(s['recall_mineure'])}, "
            f"bonne échéance {_pct(s['due_accuracy'])}, "
            f"jalons retrouvés {_pct(s['jalon_recall'])} "
            f"({s['jalon_spurious_per_call']} jalon(s) en trop par réunion), "
            f"JSON invalide {_pct(s['invalid_json_rate'])}, "
            f"doublons ignorés {s['duplicates']}."
        ),
        (
            f"Coût : {s['tokens_in_per_meeting']} tokens en entrée et "
            f"{s['tokens_out_per_meeting']} en sortie par réunion "
            f"(dont {s['thought_tokens_per_meeting']} de raisonnement), "
            f"{s['cost_usd_per_meeting']} $ (grille litellm)."
        ),
    ]
    if args.split == "eval":
        checks = verdict(s)
        word = "GO" if all(checks.values()) else "NO-GO"
        failed = [k for k, ok in checks.items() if not ok]
        lines += [
            "",
            f"**Verdict : {word}**"
            + (f" (échecs : {', '.join(failed)})" if failed else ""),
        ]
    else:
        lines += ["", "Pas de verdict : seule la séparation `eval` en donne un."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--model", required=True, help="chaîne litellm, ou « scripted »"
    )
    parser.add_argument(
        "--agent",
        default="",
        help="nom d'un agent apowerb : le prompt passe par l'API du produit (APOWERB_URL/EMAIL/PASSWORD)",
    )
    parser.add_argument("--split", choices=("dev", "eval", "all"), default="dev")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument(
        "--save", default="", help="écrit le rapport dans results/ sous ce suffixe"
    )
    parser.add_argument(
        "--dump-prompt",
        metavar="MID",
        help="affiche le prompt d'une réunion et s'arrête",
    )
    args = parser.parse_args(argv)

    reference = load_reference()
    meetings = load_meetings()
    if args.dump_prompt:
        sys.stdout.write(
            build_prompt(args.dump_prompt, meetings[args.dump_prompt], reference)
        )
        return 0

    result = asyncio.run(run(args, reference, meetings))
    report = render(args, result)
    sys.stdout.write(report)
    if args.save:
        stem = f"{TODAY}-{args.model.replace('/', '_')}-{args.save}"
        out = HERE / "results"
        out.mkdir(exist_ok=True)
        (out / f"{stem}.md").write_text(report, encoding="utf-8")
        raw = {"model": args.model, "agent": args.agent or None, "prompt_version": PROMPT_VERSION,
               "split": args.split, "repeats": args.repeats,
               "summary": result["summary"], "counts": result["counts"], "calls": result["calls"]}  # fmt: skip
        (out / f"{stem}.json").write_text(
            json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
