"""Graphe de workflow typé, compilé en ``google.adk.workflow.Workflow``.

Le canvas du builder était une liste ordonnée d'agents (roadmap#54) : aucune
branche dessinable, aucun outil sans agent autour. Ici le workflow est un
graphe persistable — nœuds typés, arêtes éventuellement routées — que l'on
compile en ``Workflow`` ADK pour l'exécution.

Types de nœuds :

* ``trigger`` — point d'entrée ; sa sortie est la charge utile du run ;
* ``agent`` — un agent existant (``agent_id``), entrée optionnelle en gabarit ;
* ``tool`` — un outil du tools_store (``tool``), arguments en gabarits ;
* ``router`` — règles déclaratives (champ, opérateur, valeur) -> une route ;
* ``classifier`` — un agent choisit la route parmi celles déclarées ;
* ``merge`` — attend toutes ses entrées, sortie indexée par nœud source ;
* ``loop`` — exécute un sous-graphe (``body``) pour chaque élément d'une liste
  (``foreach``) ou jusqu'à une condition (``until``), jamais plus de
  ``max_iterations`` fois (plafond obligatoire, au plus 100) ;
* ``extract`` — un agent lit un objet JSON typé (``fields``) hors de son
  entrée, validé champ par champ ;
* ``rag`` — interroge les bases de connaissances rattachées à un agent
  (``run_rag``), sortie normalisée en passages.
* ``try`` — exécute un sous-graphe (``body``) comme le corps d'un ``loop`` ;
  succès -> route ``ok`` (sortie du corps), échec après ``retries`` tentatives
  -> route ``error`` (sortie lisible ``code``/``detail``/``params``/``node``,
  jamais l'exception brute) ; son corps ne peut pas contenir de ``try`` ni de
  ``loop`` imbriqué ;
* ``subworkflow`` — exécute un autre workflow enregistré (``workflow_id``) par
  un callback résolu côté routeur (mêmes droits que pour le lancer), profondeur
  3 maximum, cycle détecté à l'exécution via la pile des ``workflow_id``.

* ``approval`` — décision humaine : le run s'arrête sur ``awaiting_input``
  (question en gabarit, ``mode`` ``choices``/``text``/``both``) et reprend
  quand quelqu'un répond. Chaque choix est une route ; en mode ``both`` une
  réponse libre suit la route réservée ``text``. Sa sortie est
  ``{choice, text, answered_by, answered_at}``. Le moteur ne sait pas
  suspendre une tâche ADK : l'arrêt confie l'instantané du run (sorties et
  routes déjà prises) à ``on_await``, et ``run_graph(resume=...)`` rejoue les
  nœuds faits sans les réexécuter (``replayed``). Refusé dans le corps d'un
  ``loop``/``try`` et dans un sous-workflow (``approval_nested``).
* ``file`` — produit un fichier (csv, xlsx, json, markdown, text, docx, pdf)
  à partir d'un gabarit (``content``), le confie à ``services.save_file``
  (référence opaque ``att_`` du propriétaire) et rend
  ``{name, ref, size, content_type, format, rows}`` ; borné en taille
  (``MAX_FILE_BYTES``) et en lignes (``MAX_FILE_ROWS``), jamais d'octets dans
  la sortie ni dans les événements.
* ``file_save`` — dépose un fichier produit (sa ref) dans le stockage du
  propriétaire (OneDrive pour l'instant) via ``services.save_to_drive`` et
  l'intégration déjà connectée : aucun identifiant dans le graphe.

Gestion d'erreur par nœud (``on_error``, sur les nœuds qui peuvent
échouer : ``_ON_ERROR_TYPES``) : ``fail`` (défaut) arrête le run ;
``continue`` laisse le flux avancer, l'erreur restant visible dans la trace
(``handled_error`` du ``node_complete``) ; ``route`` ajoute une sortie
``error`` qui porte ``{code, detail, params, node}`` comme celle d'un
``try``, et n'arrête jamais le run. Sur un ``tool``, ``continue`` garde son
sens d'avant : seule l'erreur que l'outil signale dans son résultat est
absorbée. ``timeout_s`` borne la durée d'un sous-workflow
(``_TIMEOUT_TYPES``) : au-delà, son run interne est annulé et l'erreur
``node_timeout`` suit ``on_error``. Limite : un outil synchrone en cours
dans ce sous-workflow tourne dans un thread que l'annulation n'arrête pas ;
il finit son appel (et ses écritures), seul son résultat est perdu. Une
valeur ``on_error`` inconnue vaut ``fail`` (avertie à la validation), sauf
sur un ``tool`` qui la refusait déjà.
Posés sur un nœud qui n'en a pas, ces réglages sont ignorés, comme avant
leur arrivée : un graphe enregistré s'exécute toujours.

« Reprendre ici » s'appuie sur le même rejeu : un run qui échoue sur un nœud
de premier niveau confie à ``on_fail`` l'instantané de ce qui était fait, et
un nouveau run repart avec ``resume=`` sans réexécuter l'amont. Un ``loop``,
un ``try`` ou un ``subworkflow`` en échec est repris en entier.

Le déclencheur du corps d'une boucle reçoit ``{item, index, previous}`` —
``previous`` est la sortie de l'itération précédente, ou l'entrée de la
boucle au premier tour. Le corps ne lit que son propre déclencheur ; la
condition ``until`` lit ``{{iteration.output...}}`` et ``{{iteration.index}}``.
La sortie d'un ``foreach`` est la liste des sorties du corps, celle d'un
``until`` la sortie du dernier tour.

Aucun code utilisateur n'est exécuté : routes et gabarits sont évalués par ce
module. Un gabarit ``{{noeud.chemin.vers.valeur}}`` lit la sortie d'un nœud
amont ; seul, il garde le type de la valeur, inclus dans du texte il est
converti en texte.

Un chemin n'est autorisé statiquement que vers un champ garanti par le
moteur (les clés d'un ``merge``, ``iteration.output``/``iteration.index``
dans un ``until``). Un nœud à sortie simple connue d'avance (``convert``
vers texte, nombre ou booléen) refuse tout chemin, et ``router``/
``classifier`` refusent ``.route`` : aucun des deux n'est jamais stocké.
``agent`` renvoie du texte ou du JSON relu (voir ``run_agent_message``) —
sa forme n'est connue qu'à l'exécution : un chemin y est donc accepté à la
validation, mais échoue à l'exécution (``template_ref_invalid``) s'il
traverse une valeur scalaire. Seule la référence nue ``{{id}}`` est
toujours fiable pour lire la sortie entière d'un nœud.
"""

from __future__ import annotations

import asyncio
import csv
import io
import ipaddress
import json
import re
import socket
import time
from contextlib import aclosing
from datetime import date, datetime, timezone
from typing import Any, AsyncGenerator, Awaitable, Callable, Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.adk.events import Event
from google.adk.workflow import Edge as AdkEdge
from google.adk.workflow import FunctionNode, JoinNode, Workflow
from google.genai import types
from pydantic import BaseModel, Field, model_validator

from apowerb.configs.th2logger import setup_logging
from apowerb.core import workflow_files
from apowerb.core.workflow_engine import (
    AgentReply,
    _Finished,
    WorkflowCancelled,
    WorkflowUserError,
    _sse,
    collect_tool_calls,
    error_fields,
    drive_workflow,
    leaf_message,
    tool_artifacts,
    try_parse_json,
)

NodeType = Literal[
    "trigger",
    "agent",
    "tool",
    "router",
    "classifier",
    "merge",
    "loop",
    "try",
    "subworkflow",
    "approval",
    "output",
    "convert",
    "set",
    "condition",
    "extract",
    "rag",
    "http",
    "notification",
    "document",
    "db_write",
    "file",
    "file_save",
]
CONVERT_TARGETS = ("text", "json", "number", "boolean", "list", "csv", "date")
EXTRACT_FIELD_TYPES = ("string", "number", "boolean", "list", "object")
_TRUE = {"true", "yes", "oui", "1", "vrai"}
_FALSE = {"false", "no", "non", "0", "faux"}
_ROUTED = {"router", "classifier", "condition", "try"}
_CSV_DELIMITERS = ",;\t"
_DATE_FORMATS = ("%d/%m/%Y",)
_NOT_YET: set[str] = set()
# Route réservée d'une décision en mode ``both`` : la réponse libre.
_TEXT_ROUTE = "text"
_DECISION_MODES = ("choices", "text", "both")
_MAX_LOOP = 100
_MAX_RETRIES = 3
_MAX_RETRY_DELAY_MS = 5000
_MAX_SUBWORKFLOW_DEPTH = 3
logger = setup_logging(__name__)
# Conversion csv bornée comme la réponse du nœud http (1 Mio) : le texte
# vient d'un agent, d'un outil ou d'un payload, donc d'une source non sûre.
MAX_CSV_BYTES = 1 * 1024 * 1024
MAX_CSV_ROWS = 10_000
_MAX_EXTRACT_FIELDS = 30
_MIN_RAG_TOP_K, _MAX_RAG_TOP_K = 1, 20
_DEFAULT_RAG_TOP_K = 5
# Sortie d'un nœud bornée comme la réponse http : sans plafond, une boucle
# dont le corps re-sérialise ``previous`` double de taille à chaque tour
# (mesuré sur agent-dev le 22/09) et 100 itérations tuent le backend.
MAX_NODE_OUTPUT_BYTES = 1 * 1024 * 1024
# Décision humaine : une attente expire (une semaine par défaut, un mois au
# plus) et son instantané, gardé en base jusqu'à la réponse, est borné au
# total — chaque sortie l'est déjà, pas leur somme.
DEFAULT_DECISION_HOURS, MAX_DECISION_HOURS = 168, 720
MAX_PAUSED_STATE_BYTES = 8 * 1024 * 1024
# Longueur qu'un rendu de gabarit peut produire (``render``). Un gabarit court
# peut répéter mille fois la même grande sortie : sans ce plafond, la chaîne
# entière était construite avant le contrôle de MAX_NODE_OUTPUT_BYTES, qui ne
# porte que sur la sortie finie. Au double de ce dernier, aucun résultat
# légitime n'est refusé.
MAX_RENDERED_CHARS = 2 * MAX_NODE_OUTPUT_BYTES

# Entrée d'un nœud recopiée dans les événements (``node_input``,
# ``node_complete``, ``node_error``) pour le panneau Test : coupée au-delà,
# l'agent reçoit toujours le message entier.
MAX_TRACE_INPUT_CHARS = 20_000


class AgentNodeMessage(str):
    """Le message d'un nœud ``agent``, et de lui seul.

    La liaison de production (``workflow_runtime.bindings_for``) y ajoute la
    consigne « personne ne répondra » ; un classifieur ou une extraction, qui
    passent par le même ``run_agent`` avec leur propre format de réponse, ne
    la reçoivent pas. Une sous-classe de ``str`` garde la signature
    ``run_agent(agent_id, message)`` inchangée.
    """


def _asks_question(output: Any) -> bool:
    """Vrai si une réponse texte se termine par une question."""
    if not isinstance(output, str):
        return False
    lines = [line.strip() for line in output.strip().splitlines() if line.strip()]
    # Markdown, guillemets et parenthèses autour de la question finale.
    return bool(lines) and lines[-1].rstrip("*_ \u00a0»”\"')").endswith("?")


# --- Triggers (T1 : socle + validation des 8 kinds) -------------------------
#
# Un trigger automatique n'exécute que la version PUBLIÉE d'un workflow, au
# nom de son propriétaire (voir apowerb.core.workflow_triggers). Ici on ne
# valide que la FORME de ``config`` du nœud ``trigger`` — c'est l'API de
# gestion qui répond ``active:false, reason:"not_available"`` pour un kind
# pas encore branché (email, agent_tool, form, file, workflow_done : T2).
TRIGGER_KINDS = (
    "manual",
    "webhook",
    "schedule",
    "email",
    "agent_tool",
    "form",
    "file",
    "workflow_done",
)
_EMAIL_PROVIDERS = ("outlook", "gmail")
# Filtre expéditeur : adresse exacte ou domaine (``@y.fr`` / ``y.fr``),
# jamais un mot libre qui serait comparé en sous-chaîne.
_EMAIL_FROM_FILTER = re.compile(
    r"(?:[^@\s]+@|@)?(?:[a-z0-9-]+\.)+[a-z0-9-]+", re.IGNORECASE
)
_FILE_PROVIDERS = ("onedrive", "google_drive")
_FORM_FIELD_TYPES = ("text", "textarea", "number", "boolean", "select", "date")
_FORM_ACCESS = ("authenticated", "public")
_TOOL_ARG_TYPES = ("string", "number", "boolean", "array", "object")
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
_WORKFLOW_DONE_ON = ("success", "error", "any")
_DEFAULT_TRIGGER_TIMEZONE = "Europe/Paris"
_MIN_CRON_INTERVAL_MINUTES = 5
_MIN_FILE_INTERVAL_MINUTES = 5
_MAX_FILE_INTERVAL_MINUTES = 1440
# ``weekday`` va jusqu'à 7 : 0 et 7 valent tous deux dimanche, comme cron.
_CRON_FIELD_BOUNDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day", 1, 31),
    ("month", 1, 12),
    ("weekday", 0, 7),
)
_ITERATION = "iteration"
_ATTEMPT = "attempt"
_TEMPLATE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_-]*)((?:\.[A-Za-z0-9_-]+)*)\s*\}\}")
_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ROOT = "workflow"

# --- Nœud http ---------------------------------------------------------------
# En-têtes qui ne doivent jamais être écrits en clair dans un graphe : c'est
# exactement ce qu'on demande de faire passer par ``auth.integration_id`` (pas
# encore disponible, voir validate_graph) plutôt que par un secret recopié
# dans la configuration, visible de quiconque lit ou exporte le workflow.
_FORBIDDEN_HTTP_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-api-key",
}
_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
MIN_HTTP_TIMEOUT, MAX_HTTP_TIMEOUT, DEFAULT_HTTP_TIMEOUT = 1, 30, 15
MAX_HTTP_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_HTTP_REDIRECTS = 5

# --- Nœud notification --------------------------------------------------------
_NOTIF_CHANNELS = {"email", "app", "teams"}
MAX_NOTIFICATION_RECIPIENTS = 10
# Pièces jointes d'un email : des refs de fichiers produits (nœud file) ou
# reçus (trigger email), résolues pour le propriétaire seulement.
MAX_NOTIFICATION_ATTACHMENTS = 5

# --- Nœuds file et file_save --------------------------------------------------
FILE_FORMATS = tuple(workflow_files.FORMATS)
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILE_ROWS = 10_000
# Word et PDF : texte borné en caractères (et en lignes, plus bas).
MAX_FILE_TEXT_CHARS = 200_000
# Bornées avant construction : des objets aux clés toutes différentes
# multiplient les colonnes, donc les cellules.
MAX_FILE_COLUMNS = 1_000
MAX_FILE_CELLS = 500_000
# Une valeur non textuelle est écrite en JSON indenté : l'indentation croît
# avec la profondeur, bornée avant toute sérialisation.
MAX_FILE_DEPTH = 50
# Word et PDF : tableaux Markdown (Word plafonne à 63 colonnes) et lignes
# (le rendu PDF coûte surtout à la ligne : ≈ 5 s pour 2 000 lignes).
MAX_DOC_TABLE_COLUMNS = 63
MAX_DOC_TABLE_CELLS = 20_000
MAX_FILE_TEXT_LINES = 2_000
MAX_FILE_NAME = 120
# Règles d'Excel pour un nom de feuille.
_SHEET_FORBIDDEN = re.compile(r"[\[\]:*?/\\]")
MAX_SHEET_NAME = 31
FILE_SAVE_PROVIDERS = ("onedrive",)
_FILE_SAVE_CONFLICTS = ("rename", "replace", "fail")
MAX_FILE_FOLDER = 200

RunAgent = Callable[[str, str], Awaitable[Any]]
RunTool = Callable[[str, dict], Awaitable[Any]]
# (node_id, channel, destinataires rendus, sujet rendu, corps rendu) -> nombre
# d'envois effectués. Construit dans workflow_runtime.bindings_for, comme
# run_tool : les notifications "app" et "teams" doivent connaître le
# propriétaire du run pour savoir QUI notifier (app) ou quel webhook viser
# (teams, résolu depuis son intégration chiffrée), ce que ce module ignore
# volontairement.
RunNotify = Callable[[str, str, list, str, str], Awaitable[int]]
RunRag = Callable[[str, str, int], Awaitable[dict]]
# Résolu côté routeur (mêmes droits que pour lancer ce workflow directement) ;
# ``None`` si l'appelant ne trouve pas — ou ne peut pas voir — ce workflow_id.
ResolveWorkflow = Callable[[str], Awaitable[Optional["WorkflowGraph"]]]


class NodeServices(BaseModel):
    """Services des nœuds ``document``, ``classifier`` (moteur Jev) et
    ``db_write``, construits pour UN propriétaire par
    ``workflow_runtime.services_for`` — ce module ne sait ni lire une pièce
    jointe, ni joindre Jev, ni ouvrir une connexion.

    * ``document(ref)`` -> ``{"name", "text", "page_count"}`` : ref opaque
      d'une pièce jointe (``workflow_attachments``), propriétaire contrôlé ;
    * ``jev_classify(labels, text, instructions, min_confidence)`` ->
      ``{"label", "confidence", "uncertain", "best_guess"[, "usage"]}`` ;
    * ``db_write(connection, table, row)`` -> ``{"inserted"}`` : valeurs
      liées, jamais concaténées dans le SQL ;
    * ``save_file(name, content_type, data)`` -> ``{"name", "ref", "size",
      "content_type"}`` : stocke un fichier produit pour le propriétaire ;
    * ``save_to_drive(provider, ref, folder, conflict)`` -> ``{"name",
      "path", "web_url"}`` : dépose la ref dans son stockage en ligne.
    """

    model_config = {"arbitrary_types_allowed": True}

    document: Optional[Callable[[str], Awaitable[dict]]] = None
    jev_classify: Optional[Callable[[dict, str, str, float], Awaitable[dict]]] = None
    db_write: Optional[Callable[[str, str, dict], Awaitable[dict]]] = None
    save_file: Optional[Callable[[str, str, bytes], Awaitable[dict]]] = None
    save_to_drive: Optional[Callable[[str, str, str, str], Awaitable[dict]]] = None


class UpstreamArgs(dict):
    """Entrée amont passée à un outil faute d arguments déclarés.

    Le runtime n en garde que les paramètres que l outil accepte : le
    payload d un trigger n a aucune raison de coïncider avec la signature
    de l outil. Des arguments déclarés restent un ``dict`` et passent tels
    quels, pour qu une faute de frappe de l utilisateur se voie.
    """


class GraphError(WorkflowUserError):
    """Le graphe est invalide ; rien n'a été exécuté."""


