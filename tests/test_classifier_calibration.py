"""Calibration d'un classifieur Jev, par nœud et par route (#547).

Deux contrats :

* la décision d'un classifieur survit à une décision humaine : à la reprise,
  le nœud rejoué réémet sa ``classification``, sinon la trace finale (celle
  qui est stockée) porte le choix de la personne sans ce qu'elle corrige ;
* le rapport range chaque décision dans sa tranche de confiance et compte,
  par (nœud, route, tranche), la part incertaine et l'accord avec la
  personne quand elle a tranché.
"""

import asyncio
import json

import pytest

from apowerb.core import classifier_calibration as cal
from apowerb.core import workflow_graph as wg

ROUTES = [
    {"route": "ar", "description": "Accusé de réception de commande"},
    {"route": "autre", "description": "Tout autre document"},
]
NODES = [
    {"id": "t", "type": "trigger", "config": {"kind": "manual"}},
    {
        "id": "clf",
        "type": "classifier",
        "config": {"engine": "jev", "routes": ROUTES, "text": "{{t}}"},
    },
    {
        "id": "review",
        "type": "approval",
        "config": {
            "question": "Quel type de document ?",
            "choices": [
                {"route": "ar", "label": "AR"},
                {"route": "autre", "label": "Autre"},
            ],
        },
    },
    {"id": "o_ar", "type": "output", "config": {"value": "AR"}},
    {"id": "o_autre", "type": "output", "config": {"value": "autre"}},
    {"id": "r_ar", "type": "output", "config": {"value": "AR (revu)"}},
    {"id": "r_autre", "type": "output", "config": {"value": "autre (revu)"}},
]
EDGES = [
    {"source": "t", "target": "clf"},
    {"source": "clf", "target": "o_ar", "route": "ar"},
    {"source": "clf", "target": "o_autre", "route": "autre"},
    {"source": "clf", "target": "review", "route": "uncertain"},
    {"source": "review", "target": "r_ar", "route": "ar"},
    {"source": "review", "target": "r_autre", "route": "autre"},
]
GRAPH = wg.WorkflowGraph.model_validate({"version": 1, "nodes": NODES, "edges": EDGES})


def _jev(label, conf, uncertain=False):
    return {
        "label": None if uncertain else label,
        "confidence": conf,
        "uncertain": uncertain,
        "best_guess": label,
    }


def _run(answer, *, resume=None, saved=None):
    async def jev_classify(labels, text, instructions, min_confidence):
        return answer

    async def on_await(snapshot):
        saved.append(snapshot)

    async def refuse(*_):
        pytest.fail("ni agent ni outil dans ce graphe")

    async def go():
        out = []
        async for chunk in wg.run_graph(
            GRAPH,
            payload="un document",
            run_agent=refuse,
            run_tool=refuse,
            cancel_event=asyncio.Event(),
            services=wg.NodeServices(jev_classify=jev_classify),
            on_await=on_await,
            resume=resume,
            run_id="r1",
        ):
            out.append(json.loads(chunk[len("data: ") :]))
        return out

    return asyncio.run(go())


def _reviewed_run(answer, choice):
    """Le déroulé stocké d'un run passé par la revue : celui de la reprise."""
    saved: list[dict] = []
    _run(answer, saved=saved)
    resume = {
        **saved[0],
        "answer": {
            "node_id": "review",
            "choice": choice,
            "text": None,
            "answered_by": "u@example.com",
            "answered_at": "2026-12-15T10:00:00+00:00",
        },
    }
    return _run(answer, resume=resume)


def _complete(events, node_id):
    return next(
        e for e in events if e["event"] == "node_complete" and e["node_id"] == node_id
    )


# --- La décision du classifieur survit à la reprise ------------------------


def test_a_resumed_run_still_carries_the_classifier_decision():
    events = _reviewed_run(_jev("ar", 0.62, uncertain=True), choice="autre")
    replayed = _complete(events, "clf")
    assert replayed["replayed"] is True
    assert replayed["classification"] == {
        "label": None,
        "confidence": 0.62,
        "uncertain": True,
        "best_guess": "ar",
        "route": "uncertain",
    }
    assert events[-1] == {"event": "done", "output": "autre (revu)"}


def test_a_snapshot_from_before_this_change_still_resumes():
    saved: list[dict] = []
    _run(_jev("ar", 0.62, uncertain=True), saved=saved)
    legacy = {k: v for k, v in saved[0].items() if k != "classifications"}
    legacy["answer"] = {"node_id": "review", "choice": "ar"}
    events = _run(_jev("ar", 0.62, uncertain=True), resume=legacy)
    assert "classification" not in _complete(events, "clf")
    assert events[-1] == {"event": "done", "output": "AR (revu)"}


