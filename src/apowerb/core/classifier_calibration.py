"""Calibration d'un classifieur Jev, par nœud et par route (#547).

La question : à 0,8 de confiance, combien de décisions de ce nœud, vers
cette route, sont justes ? Le moteur consigne déjà chaque décision dans la
trace du run (``classification`` : ``label``, ``confidence``, ``uncertain``,
``best_guess``). Il manquait la réponse juste.

Elle existe dès qu'un workflow envoie la route ``uncertain`` d'un classifieur
vers une décision humaine (``approval``) dont chaque choix est une route de ce
classifieur : la personne qui répond choisit la bonne route, et sa réponse
(``choice``) est dans la même trace. Ce module relie les deux, sans rien
stocker :

* ``review_nodes(graph)`` : quel ``approval`` tranche les cas incertains de
  quel classifieur ;
* ``calls_from_events(events, graph)`` : les décisions d'un run, avec la
  réponse humaine quand il y en a une ;
* ``calibration_report(calls)`` : le tableau agrégé (nœud, route, tranche de
  confiance, effectifs, part incertaine, accord avec la personne).

Le tableau ne garde aucune entrée : il peut survivre à la purge des traces
(``RUN_TRACE_RETENTION_DAYS``), qui sont chiffrées et effacées après 30 jours
par défaut.

Une décision confiante n'a pas de réponse humaine : son exactitude reste
inconnue (``accuracy`` à ``None``) tant qu'un audit (#548) n'en envoie pas un
échantillon en revue.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any, Optional

from apowerb.core.workflow_graph import _UNCERTAIN, WorkflowGraph

UNKNOWN_BUCKET = "unknown"
BELOW_BUCKET = "<0.5"
# Tranches de 0,1 entre 0,5 et 1, fermées à gauche ; la dernière inclut 1.
BUCKETS = (
    UNKNOWN_BUCKET,
    BELOW_BUCKET,
    "0.5-0.6",
    "0.6-0.7",
    "0.7-0.8",
    "0.8-0.9",
    "0.9-1.0",
)


def confidence_bucket(confidence: Any) -> str:
    """La tranche d'une confiance ; ``unknown`` hors de [0, 1] ou illisible."""
    if isinstance(confidence, bool):
        return UNKNOWN_BUCKET
    try:
        value = float(confidence)
    except (TypeError, ValueError):
        return UNKNOWN_BUCKET
    if math.isnan(value) or not 0.0 <= value <= 1.0:
        return UNKNOWN_BUCKET
    if value < 0.5:
        return BELOW_BUCKET
    # ``round`` : 0.7 * 10 vaut 7.000000000000001, 0.6 * 10 vaut 6.0.
    tenth = min(int(round(value * 10, 9)), 9)
    return BUCKETS[tenth - 3]


def review_nodes(graph: WorkflowGraph) -> dict[str, str]:
    """Classifieur -> ``approval`` qui tranche ses cas incertains.

    Seulement quand la route ``uncertain`` mène directement à l'approbation
    et que chacun de ses choix est une route du classifieur : une réponse
    hors des routes (« ignorer », « rejeter ») ne dit pas quelle était la
    bonne, elle ne peut pas servir de référence.
    """
    nodes = {n.id: n for n in graph.nodes}
    linked: dict[str, str] = {}
    for edge in graph.edges:
        if edge.route != _UNCERTAIN:
            continue
        source, target = nodes.get(edge.source), nodes.get(edge.target)
        if source is None or target is None:
            continue
        if source.type != "classifier" or target.type != "approval":
            continue
        routes = {
            r.get("route")
            for r in source.config.get("routes") or []
            if isinstance(r, dict)
        }
        choices = {
            c.get("route")
            for c in target.config.get("choices") or []
            if isinstance(c, dict)
        }
        if choices and choices <= routes:
            linked[source.id] = target.id
    return linked


@dataclass(frozen=True)
class ClassifierCall:
    """Une décision d'un classifieur, et la réponse humaine si elle existe.

    ``route`` est la route choisie, ou la meilleure hypothèse (``best_guess``)
    d'une décision incertaine : c'est elle que la personne confirme ou non.
    """

    node_id: str
    route: Optional[str]
    confidence: Any
    uncertain: bool
    final: Optional[str] = None


def calls_from_events(
    events: Iterable[dict], graph: WorkflowGraph
) -> list[ClassifierCall]:
    """Les décisions de classifieur d'un run, lues dans sa trace.

    ``events`` : la trace déchiffrée (``run_main.get_trace(...)["events"]``),
    ``graph`` : le graphe du run. Une trace d'avant la trace des décisions, ou
    sans classifieur, rend une liste vide.
    """
    reviews = review_nodes(graph)
    reviewers = set(reviews.values())
    decisions: list[tuple[str, dict]] = []
    answers: dict[str, Any] = {}
    for event in events:
        kind = event.get("event")
        node_id = event.get("node_id")
        if kind not in ("node_complete", "node_error") or not isinstance(node_id, str):
            continue
        detail = event.get("classification")
        if isinstance(detail, dict):
            decisions.append((node_id, detail))
        elif kind == "node_complete" and node_id in reviewers:
            output = event.get("output")
            if isinstance(output, dict):
                answers[node_id] = output.get("choice")
    calls = []
    for node_id, detail in decisions:
        uncertain = bool(detail.get("uncertain"))
        final = answers.get(reviews.get(node_id, "")) if uncertain else None
        calls.append(
            ClassifierCall(
                node_id=node_id,
                route=detail.get("best_guess") if uncertain else detail.get("label"),
                confidence=detail.get("confidence"),
                uncertain=uncertain,
                final=final if isinstance(final, str) else None,
            )
        )
    return calls


@dataclass
class CalibrationRow:
    """Une ligne du rapport : un nœud, une route, une tranche de confiance.

    ``reviewed`` : décisions dont on connaît la bonne réponse ; ``agreed`` :
    celles où elle est la route du classifieur.
    """

    node_id: str
    route: Optional[str]
    bucket: str
    decisions: int = 0
    uncertain: int = 0
    reviewed: int = 0
    agreed: int = 0

    @property
    def uncertain_share(self) -> float:
        return self.uncertain / self.decisions if self.decisions else 0.0

    @property
    def accuracy(self) -> Optional[float]:
        """Part des décisions revues où la personne a confirmé ; ``None`` sans revue."""
        return self.agreed / self.reviewed if self.reviewed else None

    def as_dict(self) -> dict:
        return {
            **asdict(self),
            "uncertain_share": self.uncertain_share,
            "accuracy": self.accuracy,
        }


def calibration_report(calls: Iterable[ClassifierCall]) -> list[CalibrationRow]:
    """Agrège les décisions par (nœud, route, tranche), dans un ordre stable."""
    rows: dict[tuple[str, Optional[str], str], CalibrationRow] = {}
    for call in calls:
        bucket = confidence_bucket(call.confidence)
        key = (call.node_id, call.route, bucket)
        row = rows.get(key)
        if row is None:
            row = rows[key] = CalibrationRow(call.node_id, call.route, bucket)
        row.decisions += 1
        row.uncertain += call.uncertain
        if call.final is not None:
            row.reviewed += 1
            row.agreed += call.final == call.route
    return sorted(
        rows.values(),
        key=lambda r: (r.node_id, r.route or "", BUCKETS.index(r.bucket)),
    )