class Node(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    type: NodeType
    label: Optional[str] = None
    config: dict = Field(default_factory=dict)
    position: Optional[dict] = None


class GraphEdge(BaseModel):
    id: Optional[str] = None
    source: str
    target: str
    route: Optional[str] = None


class TestOutputExpectation(BaseModel):
    """Sortie finale attendue : égalité profonde, inclusion de texte, ou ignorée."""

    mode: Literal["equals", "contains", "ignore"]
    value: Any = None


class TestExpectation(BaseModel):
    status: Literal["done", "error"]
    # id de nœud routeur → route attendue ; un nœud absent n'est pas une
    # erreur de structure : l'UI le signale comme attendu obsolète.
    routes: Optional[dict[str, str]] = None
    output: Optional[TestOutputExpectation] = None


class WorkflowTestCase(BaseModel):
    """Cas de test rejouable depuis le Studio ; ignoré par le moteur."""

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    payload: Any = None
    expect: TestExpectation


class WorkflowSettings(BaseModel):
    """Réglages du workflow, hors nœuds. ``None`` = valeur par défaut."""

    # « Me prévenir en cas d'échec » (``workflow_alerts``) : par défaut, oui
    # sur un workflow publié, non sur un brouillon.
    notify_on_failure: Optional[bool] = None


class WorkflowGraph(BaseModel):
    version: Literal[1] = 1
    nodes: list[Node] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    # None (et non []) : avec exclude_none, un graphe sans tests reste stocké
    # à l'identique.
    tests: Optional[list[WorkflowTestCase]] = None
    settings: Optional[WorkflowSettings] = None

    @model_validator(mode="after")
    def _unique_test_ids(self):
        ids = [t.id for t in self.tests or []]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ValueError(f"identifiants de test en double : {', '.join(dup)}")
        return self


# --- Gabarits et règles -----------------------------------------------------


def _lookup(outputs: dict, ref: str, path: str, node_id: Optional[str] = None) -> Any:
    if ref not in outputs:
        return None
    value = outputs[ref]
    for key in [k for k in path.split(".") if k]:
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        elif isinstance(value, (str, int, float, bool)):
            full = f"{ref}{path}"
            raise GraphError(
                f"{node_id} : {{{{{full}}}}} invalide à l'exécution — la "
                f"sortie de {ref} est une valeur simple, utilisez {{{{{ref}}}}}",
                code="template_ref_invalid",
                params={"node": node_id or "", "ref": full},
            )
        else:
            return None
    return value


class _RenderBudget:
    """Ce qu'un rendu peut encore produire ; épuisé, il lève render_too_large."""

    def __init__(self, node_id: Optional[str]):
        self.left = MAX_RENDERED_CHARS
        self.node_id = node_id

    def spend(self, n: int) -> None:
        self.left -= n
        if self.left < 0:
            raise GraphError(
                f"{self.node_id} : gabarit trop grand une fois rendu "
                f"(max {MAX_RENDERED_CHARS} caractères)",
                code="render_too_large",
                params={"node": self.node_id or "", "max": str(MAX_RENDERED_CHARS)},
            )


def _value_size(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if value is None or isinstance(value, (bool, int, float)):
        return 0
    return len(json.dumps(value, ensure_ascii=False, default=str))


def render(
    template: Any,
    outputs: dict,
    node_id: Optional[str] = None,
    _budget: Optional[_RenderBudget] = None,
) -> Any:
    """Résout les gabarits ``{{noeud.chemin}}`` d'une valeur (récursivement).

    ``node_id`` est le nœud dont la configuration est rendue : il n'accuse
    personne d'autre si le chemin traverse un scalaire (``template_ref_invalid``,
    voir ``_lookup``).

    Le rendu s'arrête dès qu'il dépasse ``MAX_RENDERED_CHARS``
    (``render_too_large``) : chaque morceau est compté avant d'être ajouté,
    la chaîne géante n'est jamais construite.
    """
    budget = _budget if _budget is not None else _RenderBudget(node_id)
    if isinstance(template, dict):
        return {k: render(v, outputs, node_id, budget) for k, v in template.items()}
    if isinstance(template, list):
        return [render(v, outputs, node_id, budget) for v in template]
    if not isinstance(template, str):
        return template
    whole = _TEMPLATE.fullmatch(template.strip())
    if whole:
        value = _lookup(outputs, whole.group(1), whole.group(2), node_id)
        budget.spend(_value_size(value))
        return value

    parts: list[str] = []
    last = 0
    for m in _TEMPLATE.finditer(template):
        literal = template[last : m.start()]
        budget.spend(len(literal))
        parts.append(literal)
        v = _lookup(outputs, m.group(1), m.group(2), node_id)
        if v is not None:
            text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            budget.spend(len(text))
            parts.append(text)
        last = m.end()
    tail = template[last:]
    budget.spend(len(tail))
    parts.append(tail)
    return "".join(parts)


def _refs(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set().union(*(_refs(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_refs(v) for v in value)) if value else set()
    return (
        {m.group(1) for m in _TEMPLATE.finditer(value)}
        if isinstance(value, str)
        else set()
    )


def _ref_paths(value: Any) -> set[tuple[str, str]]:
    """Comme ``_refs``, mais garde le chemin : ``{{id.a.b}}`` -> ``(id, '.a.b')``."""
    if isinstance(value, dict):
        return set().union(*(_ref_paths(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_ref_paths(v) for v in value)) if value else set()
    if not isinstance(value, str):
        return set()
    return {(m.group(1), m.group(2)) for m in _TEMPLATE.finditer(value)}


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rule_subject(rule: dict, scope: dict, node_id: str, default: Any) -> Any:
    """La valeur qu'une règle teste : son ``field`` rendu, ou ``default``
    (l'entrée du routeur, la sortie de l'itération) quand il est vide.

    Rendre un champ vide donnait ``""`` : la règle comparait une chaîne vide
    et la route par défaut était prise à chaque run, sans aucune erreur.
    """
    field = rule.get("field")
    if field is None or (isinstance(field, str) and not field.strip()):
        return default
    return render(field, scope, node_id)


_ON_ERROR = ("fail", "continue", "route")
# Nœuds dont l'échec peut être géré (``on_error``) : ceux qui appellent un
# agent, un outil, le réseau, la base ou un autre workflow. Un classifieur
# n'a pas de ``continue`` : sans route, il ne mène nulle part.
_ON_ERROR_TYPES = {
    "agent",
    "tool",
    "extract",
    "classifier",
    "rag",
    "http",
    "subworkflow",
    "notification",
    "document",
    "db_write",
}
_ERROR_ROUTE = "error"
# Route interne des arêtes de succès d'un nœud ``on_error: route`` : ADK
# déclenche toujours une arête sans route, l'échec partirait aussi par là.
# Jamais stockée dans le graphe ni émise.
_SUCCESS_ROUTE = "__success__"
# Ce qu'un « Reprendre ici » reprend de l'instantané d'échec pour rejouer
# l'amont ; ``handled_errors`` garde un échec absorbé visible au rejeu.
RESUME_KEYS = ("outputs", "routes", "artifacts", "handled_errors")
# Sortie d'un échec géré (``route``, ou ``continue`` sans résultat partiel),
# la même que la route ``error`` d'un ``try``.
_ERROR_OUTPUT_KEYS = {"code", "detail", "params", "node"}
# ``timeout_s`` d'un nœud ; ``http`` garde le sien (borne et code propres).
# Seulement là où l'annulation arrête vraiment le travail : un agent tourne
# derrière un appel HTTP à ADK (le serveur continue sans le client), un outil
# synchrone dans un thread qu'on ne peut pas interrompre.
_TIMEOUT_TYPES = {"subworkflow"}
MIN_NODE_TIMEOUT, MAX_NODE_TIMEOUT = 1, 3600
# Ce qu'un nœud agent ou tool promet de rendre. « any » (ou absent) garde le
# comportement d'avant : la réponse passe telle quelle, texte ou JSON.
_OUTPUT_TYPES = ("any", "text", "json")
_ON_QUESTION = ("continue", "fail")
# Ces outils rendent un identifiant qu'ils n'ont pas créé (lecture seule) :
# le montrer comme un résultat du run induirait en erreur.
_READ_ONLY_ARTIFACT_TOOLS = {"tool_describe_dataset"}
_MAX_RUN_ARTIFACTS = 50
_CLASSIFIER_ENGINES = ("agent", "jev")
_UNCERTAIN = "uncertain"
_DEFAULT_MIN_CONFIDENCE = 0.7
MAX_DOCUMENT_FILES = 10
MAX_DB_WRITE_COLUMNS = 50
_SQL_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_TOOL_CONFIG_REF = re.compile(r"^tool_config\d+$")
_MAX_REPORTED_ERROR = 500


def tool_reported_error(result: Any) -> Optional[str]:
    """Le message d'erreur qu'un outil renvoie DANS son résultat, sinon ``None``.

    Les outils du portfolio ne lèvent presque jamais : ils renvoient
    ``{"status": "error", ...}`` ou ``{"success": False, ...}``. Seules ces deux
    formes exactes comptent ; tout autre résultat est un succès.
    """
    if not isinstance(result, dict):
        return None
    if result.get("status") != "error" and result.get("success") is not False:
        return None
    for key in ("error_message", "message", "error"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:_MAX_REPORTED_ERROR]
    return "erreur sans message"


def evaluate_rule(rule: dict, value: Any) -> bool:
    op, expected = rule.get("op", "eq"), rule.get("value")
    if op == "exists":
        return value is not None
    if op == "eq":
        return value == expected
    if op == "ne":
        return value != expected
    if op in ("gt", "gte", "lt", "lte"):
        a, b = _num(value), _num(expected)
        if a is None or b is None:
            return False
        return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[op]
    if op == "contains":
        return value is not None and str(expected).lower() in str(value).lower()
    if op == "in":
        return isinstance(expected, list) and value in expected
    raise GraphError(f"opérateur inconnu : {op}")


# --- Validation ---------------------------------------------------------------


def _declared_routes(node: Node) -> set[str]:
    cfg = node.config
    if node.type == "router":
        routes = {r.get("route") for r in cfg.get("rules") or []}
        if cfg.get("default_route"):
            routes.add(cfg["default_route"])
        return {r for r in routes if r}
    if node.type == "try":
        return {"ok", "error"}
    if node.type == "condition":
        return {"true", "false"}
    if node.type == "approval":
        routes = {c.get("route") for c in _decision_choices(node)}
        if node.config.get("mode", "choices") == "both":
            routes.add(_TEXT_ROUTE)
        return routes
    routes = {r.get("route") for r in cfg.get("routes") or [] if r.get("route")}
    if node.type == "classifier" and cfg.get("engine") == "jev":
        routes.add(_UNCERTAIN)
    if _routes_on_error(node):
        routes.add(_ERROR_ROUTE)
    return routes


def _on_error(node: Node) -> str:
    """Mode effectif : ``null`` ou une valeur que ce type n'a pas valent
    ``fail``, comme dans le Studio ; un graphe enregistré reste exécutable."""
    mode = node.config.get("on_error") or "fail"
    if (
        node.type not in _ON_ERROR_TYPES
        or mode not in _ON_ERROR
        or (node.type == "classifier" and mode == "continue")
    ):
        return "fail"
    return mode


def _routes_on_error(node: Node) -> bool:
    """Le nœud a-t-il une sortie ``error`` (``on_error: route``) ?"""
    return node.type in _ON_ERROR_TYPES and _on_error(node) == "route"


def _error_output(exc: BaseException, node_id: Optional[str]) -> dict:
    """Ce qu'un échec rend à la suite du flux : jamais l'exception brute."""
    fields = error_fields(exc)
    return {
        "code": fields.get("code"),
        "detail": fields.get("detail"),
        "params": fields.get("params") or {},
        "node": getattr(exc, "_apowerb_inner_node", None) or node_id,
    }


def _decision_choices(node: Node) -> list[dict]:
    return [c for c in node.config.get("choices") or [] if isinstance(c, dict)]


def _is_routed(node: Node) -> bool:
    """Les arêtes sortantes portent-elles une route ? Une décision en mode
    ``text`` n'a qu'une sortie ; ses autres modes routent par choix."""
    if node.type == "approval":
        return node.config.get("mode", "choices") != "text"
    return node.type in _ROUTED


def _refuse_nested_decision(node: Node, body: "WorkflowGraph") -> None:
    """Une décision ne peut pas suspendre un corps de loop/try ni un
    sous-workflow : la reprise ne sait pas restaurer une itération en cours."""
    nested = [n.id for n in body.nodes if n.type == "approval"]
    if nested:
        raise GraphError(
            f"{node.id} : décision humaine {nested[0]} impossible ici "
            "(corps de loop/try ou sous-workflow)",
            code="approval_nested",
            params={"node": node.id, "decision": nested[0]},
        )


def check_decision_answer(
    prompt: dict, choice: Optional[str], text: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    """La réponse est-elle permise par la décision ? Renvoie ``(choice, text)``.

    ``choices`` : un choix déclaré ; ``text`` : un texte non vide ; ``both`` :
    l'un ou l'autre (un choix garde le texte en commentaire).
    """
    mode = prompt.get("mode", "choices")
    routes = {c.get("route") for c in prompt.get("choices") or []}
    text = text.strip() if isinstance(text, str) and text.strip() else None
    ok = (
        (mode == "choices" and choice in routes and text is None)
        or (mode == "text" and choice is None and text is not None)
        or (mode == "both" and (choice in routes or (choice is None and text)))
    )
    if not ok:
        raise GraphError(
            "réponse non permise par cette décision",
            code="decision_invalid_answer",
            params={"mode": mode},
        )
    return choice, text


def _body_graph(
    node: Node, key: str = "body", *, workflow_id: Optional[str] = None
) -> WorkflowGraph:
    """Parse et valide le sous-graphe d'un corps (``loop`` ou ``try``).

    Structure valide, règles internes cohérentes, exactement un déclencheur —
    partagé par les deux nœuds qui exécutent un corps isolé. ``workflow_id``
    est transmis pour qu'un ``subworkflow`` niché dans le corps refuse aussi
    de s'appeler lui-même.
    """
    if not isinstance(node.config.get(key), dict):
        raise GraphError(f"{node.id} : {key} manquant (le sous-graphe à exécuter)")
    try:
        body = WorkflowGraph.model_validate(node.config[key])
        validate_graph(body, workflow_id=workflow_id)
    except GraphError as exc:
        raise GraphError(f"{node.id} (corps) : {exc}") from exc
    except ValueError as exc:
        raise GraphError(f"{node.id} (corps) : graphe mal formé") from exc
    _refuse_nested_decision(node, body)
    if [n.type for n in body.nodes].count("trigger") != 1:
        raise GraphError(f"{node.id} (corps) : il faut exactement un déclencheur")
    return body


def _loop_body(node: Node, *, workflow_id: Optional[str] = None) -> WorkflowGraph:
    cfg = node.config
    mode, cap = cfg.get("mode"), cfg.get("max_iterations")
    if mode not in ("foreach", "until"):
        raise GraphError(
            f"{node.id} : mode de boucle inconnu {mode!r} (foreach ou until)"
        )
    if isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= _MAX_LOOP:
        raise GraphError(
            f"{node.id} : max_iterations doit être un entier de 1 à {_MAX_LOOP}"
        )
    if mode == "foreach" and not cfg.get("items"):
        raise GraphError(f"{node.id} : items manquant (la liste à parcourir)")
    if mode == "until" and not isinstance(cfg.get("until"), dict):
        raise GraphError(f"{node.id} : condition until manquante")
    return _body_graph(node, workflow_id=workflow_id)


def _bounded_int(
    cfg: dict, key: str, node_id: str, lo: int, hi: int, default: int = 0
) -> int:
    value = cfg.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise GraphError(f"{node_id} : {key} doit être un entier de {lo} à {hi}")
    return value


def _try_config(node: Node, *, workflow_id: Optional[str] = None) -> WorkflowGraph:
    """Bornes de ``retries``/``retry_delay_ms``, puis corps sans try/loop imbriqué.

    Même restriction que le ``loop`` actuel pour son propre corps : aucune —
    ``_loop_body`` ne l'interdit pas (vérifié, aucun contrôle de type dans le
    corps). Elle est donc ajoutée ici spécifiquement pour ``try``, comme
    demandé, sans toucher au comportement existant de ``loop``.
    """
    _bounded_int(node.config, "retries", node.id, 0, _MAX_RETRIES)
    _bounded_int(node.config, "retry_delay_ms", node.id, 0, _MAX_RETRY_DELAY_MS)
    body = _body_graph(node, workflow_id=workflow_id)
    if any(n.type in ("try", "loop") for n in body.nodes):
        raise GraphError(
            f"{node.id} (corps) : un try ne peut pas contenir de try ni de loop imbriqué"
        )
    return body


def _validate_extract_fields(node: Node) -> None:
    fields = node.config.get("fields")
    if not isinstance(fields, list) or not 1 <= len(fields) <= _MAX_EXTRACT_FIELDS:
        raise GraphError(
            f"{node.id} : fields doit compter de 1 à {_MAX_EXTRACT_FIELDS} champs"
        )
    names: set[str] = set()
    for f in fields:
        name = f.get("name") if isinstance(f, dict) else None
        if not isinstance(name, str) or not _FIELD_NAME.match(name):
            raise GraphError(f"{node.id} : nom de champ invalide : {name!r}")
        if name in names:
            raise GraphError(f"{node.id} : champ dupliqué : {name}")
        names.add(name)
        if f.get("type") not in EXTRACT_FIELD_TYPES:
            raise GraphError(
                f"{node.id} : type de champ inconnu {f.get('type')!r} pour {name} "
                f"(attendu : {', '.join(EXTRACT_FIELD_TYPES)})"
            )


def _outer_refs(node: Node) -> set[str]:
    """Les nœuds du graphe englobant qu'une configuration référence."""
    if node.type == "loop":
        return _refs(node.config.get("items")) | (
            _refs(node.config.get("until")) - {_ITERATION}
        )
    if node.type == "try":
        return (
            set()
        )  # le corps est isolé ; retries/retry_delay_ms ne sont pas des gabarits
    return _refs(node.config)


def _template_paths(node: Node) -> tuple[set[tuple[str, str]], set[str]]:
    """(nœud, chemin) référencés par un nœud ; le pseudo-nœud ``iteration``
    (condition ``until`` d'une boucle) est séparé, il n'a pas d'ancêtre.
    """
    if node.type == "try":
        return set(), set()  # le corps est isolé, comme dans _outer_refs
    if node.type != "loop":
        return _ref_paths(node.config), set()
    until_paths = _ref_paths(node.config.get("until"))
    outer = _ref_paths(node.config.get("items")) | {
        (rid, path) for rid, path in until_paths if rid != _ITERATION
    }
    iteration = {path for rid, path in until_paths if rid == _ITERATION}
    return outer, iteration


def convert_value(value: Any, to: str) -> Any:
    """``value`` sous la forme ``to`` ; ``ValueError`` si elle ne s'y lit pas."""
    if to == "text":
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)
    if to == "json":
        if not isinstance(value, str):
            return value
        parsed = try_parse_json(value)
        if isinstance(parsed, str):
            raise ValueError("not JSON")
        return parsed
    if to == "number":
        if isinstance(value, bool):
            raise ValueError("a boolean is not a number")
        if isinstance(value, (int, float)):
            return value
        number = float(str(value).strip().replace(",", "."))
        return int(number) if number.is_integer() else number
    if to == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        word = str(value).strip().lower()
        if word in _TRUE:
            return True
        if word in _FALSE:
            return False
        raise ValueError(f"{word!r} is not a boolean")
    if to == "list":
        if value is None:
            return []
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            parsed = try_parse_json(value)
            if isinstance(parsed, list):
                return parsed
            return [line.strip() for line in value.splitlines() if line.strip()]
        return [value]
    if to == "csv":
        if isinstance(value, str):
            return _csv_to_rows(value)
        if isinstance(value, list) and all(isinstance(r, dict) for r in value):
            return _rows_to_csv(value)
        raise ValueError(f"cannot read csv from {type(value).__name__}")
    if to == "date":
        return _parse_date(value).isoformat()
    raise ValueError(f"unknown conversion {to!r}")


def _parse_cron_field(part_group: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in part_group.split(","):
        rng, step = part, 1
        if "/" in part:
            rng, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise ValueError(f"pas invalide : {part!r}")
            step = int(step_s)
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            a, b = rng.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise ValueError(f"plage invalide : {part!r}")
            start, end = int(a), int(b)
        elif rng.isdigit():
            start = end = int(rng)
        else:
            raise ValueError(f"champ invalide : {part!r}")
        if not (lo <= start <= hi and lo <= end <= hi and start <= end):
            raise ValueError(f"hors bornes [{lo}-{hi}] : {part!r}")
        values.update(range(start, end + 1, step))
    return values


def parse_cron(cron: str) -> dict[str, set[int]]:
    """5 champs (minute heure jour mois jour_semaine) -> ensembles de valeurs.

    Supporte ``*``, ``A``, ``A-B``, ``A,B,C`` et ``.../N`` (pas), combinables.
    ``jour_semaine`` accepte 0-7 (0 et 7 valent dimanche) ; 7 est ramené à 0.
    """
    parts = (cron or "").split()
    if len(parts) != 5:
        raise GraphError(
            f"cron invalide (5 champs attendus, {len(parts)} reçus) : {cron!r}",
            code="invalid_cron",
        )
    parsed: dict[str, set[int]] = {}
    for (name, lo, hi), part in zip(_CRON_FIELD_BOUNDS, parts):
        try:
            parsed[name] = _parse_cron_field(part, lo, hi)
        except ValueError as exc:
            raise GraphError(
                f"cron invalide (champ {name}) : {exc}",
                code="invalid_cron",
                params={"field": name},
            ) from None
    if 7 in parsed["weekday"]:
        parsed["weekday"].discard(7)
        parsed["weekday"].add(0)
    return parsed


def _check_cron_min_interval(cron: str) -> None:
    """Refuse un cron qui peut se déclencher à moins de 5 minutes d'intervalle.

    Ne modélise que le pire cas des champs jour/mois/jour_semaine (ignorés :
    un cron qui ne correspond qu'à un jour par mois est de toute façon bien
    au-delà de l'intervalle minimal). Seuls minute et heure comptent : c'est
    la seule paire qui peut faire tomber deux déclenchements dans la même
    fenêtre de 5 minutes.
    """
    fields = parse_cron(cron)
    minutes = sorted(fields["minute"])
    if not minutes:
        raise GraphError(
            "cron invalide : aucune minute ne correspond", code="invalid_cron"
        )
    gaps = [b - a for a, b in zip(minutes, minutes[1:])]
    if len(fields["hour"]) > 1:
        # Plus d'une heure retenue : la minute la plus haute d'une heure peut
        # être suivie de la plus basse de l'heure d'après.
        gaps.append(60 - minutes[-1] + minutes[0])
    if gaps and min(gaps) < _MIN_CRON_INTERVAL_MINUTES:
        raise GraphError(
            f"cron trop fréquent : intervalle minimal {_MIN_CRON_INTERVAL_MINUTES} minutes",
            code="cron_too_frequent",
        )


def _check_timezone(tz_name: str) -> None:
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise GraphError(
            f"fuseau horaire inconnu : {tz_name!r}", code="unknown_timezone"
        ) from None


def _check_at_not_past(at: str, tz_name: str) -> None:
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        raise GraphError(f"date/heure invalide : {at!r}", code="invalid_at") from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo(tz_name))
    if when.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise GraphError(f"{at!r} est déjà passé", code="at_in_past")


def _require_trigger_str(cfg: dict, field: str, *, code: str) -> str:
    value = cfg.get(field)
    if not isinstance(value, str) or not value.strip():
        raise GraphError(
            f"champ requis manquant : {field}", code=code, params={"field": field}
        )
    return value


def validate_trigger_config(
    cfg: dict,
    *,
    node_id: str = "trigger",
    workflow_id: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> None:
    """Valide ``config`` d'un nœud ``trigger`` pour l'un des 8 kinds du contrat.

    Validation de FORME uniquement (plus, depuis T2, deux vérifications
    d'appartenance quand ``owner_id`` est connu — voir plus bas). Les 5 kinds
    T2 (email, agent_tool, form, file, workflow_done) sont désormais exécutés
    par le moteur (``core.workflow_triggers``) ; cette fonction ne fait
    toujours que la forme.

    ``workflow_id``, quand connu (édition d'un workflow existant), permet le
    refus d'un ``workflow_done`` qui s'écouterait lui-même.

    ``owner_id``, quand connu (appel depuis ``workflow_main``, où le
    propriétaire est toujours disponible), active deux contrôles qui ont
    besoin de la base : un ``agent_tool.tool_name`` déjà pris par un AUTRE
    workflow du même propriétaire, et un ``workflow_done.workflow_id`` qui ne
    lui appartient pas. Import différé (``workflow_triggers``/``workflow_main``
    dépendent tous deux de ce module) pour éviter un cycle au chargement.
    """
    kind = cfg.get("kind", "manual")
    if kind not in TRIGGER_KINDS:
        raise GraphError(
            f"{node_id} : kind de trigger inconnu {kind!r} "
            f"(attendu : {', '.join(TRIGGER_KINDS)})",
            code="unknown_trigger_kind",
            params={"node": node_id, "kind": str(kind)},
        )
    if kind == "manual":
        return
    if kind == "webhook":
        hmac_flag = cfg.get("hmac", False)
        if not isinstance(hmac_flag, bool):
            raise GraphError(
                f"{node_id} : hmac doit être un booléen",
                code="invalid_field",
                params={"field": "hmac"},
            )
        return
    if kind == "schedule":
        cron, at = cfg.get("cron"), cfg.get("at")
        if bool(cron) == bool(at):
            raise GraphError(
                f"{node_id} : exactement un de cron ou at est requis",
                code="schedule_needs_one_of_cron_or_at",
            )
        tz_name = cfg.get("timezone") or _DEFAULT_TRIGGER_TIMEZONE
        _check_timezone(tz_name)
        if cron:
            _check_cron_min_interval(cron)
        else:
            _check_at_not_past(at, tz_name)
        return
    if kind == "email":
        provider = cfg.get("provider")
        if provider not in _EMAIL_PROVIDERS:
            raise GraphError(
                f"{node_id} : provider email inconnu {provider!r} "
                f"(attendu : {', '.join(_EMAIL_PROVIDERS)})",
                code="unknown_email_provider",
            )
        for field in ("from_filter", "subject_filter"):
            value = cfg.get(field)
            if value is not None and not isinstance(value, str):
                raise GraphError(
                    f"{node_id} : {field} doit être une chaîne ou null",
                    code="invalid_field",
                    params={"field": field},
                )
        from_filter = (cfg.get("from_filter") or "").strip()
        if from_filter and not _EMAIL_FROM_FILTER.fullmatch(from_filter):
            raise GraphError(
                f"{node_id} : from_filter doit être une adresse (x@y.fr) ou un "
                "domaine (@y.fr ou y.fr)",
                code="invalid_field",
                params={"field": "from_filter"},
            )
        return
    if kind == "agent_tool":
        tool_name = cfg.get("tool_name")
        if not isinstance(tool_name, str) or not _TOOL_NAME_RE.match(tool_name):
            raise GraphError(
                f"{node_id} : tool_name invalide {tool_name!r} "
                "(attendu : ^[a-z][a-z0-9_]{2,40}$)",
                code="invalid_tool_name",
            )
        _require_trigger_str(cfg, "description", code="tool_description_required")
        schema = cfg.get("input_schema")
        if not isinstance(schema, list):
            raise GraphError(
                f"{node_id} : input_schema doit être une liste",
                code="invalid_input_schema",
            )
        names: set[str] = set()
        for field in schema:
            if not isinstance(field, dict) or not field.get("name"):
                raise GraphError(
                    f"{node_id} : champ input_schema sans nom",
                    code="invalid_input_schema",
                )
            if field["name"] in names:
                raise GraphError(
                    f"{node_id} : champ dupliqué dans input_schema : {field['name']}",
                    code="duplicate_tool_field",
                )
            names.add(field["name"])
            if field.get("type") not in _TOOL_ARG_TYPES:
                raise GraphError(
                    f"{node_id} : type de champ inconnu {field.get('type')!r} "
                    f"pour {field['name']}",
                    code="invalid_input_schema_type",
                )
        if owner_id is not None:
            from apowerb.core.workflow_triggers import tool_name_taken

            if tool_name_taken(
                tool_name, owner_id=owner_id, exclude_workflow_id=workflow_id
            ):
                raise GraphError(
                    f"{node_id} : tool_name {tool_name!r} déjà pris par un "
                    "autre workflow",
                    code="tool_name_taken",
                    params={"tool_name": tool_name},
                )
        return
    if kind == "form":
        _require_trigger_str(cfg, "title", code="form_title_required")
        if cfg.get("description") is not None and not isinstance(
            cfg.get("description"), str
        ):
            raise GraphError(
                f"{node_id} : description doit être une chaîne ou null",
                code="invalid_field",
                params={"field": "description"},
            )
        fields = cfg.get("fields")
        if not isinstance(fields, list) or not fields:
            raise GraphError(
                f"{node_id} : au moins un champ de formulaire est requis",
                code="form_fields_required",
            )
        names = set()
        for field in fields:
            if (
                not isinstance(field, dict)
                or not field.get("name")
                or not field.get("label")
            ):
                raise GraphError(
                    f"{node_id} : champ de formulaire invalide",
                    code="invalid_form_field",
                )
            if field["name"] in names:
                raise GraphError(
                    f"{node_id} : champ de formulaire dupliqué : {field['name']}",
                    code="duplicate_form_field",
                )
            names.add(field["name"])
            if field.get("type") not in _FORM_FIELD_TYPES:
                raise GraphError(
                    f"{node_id} : type de champ de formulaire inconnu {field.get('type')!r}",
                    code="invalid_form_field",
                )
        if cfg.get("access") not in _FORM_ACCESS:
            raise GraphError(
                f"{node_id} : access inconnu {cfg.get('access')!r} "
                f"(attendu : {', '.join(_FORM_ACCESS)})",
                code="invalid_form_access",
            )
        return
    if kind == "file":
        provider = cfg.get("provider")
        if provider not in _FILE_PROVIDERS:
            raise GraphError(
                f"{node_id} : provider fichier inconnu {provider!r} "
                f"(attendu : {', '.join(_FILE_PROVIDERS)})",
                code="unknown_file_provider",
            )
        _require_trigger_str(cfg, "folder_id", code="folder_id_required")
        _require_trigger_str(cfg, "folder_label", code="folder_label_required")
        interval = cfg.get("interval_min", 15)
        if (
            isinstance(interval, bool)
            or not isinstance(interval, int)
            or not (
                _MIN_FILE_INTERVAL_MINUTES <= interval <= _MAX_FILE_INTERVAL_MINUTES
            )
        ):
            raise GraphError(
                f"{node_id} : interval_min doit être un entier entre "
                f"{_MIN_FILE_INTERVAL_MINUTES} et {_MAX_FILE_INTERVAL_MINUTES}",
                code="invalid_file_interval",
            )
        return
    if kind == "workflow_done":
        source_id = _require_trigger_str(
            cfg, "workflow_id", code="workflow_done_workflow_id_required"
        )
        if cfg.get("on") not in _WORKFLOW_DONE_ON:
            raise GraphError(
                f"{node_id} : on inconnu {cfg.get('on')!r} "
                f"(attendu : {', '.join(_WORKFLOW_DONE_ON)})",
                code="invalid_workflow_done_on",
            )
        if workflow_id is not None and source_id == workflow_id:
            raise GraphError(
                f"{node_id} : un workflow ne peut pas s'écouter lui-même",
                code="workflow_done_self_listen",
            )
        if owner_id is not None:
            from apowerb.core.workflow_main import get_workflow

            if get_workflow(source_id, owner_id=owner_id) is None:
                raise GraphError(
                    f"{node_id} : workflow source introuvable {source_id!r}",
                    code="workflow_done_unknown_source",
                    params={"workflow_id": source_id},
                )
        return


def trigger_spec(graph: WorkflowGraph) -> dict:
    """``config`` du nœud ``trigger`` de tête, ``{"kind": "manual"}`` à défaut.

    Ne regarde que les nœuds de premier niveau : le déclencheur du corps
    d'une boucle (``_loop_body``) vit dans un sous-graphe séparé et n'est pas
    le trigger automatique du workflow.
    """
    for node in graph.nodes:
        if node.type == "trigger":
            return {"kind": "manual", **node.config}
    return {"kind": "manual"}


_SCALAR = "scalar"
_KNOWN_DICT = "dict"
_UNKNOWN = "unknown"
_SCALAR_CONVERT_TARGETS = {"text", "number", "boolean", "date"}
# Sorties à clés fixes, telles que construites par le moteur.
_FIXED_OUTPUT_KEYS = {
    "rag": {"query", "passages"},
    "http": {"status", "headers", "body"},
    "notification": {"channel", "sent"},
    "document": {"documents", "text", "count"},
    "db_write": {"table", "inserted"},
    "file": {"name", "ref", "size", "content_type", "format", "rows"},
    "file_save": {"provider", "name", "path", "web_url"},
    "approval": {"choice", "text", "answered_by", "answered_at"},
}


def _first_segment(path: str) -> Optional[str]:
    parts = [p for p in path.split(".") if p]
    return parts[0] if parts else None


def _output_form(node: Node, graph: WorkflowGraph) -> tuple[str, Optional[set[str]]]:
    """La forme de sortie d'un nœud connue statiquement (avant exécution).

    ``merge`` est le seul nœud à clés connues : ce sont les identifiants (du
    graphe) de ses entrées. ``convert`` vers texte/nombre/booléen est un
    scalaire garanti. ``agent`` ne l'est PAS : ``run_agent_message`` relit sa
    réponse en JSON quand elle y ressemble (``try_parse_json``), donc un
    chemin dessus n'est jamais refusé ici — seule l'exécution, qui voit la
    vraie valeur, peut le faire (voir ``_lookup``). Le reste (``trigger``,
    ``tool``, passthrough d'un ``router``/``classifier``, ``convert`` vers
    json/list, ``loop``) garde aussi une forme non garantie.
    """
    if node.type == "convert" and node.config.get("to") in _SCALAR_CONVERT_TARGETS:
        return _SCALAR, None
    if node.type == "merge":
        sources = {e.source for e in graph.edges if e.target == node.id}
        return _KNOWN_DICT, sources
    if node.type in ("set", "extract"):
        name = "key" if node.type == "set" else "name"
        fields = node.config.get("fields") or []
        return _KNOWN_DICT, {f.get(name) for f in fields if isinstance(f, dict)}
    if node.type in _FIXED_OUTPUT_KEYS:
        keys = _FIXED_OUTPUT_KEYS[node.type]
        if node.type in _ON_ERROR_TYPES and _on_error(node) != "fail":
            # Un échec géré rend sa description à la place de la sortie.
            keys = keys | _ERROR_OUTPUT_KEYS
        return _KNOWN_DICT, keys
    return _UNKNOWN, None


def _check_template_path(
    node_id: str, ref: str, path: str, target: Node, graph: WorkflowGraph
) -> None:
    seg = _first_segment(path)
    if seg is None:
        return
    full = f"{ref}{path}"
    if target.type in _ROUTED and seg == "route":
        raise GraphError(
            f"{node_id} : {{{{{full}}}}} invalide — {ref} ne stocke jamais sa "
            f"route, utilisez {{{{{ref}}}}} pour sa sortie",
            code="template_ref_invalid",
            params={"node": node_id, "ref": full},
        )
    form, keys = _output_form(target, graph)
    if form == _SCALAR:
        raise GraphError(
            f"{node_id} : {{{{{full}}}}} invalide — la sortie de {ref} est une "
            f"valeur simple, utilisez {{{{{ref}}}}}",
            code="template_ref_invalid",
            params={"node": node_id, "ref": full},
        )
    if form == _KNOWN_DICT and seg not in keys:
        raise GraphError(
            f"{node_id} : {{{{{full}}}}} invalide — {ref} n'a pas de champ "
            f"{seg!r}, utilisez {{{{{ref}}}}} ou l'un de : "
            f"{', '.join(sorted(keys))}",
            code="template_ref_invalid",
            params={"node": node_id, "ref": full},
        )


def _parse_http_body(text: str) -> Any:
    """JSON si ``text`` s'y lit, texte brut sinon (peu importe le content-type
    déclaré : un serveur qui ment sur son content-type ne doit pas nous faire
    planter, et un JSON sans content-type correct doit quand même être lu)."""
    try:
        return json.loads(text)
    except ValueError:
        return text


async def _read_capped_response(resp, node_id: str) -> dict:
    """Lit ``resp`` en flux, coupe au-delà de ``MAX_HTTP_RESPONSE_BYTES``."""
    chunks = bytearray()
    async for chunk in resp.aiter_bytes():
        chunks.extend(chunk)
        if len(chunks) > MAX_HTTP_RESPONSE_BYTES:
            raise GraphError(
                f"{node_id} : réponse trop grande",
                code="http_response_too_large",
                params={"node": node_id, "max": str(MAX_HTTP_RESPONSE_BYTES)},
            )
    text = bytes(chunks).decode(resp.encoding or "utf-8", errors="replace")
    return {
        "status": resp.status_code,
        "headers": dict(resp.headers),
        "body": _parse_http_body(text),
    }


async def _http_call(node_id: str, cfg: dict, outputs: dict) -> dict:
    """Requête HTTP bornée et protégée SSRF pour le nœud ``http``.

    Réutilise la garde SSRF de ``routers/rag/validators`` (résolution DNS,
    IP privées/loopback/link-local/réservées/multicast, forme d'URL) au lieu
    de la dupliquer : c'est elle qui décide ce qui est interne, ici on ne fait
    que traduire son refus en ``GraphError`` lisible côté workflow. Les
    redirections sont suivies à la main, chaque saut revalidé (même piège que
    ``index_url.py`` : httpx ``follow_redirects=True`` ne revalide pas la
    ``Location`` qu'il suit).
    """
    import httpx
    from fastapi import HTTPException as _HTTPException

    from apowerb.routers.rag.validators import (
        _is_disallowed_ip,
        _validate_url_not_internal,
    )

    def _refused(reason: str) -> GraphError:
        return GraphError(
            f"{node_id} : url refusée ({reason})",
            code="http_url_refused",
            params={"node": node_id, "reason": reason},
        )

    def _safe_url(url: str) -> str:
        try:
            return _validate_url_not_internal(url)
        except _HTTPException as exc:
            raise _refused(str(exc.detail)) from None

    async def _pinned(url: str) -> tuple[str, str, dict]:
        """Résout l'hôte UNE fois, valide chaque adresse, et renvoie l'URL
        réécrite sur l'IP retenue, l'en-tête Host et l'extension SNI.

        Sans cela httpx re-résout le nom à la connexion : un DNS à TTL court
        répond une IP publique à la garde puis 169.254.169.254 au connect.
        """
        parsed = httpx.URL(url)
        host = parsed.host
        default_port = 443 if parsed.scheme == "https" else 80
        port = parsed.port or default_port
        host_header = host if port == default_port else f"{host}:{port}"
        try:
            ipaddress.ip_address(host)
            return url, host_header, {}
        except ValueError:
            pass
        try:
            infos = await asyncio.to_thread(
                socket.getaddrinfo, host, port, type=socket.SOCK_STREAM
            )
            ips = [ipaddress.ip_address(info[4][0]) for info in infos]
        except (OSError, ValueError):
            raise _refused("Could not resolve URL hostname") from None
        if not ips or any(_is_disallowed_ip(ip) for ip in ips):
            raise _refused("URLs pointing to private networks are not allowed")
        extensions = {"sni_hostname": host} if parsed.scheme == "https" else {}
        return str(parsed.copy_with(host=str(ips[0]))), host_header, extensions

    method = cfg["method"]
    url = render(cfg["url"], outputs, node_id)
    url = url if isinstance(url, str) else json.dumps(url, ensure_ascii=False)

    headers: dict[str, str] = {}
    for h in cfg.get("headers") or []:
        key = render(h.get("key", ""), outputs, node_id)
        value = render(h.get("value", ""), outputs, node_id)
        key = key if isinstance(key, str) else json.dumps(key, ensure_ascii=False)
        value = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        )
        # validate_graph ne voit que la clé brute : ``{{a}}`` qui rend
        # "Authorization" doit être refusé ici, sur la clé réellement envoyée.
        sent_key = key.strip().lower()
        if sent_key in _FORBIDDEN_HTTP_HEADERS or sent_key == "host":
            raise GraphError(
                f"{node_id} : en-tête {sent_key!r} interdit",
                code="http_header_forbidden",
                params={"node": node_id, "header": sent_key},
            )
        headers[key] = value

    raw_body = cfg.get("body")
    raw_body = render(raw_body, outputs, node_id) if raw_body is not None else None
    json_body = raw_body if isinstance(raw_body, (dict, list)) else None
    content_body = None
    if json_body is None and raw_body is not None:
        content_body = (
            raw_body
            if isinstance(raw_body, str)
            else json.dumps(raw_body, ensure_ascii=False)
        )

    timeout = cfg.get("timeout_s", DEFAULT_HTTP_TIMEOUT)
    current_url = _safe_url(url)

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            for _ in range(MAX_HTTP_REDIRECTS + 1):
                pinned_url, host_header, extensions = await _pinned(current_url)
                async with client.stream(
                    method,
                    pinned_url,
                    headers={**headers, "Host": host_header},
                    json=json_body,
                    content=content_body,
                    extensions=extensions,
                ) as resp:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            return await _read_capped_response(resp, node_id)
                        current_url = _safe_url(
                            str(httpx.URL(current_url).join(location))
                        )
                        continue
                    return await _read_capped_response(resp, node_id)
    except httpx.TimeoutException:
        raise GraphError(
            f"{node_id} : délai dépassé",
            code="http_timeout",
            params={"node": node_id, "seconds": str(timeout)},
        ) from None
    except httpx.HTTPError:
        # Erreur réseau (DNS, connexion, protocole...) : jamais le message
        # brut de la librairie, qui peut porter l'hôte ou le chemin visés.
        raise GraphError(
            f"{node_id} : échec réseau",
            code="http_failed",
            params={"node": node_id},
        ) from None
    raise GraphError(
        f"{node_id} : trop de redirections",
        code="http_failed",
        params={"node": node_id},
    )


def _rows_to_csv(rows: list[dict]) -> str:
    """Liste de dicts -> texte CSV, en-tête = clés en ordre de 1re apparition."""
    if len(rows) > MAX_CSV_ROWS:
        raise ValueError(f"csv over {MAX_CSV_ROWS} rows")
    fieldnames: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                fieldnames.append(key)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    text = buf.getvalue()
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError(f"csv over {MAX_CSV_BYTES} bytes")
    return text


def _csv_to_rows(text: str) -> list[dict]:
    """Texte CSV -> liste de dicts ; séparateur détecté, repli ``,``."""
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError(f"csv over {MAX_CSV_BYTES} bytes")
    try:
        delimiter = (
            csv.Sniffer().sniff(text[:4096], delimiters=_CSV_DELIMITERS).delimiter
        )
    except csv.Error:
        delimiter = ","
    rows = []
    for row in csv.DictReader(io.StringIO(text), delimiter=delimiter):
        if len(rows) == MAX_CSV_ROWS:
            raise ValueError(f"csv over {MAX_CSV_ROWS} rows")
        rows.append(dict(row))
    return rows


def _parse_date(value: Any):
    """``value`` en ``date`` ou ``datetime`` (naïf, UTC) ; ``ValueError`` sinon."""
    if isinstance(value, bool):
        raise ValueError("a boolean is not a date")
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(
            tzinfo=None
        )
    if not isinstance(value, str):
        raise ValueError(f"cannot read a date from {type(value).__name__}")
    text = value.strip()
    if not text:
        raise ValueError("empty date")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return date.fromisoformat(iso_text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(iso_text)
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        pass
    raise ValueError(f"{value!r} is not a recognizable date")


def validate_node(
    n: Node,
    *,
    workflow_id: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> None:
    """Configuration d'un nœud seul, sans ses arêtes ni ses références.

    Extraite de ``validate_graph`` pour juger un nœud qui n'est pas encore
    dans le graphe : une proposition de ``workflow_suggest`` doit passer les
    mêmes règles qu'un nœud enregistré, sans qu'un brouillon encore incomplet
    ailleurs ne masque son verdict.
    """
    cfg = n.config
    if n.type in _NOT_YET:
        raise GraphError(
            f"{n.id} : le type {n.type} n'est pas encore exécutable",
            code="node_not_runnable",
            params={"node": n.id, "type": n.type},
        )
    if n.type == "approval":
        _validate_approval(n)
    if (
        n.type in ("agent", "tool")
        and cfg.get("output_type", "any") not in _OUTPUT_TYPES
    ):
        raise GraphError(
            f"{n.id} : type de sortie inconnu {cfg.get('output_type')!r} "
            f"(attendu : {', '.join(_OUTPUT_TYPES)})",
            code="output_type_unknown",
            params={"node": n.id, "value": str(cfg.get("output_type"))},
        )
    if n.type == "agent" and cfg.get("on_question", "continue") not in _ON_QUESTION:
        raise GraphError(
            f"{n.id} : on_question inconnu {cfg.get('on_question')!r} "
            f"(attendu : {', '.join(_ON_QUESTION)})",
            code="on_question_unknown",
            params={"node": n.id, "value": str(cfg.get("on_question"))},
        )
    if n.type == "classifier":
        _validate_classifier(n)
    jev_classifier = n.type == "classifier" and cfg.get("engine") == "jev"
    if (
        n.type in ("agent", "classifier", "extract", "rag")
        and not jev_classifier
        and not cfg.get("agent_id")
    ):
        raise GraphError(f"{n.id} : agent_id manquant")
    if n.type == "document":
        files = cfg.get("files")
        if not isinstance(files, str) or not files.strip():
            raise GraphError(
                f"{n.id} : files manquant (ex. {{{{trigger.attachments}}}})"
            )
    if n.type == "db_write":
        _validate_db_write(n)
    if n.type == "file":
        _validate_file(n)
    if n.type == "file_save":
        _validate_file_save(n)
    if n.type == "tool" and not cfg.get("tool"):
        raise GraphError(f"{n.id} : outil manquant")
    _validate_error_handling(n)
    if n.type == "router" and not cfg.get("rules"):
        raise GraphError(f"{n.id} : aucune règle de routage")
    if n.type == "classifier" and len(_declared_routes(n)) < 2:
        raise GraphError(f"{n.id} : un classifieur demande au moins deux routes")
    if n.type == "loop":
        _loop_body(n, workflow_id=workflow_id)
    if n.type == "try":
        _try_config(n, workflow_id=workflow_id)
    if n.type == "subworkflow":
        target = cfg.get("workflow_id")
        if not isinstance(target, str) or not target.strip():
            raise GraphError(f"{n.id} : workflow_id manquant")
        if workflow_id is not None and target == workflow_id:
            raise GraphError(
                f"{n.id} : un workflow ne peut pas s'appeler lui-même",
                code="subworkflow_cycle",
                params={"node": n.id, "workflow": target},
            )
    if n.type == "convert" and cfg.get("to") not in CONVERT_TARGETS:
        raise GraphError(
            f"{n.id} : conversion inconnue {cfg.get('to')!r} "
            f"(attendu : {', '.join(CONVERT_TARGETS)})"
        )
    if n.type == "trigger":
        validate_trigger_config(
            cfg, node_id=n.id, workflow_id=workflow_id, owner_id=owner_id
        )
    if n.type == "set":
        fields = cfg.get("fields") or []
        if not fields:
            raise GraphError(f"{n.id} : aucun champ à définir")
        keys = [f.get("key") if isinstance(f, dict) else None for f in fields]
        for key in keys:
            if not isinstance(key, str) or not key.strip():
                raise GraphError(f"{n.id} : clé de champ vide")
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        if dupes:
            raise GraphError(
                f"{n.id} : clé de champ dupliquée : {', '.join(dupes)}"
            )
    if n.type == "condition":
        if not cfg.get("rules"):
            raise GraphError(f"{n.id} : aucune règle de condition")
        match = cfg.get("match", "all")
        if match not in ("all", "any"):
            raise GraphError(f"{n.id} : match inconnu {match!r} (all ou any)")
    if n.type == "extract":
        _validate_extract_fields(n)
    if n.type == "rag":
        if not cfg.get("query"):
            raise GraphError(f"{n.id} : query manquant")
        top_k = cfg.get("top_k", _DEFAULT_RAG_TOP_K)
        if (
            isinstance(top_k, bool)
            or not isinstance(top_k, int)
            or not _MIN_RAG_TOP_K <= top_k <= _MAX_RAG_TOP_K
        ):
            raise GraphError(
                f"{n.id} : top_k doit être un entier de {_MIN_RAG_TOP_K} à "
                f"{_MAX_RAG_TOP_K}"
            )
    if n.type == "http":
        if cfg.get("method") not in _HTTP_METHODS:
            raise GraphError(
                f"{n.id} : méthode HTTP inconnue {cfg.get('method')!r} "
                f"(attendu : {', '.join(_HTTP_METHODS)})"
            )
        if not cfg.get("url"):
            raise GraphError(f"{n.id} : url manquante")
        for h in cfg.get("headers") or []:
            key = str(h.get("key", "")).strip().lower()
            if key in _FORBIDDEN_HTTP_HEADERS:
                raise GraphError(
                    f"{n.id} : l'en-tête {h.get('key')!r} ne peut pas être écrit en "
                    "clair dans le graphe (secret potentiel) ; l'authentification "
                    "HTTP passera par auth.integration_id"
                )
            if key == "host":
                # Refusé aussi à l'exécution : le moteur fixe Host lui-même
                # (IP résolue et vérifiée, protection contre le DNS rebinding).
                raise GraphError(
                    f"{n.id} : l'en-tête Host est fixé par le moteur d'après "
                    "l'URL ; retirez-le"
                )
        timeout = cfg.get("timeout_s", DEFAULT_HTTP_TIMEOUT)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int)
            or not MIN_HTTP_TIMEOUT <= timeout <= MAX_HTTP_TIMEOUT
        ):
            raise GraphError(
                f"{n.id} : timeout_s doit être un entier de {MIN_HTTP_TIMEOUT} à "
                f"{MAX_HTTP_TIMEOUT}"
            )
        if not isinstance(cfg.get("accept_error_status", True), bool):
            # Ignoré (accepté, comme avant ce réglage) plutôt que refusé.
            logger.warning(
                "%s : accept_error_status %r ignoré (true ou false attendu)",
                n.id,
                cfg["accept_error_status"],
            )
        if cfg.get("auth") is not None:
            # Pas de stockage de secret encore branché pour ce nœud : voir le
            # docstring du module et le rapport du lot. auth doit rester null
            # tant que ça n'existe pas, plutôt que d'inventer une résolution.
            raise GraphError(
                f"{n.id} : authentification HTTP pas encore disponible"
            )
    if n.type == "notification":
        channel = cfg.get("channel")
        if channel not in _NOTIF_CHANNELS:
            raise GraphError(
                f"{n.id} : canal de notification inconnu {channel!r} "
                f"(attendu : {', '.join(sorted(_NOTIF_CHANNELS))})"
            )
        to = cfg.get("to") or []
        attachments = cfg.get("attachments")
        if attachments not in (None, "", []):
            if channel != "email":
                raise GraphError(
                    f"{n.id} : seules les notifications email ont des pièces jointes",
                    code="notification_attachments_email_only",
                    params={"node": n.id},
                )
            if not isinstance(attachments, (str, list)):
                raise GraphError(
                    f"{n.id} : attachments doit être un gabarit (ex. {{{{file1}}}}) "
                    "ou une liste de gabarits",
                    code="notification_attachment_bad_ref",
                    params={"node": n.id},
                )
        if channel == "email":
            if (
                not isinstance(to, list)
                or not 1 <= len(to) <= MAX_NOTIFICATION_RECIPIENTS
            ):
                raise GraphError(
                    f"{n.id} : de 1 à {MAX_NOTIFICATION_RECIPIENTS} destinataires "
                    "(to) requis pour l'email"
                )
            if not cfg.get("subject"):
                raise GraphError(f"{n.id} : subject manquant")
        elif channel == "app" and to:
            raise GraphError(
                f"{n.id} : to doit être vide pour une notification app "
                "(le destinataire est le propriétaire du workflow)"
            )
        elif channel == "teams":
            if to:
                raise GraphError(
                    f"{n.id} : to doit être vide pour une notification teams "
                    "(le destinataire est le webhook Teams du propriétaire)"
                )
            if not cfg.get("subject"):
                raise GraphError(f"{n.id} : subject manquant")



def _validate_error_handling(n: Node) -> None:
    """``on_error`` et ``timeout_s`` d'un nœud, mêmes règles que le Studio.

    Sur un type qui n'en a pas, ils sont ignorés et non refusés : main ne les
    vérifiait pas, et un graphe enregistré doit continuer de s'exécuter. Une
    valeur ``on_error`` inconnue aussi : elle vaut ``fail``, avec un
    avertissement. Le Studio les signale à l'édition.
    """
    cfg = n.config
    mode = _on_error(n)
    raw = cfg.get("on_error")
    if n.type == "tool" and raw is not None and raw not in _ON_ERROR:
        # Déjà refusé avant la v1 : aucun outil enregistré n'en porte.
        raise GraphError(
            f"{n.id} : on_error inconnu {raw!r} (attendu : {', '.join(_ON_ERROR)})",
            code="on_error_unknown",
            params={"node": n.id, "value": str(raw)},
        )
    if n.type in _ON_ERROR_TYPES and raw is not None and raw != mode:
        logger.warning("%s : on_error %r ignoré, vaut fail", n.id, raw)
    if (
        mode == "route"
        and n.type == "classifier"
        and any(r.get("route") == _ERROR_ROUTE for r in cfg.get("routes") or [])
    ):
        raise GraphError(
            f"{n.id} : la route {_ERROR_ROUTE!r} est réservée à la sortie d'erreur",
            code="on_error_route_conflict",
            params={"node": n.id},
        )
    if cfg.get("timeout_s") is not None and n.type in _TIMEOUT_TYPES:
        value = cfg["timeout_s"]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not MIN_NODE_TIMEOUT <= value <= MAX_NODE_TIMEOUT
        ):
            raise GraphError(
                f"{n.id} : timeout_s doit être un entier de {MIN_NODE_TIMEOUT} "
                f"à {MAX_NODE_TIMEOUT} secondes",
                code="node_timeout_invalid",
                params={
                    "node": n.id,
                    "min": str(MIN_NODE_TIMEOUT),
                    "max": str(MAX_NODE_TIMEOUT),
                },
            )


def _validate_approval(n: Node) -> None:
    cfg = n.config
    question = cfg.get("question")
    if not isinstance(question, str) or not question.strip():
        raise GraphError(
            f"{n.id} : question manquante",
            code="approval_question_missing",
            params={"node": n.id},
        )
    mode = cfg.get("mode", "choices")
    if mode not in _DECISION_MODES:
        raise GraphError(
            f"{n.id} : mode de réponse inconnu {mode!r} (choices, text ou both)",
            code="approval_mode_unknown",
            params={"node": n.id, "mode": str(mode)},
        )
    hours = cfg.get("expires_after_hours", DEFAULT_DECISION_HOURS)
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= MAX_DECISION_HOURS:
        raise GraphError(
            f"{n.id} : expires_after_hours doit être un entier de 1 à {MAX_DECISION_HOURS}",
            code="approval_expiry_invalid",
            params={"node": n.id, "max": str(MAX_DECISION_HOURS)},
        )
    if mode == "text":
        return
    routes = [c.get("route") for c in _decision_choices(n)]
    if not routes or not all(isinstance(r, str) and r.strip() for r in routes):
        raise GraphError(
            f"{n.id} : il faut au moins un choix, chacun avec sa route",
            code="approval_choices_missing",
            params={"node": n.id},
        )
    if _TEXT_ROUTE in routes:
        raise GraphError(
            f"{n.id} : la route {_TEXT_ROUTE!r} est réservée à la réponse libre",
            code="approval_choice_reserved",
            params={"node": n.id, "route": _TEXT_ROUTE},
        )
    dupes = sorted({r for r in routes if routes.count(r) > 1})
    if dupes:
        raise GraphError(
            f"{n.id} : choix en double : {', '.join(dupes)}",
            code="approval_choice_duplicate",
            params={"node": n.id, "route": dupes[0]},
        )


def _validate_file(n: Node) -> None:
    cfg = n.config
    fmt = cfg.get("format")
    if fmt not in FILE_FORMATS:
        raise GraphError(
            f"{n.id} : format de fichier inconnu {fmt!r} "
            f"(attendu : {', '.join(FILE_FORMATS)})",
            code="file_format_unknown",
            params={"node": n.id, "value": str(fmt)},
        )
    content = cfg.get("content")
    if content is None or (isinstance(content, str) and not content.strip()):
        raise GraphError(
            f"{n.id} : contenu du fichier manquant (ex. {{{{agent1}}}})",
            code="file_content_missing",
            params={"node": n.id},
        )
    name = cfg.get("filename")
    if name is not None and (not isinstance(name, str) or len(name) > MAX_FILE_NAME):
        raise GraphError(
            f"{n.id} : nom de fichier invalide (texte de {MAX_FILE_NAME} caractères au plus)",
            code="file_filename_invalid",
            params={"node": n.id, "max": str(MAX_FILE_NAME)},
        )
    sheet = cfg.get("sheet_name")
    if sheet not in (None, "") and (
        not isinstance(sheet, str)
        or len(sheet) > MAX_SHEET_NAME
        or _SHEET_FORBIDDEN.search(sheet)
    ):
        raise GraphError(
            f"{n.id} : nom de feuille invalide (31 caractères au plus, sans [ ] : * ? / \\)",
            code="file_sheet_invalid",
            params={"node": n.id},
        )


def _check_folder(node_id: str, folder: Any) -> str:
    """Le dossier de destination, sans remontée ni chemin absolu détourné."""
    if folder is None:
        return ""
    if not isinstance(folder, str):
        folder = str(folder)
    parts = [p for p in folder.strip().strip("/").split("/") if p.strip()]
    if (
        len(folder) > MAX_FILE_FOLDER
        or "\\" in folder
        or any(p.strip() in (".", "..") for p in parts)
        or any(ord(c) < 32 for c in folder)
    ):
        raise GraphError(
            f"{node_id} : dossier de destination invalide {folder[:80]!r} "
            "(chemin relatif, sans .. ni \\)",
            code="file_save_folder_invalid",
            params={"node": node_id},
        )
    return "/".join(p.strip() for p in parts)


def _validate_file_save(n: Node) -> None:
    cfg = n.config
    provider = cfg.get("provider")
    if provider not in FILE_SAVE_PROVIDERS:
        raise GraphError(
            f"{n.id} : stockage inconnu {provider!r} "
            f"(attendu : {', '.join(FILE_SAVE_PROVIDERS)})",
            code="file_save_provider_unknown",
            params={"node": n.id, "value": str(provider)},
        )
    file = cfg.get("file")
    if not isinstance(file, str) or not file.strip():
        raise GraphError(
            f"{n.id} : fichier à déposer manquant (ex. {{{{file1}}}})",
            code="file_save_file_missing",
            params={"node": n.id},
        )
    conflict = cfg.get("conflict") or "rename"
    if conflict not in _FILE_SAVE_CONFLICTS:
        raise GraphError(
            f"{n.id} : conflict inconnu {conflict!r} "
            f"(attendu : {', '.join(_FILE_SAVE_CONFLICTS)})",
            code="file_save_conflict_unknown",
            params={"node": n.id, "value": str(conflict)},
        )
    folder = cfg.get("folder") or ""
    if not _TEMPLATE.search(str(folder)):
        _check_folder(n.id, folder)
    else:
        # Rendu à l'exécution, revérifié alors ; la partie écrite en dur ne
        # peut déjà pas remonter.
        _check_folder(n.id, _TEMPLATE.sub("x", str(folder)))


def _file_refs(node_id: str, value: Any, *, code_prefix: str, limit: int) -> list[str]:
    """Les refs désignées par ``value`` rendu : une ref, la sortie d'un nœud
    ``file`` (``{"ref": …}``) ou une liste de l'un ou l'autre."""
    items = value if isinstance(value, list) else [value]
    items = [i for i in items if i not in (None, "")]
    if len(items) > limit:
        raise GraphError(
            f"{node_id} : {len(items)} fichiers, max {limit}",
            code=f"{code_prefix}_too_many_attachments",
            params={"node": node_id, "max": str(limit)},
        )
    refs = []
    for item in items:
        ref = item.get("ref") if isinstance(item, dict) else item
        if not isinstance(ref, str) or not ref.strip():
            raise GraphError(
                f"{node_id} : élément qui n'est pas un fichier (attendu : une ref "
                "ou la sortie d'un nœud Fichier)",
                code=f"{code_prefix}_attachment_bad_ref",
                params={"node": node_id},
            )
        refs.append(ref.strip())
    return refs


def _bounded_file_text(node_id: str, fmt: str, value: Any) -> str:
    """Le texte d'un fichier json, markdown, text, docx ou pdf, bornes
    vérifiées avant de le produire en entier et avant tout rendu."""
    if fmt == "json":
        value = workflow_files.json_value(value)
    if workflow_files.depth(value, MAX_FILE_DEPTH) > MAX_FILE_DEPTH:
        raise GraphError(
            f"{node_id} : valeur imbriquée sur plus de {MAX_FILE_DEPTH} niveaux",
            code="file_too_deep",
            params={"node": node_id, "max": str(MAX_FILE_DEPTH)},
        )
    rich = fmt in workflow_files.RICH_TEXT
    # Un caractère vaut au moins un octet : la borne en octets reste vérifiée
    # après coup, celle-ci évite seulement de produire au-delà.
    limit = MAX_FILE_TEXT_CHARS if rich else MAX_FILE_BYTES
    try:
        text = workflow_files.bounded_text(value, limit, as_json=fmt == "json")
    except workflow_files.TextTooLong:
        if rich:
            raise GraphError(
                f"{node_id} : texte trop long pour un fichier {fmt} "
                f"(max {MAX_FILE_TEXT_CHARS} caractères)",
                code="file_text_too_long",
                params={"node": node_id, "format": fmt, "max": str(MAX_FILE_TEXT_CHARS)},
            ) from None
        raise GraphError(
            f"{node_id} : fichier de plus de {MAX_FILE_BYTES} octets",
            code="file_too_large",
            params={"node": node_id, "max": str(MAX_FILE_BYTES)},
        ) from None
    if not rich:
        return text
    # Compté sur le texte même que le rendu reçoit : sans caractères de
    # contrôle (l'un d'eux couperait une ligne pour ``splitlines`` et cacherait
    # un tableau), lignes découpées comme ``_docx`` (\r, \x0b… comptent).
    text = workflow_files.strip_control(text)
    if len(text.splitlines()) > MAX_FILE_TEXT_LINES:
        raise GraphError(
            f"{node_id} : plus de {MAX_FILE_TEXT_LINES} lignes de texte",
            code="file_too_many_lines",
            params={"node": node_id, "max": str(MAX_FILE_TEXT_LINES)},
        )
    widest, cells = workflow_files.markdown_tables(text)
    if widest > MAX_DOC_TABLE_COLUMNS:
        raise GraphError(
            f"{node_id} : tableau de {widest} colonnes, max {MAX_DOC_TABLE_COLUMNS}",
            code="file_too_many_columns",
            params={"node": node_id, "max": str(MAX_DOC_TABLE_COLUMNS)},
        )
    if cells > MAX_DOC_TABLE_CELLS:
        raise GraphError(
            f"{node_id} : {cells} cellules de tableau, max {MAX_DOC_TABLE_CELLS}",
            code="file_too_many_cells",
            params={"node": node_id, "max": str(MAX_DOC_TABLE_CELLS)},
        )
    return text


def _build_file(node_id: str, fmt: str, value: Any, sheet: Optional[str]) -> tuple:
    """(octets, lignes) du fichier, bornes vérifiées avant toute cellule."""
    table = None
    if fmt in workflow_files.TABULAR:
        try:
            table = workflow_files.parse_table(value)
        except workflow_files.RowsError as exc:
            raise GraphError(
                f"{node_id} : {fmt} attend une liste de lignes "
                f"(objets, ou listes avec l'en-tête en premier) : {exc}",
                code="file_bad_rows",
                params={"node": node_id, "format": fmt},
            ) from None
        rows = len(table.records)
        if rows > MAX_FILE_ROWS:
            raise GraphError(
                f"{node_id} : {rows} lignes, max {MAX_FILE_ROWS}",
                code="file_too_many_rows",
                params={"node": node_id, "max": str(MAX_FILE_ROWS)},
            )
        if table.width > MAX_FILE_COLUMNS:
            raise GraphError(
                f"{node_id} : {table.width} colonnes, max {MAX_FILE_COLUMNS}",
                code="file_too_many_columns",
                params={"node": node_id, "max": str(MAX_FILE_COLUMNS)},
            )
        if rows * table.width > MAX_FILE_CELLS:
            raise GraphError(
                f"{node_id} : {rows * table.width} cellules, max {MAX_FILE_CELLS}",
                code="file_too_many_cells",
                params={"node": node_id, "max": str(MAX_FILE_CELLS)},
            )
    text = None
    if table is None:
        text = _bounded_file_text(node_id, fmt, value)
    try:
        return workflow_files.build(fmt, value, sheet, table=table, text=text)
    except Exception as exc:
        # Type seulement : le message d'une bibliothèque de rendu peut citer
        # le contenu d'une cellule.
        logger.warning(
            "[workflow file] %s : rendu %s impossible (%s)", node_id, fmt, type(exc).__name__
        )
        raise GraphError(
            f"{node_id} : fichier {fmt} impossible à produire depuis ce contenu",
            code="file_build_failed",
            params={"node": node_id, "format": fmt},
        ) from None


def _file_name(node: Node, rendered: Any, fmt: str) -> str:
    from apowerb.storage.filename import sanitize_filename

    ext = workflow_files.FORMATS[fmt][0]
    raw = rendered if isinstance(rendered, str) and rendered.strip() else node.id
    name = sanitize_filename(raw.strip())
    if name.lower().endswith(ext):
        name = name[: -len(ext)]
    name = name[: MAX_FILE_NAME - len(ext)].rstrip(" .") or node.id
    return name + ext


def _validate_requires(where: str, requires: Any) -> None:
    """Un champ amont par entrée ; ``validate_graph`` vérifie ensuite, comme
    pour tout gabarit, que le nœud est en amont et que le champ peut exister."""
    if not isinstance(requires, list) or not all(
        isinstance(t, str) and _TEMPLATE.fullmatch(t.strip()) for t in requires
    ):
        raise GraphError(
            f"{where} : requires doit être une liste de champs amont, un par "
            "entrée (ex. {{extraction.lignes}})"
        )


def _completeness(
    requires: list[str], outputs: dict, node_id: str
) -> dict[str, list[str]]:
    """Les champs vérifiés, et ceux qui manquent : ``null``, texte blanc,
    liste ou objet vide. ``0`` et ``false`` sont des valeurs.

    Le contenu d'une collection n'est pas jugé : trois lignes sur quatre, c'est
    une collection présente.
    """
    checked: list[str] = []
    missing: list[str] = []
    for m in (m for t in requires for m in _TEMPLATE.finditer(t)):
        name = m.group(1) + m.group(2)
        try:
            value = _lookup(outputs, m.group(1), m.group(2), node_id)
        except GraphError:
            # Le chemin traverse une valeur simple (un agent a répondu en
            # texte) : le champ n'y est pas, c'est ce que le relecteur doit lire.
            value = None
        if isinstance(value, str):
            value = value.strip()
        checked.append(name)
        if value is None or (isinstance(value, (str, list, dict)) and not value):
            missing.append(name)
    return {"checked": checked, "missing": missing}


def _validate_classifier(n: Node) -> None:
    cfg = n.config
    engine = cfg.get("engine", "agent")
    if engine not in _CLASSIFIER_ENGINES:
        raise GraphError(
            f"{n.id} : engine inconnu {engine!r} "
            f"(attendu : {', '.join(_CLASSIFIER_ENGINES)})"
        )
    routes = cfg.get("routes") or []
    if engine != "jev":
        if any(r.get("requires") for r in routes):
            # L'ignorer laisserait croire que l'entrée est vérifiée.
            raise GraphError(f"{n.id} : requires demande engine: jev")
        return
    for r in routes:
        if r.get("route") == _UNCERTAIN:
            raise GraphError(
                f"{n.id} : la route {_UNCERTAIN!r} est réservée (cas incertain de Jev)"
            )
        if "requires" in r:
            _validate_requires(f"{n.id} : route {r.get('route')!r}", r["requires"])
        desc = r.get("description")
        if not isinstance(desc, str) or not desc.strip():
            raise GraphError(
                f"{n.id} : route {r.get('route')!r} sans description "
                "(Jev classe d'après les descriptions)"
            )
    mc = cfg.get("min_confidence", _DEFAULT_MIN_CONFIDENCE)
    if isinstance(mc, bool) or not isinstance(mc, (int, float)) or not 0 < mc <= 1:
        raise GraphError(f"{n.id} : min_confidence doit être un nombre dans ]0, 1]")


def _validate_db_write(n: Node) -> None:
    cfg = n.config
    conn = cfg.get("connection")
    if not isinstance(conn, str) or not _TOOL_CONFIG_REF.match(conn):
        raise GraphError(
            f"{n.id} : connection doit désigner une connexion base enregistrée "
            "(tool_config<id>), jamais une URL ou des identifiants"
        )
    table = cfg.get("table")
    parts = table.split(".") if isinstance(table, str) else []
    if not 1 <= len(parts) <= 2 or not all(_SQL_IDENT.match(p) for p in parts):
        raise GraphError(
            f"{n.id} : table invalide {table!r} (nom ou schema.nom, lettres, "
            "chiffres et _)"
        )
    values = cfg.get("values")
    if not isinstance(values, dict) or not 1 <= len(values) <= MAX_DB_WRITE_COLUMNS:
        raise GraphError(
            f"{n.id} : values doit associer de 1 à {MAX_DB_WRITE_COLUMNS} "
            "colonnes à leur valeur"
        )
    for col in values:
        if not isinstance(col, str) or not _SQL_IDENT.match(col):
            raise GraphError(f"{n.id} : nom de colonne invalide {col!r}")


def _document_refs(node_id: str, files: Any) -> list[str]:
    """Les refs de pièces jointes désignées par ``files`` une fois rendu :
    une ref, un objet ``{"ref": …}`` ou une liste de l'un ou l'autre."""
    items = files if isinstance(files, list) else [files]
    items = [i for i in items if i not in (None, "")]
    if not items:
        raise GraphError(
            f"{node_id} : aucune pièce jointe à lire",
            code="document_no_file",
            params={"node": node_id},
        )
    if len(items) > MAX_DOCUMENT_FILES:
        raise GraphError(
            f"{node_id} : {len(items)} pièces jointes, max {MAX_DOCUMENT_FILES}",
            code="document_too_many",
            params={"node": node_id, "max": str(MAX_DOCUMENT_FILES)},
        )
    refs = []
    for item in items:
        ref = item.get("ref") if isinstance(item, dict) else item
        if not isinstance(ref, str) or not ref.strip():
            raise GraphError(
                f"{node_id} : élément sans référence de pièce jointe ({str(item)[:80]!r})",
                code="document_bad_ref",
                params={"node": node_id},
            )
        refs.append(ref.strip())
    return refs


def _db_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def validate_graph(
    graph: WorkflowGraph,
    *,
    workflow_id: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> None:
    """Valide ``graph``.

    ``workflow_id`` — l'identifiant du workflow en cours de validation, s'il
    est déjà connu (un brouillon pas encore enregistré ne l'a pas) — permet de
    refuser un ``subworkflow`` qui s'appellerait directement lui-même. Le
    cycle indirect (A -> B -> A) n'est détectable qu'à l'exécution, via la
    pile des ``workflow_id`` traversés (``_Compiler._subworkflow``).
    """
    if not graph.nodes:
        raise GraphError("graphe vide")
    ids = [n.id for n in graph.nodes]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise GraphError(f"identifiant de nœud dupliqué : {', '.join(dupes)}")
    # Un seul déclencheur : trigger_spec n'arme que le premier, mais chacun
    # émettrait le payload à l'exécution. Aucun reste permis (lancement manuel).
    triggers = [n.id for n in graph.nodes if n.type == "trigger"]
    if len(triggers) > 1:
        raise GraphError(
            f"un seul déclencheur par workflow ({', '.join(triggers)}) ; "
            "supprimez les autres",
            code="single_trigger",
            params={"triggers": ", ".join(triggers)},
        )
    by_id = {n.id: n for n in graph.nodes}
    for e in graph.edges:
        for end in (e.source, e.target):
            if end not in by_id:
                raise GraphError(f"arête vers un nœud inconnu : {end}")

    for n in graph.nodes:
        validate_node(n, workflow_id=workflow_id, owner_id=owner_id)

    for e in graph.edges:
        src = by_id[e.source]
        if src.type == "output":
            raise GraphError(
                f"arête {e.source} -> {e.target} : un nœud output termine le flux"
            )
        if _is_routed(src):
            if e.route not in _declared_routes(src):
                raise GraphError(
                    f"arête {e.source} -> {e.target} : route {e.route!r} non déclarée par {e.source}"
                )
        elif _routes_on_error(src):
            # Succès sans route, échec par la route « error ».
            if e.route not in (None, _ERROR_ROUTE):
                raise GraphError(
                    f"arête {e.source} -> {e.target} : {e.source} n'a que la "
                    f"sortie {_ERROR_ROUTE!r} en plus de son succès",
                    code="on_error_route_unknown",
                    params={"node": e.source, "route": str(e.route)},
                )
        elif e.route == _ERROR_ROUTE and src.type in _ON_ERROR_TYPES:
            raise GraphError(
                f"arête {e.source} -> {e.target} : une sortie d'erreur demande "
                "on_error: route",
                code="on_error_route_unexpected",
                params={"node": e.source},
            )
        elif e.route is not None:
            raise GraphError(
                f"arête {e.source} -> {e.target} : route sur un nœud qui ne route pas"
            )

    for n in graph.nodes:
        if _routes_on_error(n) and not any(
            e.source == n.id and e.route == _ERROR_ROUTE for e in graph.edges
        ):
            raise GraphError(
                f"{n.id} : branchez la sortie {_ERROR_ROUTE!r} (on_error: route)",
                code="on_error_route_missing",
                params={"node": n.id},
            )
        if (
            n.type == "approval"
            and n.config.get("mode", "choices") == "both"
            and not any(e.source == n.id and e.route == _TEXT_ROUTE for e in graph.edges)
        ):
            raise GraphError(
                f"{n.id} : branchez la route {_TEXT_ROUTE!r} (réponse libre)",
                code="approval_text_route_missing",
                params={"node": n.id},
            )
        if n.type in ("try", "condition"):
            used = [e.route for e in graph.edges if e.source == n.id]
            dupes = sorted({r for r in used if r and used.count(r) > 1})
            if dupes:
                raise GraphError(
                    f"{n.id} : au plus une arête par route ({', '.join(dupes)})"
                )

    parents: dict[str, set[str]] = {i: set() for i in by_id}
    for e in graph.edges:
        parents[e.target].add(e.source)
    order: list[str] = []
    state: dict[str, int] = {}

    def _visit(i: str) -> None:
        if state.get(i) == 1:
            raise GraphError(f"cycle détecté autour de {i}")
        if state.get(i) == 2:
            return
        state[i] = 1
        for p in parents[i]:
            _visit(p)
        state[i] = 2
        order.append(i)

    for i in by_id:
        _visit(i)

    ancestors: dict[str, set[str]] = {}
    for i in order:
        ancestors[i] = (
            set().union(*[{p} | ancestors[p] for p in parents[i]])
            if parents[i]
            else set()
        )
    for n in graph.nodes:
        for ref in _outer_refs(n):
            if ref not in by_id:
                raise GraphError(f"{n.id} : référence inconnue {{{{{ref}}}}}")
            if ref not in ancestors[n.id]:
                raise GraphError(
                    f"{n.id} : {ref} n'est pas en amont, sa sortie n'existe pas encore"
                )
        outer_paths, iteration_paths = _template_paths(n)
        for ref, path in outer_paths:
            _check_template_path(n.id, ref, path, by_id[ref], graph)
        for path in iteration_paths:
            seg = _first_segment(path)
            if seg is not None and seg not in ("output", "index"):
                raise GraphError(
                    f"{n.id} : {{{{iteration{path}}}}} invalide — iteration n'a "
                    "que output et index, utilisez {{iteration.output}} ou "
                    "{{iteration.index}}",
                    code="template_ref_invalid",
                    params={"node": n.id, "ref": f"iteration{path}"},
                )


# --- Compilation ------------------------------------------------------------


class _AwaitingDecision(Exception):
    """Levée par un nœud ``approval`` sans réponse : le run s'arrête là."""

    def __init__(self, node_id: str, prompt: dict):
        super().__init__(f"{node_id} : décision humaine attendue")
        self.node_id = node_id
        self.prompt = prompt


def _awaiting_in(exc: Optional[BaseException]) -> Optional[_AwaitingDecision]:
    # ADK réemballe l'exception d'un nœud quand le workflow échoue.
    seen: list[BaseException] = []
    while exc is not None and exc not in seen:
        if isinstance(exc, _AwaitingDecision):
            return exc
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    return None


def _adk_name(node_id: str) -> str:
    return "n_" + node_id.replace("-", "_")


def _classifier_prompt(routes: list[dict], node_input: Any) -> str:
    lines = [
        "Classify the input below into exactly one of these routes.",
        "Answer with the route name only, nothing else.",
        "",
    ]
    for r in routes:
        desc = r.get("description")
        lines.append(f"- {r['route']}" + (f": {desc}" if desc else ""))
    lines += ["", "<<< INPUT >>>", leaf_message(node_input), "<<< END INPUT >>>"]
    return "\n".join(lines)


def _pick_route(answer: Any, routes: list[str]) -> Optional[str]:
    text = re.sub(r"[^\w-]+", " ", str(answer)).strip().lower()
    for r in routes:
        if text == r.lower():
            return r
    hits = [r for r in routes if re.search(rf"\b{re.escape(r.lower())}\b", text)]
    return hits[0] if len(hits) == 1 else None


def _extract_prompt(fields: list[dict], text: str) -> str:
    lines = [
        "Reply with ONLY a JSON object with exactly these fields, nothing else.",
        "",
    ]
    for f in fields:
        req = "required" if f.get("required") else "optional"
        desc = f.get("description")
        lines.append(
            f"- {f['name']} ({f['type']}, {req})" + (f": {desc}" if desc else "")
        )
    lines += ["", "<<< INPUT >>>", text, "<<< END INPUT >>>"]
    return "\n".join(lines)


def _matches_extract_type(value: Any, type_: str) -> bool:
    if type_ == "string":
        return isinstance(value, str)
    if type_ == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_ == "boolean":
        return isinstance(value, bool)
    if type_ == "list":
        return isinstance(value, list)
    if type_ == "object":
        return isinstance(value, dict)
    return False  # pragma: no cover - refusé par validate_graph


def _extract_result(node_id: str, fields: list[dict], answer: Any) -> dict:
    """La réponse d'un agent, relue comme JSON puis validée champ par champ.

    Le texte brut de la réponse n'apparaît jamais dans l'erreur : seuls le
    nom du champ fautif (``None`` si la réponse n'est pas du JSON) et la
    nature du problème sont exposés.
    """
    parsed = try_parse_json(answer)
    if not isinstance(parsed, dict):
        raise GraphError(
            f"{node_id} : réponse d'extraction inexploitable (pas un objet JSON)",
            code="extract_failed",
            params={"node": node_id, "field": None, "problem": "not_json"},
        )
    result: dict[str, Any] = {}
    for f in fields:
        name, type_ = f["name"], f["type"]
        value = parsed.get(name)
        if name not in parsed or value is None:
            if f.get("required"):
                raise GraphError(
                    f"{node_id} : champ requis manquant : {name}",
                    code="extract_failed",
                    params={"node": node_id, "field": name, "problem": "missing"},
                )
            result[name] = None
            continue
        if not _matches_extract_type(value, type_):
            raise GraphError(
                f"{node_id} : {name} n'est pas du type {type_}",
                code="extract_failed",
                params={"node": node_id, "field": name, "problem": "type"},
            )
        result[name] = value
    return result


class _Compiler:
    def __init__(
        self,
        graph,
        payload,
        run_agent,
        run_tool,
        emit,
        cancel_event,
        *,
        run_rag: Optional[RunRag] = None,
        run_notify: Optional[RunNotify] = None,
        run_subworkflow: Optional["ResolveWorkflow"] = None,
        workflow_stack: tuple[str, ...] = (),
        depth: int = 1,
        services: Optional[NodeServices] = None,
        resume: Optional[dict] = None,
        nested: bool = False,
        on_answered: Optional[Callable[[str], Any]] = None,
    ):
        self.services = services or NodeServices()
        # Reprise après une décision : sorties et routes des nœuds déjà
        # faits (rejoués sans être réexécutés) et la réponse attendue.
        resume = resume or {}
        self._replay_outputs: dict[str, Any] = dict(resume.get("outputs") or {})
        self._replay_routes: dict[str, str] = dict(resume.get("routes") or {})
        self._replay_handled: dict[str, dict] = dict(
            resume.get("handled_errors") or {}
        )
        # Échecs absorbés par on_error, gardés dans les instantanés.
        self.handled_errors: dict[str, dict] = {}
        self.answer: Optional[dict] = resume.get("answer")
        # Prévenu quand la réponse est prise, avant tout nœud en aval : à
        # partir de là, une coupure ne doit plus remettre le run en attente.
        self.on_answered = on_answered
        # Corps de loop/try ou sous-workflow : une décision n'y peut pas
        # suspendre le run.
        self.nested = nested
        self.g = graph
        self.payload = payload
        self._run_agent_raw = run_agent
        self.run_tool = run_tool
        self.run_rag = run_rag
        self.run_notify = run_notify
        self.emit = emit
        self.cancel = cancel_event
        # Sous-workflows : callback de résolution (owner-scopé, côté routeur),
        # pile des workflow_id déjà en cours d'exécution (cycle) et
        # profondeur courante (plafond _MAX_SUBWORKFLOW_DEPTH). Inchangés
        # pour un corps de loop/try (même workflow) ; avancés d'un cran pour
        # un saut de subworkflow.
        self.run_subworkflow = run_subworkflow
        self.workflow_stack = workflow_stack
        self.depth = depth
        self.outputs: dict[str, Any] = {}
        # Route prise par chaque nœud routé : une reprise doit refaire la même.
        self.routes: dict[str, str] = {}
        # Ce que le nœud a reçu et les outils appelés par son agent, joints à
        # son node_complete ou node_error (voir _note_input).
        self._trace: dict[str, dict] = {}
        # Identifiants rendus par les outils d'un nœud agent, ajoutés à son
        # node_complete : à côté de la sortie, pour que {{id}} garde sa forme.
        self._artifacts: dict[str, list[dict]] = {}
        # Tous les graphiques, tableaux de bord… créés pendant le run, avec
        # leur nœud : ``done`` les rend, pour qui ne lit pas chaque nœud.
        self.run_artifacts: list[dict] = list(resume.get("artifacts") or [])
        # Le dernier nœud de ce niveau qui a échoué : « Reprendre ici » repart de lui.
        self.failed_node: Optional[str] = None

    def _note_input(self, node: Node, value: Any) -> None:
        """Montre au panneau Test ce que ``node`` va recevoir, dès maintenant.

        Sans cela, seules les sorties étaient visibles : un agent qui ne
        recevait que la réponse de l'agent précédent, sans la demande
        d'origine, semblait « ne pas récupérer les valeurs ».
        """
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        )
        fields: dict[str, Any] = {"input": value}
        if len(text) > MAX_TRACE_INPUT_CHARS:
            fields = {
                "input": text[:MAX_TRACE_INPUT_CHARS],
                "input_truncated": True,
                "input_length": len(text),
            }
        self._trace[node.id] = fields
        self.emit({"event": "node_input", "node_id": node.id, **fields})

    async def _agent_reply(self, agent_id: str, message: str) -> AgentReply:
        # Un run_agent injecté peut rendre la valeur seule (stubs, anciens
        # appelants) ou une AgentReply (production, run_agent_message).
        reply = await self._run_agent_raw(agent_id, message)
        return reply if isinstance(reply, AgentReply) else AgentReply(output=reply)

    async def run_agent(self, agent_id: str, message: str) -> Any:
        return (await self._agent_reply(agent_id, message)).output

    def _artifacts_of(self, node_id: str) -> dict:
        found = [
            a
            for a in self._artifacts.pop(node_id, None) or []
            if a.get("tool") not in _READ_ONLY_ARTIFACT_TOOLS
        ]
        self.run_artifacts.extend({"node_id": node_id, **a} for a in found)
        return {"artifacts": found} if found else {}

    def _check_contract(self, node: Node, result: Any) -> None:
        """Refuse une sortie qui ne tient pas ce que le nœud promet.

        ``output_type`` : « json » attend un objet ou une liste, « text » une
        chaîne. ``on_question: fail`` : un agent qui finit par une question
        arrête le run au lieu de la passer à l'étape suivante, que personne
        ne lira avant la fin.
        """
        cfg = node.config
        expected = cfg.get("output_type", "any")
        if isinstance(result, (dict, list)):
            actual = "json"
        elif isinstance(result, str):
            actual = "text"
        else:
            # Nombre, booléen, None : ni du texte ni un objet JSON.
            actual = "none" if result is None else type(result).__name__
        if expected in ("json", "text") and expected != actual:
            raise GraphError(
                f"{node.id} : sortie {actual} alors que {expected} est attendu",
                code="output_type_mismatch",
                params={"node": node.id, "expected": expected, "actual": actual},
            )
        if (
            node.type == "agent"
            and cfg.get("on_question") == "fail"
            and _asks_question(result)
        ):
            last = [line for line in str(result).strip().splitlines() if line.strip()]
            raise GraphError(
                f"{node.id} : l'agent a posé une question au lieu de répondre",
                code="agent_asked_question",
                params={"node": node.id, "question": last[-1][:300] if last else ""},
            )

    def _service(self, node: Node, name: str):
        fn = getattr(self.services, name)
        if fn is None:
            raise GraphError(
                f"{node.id} : service {name} indisponible sur ce serveur",
                code="service_unavailable",
                params={"node": node.id, "service": name},
            )
        return fn

    async def _read_documents(self, node: Node) -> dict:
        read = self._service(node, "document")
        refs = _document_refs(node.id, render(node.config["files"], self.outputs, node.id))
        documents = []
        for ref in refs:
            doc = await read(ref)
            documents.append(
                {
                    "name": doc.get("name"),
                    "ref": ref,
                    "text": doc.get("text") or "",
                    "page_count": doc.get("page_count"),
                }
            )
        return {
            "documents": documents,
            "text": "\n\n".join(d["text"] for d in documents),
            "count": len(documents),
        }

    async def _classify_jev(self, node: Node, node_input: Any) -> tuple[Any, str]:
        cfg = node.config
        classify = self._service(node, "jev_classify")
        if cfg.get("text") is not None:
            text = render(cfg["text"], self.outputs, node.id)
            text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
        else:
            text = leaf_message(node_input)
        if not text or not text.strip():
            raise GraphError(
                f"{node.id} : rien à classer (texte d'entrée vide)",
                code="classifier_empty_input",
                params={"node": node.id},
            )
        routes = cfg["routes"]
        result = await classify(
            {r["route"]: r["description"] for r in routes},
            text,
            cfg.get("instructions") or "",
            float(cfg.get("min_confidence", _DEFAULT_MIN_CONFIDENCE)),
        )
        # La décision va dans la trace (node_complete, ou node_error si elle
        # échoue) ; la sortie reste l'entrée, que les nœuds suivants lisent.
        detail = {
            "label": result.get("label"),
            "confidence": result.get("confidence"),
            "uncertain": bool(result.get("uncertain")),
        }
        if detail["uncertain"]:
            detail["best_guess"] = result.get("best_guess")
        if result.get("usage") is not None:
            detail["usage"] = result["usage"]
        self._trace.setdefault(node.id, {})["classification"] = detail
        guess = result.get("best_guess") if detail["uncertain"] else detail["label"]
        requires = next(
            (r.get("requires") for r in routes if r["route"] == guess), None
        )
        missing: list[str] = []
        if requires:
            detail["completeness"] = _completeness(requires, self.outputs, node.id)
            missing = detail["completeness"]["missing"]
        if missing:
            # Jev note ce qu'il a lu, pas ce qui manque : aussi sûr soit-il, le
            # label ne tient pas (#541).
            detail.update(label=None, uncertain=True, best_guess=guess)
        if detail["uncertain"]:
            if any(e.source == node.id and e.route == _UNCERTAIN for e in self.g.edges):
                detail["route"] = _UNCERTAIN
                return node_input, _UNCERTAIN
            if missing:
                raise GraphError(
                    f"{node.id} : entrée incomplète pour la route {guess!r} "
                    f"({', '.join(missing)}) et aucune route {_UNCERTAIN!r} "
                    "n'est branchée",
                    code="classifier_incomplete",
                    params={
                        "node": node.id,
                        "best_guess": str(guess),
                        "missing": ", ".join(missing),
                    },
                )
            raise GraphError(
                f"{node.id} : Jev hésite (meilleure route {result.get('best_guess')!r}, "
                f"confiance {result.get('confidence')}) et aucune route "
                f"{_UNCERTAIN!r} n'est branchée",
                code="classifier_uncertain",
                params={"node": node.id, "best_guess": str(result.get("best_guess"))},
            )
        label = result.get("label")
        if label not in {r["route"] for r in routes}:
            raise GraphError(
                f"{node.id} : réponse du classifieur hors routes : {str(label)[:80]!r}",
                code="classifier_no_route",
                params={"node": node.id, "routes": ", ".join(r["route"] for r in routes)},
            )
        detail["route"] = label
        return node_input, label

    async def _db_write(self, node: Node) -> dict:
        cfg = node.config
        write = self._service(node, "db_write")
        row = {
            col: _db_value(render(tpl, self.outputs, node.id))
            for col, tpl in cfg["values"].items()
        }
        result = await write(cfg["connection"], cfg["table"], row)
        return {"table": cfg["table"], "inserted": result.get("inserted", 0)}

    async def _make_file(self, node: Node) -> dict:
        cfg = node.config
        save = self._service(node, "save_file")
        fmt = cfg["format"]
        value = render(cfg["content"], self.outputs, node.id)
        name = _file_name(node, render(cfg.get("filename"), self.outputs, node.id), fmt)
        # Lecture, bornes et rendu hors de la boucle d'événements.
        data, rows = await asyncio.to_thread(
            _build_file, node.id, fmt, value, cfg.get("sheet_name") or None
        )
        if not data:
            raise GraphError(
                f"{node.id} : contenu vide, aucun fichier produit",
                code="file_empty",
                params={"node": node.id},
            )
        if len(data) > MAX_FILE_BYTES:
            raise GraphError(
                f"{node.id} : fichier de {len(data)} octets, max {MAX_FILE_BYTES}",
                code="file_too_large",
                params={"node": node.id, "max": str(MAX_FILE_BYTES)},
            )
        content_type = workflow_files.FORMATS[fmt][1]
        stored = await save(name, content_type, data)
        out = {
            "name": stored.get("name", name),
            "ref": stored["ref"],
            "size": stored.get("size", len(data)),
            "content_type": content_type,
            "format": fmt,
            "rows": rows,
        }
        self._artifacts[node.id] = [
            {
                "file_ref": out["ref"],
                "file_name": out["name"],
                "content_type": content_type,
                "size": out["size"],
            }
        ]
        return out

    async def _save_to_drive(self, node: Node) -> dict:
        cfg = node.config
        save = self._service(node, "save_to_drive")
        value = render(cfg["file"], self.outputs, node.id)
        ref = value.get("ref") if isinstance(value, dict) else value
        if not isinstance(ref, str) or not ref.strip():
            raise GraphError(
                f"{node.id} : ce n'est pas un fichier "
                "(attendu : la sortie d'un nœud Fichier, ex. {{file1}})",
                code="file_save_bad_file",
                params={"node": node.id},
            )
        folder = _check_folder(node.id, render(cfg.get("folder") or "", self.outputs, node.id))
        provider = cfg["provider"]
        result = await save(
            provider, ref.strip(), folder, cfg.get("conflict") or "rename"
        )
        return {
            "provider": provider,
            "name": result.get("name"),
            "path": result.get("path"),
            "web_url": result.get("web_url"),
        }

    def _wrap(self, node: Node, body):
        async def _fn(node_input: Any) -> Any:
            if self.cancel.is_set():
                raise WorkflowCancelled()
            if isinstance(node_input, types.Content):
                node_input = None
            if node.id in self._replay_outputs:
                return self._replay(node)
            self.emit({"event": "node_start", "node_id": node.id, "type": node.type})
            t0 = time.monotonic()
            self._trace.pop(node.id, None)
            try:
                result, route = await self._timed(node, body, node_input)
                if node.type in ("agent", "tool"):
                    self._check_contract(node, result)
            except _AwaitingDecision:
                raise
            except Exception as exc:
                handled = self._handled(node, exc)
                if handled is None:
                    self.failed_node = node.id
                    self.emit(
                        {
                            "event": "node_error",
                            "node_id": node.id,
                            **error_fields(exc),
                            **self._trace.pop(node.id, {}),
                        }
                    )
                    raise
                result, route = handled
            trace = self._trace.pop(node.id, {})
            size = len(json.dumps(result, ensure_ascii=False, default=str).encode())
            if size > MAX_NODE_OUTPUT_BYTES:
                exc = GraphError(
                    f"{node.id} : sortie trop grande ({size} octets, "
                    f"max {MAX_NODE_OUTPUT_BYTES})",
                    code="node_output_too_large",
                    params={"node": node.id, "max": str(MAX_NODE_OUTPUT_BYTES)},
                )
                self.failed_node = node.id
                self.emit(
                    {
                        "event": "node_error",
                        "node_id": node.id,
                        **error_fields(exc),
                        **trace,
                    }
                )
                raise exc
            self.outputs[node.id] = result
            if route is not None:
                self.routes[node.id] = route
            complete = {
                "event": "node_complete",
                "node_id": node.id,
                "output": result,
                "duration_ms": round((time.monotonic() - t0) * 1000),
                **trace,
                **self._artifacts_of(node.id),
            }
            if node.type == "agent" and _asks_question(result):
                complete["asks_question"] = True
            self.emit(complete)
            if route is not None:
                self.emit({"event": "route", "node_id": node.id, "route": route})
            return self._hand_over(node, result, route)

        return FunctionNode(func=_fn, name=_adk_name(node.id))

    async def _timed(self, node: Node, body, node_input: Any) -> tuple[Any, Any]:
        """``body`` borné par ``timeout_s`` : au-delà, sa tâche est annulée."""
        seconds = node.config.get("timeout_s") if node.type in _TIMEOUT_TYPES else None
        if seconds is None:
            return await body(node_input)
        deadline = asyncio.timeout(seconds)
        try:
            async with deadline:
                return await body(node_input)
        except TimeoutError:
            if not deadline.expired():
                raise  # levée par le nœud lui-même, pas par son délai
            raise GraphError(
                f"{node.id} : délai dépassé ({seconds} s)",
                code="node_timeout",
                params={"node": node.id, "seconds": str(seconds)},
            ) from None

    def _handled(self, node: Node, exc: Exception) -> Optional[tuple[Any, Any]]:
        """``(sortie, route)`` d'un échec que ``on_error`` absorbe, sinon ``None``.

        L'annulation n'est jamais un échec du nœud. L'erreur absorbée reste
        dans la trace (``handled_error``) : sans elle, le panneau Test
        montrerait un nœud réussi.
        """
        mode = _on_error(node)
        if (
            mode == "fail"
            or node.type not in _ON_ERROR_TYPES
            or isinstance(exc, WorkflowCancelled)
        ):
            return None
        if (
            node.type == "tool"
            and mode == "continue"
            and not getattr(exc, "_apowerb_reported", False)
        ):
            # Sens d'avant : un outil qui lève ou rate son contrat arrête le
            # run ; seule l'erreur qu'il signale lui-même est absorbée.
            return None
        error = _error_output(exc, node.id)
        ref = error_fields(exc).get("ref")
        handled = {**error, "on_error": mode, **({"ref": ref} if ref else {})}
        self._trace.setdefault(node.id, {})["handled_error"] = handled
        self.handled_errors[node.id] = handled
        if mode == "route":
            return error, _ERROR_ROUTE
        # ``continue`` : un résultat partiel (réponse http, résultat d'outil)
        # vaut mieux que la description de l'erreur.
        return getattr(exc, "_apowerb_partial", error), None

    def _replay(self, node: Node) -> Any:
        """Un nœud fait avant la pause : ses événements, pas son exécution."""
        result = self._replay_outputs[node.id]
        route = self._replay_routes.get(node.id)
        base = {"node_id": node.id, "replayed": True}
        self.emit({"event": "node_start", "type": node.type, **base})
        self.outputs[node.id] = result
        handled = self._replay_handled.get(node.id)
        if handled is not None:
            self.handled_errors[node.id] = handled
            base["handled_error"] = handled
        self.emit({"event": "node_complete", "output": result, "duration_ms": 0, **base})
        if route is not None:
            self.routes[node.id] = route
            self.emit({"event": "route", "route": route, **base})
        return self._hand_over(node, result, route)

    def _hand_over(self, node: Node, result: Any, route: Optional[str]) -> Any:
        """Ce que le nœud rend à ADK."""
        if node.id in self._terminal_ids:
            # Feuille du graphe : sa valeur est déjà dans self.outputs,
            # d'où _final_output compose la sortie du run. La remonter à
            # ADK ferait échouer tout run qui atteint plusieurs feuilles
            # (« multiple terminal nodes produced output », ADK 2.9) :
            # un fan-out sans merge, ou plusieurs nœuds output.
            return None
        if route is None and _routes_on_error(node) and not _is_routed(node):
            route = _SUCCESS_ROUTE
        return result if route is None else Event(output=result, route=route)

    def _body(self, node: Node):
        cfg = node.config

        if node.type == "trigger":

            async def body(_):
                return self.payload, None
        elif node.type == "agent":

            async def body(node_input):
                tpl = cfg.get("input")
                if isinstance(tpl, str) and not tpl.strip():
                    # Champ Entrée effacé : comme un champ vide, l'agent lit
                    # la sortie amont (l'aide du nœud le promet).
                    tpl = None
                if tpl is not None:
                    msg = render(tpl, self.outputs, node.id)
                    msg = (
                        msg
                        if isinstance(msg, str)
                        else json.dumps(msg, ensure_ascii=False)
                    )
                elif isinstance(node_input, str) and node_input:
                    # Une réponse texte passe telle quelle : en JSON, elle
                    # arrivait entre guillemets avec ses retours à la ligne
                    # échappés.
                    msg = node_input
                else:
                    msg = leaf_message(node_input)
                self._note_input(node, msg)
                with collect_tool_calls() as calls:
                    try:
                        reply = await self._agent_reply(
                            cfg["agent_id"], AgentNodeMessage(msg)
                        )
                    finally:
                        self._trace[node.id]["tool_calls"] = calls
                self._artifacts[node.id] = reply.artifacts
                return reply.output, None
        elif node.type == "tool":

            async def body(node_input):
                if cfg.get("args") is not None:
                    args = render(cfg["args"], self.outputs, node.id)
                else:
                    args = UpstreamArgs(
                        node_input if isinstance(node_input, dict) else {}
                    )
                self._note_input(node, dict(args))
                result = await self.run_tool(cfg["tool"], args)
                reported = tool_reported_error(result)
                if isinstance(result, dict) and reported is None:
                    # Même lecture que pour les outils appelés par un agent.
                    call = {
                        "functionResponse": {"name": cfg["tool"], "response": result}
                    }
                    self._artifacts[node.id] = tool_artifacts(
                        [{"content": {"parts": [call]}}]
                    )
                if reported is not None:
                    if _on_error(node) == "continue":
                        # Comme avant : le résultat passé en aval tient son
                        # contrat, sinon le run s'arrête (output_type_mismatch).
                        self._check_contract(node, result)
                        # Le message tel que l'outil l'a écrit, à côté du code.
                        self._trace.setdefault(node.id, {})["reported_error"] = reported
                    exc = GraphError(
                        f"{node.id} : l'outil a signalé une erreur : {reported}",
                        code="tool_reported_error",
                        params={
                            "node": node.id,
                            "tool": cfg["tool"],
                            "message": reported,
                        },
                    )
                    # ``continue`` passe le résultat de l'outil, comme avant.
                    exc._apowerb_partial = result
                    exc._apowerb_reported = True
                    raise exc
                return result, None
        elif node.type == "router":

            async def body(node_input):
                for rule in cfg["rules"]:
                    if evaluate_rule(
                        rule, _rule_subject(rule, self.outputs, node.id, node_input)
                    ):
                        return node_input, rule["route"]
                if cfg.get("default_route"):
                    return node_input, cfg["default_route"]
                raise GraphError(
                    f"{node.id} : aucune règle ne correspond et pas de route par défaut",
                    code="no_route",
                    params={"node": node.id},
                )
        elif node.type == "classifier" and cfg.get("engine") == "jev":

            async def body(node_input):
                return await self._classify_jev(node, node_input)
        elif node.type == "document":

            async def body(node_input):
                return await self._read_documents(node), None
        elif node.type == "db_write":

            async def body(node_input):
                return await self._db_write(node), None
        elif node.type == "file":

            async def body(node_input):
                return await self._make_file(node), None
        elif node.type == "file_save":

            async def body(node_input):
                return await self._save_to_drive(node), None
        elif node.type == "classifier":

            async def body(node_input):
                routes = cfg["routes"]
                answer = await self.run_agent(
                    cfg["agent_id"], _classifier_prompt(routes, node_input)
                )
                route = _pick_route(answer, [r["route"] for r in routes])
                if route is None:
                    raise GraphError(
                        f"{node.id} : réponse du classifieur hors routes : {str(answer)[:80]!r}",
                        code="classifier_no_route",
                        params={
                            "node": node.id,
                            "routes": ", ".join(r["route"] for r in routes),
                        },
                    )
                return node_input, route
        elif node.type == "merge":

            async def body(node_input):
                # JoinNode indexe ses entrées par nom de nœud ADK : on revient
                # aux identifiants du graphe, seuls connus de l'utilisateur.
                sources = sorted(
                    {e.source for e in self.g.edges if e.target == node.id}
                )
                return {
                    src: (node_input or {}).get(_adk_name(src)) for src in sources
                }, None
        elif node.type == "output":

            async def body(node_input):
                # Valeur vide = non configurée : la sortie reprend son entrée.
                # Une sortie volontairement vide n'est donc pas exprimable.
                if cfg.get("value") not in (None, ""):
                    return render(cfg["value"], self.outputs, node.id), None
                return node_input, None
        elif node.type == "convert":

            async def body(node_input):
                value = (
                    render(cfg["input"], self.outputs, node.id)
                    if cfg.get("input") not in (None, "")
                    else node_input
                )
                try:
                    return convert_value(value, cfg["to"]), None
                except (ValueError, TypeError) as exc:
                    raise GraphError(
                        f"{node.id} : conversion en {cfg['to']} impossible ({exc})",
                        code="convert_failed",
                        params={"node": node.id, "to": cfg["to"]},
                    ) from None
        elif node.type == "set":

            async def body(node_input):
                return {
                    f["key"]: render(f.get("value"), self.outputs, node.id)
                    for f in cfg["fields"]
                }, None
        elif node.type == "condition":

            async def body(node_input):
                # Champ vide = l'entrée du nœud : rendu, il donnerait "" et la
                # condition sortirait toujours false, sans erreur.
                outcomes = [
                    evaluate_rule(
                        rule,
                        render(rule["field"], self.outputs, node.id)
                        if (rule.get("field") or "").strip()
                        else node_input,
                    )
                    for rule in cfg["rules"]
                ]
                matched = (
                    all(outcomes) if cfg.get("match", "all") == "all" else any(outcomes)
                )
                return node_input, "true" if matched else "false"
        elif node.type == "extract":

            async def body(node_input):
                value = (
                    render(cfg["input"], self.outputs, node.id)
                    if cfg.get("input") not in (None, "")
                    else node_input
                )
                text = (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False)
                )
                answer = await self.run_agent(
                    cfg["agent_id"], _extract_prompt(cfg["fields"], text)
                )
                return _extract_result(node.id, cfg["fields"], answer), None
        elif node.type == "rag":

            async def body(node_input):
                query = render(cfg["query"], self.outputs, node.id)
                query = (
                    query
                    if isinstance(query, str)
                    else json.dumps(query, ensure_ascii=False)
                )
                top_k = cfg.get("top_k", _DEFAULT_RAG_TOP_K)
                if self.run_rag is None:
                    raise GraphError(
                        f"{node.id} : recherche RAG indisponible",
                        code="rag_failed",
                        params={"node": node.id},
                    )
                try:
                    return await self.run_rag(cfg["agent_id"], query, top_k), None
                except GraphError as exc:
                    # agent_not_found (mauvais propriétaire / agent inconnu) se
                    # propage tel quel, comme pour le nœud agent : seules les
                    # erreurs propres au RAG portent le nœud fautif.
                    if exc.code in ("rag_no_knowledge", "rag_failed"):
                        raise GraphError(
                            str(exc),
                            code=exc.code,
                            params={**exc.params, "node": node.id},
                        ) from None
                    raise
        elif node.type == "http":

            async def body(node_input):
                response = await _http_call(node.id, cfg, self.outputs)
                # Absent = accepté : un nœud enregistré avant ce réglage garde
                # son comportement ; le Studio écrit false sur un nœud neuf.
                # Une valeur non booléenne vaut l'absence (voir la validation).
                if response["status"] >= 400 and cfg.get("accept_error_status") is False:
                    exc = GraphError(
                        f"{node.id} : réponse HTTP {response['status']}",
                        code="http_error_status",
                        params={"node": node.id, "status": str(response["status"])},
                    )
                    exc._apowerb_partial = response
                    raise exc
                return response, None
        elif node.type == "notification":

            async def body(node_input):
                channel = cfg["channel"]
                to = [render(t, self.outputs, node.id) for t in cfg.get("to") or []]
                to = [
                    t if isinstance(t, str) else json.dumps(t, ensure_ascii=False)
                    for t in to
                ]
                subject = render(cfg.get("subject", ""), self.outputs, node.id)
                subject = (
                    subject
                    if isinstance(subject, str)
                    else json.dumps(subject, ensure_ascii=False)
                )
                message = render(cfg.get("body", ""), self.outputs, node.id)
                message = (
                    message
                    if isinstance(message, str)
                    else json.dumps(message, ensure_ascii=False)
                )
                if self.run_notify is None:
                    raise GraphError(
                        f"{node.id} : notifications indisponibles dans ce contexte d'exécution",
                        code="notification_unavailable",
                        params={"node": node.id},
                    )
                refs = []
                if cfg.get("attachments") not in (None, "", []):
                    refs = _file_refs(
                        node.id,
                        render(cfg["attachments"], self.outputs, node.id),
                        code_prefix="notification",
                        limit=MAX_NOTIFICATION_ATTACHMENTS,
                    )
                    if not refs:
                        raise GraphError(
                            f"{node.id} : pièces jointes demandées mais aucun fichier reçu",
                            code="notification_attachment_missing",
                            params={"node": node.id},
                        )
                if refs:
                    # Mot-clé seulement s'il sert : les run_notify injectés
                    # avant les pièces jointes gardent leur signature.
                    sent = await self.run_notify(
                        node.id, channel, to, subject, message, attachments=refs
                    )
                    return {"channel": channel, "sent": sent}, None
                sent = await self.run_notify(node.id, channel, to, subject, message)
                return {"channel": channel, "sent": sent}, None
        elif node.type == "loop":
            body_graph = WorkflowGraph.model_validate(cfg["body"])

            async def body(node_input):
                return await self._loop(node, body_graph, node_input), None
        elif node.type == "try":
            body_graph = WorkflowGraph.model_validate(cfg["body"])

            async def body(node_input):
                return await self._try(node, body_graph, node_input)
        elif node.type == "subworkflow":

            async def body(node_input):
                return await self._subworkflow(node, cfg, node_input), None
        elif node.type == "approval":

            async def body(node_input):
                if self.nested:
                    raise GraphError(
                        f"{node.id} : décision humaine impossible ici "
                        "(corps de loop/try ou sous-workflow)",
                        code="approval_nested",
                        params={"node": node.id, "decision": node.id},
                    )
                answer = self.answer
                if answer is not None and answer.get("node_id") == node.id:
                    if self.on_answered is not None:
                        taken = self.on_answered(node.id)
                        if asyncio.iscoroutine(taken):
                            await taken
                    output = {
                        k: answer.get(k)
                        for k in ("choice", "text", "answered_by", "answered_at")
                    }
                    if answer.get("choice") is not None:
                        route = answer["choice"]
                    elif cfg.get("mode", "choices") == "both":
                        route = _TEXT_ROUTE
                    else:
                        route = None
                    return output, route
                question = render(cfg["question"], self.outputs, node.id)
                if not isinstance(question, str):
                    question = json.dumps(question, ensure_ascii=False, default=str)
                raise _AwaitingDecision(
                    node.id,
                    {
                        "question": question,
                        "mode": cfg.get("mode", "choices"),
                        "choices": [
                            {"route": c["route"], "label": c.get("label") or c["route"]}
                            for c in _decision_choices(node)
                        ],
                        "assignee": cfg.get("assignee") or None,
                        "expires_after_hours": cfg.get(
                            "expires_after_hours", DEFAULT_DECISION_HOURS
                        ),
                    },
                )
        else:  # pragma: no cover - refusé par validate_graph
            raise GraphError(f"type non pris en charge : {node.type}")
        return body

    async def _loop(self, node: Node, body: WorkflowGraph, node_input: Any) -> Any:
        cfg = node.config
        cap = cfg["max_iterations"]
        if cfg["mode"] == "foreach":
            items = render(cfg["items"], self.outputs, node.id)
            if not isinstance(items, list):
                raise GraphError(
                    f"{node.id} : items n'est pas une liste ({type(items).__name__})",
                    code="loop_items_not_list",
                    params={"node": node.id, "type": type(items).__name__},
                )
            if len(items) > cap:
                self.emit(
                    {
                        "event": "loop_capped",
                        "node_id": node.id,
                        "max_iterations": cap,
                        "remaining": len(items) - cap,
                    }
                )
            results, previous = [], node_input
            for i, item in enumerate(items[:cap]):
                previous = await self._iteration(
                    node, body, i, {"item": item, "index": i, "previous": previous}
                )
                results.append(previous)
            return results
        previous = node_input
        for i in range(cap):
            previous = await self._iteration(
                node, body, i, {"item": None, "index": i, "previous": previous}
            )
            scope = {**self.outputs, _ITERATION: {"output": previous, "index": i}}
            if evaluate_rule(
                cfg["until"], _rule_subject(cfg["until"], scope, node.id, previous)
            ):
                return previous
        self.emit(
            {
                "event": "loop_capped",
                "node_id": node.id,
                "max_iterations": cap,
                "remaining": None,
            }
        )
        return previous

    async def _iteration(
        self, node: Node, body: WorkflowGraph, index: int, payload: dict
    ) -> Any:
        """Un tour de boucle : le corps est un workflow ADK à part entière."""
        return await self._run_body(
            node, body, payload, index_key=_ITERATION, index=index
        )

    async def _run_body(
        self,
        node: Node,
        body: WorkflowGraph,
        payload: Any,
        *,
        index_key: Optional[str] = None,
        index: Optional[int] = None,
        workflow_stack: Optional[tuple[str, ...]] = None,
        depth: Optional[int] = None,
    ) -> Any:
        """Exécute ``body`` comme un workflow ADK à part entière, portée isolée.

        Partagé par ``loop`` (``iteration``), ``try`` (``attempt``) et
        ``subworkflow`` (ni l'un ni l'autre : ``index_key`` reste ``None``).
        Événements préfixés ``"<node.id>.<inner>"``. En cas d'échec, le nœud
        interne responsable (identifiant brut, non préfixé) est mémorisé sur
        l'exception (``_apowerb_inner_node``) pour que ``try`` puisse le
        rapporter sans avoir à relire les événements déjà émis.
        """
        if self.cancel.is_set():
            raise WorkflowCancelled()
        last_error_node: Optional[str] = None

        def emit(ev: dict) -> None:
            nonlocal last_error_node
            if ev.get("event") == "node_error":
                last_error_node = ev.get("node_id")
            if "node_id" in ev:
                ev = {**ev, "node_id": f"{node.id}.{ev['node_id']}"}
                if index_key is not None:
                    ev[index_key] = index
            self.emit(ev)

        queue: asyncio.Queue = asyncio.Queue()
        inner = _Compiler(
            body,
            payload,
            self._run_agent_raw,
            self.run_tool,
            queue.put_nowait,
            self.cancel,
            run_rag=self.run_rag,
            run_notify=self.run_notify,
            services=self.services,
            run_subworkflow=self.run_subworkflow,
            workflow_stack=self.workflow_stack
            if workflow_stack is None
            else workflow_stack,
            depth=self.depth if depth is None else depth,
            nested=True,
        )
        # aclosing : un nœud annulé (délai, arrêt) ferme le générateur dès la
        # sortie du bloc plutôt qu'au ramasse-miettes. Non discriminé par les
        # tests : l'annulation de la tâche suffit déjà à arrêter l'interne.
        async with aclosing(
            drive_workflow(inner.build(), queue, root_name=_ROOT)
        ) as items:
            async for item in items:
                if isinstance(item, _Finished):
                    if item.exc is not None:
                        try:
                            item.exc._apowerb_inner_node = last_error_node
                        except (AttributeError, TypeError):
                            pass
                        raise item.exc
                    break
                emit(item)
        return _final_output(body, inner.outputs)

    async def _try(
        self, node: Node, body: WorkflowGraph, node_input: Any
    ) -> tuple[Any, str]:
        """Rejoue le corps jusqu'à ``retries`` fois ; ``ok``/``error`` en route.

        Une exception épuisée après les tentatives ne remonte JAMAIS comme un
        échec du nœud : elle devient une sortie lisible routée "error", comme
        un router sans règle par défaut mais sans jamais échouer le run.
        L'annulation, elle, n'est pas une tentative ratée : elle se propage.
        """
        cfg = node.config
        retries = cfg.get("retries", 0)
        delay_s = cfg.get("retry_delay_ms", 0) / 1000
        last_exc: Optional[BaseException] = None
        for attempt in range(retries + 1):
            if attempt and delay_s:
                await asyncio.sleep(delay_s)
            try:
                result = await self._run_body(
                    node, body, node_input, index_key=_ATTEMPT, index=attempt
                )
                return result, "ok"
            except WorkflowCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - épuisé -> route "error", jamais une exception globale
                last_exc = exc
        return _error_output(last_exc, None), "error"

    async def _subworkflow(self, node: Node, cfg: dict, node_input: Any) -> Any:
        """Exécute le workflow ``cfg['workflow_id']`` via ``self.run_subworkflow``.

        Gardes AVANT tout appel réseau/DB : cycle (pile des workflow_id déjà
        en cours) puis profondeur (``_MAX_SUBWORKFLOW_DEPTH``) — un cycle ou
        une profondeur excessive ne doit jamais déclencher la résolution du
        workflow suivant.
        """
        target = cfg["workflow_id"]
        if self.run_subworkflow is None:
            raise GraphError(
                f"{node.id} : les sous-workflows ne sont pas disponibles dans ce contexte",
                code="subworkflow_not_found",
                params={"node": node.id, "workflow": target},
            )
        if target in self.workflow_stack:
            raise GraphError(
                f"{node.id} : cycle de sous-workflow sur {target}",
                code="subworkflow_cycle",
                params={"node": node.id, "workflow": target},
            )
        if self.depth + 1 > _MAX_SUBWORKFLOW_DEPTH:
            raise GraphError(
                f"{node.id} : profondeur de sous-workflow dépassée (max {_MAX_SUBWORKFLOW_DEPTH})",
                code="subworkflow_too_deep",
                params={"node": node.id, "max": _MAX_SUBWORKFLOW_DEPTH},
            )
        body = await self.run_subworkflow(target)
        if body is None:
            raise GraphError(
                f"{node.id} : workflow introuvable : {target}",
                code="subworkflow_not_found",
                params={"node": node.id, "workflow": target},
            )
        try:
            validate_graph(body, workflow_id=target)
        except GraphError as exc:
            raise GraphError(f"{node.id} (sous-workflow {target}) : {exc}") from exc
        _refuse_nested_decision(node, body)
        payload = (
            render(cfg["input"], self.outputs, node.id)
            if cfg.get("input") is not None
            else node_input
        )
        return await self._run_body(
            node,
            body,
            payload,
            workflow_stack=self.workflow_stack + (target,),
            depth=self.depth + 1,
        )

    def build(self) -> Workflow:
        sources = {e.source for e in self.g.edges}
        self._terminal_ids = {n.id for n in self.g.nodes if n.id not in sources}
        entry: dict[str, Any] = {}
        exit_: dict[str, Any] = {}
        for n in self.g.nodes:
            fn = self._wrap(n, self._body(n))
            if n.type == "merge":
                join = JoinNode(name=_adk_name(n.id) + "_in")
                entry[n.id], exit_[n.id] = join, fn
            else:
                entry[n.id] = exit_[n.id] = fn
        edges: list = []
        targets = {e.target for e in self.g.edges}
        for n in self.g.nodes:
            if n.id not in targets:
                edges.append(("START", entry[n.id]))
            if n.type == "merge":
                edges.append((entry[n.id], exit_[n.id]))
        # ADK refuse deux arêtes entre les mêmes nœuds : plusieurs routes
        # vers une même cible (« non » et la réponse libre d'une décision)
        # deviennent une arête à liste de routes.
        routed: dict[tuple[str, str], list[str]] = {}
        by_id = {n.id: n for n in self.g.nodes}
        for e in self.g.edges:
            route = e.route
            src = by_id[e.source]
            if route is None and _routes_on_error(src) and not _is_routed(src):
                route = _SUCCESS_ROUTE
            if route is None:
                edges.append((exit_[e.source], entry[e.target]))
            else:
                routed.setdefault((e.source, e.target), []).append(route)
        for (source, target), routes in routed.items():
            edges.append(
                AdkEdge(
                    from_node=exit_[source],
                    to_node=entry[target],
                    route=routes[0] if len(routes) == 1 else routes,
                )
            )
        return Workflow(name=_ROOT, edges=edges, max_concurrency=1)


def upstream_of(graph: WorkflowGraph, node_id: str) -> set[str]:
    """``node_id`` et tous ses ancêtres parmi les nœuds de premier niveau."""
    parents: dict[str, set[str]] = {}
    for e in graph.edges:
        parents.setdefault(e.target, set()).add(e.source)
    seen, stack = {node_id}, [node_id]
    while stack:
        for p in parents.get(stack.pop(), ()):
            if p not in seen:
                seen.add(p)
                stack.append(p)
    return seen


def _until_subgraph(graph: WorkflowGraph, until: str) -> WorkflowGraph:
    """Le graphe réduit à ``until`` et à son amont.

    Les entrées d'un ``merge`` sont ses ancêtres : elles restent toutes, le
    merge ne les attend donc jamais en vain.
    """
    keep = upstream_of(graph, until)
    return graph.model_copy(
        update={
            "nodes": [n for n in graph.nodes if n.id in keep],
            "edges": [e for e in graph.edges if e.source in keep and e.target in keep],
        }
    )


def _final_output(graph: WorkflowGraph, outputs: dict) -> Any:
    # Un nœud output désigne la sortie ; à défaut, les feuilles atteintes.
    explicit = [n.id for n in graph.nodes if n.type == "output" and n.id in outputs]
    if len(explicit) == 1:
        return outputs[explicit[0]]
    if explicit:
        return {i: outputs[i] for i in explicit}
    sources = {e.source for e in graph.edges}
    leaves = [n.id for n in graph.nodes if n.id not in sources and n.id in outputs]
    if len(leaves) == 1:
        return outputs[leaves[0]]
    return {i: outputs[i] for i in leaves}


async def run_graph(
    graph: WorkflowGraph,
    *,
    payload: Any,
    run_agent: RunAgent,
    run_tool: RunTool,
    run_rag: Optional[RunRag] = None,
    cancel_event: asyncio.Event,
    run_subworkflow: Optional[ResolveWorkflow] = None,
    workflow_id: Optional[str] = None,
    run_notify: Optional[RunNotify] = None,
    services: Optional[NodeServices] = None,
    until: Optional[str] = None,
    on_await: Optional[Callable[[dict], Any]] = None,
    resume: Optional[dict] = None,
    run_id: Optional[str] = None,
    on_answered: Optional[Callable[[str], Any]] = None,
    on_fail: Optional[Callable[[dict], Any]] = None,
) -> AsyncGenerator[str, None]:
    """Valide, compile et exécute un graphe ; produit ses événements SSE.

    Décision humaine : un nœud ``approval`` sans réponse arrête le run.
    L'instantané (graphe, payload, ``outputs``, ``routes``, ``artifacts``,
    ``node_id``, ``prompt``) est confié à ``on_await`` — qui le persiste —
    puis le terminal ``awaiting_input`` (``run_id``, ``node_id``,
    ``question`` rendue, ``mode``, ``choices``, ``assignee``) est émis. Sans
    ``on_await``, ou s'il échoue, le run finit en ``error``
    (``decision_unavailable`` / ``decision_not_saved``). ``resume`` est cet
    instantané plus ``answer`` (``node_id``, ``choice``, ``text``,
    ``answered_by``, ``answered_at``) : les nœuds déjà faits sont réémis avec
    ``replayed: true`` sans être réexécutés. ``on_answered(node_id)`` est
    appelé quand la réponse est prise, avant tout nœud en aval.

    « Reprendre ici » : quand un nœud de premier niveau échoue, l'instantané
    (``failed_node``, graphe, payload, ``outputs``, ``routes``, ``artifacts``,
    ``until``) est confié à ``on_fail``, borné comme une pause. Le terminal
    ``error`` porte alors ``failed_node`` et ``retryable`` (vrai seulement si
    l'instantané est enregistré). Une reprise est un ``resume`` sans
    ``answer`` : les nœuds de ``outputs`` sont rejoués, le reste s'exécute.

    Événements : ``node_start`` / ``node_input`` (``input``, nœuds agent et
    tool, dès que l'entrée est rendue) / ``node_complete`` (``output``,
    ``duration_ms``, et pour agent et tool ``input`` ; pour agent
    ``tool_calls``) / ``node_error`` (avec ``input`` s'il était connu) /
    ``route``, puis un seul terminal parmi ``done`` (``output``),
    ``cancelled`` et ``error`` (``detail``). ``input`` trop long est coupé à
    ``MAX_TRACE_INPUT_CHARS`` (``input_truncated``, ``input_length``).

    ``run_subworkflow`` — callback résolu côté routeur (même contrôle d'accès
    que pour lancer ce workflow directement), voir
    ``workflow_runtime.resolve_workflow_for``. ``workflow_id`` — l'identifiant
    du workflow en train de s'exécuter, s'il est connu : il amorce la pile de
    cycle et permet à ``validate_graph`` de refuser l'auto-référence directe.
    Sans lui, un ``subworkflow`` peut quand même s'exécuter (profondeur 1),
    seul le cas A -> A immédiat échappe alors à la détection.

    ``max_concurrency=1`` : les identifiants des agents et des outils passent
    encore par ``os.environ`` (``to_agent``, ``dict_to_envvar``) ; deux nœuds
    concurrents pourraient s'échanger leurs secrets. Le fan-out reste correct,
    il est seulement sérialisé.

    ``until`` — « Tester jusqu'ici » du Studio : seuls ce nœud de premier
    niveau et son amont s'exécutent, et ``done`` porte SA sortie (avec
    ``until`` et ``partial: true``). Le graphe entier est validé d'abord. Un
    nœud inconnu est refusé (``invalid_graph``, cause ``until_unknown_node``) ;
    un nœud qu'un routeur a contourné finit en ``until_not_reached``.
    """
    try:
        validate_graph(graph, workflow_id=workflow_id)
        if until is not None and until not in {n.id for n in graph.nodes}:
            raise GraphError(
                f"nœud inconnu pour un test partiel : {until}",
                code="until_unknown_node",
                params={"node": until},
            )
    except GraphError as exc:
        event = {"event": "error", "code": "invalid_graph", "detail": str(exc)}
        if exc.code:
            event.update(cause=exc.code, params=exc.params)
        yield _sse(event)
        return
    queue: asyncio.Queue = asyncio.Queue()
    compiler = _Compiler(
        graph if until is None else _until_subgraph(graph, until),
        payload,
        run_agent,
        run_tool,
        queue.put_nowait,
        cancel_event,
        run_rag=run_rag,
        run_notify=run_notify,
        services=services,
        run_subworkflow=run_subworkflow,
        workflow_stack=(workflow_id,) if workflow_id else (),
        resume=resume,
        on_answered=on_answered,
    )
    workflow = compiler.build()
    exc: Optional[BaseException] = None
    async for item in drive_workflow(workflow, queue, root_name=_ROOT):
        if isinstance(item, _Finished):
            exc = item.exc
            break
        yield _sse(item)
    awaiting = _awaiting_in(exc)
    if cancel_event.is_set() or isinstance(exc, WorkflowCancelled):
        yield _sse({"event": "cancelled"})
    elif awaiting is not None:
        yield _sse(
            await _pause(
                graph,
                payload,
                compiler,
                awaiting,
                on_await=on_await,
                run_id=run_id,
                until=until,
            )
        )
    elif exc is not None:
        event = {"event": "error", **error_fields(exc)}
        if compiler.failed_node is not None:
            event["failed_node"] = compiler.failed_node
            event["retryable"] = await _save_failure(
                graph, payload, compiler, on_fail=on_fail, until=until
            )
        yield _sse(event)
    elif until is not None and until not in compiler.outputs:
        yield _sse(
            {
                "event": "error",
                "code": "until_not_reached",
                "detail": f"{until} n'a pas été atteint (une route l'a contourné)",
                "params": {"node": until},
            }
        )
    else:
        if until is None:
            done = {"event": "done", "output": _final_output(graph, compiler.outputs)}
        else:
            done = {
                "event": "done",
                "output": compiler.outputs[until],
                "until": until,
                "partial": True,
            }
        if compiler.run_artifacts:
            # Une boucle peut créer un graphique par tour : borné comme ceux
            # d'un nœud.
            done["artifacts"] = compiler.run_artifacts[:_MAX_RUN_ARTIFACTS]
        yield _sse(done)


async def _save_failure(
    graph: WorkflowGraph,
    payload: Any,
    compiler: _Compiler,
    *,
    on_fail: Optional[Callable[[dict], Any]],
    until: Optional[str],
) -> bool:
    """Confie à ``on_fail`` de quoi reprendre au nœud en échec.

    Jamais bloquant : l'erreur du run reste l'erreur du run, l'instantané
    manquant dit seulement qu'on ne pourra pas reprendre (``retryable``).
    """
    if on_fail is None:
        return False
    snapshot = {
        "failed_node": compiler.failed_node,
        "graph": graph.model_dump(mode="json"),
        "payload": payload,
        "outputs": compiler.outputs,
        "routes": compiler.routes,
        "artifacts": compiler.run_artifacts,
        "handled_errors": compiler.handled_errors,
        "until": until,
    }
    size = len(json.dumps(snapshot, ensure_ascii=False, default=str).encode("utf-8"))
    if size > MAX_PAUSED_STATE_BYTES:
        logger.warning(
            "[workflow] échec sur %s : instantané trop lourd (%s octets), reprise impossible",
            compiler.failed_node,
            size,
        )
        return False
    try:
        saved = on_fail(snapshot)
        if asyncio.iscoroutine(saved):
            await saved
    except Exception:  # noqa: BLE001 - l'erreur du run prime
        logger.exception(
            "[workflow] échec sur %s : instantané non enregistré", compiler.failed_node
        )
        return False
    return True


def retry_mismatch(before: dict, after: WorkflowGraph, done) -> list[str]:
    """Les nœuds rejoués par « Reprendre ici » qui ont changé depuis l'échec.

    Un nœud ``done`` est rejoué avec sa sortie d'alors : elle ne vaut plus si
    son type, sa configuration ou ses entrées (arêtes qui y mènent, avec leur
    route) ont changé, ou s'il a disparu. Libellé et position ne comptent pas.
    Le nœud en échec et son aval peuvent changer : ils s'exécutent.
    """
    old = WorkflowGraph.model_validate(before)

    def signature(graph: WorkflowGraph, node_id: str):
        node = next((n for n in graph.nodes if n.id == node_id), None)
        if node is None:
            return None
        inputs = sorted((e.source, e.route or "") for e in graph.edges if e.target == node_id)
        return node.type, json.dumps(node.config, sort_keys=True, default=str), inputs

    return [i for i in sorted(done) if signature(old, i) != signature(after, i)]


async def _pause(
    graph: WorkflowGraph,
    payload: Any,
    compiler: _Compiler,
    awaiting: _AwaitingDecision,
    *,
    on_await: Optional[Callable[[dict], Any]],
    run_id: Optional[str],
    until: Optional[str] = None,
) -> dict:
    """Confie l'instantané du run à ``on_await`` ; l'événement terminal."""
    if on_await is None:
        exc = GraphError(
            f"{awaiting.node_id} : ce run ne peut pas attendre une décision humaine",
            code="decision_unavailable",
            params={"node": awaiting.node_id},
        )
        return {"event": "error", **error_fields(exc)}
    snapshot = {
        "node_id": awaiting.node_id,
        "prompt": awaiting.prompt,
        "graph": graph.model_dump(mode="json"),
        "payload": payload,
        "outputs": compiler.outputs,
        "routes": compiler.routes,
        "artifacts": compiler.run_artifacts,
        "handled_errors": compiler.handled_errors,
        # Un « Tester jusqu'ici » repris s'arrête au même nœud.
        "until": until,
    }
    size = len(json.dumps(snapshot, ensure_ascii=False, default=str).encode("utf-8"))
    if size > MAX_PAUSED_STATE_BYTES:
        exc = GraphError(
            f"{awaiting.node_id} : le run est trop lourd pour attendre une décision "
            f"({size} octets, max {MAX_PAUSED_STATE_BYTES})",
            code="decision_state_too_large",
            params={"node": awaiting.node_id, "max": str(MAX_PAUSED_STATE_BYTES)},
        )
        return {"event": "error", **error_fields(exc)}
    try:
        saved = on_await(snapshot)
        if asyncio.iscoroutine(saved):
            await saved
    except Exception as cause:  # noqa: BLE001 - sans trace, la reprise est perdue
        exc = GraphError(
            f"{awaiting.node_id} : la décision en attente n'a pas pu être enregistrée",
            code="decision_not_saved",
            params={"node": awaiting.node_id},
        )
        exc.__cause__ = cause
        return {"event": "error", **error_fields(exc)}
    return {
        "event": "awaiting_input",
        "run_id": run_id,
        "node_id": awaiting.node_id,
        **awaiting.prompt,
    }