# --- Tranches de confiance -------------------------------------------------


@pytest.mark.parametrize(
    "confidence, bucket",
    [
        (0.0, "<0.5"),
        (0.49, "<0.5"),
        (0.5, "0.5-0.6"),
        (0.59, "0.5-0.6"),
        (0.6, "0.6-0.7"),
        (0.7, "0.7-0.8"),
        (0.8, "0.8-0.9"),
        (0.9, "0.9-1.0"),
        (1.0, "0.9-1.0"),
        ("0.75", "0.7-0.8"),
        (None, "unknown"),
        ("élevée", "unknown"),
        (1.2, "unknown"),
        (-0.1, "unknown"),
        (float("nan"), "unknown"),
        (True, "unknown"),
    ],
)
def test_each_confidence_falls_in_its_bucket(confidence, bucket):
    assert cal.confidence_bucket(confidence) == bucket


# --- Qui tranche les cas incertains ----------------------------------------


def test_the_approval_on_the_uncertain_route_reviews_the_classifier():
    assert cal.review_nodes(GRAPH) == {"clf": "review"}


def test_an_approval_with_a_choice_outside_the_routes_is_no_reference():
    nodes = [dict(n) for n in NODES]
    review = next(n for n in nodes if n["id"] == "review")
    review["config"] = {
        **review["config"],
        "choices": [
            *review["config"]["choices"],
            {"route": "ignorer", "label": "Ignorer"},
        ],
    }
    nodes.append({"id": "r_ign", "type": "output", "config": {"value": "ignoré"}})
    edges = EDGES + [{"source": "review", "target": "r_ign", "route": "ignorer"}]
    graph = wg.WorkflowGraph.model_validate(
        {"version": 1, "nodes": nodes, "edges": edges}
    )
    assert cal.review_nodes(graph) == {}


# --- Le rapport, sur des runs du moteur ------------------------------------


def _calls(events):
    return cal.calls_from_events(events, GRAPH)


def test_a_reviewed_run_yields_the_decision_and_the_human_answer():
    events = _reviewed_run(_jev("ar", 0.62, uncertain=True), choice="autre")
    assert _calls(events) == [
        cal.ClassifierCall(
            "clf", route="ar", confidence=0.62, uncertain=True, final="autre"
        )
    ]


def test_a_confident_run_has_no_reference_answer():
    assert _calls(_run(_jev("ar", 0.95))) == [
        cal.ClassifierCall("clf", route="ar", confidence=0.95, uncertain=False)
    ]


def test_a_trace_without_classification_yields_nothing():
    assert _calls([{"event": "node_complete", "node_id": "clf", "output": "x"}]) == []


def test_the_report_counts_per_route_and_bucket():
    runs = [
        _run(_jev("ar", 0.95)),
        _run(_jev("ar", 0.97)),
        _run(_jev("autre", 0.81)),
        _reviewed_run(_jev("ar", 0.62, uncertain=True), choice="ar"),
        _reviewed_run(_jev("ar", 0.65, uncertain=True), choice="autre"),
        _reviewed_run(_jev("ar", 0.61, uncertain=True), choice="ar"),
        _reviewed_run(_jev("autre", 0.55, uncertain=True), choice="autre"),
    ]
    report = cal.calibration_report(c for events in runs for c in _calls(events))
    assert [r.as_dict() for r in report] == [
        {
            "node_id": "clf",
            "route": "ar",
            "bucket": "0.6-0.7",
            "decisions": 3,
            "uncertain": 3,
            "reviewed": 3,
            "agreed": 2,
            "uncertain_share": 1.0,
            "accuracy": 2 / 3,
        },
        {
            "node_id": "clf",
            "route": "ar",
            "bucket": "0.9-1.0",
            "decisions": 2,
            "uncertain": 0,
            "reviewed": 0,
            "agreed": 0,
            "uncertain_share": 0.0,
            "accuracy": None,
        },
        {
            "node_id": "clf",
            "route": "autre",
            "bucket": "0.5-0.6",
            "decisions": 1,
            "uncertain": 1,
            "reviewed": 1,
            "agreed": 1,
            "uncertain_share": 1.0,
            "accuracy": 1.0,
        },
        {
            "node_id": "clf",
            "route": "autre",
            "bucket": "0.8-0.9",
            "decisions": 1,
            "uncertain": 0,
            "reviewed": 0,
            "agreed": 0,
            "uncertain_share": 0.0,
            "accuracy": None,
        },
    ]
