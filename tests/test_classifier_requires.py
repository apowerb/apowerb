"""``requires`` on the routes of a Jev classifier node (#541).

A confidence says how well the text it saw fits a route, not whether the text
was whole. These tests run the engine on an order acknowledgement whose fields
were read upstream, with Jev always sure of itself: only what is missing may
change where the document goes.
"""

import asyncio
import json
from pathlib import Path

import pytest

from apowerb.core import workflow_graph as wg

FIXTURE = Path(__file__).parent / "fixtures" / "workflow_mail_ar" / "graph.json"

FULL = {"order_number": "PO-1042", "lines": [{"ref": "A1", "qty": 2}], "discount": 0}
REQUIRES = ["{{fields.order_number}}", "{{fields.lines}}"]

TRIGGER = {"id": "mail", "type": "trigger"}
FIELDS = {
    "id": "fields",
    "type": "extract",
    "config": {
        "agent_id": "reader",
        "input": "{{mail.text}}",
        "fields": [
            {"name": "order_number", "type": "string"},
            {"name": "lines", "type": "list"},
            {"name": "discount", "type": "number"},
        ],
    },
}
EDGES = [
    {"source": "mail", "target": "fields"},
    {"source": "fields", "target": "clf"},
    {"source": "clf", "target": "o_ar", "route": "ar"},
    {"source": "clf", "target": "o_other", "route": "other"},
]
REVIEW = {"source": "clf", "target": "o_review", "route": "uncertain"}


def _clf(requires=None, **config):
    ar = {"route": "ar", "description": "Order acknowledgement"}
    if requires is not None:
        ar["requires"] = requires
    other = {"route": "other", "description": "Any other document"}
    return {
        "id": "clf",
        "type": "classifier",
        "config": {
            "engine": "jev",
            "text": "{{mail.text}}",
            "routes": [ar, other],
            **config,
        },
    }


def _graph(clf, *, review=True, reader=FIELDS):
    nodes = [TRIGGER, reader, clf]
    for node_id in ("o_ar", "o_other", "o_review")[: 3 if review else 2]:
        nodes.append({"id": node_id, "type": "output", "config": {"value": node_id}})
    edges = EDGES + [REVIEW] if review else EDGES
    return wg.WorkflowGraph.model_validate(
        {"version": 1, "nodes": nodes, "edges": edges}
    )


def _jev(label, confidence=0.99, uncertain=False):
    return {
        "label": None if uncertain else label,
        "confidence": confidence,
        "uncertain": uncertain,
        "best_guess": label,
    }


def _run(graph, answer, read=FULL, payload=None, documents=None):
    """Run ``graph``: the upstream agent reads ``read``, Jev answers ``answer``."""

    async def run_agent(agent_id, message):
        return read if isinstance(read, str) else json.dumps(read)

    async def run_tool(tool, args):
        pytest.fail("no tool in these graphs")

    async def jev_classify(labels, text, instructions, min_confidence):
        return answer

    async def document(ref):
        return {"name": "ar.pdf", "text": "AR PO-1042", "page_count": 1}

    async def db_write(connection, table, row):
        return {"inserted": 1}

    async def go():
        return [
            json.loads(chunk[len("data: ") :])
            async for chunk in wg.run_graph(
                graph,
                payload=payload or {"text": "AR PO-1042"},
                run_agent=run_agent,
                run_tool=run_tool,
                cancel_event=asyncio.Event(),
                services=wg.NodeServices(
                    jev_classify=jev_classify, document=document, db_write=db_write
                ),
            )
        ]

    return asyncio.run(go())


def _event(events, kind, node_id="clf"):
    return next(e for e in events if e["event"] == kind and e.get("node_id") == node_id)


# --- What is missing decides, whatever the confidence ---------------------------


@pytest.mark.parametrize("confidence", [0.71, 0.99, 1.0])
def test_a_missing_field_sends_a_confident_label_to_review(confidence):
    read = {**FULL, "lines": None}
    events = _run(_graph(_clf(REQUIRES)), _jev("ar", confidence), read)
    assert events[-1] == {"event": "done", "output": "o_review"}
    detail = _event(events, "node_complete")["classification"]
    assert detail["completeness"] == {
        "checked": ["fields.order_number", "fields.lines"],
        "missing": ["fields.lines"],
    }
    # The shape of any other review, with Jev's own confidence left readable.
    assert (detail["route"], detail["label"]) == ("uncertain", None)
    assert (detail["uncertain"], detail["best_guess"]) == (True, "ar")
    assert detail["confidence"] == confidence


def test_a_complete_input_keeps_its_label_and_shows_what_was_checked():
    events = _run(_graph(_clf(REQUIRES)), _jev("ar"))
    assert events[-1] == {"event": "done", "output": "o_ar"}
    detail = _event(events, "node_complete")["classification"]
    assert (detail["route"], detail["label"]) == ("ar", "ar")
    assert detail["uncertain"] is False
    assert detail["completeness"] == {
        "checked": ["fields.order_number", "fields.lines"],
        "missing": [],
    }


def test_only_the_predicted_route_has_to_be_decidable():
    # An invoice has no order lines: that says nothing against "other".
    events = _run(_graph(_clf(REQUIRES)), _jev("other"), {"order_number": None})
    assert events[-1] == {"event": "done", "output": "o_other"}
    assert "completeness" not in _event(events, "node_complete")["classification"]


def test_a_review_for_low_confidence_also_names_what_is_missing():
    answer = _jev("ar", 0.4, uncertain=True)
    events = _run(_graph(_clf(REQUIRES)), answer, {**FULL, "order_number": ""})
    detail = _event(events, "node_complete")["classification"]
    assert (detail["route"], detail["best_guess"]) == ("uncertain", "ar")
    assert detail["completeness"]["missing"] == ["fields.order_number"]


# --- Present or missing ---------------------------------------------------------


@pytest.mark.parametrize("empty", [None, [], "absent"])
def test_null_empty_or_absent_is_missing(empty):
    read = {k: v for k, v in FULL.items() if k != "lines"}
    if empty != "absent":
        read["lines"] = empty
    events = _run(_graph(_clf(REQUIRES)), _jev("ar"), read)
    detail = _event(events, "node_complete")["classification"]
    assert detail["completeness"]["missing"] == ["fields.lines"]


def test_blank_text_is_missing_but_zero_is_a_value():
    requires = ["{{fields.order_number}}", "{{fields.discount}}"]
    read = {**FULL, "order_number": "  \n", "discount": 0}
    events = _run(_graph(_clf(requires)), _jev("ar"), read)
    detail = _event(events, "node_complete")["classification"]
    assert detail["completeness"]["missing"] == ["fields.order_number"]


def test_a_path_reaches_inside_a_collection():
    requires = ["{{fields.lines.0.qty}}", "{{fields.lines.1.qty}}"]
    events = _run(_graph(_clf(requires)), _jev("ar"))
    detail = _event(events, "node_complete")["classification"]
    assert detail["completeness"]["missing"] == ["fields.lines.1.qty"]


def test_an_agent_that_answered_prose_has_none_of_the_fields():
    # A template through plain text stops the run everywhere else; here the
    # field is simply not there, and that is what a reviewer needs to read.
    reader = {"id": "fields", "type": "agent", "config": {"agent_id": "reader"}}
    graph = _graph(_clf(REQUIRES), reader=reader)
    events = _run(graph, _jev("ar"), read="I could not read this document.")
    assert events[-1] == {"event": "done", "output": "o_review"}
    detail = _event(events, "node_complete")["classification"]
    assert detail["completeness"]["missing"] == ["fields.order_number", "fields.lines"]


# --- No review branch: the run fails, and says why ------------------------------


@pytest.mark.parametrize("answer", [_jev("ar"), _jev("ar", 0.4, uncertain=True)])
def test_without_a_review_branch_the_error_names_the_missing_fields(answer):
    graph = _graph(_clf(REQUIRES), review=False)
    events = _run(graph, answer, {"order_number": None, "lines": []})
    error = _event(events, "node_error")
    assert error["code"] == "classifier_incomplete"
    assert error["params"] == {
        "node": "clf",
        "best_guess": "ar",
        "missing": "fields.order_number, fields.lines",
    }
    assert error["classification"]["completeness"]["missing"] == [
        "fields.order_number",
        "fields.lines",
    ]
    assert events[-1]["event"] == "error"


def test_a_complete_but_hesitant_answer_keeps_its_own_error():
    graph = _graph(_clf(REQUIRES), review=False)
    events = _run(graph, _jev("ar", 0.4, uncertain=True))
    assert _event(events, "node_error")["code"] == "classifier_uncertain"


# --- No ``requires``: nothing changes -------------------------------------------


@pytest.mark.parametrize("requires", [None, []])
def test_without_requires_an_incomplete_input_is_decided_as_before(requires):
    events = _run(_graph(_clf(requires)), _jev("ar"), {"order_number": None})
    assert events[-1] == {"event": "done", "output": "o_ar"}
    detail = _event(events, "node_complete")["classification"]
    assert (detail["label"], detail["uncertain"]) == ("ar", False)
    assert "completeness" not in detail


@pytest.mark.parametrize(
    "answer, route, output",
    [
        (_jev("ar"), "ar", "AR enregistré : AR commande"),
        (_jev("autre"), "autre", "Pas un AR : AR commande"),
        (_jev("ar", 0.5, True), "uncertain", "À vérifier à la main : AR commande"),
    ],
)
def test_the_reference_graph_runs_unchanged(answer, route, output):
    graph = wg.WorkflowGraph.model_validate_json(FIXTURE.read_text(encoding="utf-8"))
    mail = {
        "from": "orders@example.com",
        "subject": "AR commande",
        "attachments": [{"name": "ar.pdf", "ref": "att_a"}],
    }
    events = _run(graph, answer, payload=mail)
    assert events[-1] == {"event": "done", "output": output}
    detail = _event(events, "node_complete", "tri")["classification"]
    assert detail["route"] == route
    assert "completeness" not in detail


# --- Validation -----------------------------------------------------------------


@pytest.mark.parametrize(
    "requires",
    [
        None,
        "{{fields.lines}}",
        [None],
        [""],
        ["lines"],
        ["order {{fields.lines}}"],
        ["{{fields.order_number}}{{fields.lines}}"],
    ],
)
def test_requires_lists_one_upstream_field_per_entry(requires):
    clf = _clf()
    clf["config"]["routes"][0]["requires"] = requires
    with pytest.raises(wg.GraphError, match="route 'ar' : requires"):
        wg.validate_graph(_graph(clf))


@pytest.mark.parametrize(
    "ref", ["{{nowhere.lines}}", "{{o_ar.lines}}", "{{fields.line}}"]
)
def test_a_field_that_can_never_be_there_is_refused_before_any_run(ref):
    # Unknown node, node that is not upstream, field the extraction has not.
    with pytest.raises(wg.GraphError, match="clf : "):
        wg.validate_graph(_graph(_clf([ref])))


def test_requires_is_refused_where_nothing_would_check_it():
    # An agent classifier has no review branch; ignoring the key would let a
    # workflow look guarded when it is not.
    clf = _clf(REQUIRES, engine="agent", agent_id="sorter")
    with pytest.raises(wg.GraphError, match="requires"):
        wg.validate_graph(_graph(clf, review=False))
