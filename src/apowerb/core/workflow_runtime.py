"""Branchement de production des nœuds d'un graphe de workflow.

``workflow_graph`` ne sait pas exécuter un agent, un outil, une recherche
RAG ni un sous-workflow : il les reçoit (``run_agent``, ``run_tool``,
``run_rag``, ``run_subworkflow``). Ce module les
fournit pour un propriétaire donné, avec les mêmes règles que le reste du
produit :

* un nœud agent ne peut viser qu'un agent **du même propriétaire** (même
  filtre que ``get_agent``) ; il s'exécute par ``/run`` sous son jeton ;
* un nœud outil passe par ``load_agent_tools_functions``, qui filtre déjà
  les ``tool_config{id}`` par propriétaire. Référence : ``categorie.outil``,
  ou ``tool_config{id}:nom_de_fonction`` quand la configuration en expose
  plusieurs ;
* un nœud rag vise le même agent (même contrôle d'appartenance) et
  interroge les bases de connaissances qui lui sont rattachées, lues comme
  ``GET /rag/knowledge/{agent_id}`` (``read_knowledge_map``), via
  ``tool_search_knowledge`` (appel bloquant, exécuté dans un thread).
* un nœud subworkflow ne peut viser qu'un workflow **du même propriétaire**
  (même filtre que ``workflow_main.get_workflow``, donc le même contrôle
  d'accès que pour lancer ce workflow directement via ``POST .../run``) —
  voir ``resolve_workflow_for``.
* un nœud notification (canal ``app``) écrit dans les notifications du
  **propriétaire du run**, jamais celles d'un tiers ; ``workflow_graph`` ne
  connaît pas non plus l'identité de ce propriétaire, d'où l'injection ;
* un nœud notification (canal ``teams``) poste sur le webhook Teams entrant
  du propriétaire, résolu et déchiffré depuis son intégration
  (``Integration``, provider ``teams_webhook`` — voir
  ``apowerb.integrations.teams``) : l'URL n'est jamais écrite dans le
  graphe, ni renvoyée dans un événement ou une erreur.
* un email peut porter des pièces jointes : des refs (``workflow_attachments``)
  résolues pour le **propriétaire du run** seulement, bornées en taille ;
* un nœud file stocke son fichier comme une ref du propriétaire
  (``store_generated``), au plus ``MAX_RUN_FILES`` par run, reprises comprises ; un nœud file_save la dépose sur son OneDrive via son
  intégration Microsoft
  (``onedrive_write.tool_upload_file``, sous son identité) : le chemin local
  vient de la ref résolue, jamais du graphe.

``workflow_graph`` ne sait pas non plus faire de requête HTTP sortante : ce
nœud (``http``) n'a en revanche besoin d'aucune ressource par propriétaire
(pas d'authentification branchée pour l'instant, voir son message de
validation), il reste donc exécuté directement par ``workflow_graph``.
"""

from __future__ import annotations

import asyncio
import contextvars
import enum
import inspect
import json
import logging
import re
import time
import types
from typing import Any, Literal, Optional, Union, get_args, get_origin, get_type_hints

from apowerb.core.workflow_engine import access_token_factory, run_agent_message
from apowerb.core.workflow_graph import (
    AgentNodeMessage,
    GraphError,
    NodeServices,
    ResolveWorkflow,
    UpstreamArgs,
    WorkflowGraph,
)

logger = logging.getLogger(__name__)

# Paramètres injectés par le runtime, jamais demandés à l'utilisateur.
_INJECTED_PARAMS = frozenset({"tool_context"})

# ``Optional[X]``/``Union[X, None]`` et, depuis 3.10, ``X | None`` partagent
# la même lecture : un seul type utile une fois ``None`` écarté.
_UNION_ORIGINS = {Union}
if hasattr(types, "UnionType"):
    _UNION_ORIGINS.add(types.UnionType)


def _agent_number(agent_id: str) -> int:
    raw = str(agent_id)
    numeric = raw[len("agent") :] if raw.startswith("agent") else raw
    if not numeric.isdigit():
        raise GraphError(f"identifiant d'agent invalide : {raw!r}")
    return int(numeric)


def check_agent_owner(agent_id: str, owner_email: str) -> str:
    """Nom de dossier ADK de l'agent s'il appartient à ``owner_email``."""
    from apowerb.core.agent_helpers import get_agent_details

    number = _agent_number(agent_id)
    details = get_agent_details(agent_id=number) or {}
    if details.get("owner_id") != owner_email:
        # Introuvable plutôt qu'interdit : on ne confirme pas l'existence d'un
        # agent d'autrui.
        raise GraphError(
            f"agent introuvable : agent{number}",
            code="agent_not_found",
            params={"agent": f"agent{number}"},
        )
    return f"agent{number}"


def resolve_tool(tool_ref: str, owner_email: str):
    """La fonction Python d'un outil, résolue pour ``owner_email``.

    Une configuration ``mcp_server`` du propriétaire donne un
    ``workflow_mcp.McpNodeTool`` (appelé sans agent par ``call_tool``).
    """
    from apowerb.core import workflow_mcp
    from apowerb.tools_store.tools_helpers import load_agent_tools_functions

    ref, _, wanted = tool_ref.partition(":")
    names, funcs = load_agent_tools_functions(tools=[ref], owner_id=owner_email)
    if not names:
        # Une configuration mcp_server n'expose aucune fonction Python.
        mcp_tool = workflow_mcp.resolve(tool_ref, owner_email)
        if mcp_tool is not None:
            return mcp_tool
    if wanted:
        from apowerb.tools_store.tools_helpers import _LEGACY_TOOL_RENAMES

        # Un graphe enregistré peut encore nommer un outil par son ancien nom.
        accepted = {wanted} | {
            new.split(".")[-1]
            for old, new in _LEGACY_TOOL_RENAMES.items()
            if wanted in (old, old.split(".")[-1])
        }
        pairs = [
            (n, f)
            for n, f in zip(names, funcs)
            if n.split(".")[-1] in accepted or n == wanted
        ]
    else:
        pairs = list(zip(names, funcs))
    if not pairs:
        raise GraphError(
            f"outil introuvable : {tool_ref}",
            code="tool_not_found",
            params={"tool": tool_ref},
        )
    if len(pairs) > 1:
        options = ", ".join(n for n, _ in pairs)
        raise GraphError(
            f"{tool_ref} expose plusieurs fonctions ({options}) : précise ref:fonction",
            code="tool_ambiguous",
            params={"tool": tool_ref, "options": options},
        )
    return pairs[0][1]


def _tool_context_required(params: Any) -> bool:
    """Vrai si ``tool_context`` est un paramètre sans défaut (donc obligatoire).

    Optionnel (``tool_context: ToolContext = None``), l'outil se passe très
    bien d'un agent ; obligatoire, il ne peut s'exécuter que dans un nœud
    agent. Partagé par ``call_tool`` (qui refuse l'appel) et
    ``tool_arg_schema`` (qui le signale au studio via ``needs_agent_context``)
    pour que les deux ne divergent jamais.
    """
    return (
        "tool_context" in params
        and params["tool_context"].default is inspect.Parameter.empty
    )


def _knowledge_sources(folder: str) -> list[dict]:
    """Sources RAG indexées (statut ``complete``) de l'agent ``folder``.

    Même lecture que ``GET /rag/knowledge/{agent_id}``
    (``apowerb.routers.rag.status``), sans notion de session : un nœud de
    workflow n'a pas de ``session_id`` d'upload.
    """
    from apowerb.core.knowledge_map import read_knowledge_map

    kmap = read_knowledge_map(folder)
    return [
        s
        for s in kmap.get("sources", [])
        if s.get("status") == "complete" and s.get("knowledge_id")
    ]


def _search_rag(folder: str, agent_id: str, query: str, top_k: int) -> dict:
    """Interroge jusqu'à ``top_k`` bases de connaissances de l'agent (bloquant).

    ``tool_search_knowledge`` est une recherche conversationnelle (une
    question, une réponse), pas un moteur de passages notés : chaque base
    interrogée avec succès fournit un seul passage, sa réponse complète, sans
    score (le service n'en renvoie pas).
    """
    from apowerb.tools_store.portfolio.rag import tool_search_knowledge

    sources = _knowledge_sources(folder)
    if not sources:
        raise GraphError(
            f"agent {agent_id} : aucune base de connaissances disponible",
            code="rag_no_knowledge",
            params={"agent": agent_id},
        )
    passages = []
    for source in sources[:top_k]:
        kid = str(source["knowledge_id"])
        try:
            result = tool_search_knowledge(kid, query)
        except Exception:  # noqa: BLE001 - le service RAG est hors de notre contrôle
            result = {"status": "error"}
        if result.get("status") == "success":
            passages.append(
                {
                    "text": str(result.get("answer") or ""),
                    "source": source.get("name") or kid,
                    "score": None,
                }
            )
    if not passages:
        raise GraphError(
            "le service RAG a échoué pour toutes les bases interrogées",
            code="rag_failed",
            params={},
        )
    return {"query": query, "passages": passages}


async def call_tool(func, args: dict) -> Any:
    from apowerb.core import workflow_mcp

    if isinstance(func, workflow_mcp.McpNodeTool):
        return await workflow_mcp.call(func, args)
    name = getattr(func, "__name__", str(func))
    signature = inspect.signature(func)
    params = signature.parameters
    if _tool_context_required(params):
        raise GraphError(
            f"{name} dépend du contexte d'un agent : utilise-le dans un nœud agent",
            code="tool_needs_agent_context",
            params={"tool": name},
        )
    if isinstance(args, UpstreamArgs) and not any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        args = {k: v for k, v in args.items() if k in params}
    try:
        # Lier avant d'appeler : un TypeError levé *dans* l'outil n'est pas
        # un problème d'arguments et ne doit pas se déguiser en l'un d'eux.
        signature.bind(**args)
    except TypeError as exc:
        raise GraphError(
            f"{name} : arguments refusés ({exc})",
            code="tool_arguments",
            params={"tool": name, "problem": str(exc)},
        ) from None
    if inspect.iscoroutinefunction(func):
        return await func(**args)
    # Les outils du portfolio sont synchrones et souvent bloquants (HTTP, SQL).
    return await asyncio.to_thread(func, **args)


# --- Nœud notification -------------------------------------------------------
#
# Débit : 30 envois / heure par propriétaire, fenêtre glissante tenue en
# mémoire du PROCESS courant (un dict module-level). Ce n'est PAS un compteur
# partagé entre workers ou instances : un déploiement multi-process laisse
# chaque process appliquer sa propre limite. Documenté ici plutôt que corrigé,
# une limite exacte demanderait un compteur externe (Redis) hors périmètre de
# ce lot.
_SEND_WINDOW_S = 3600.0
_SEND_LIMIT = 30
_send_history: dict[str, list[float]] = {}


MAX_RUN_FILES = 20
MAX_EMAIL_ATTACHMENT_BYTES = 10 * 1024 * 1024


def _read_attachments(owner_email: str, node_id: str, refs: list) -> list:
    """(nom, type, octets) des refs du propriétaire, ou le code produit."""
    from apowerb.core import workflow_attachments

    metas = []
    total = 0
    for ref in refs:
        try:
            meta = workflow_attachments.resolve(ref, owner_email)
        except workflow_attachments.AttachmentError:
            raise GraphError(
                f"{node_id} : pièce jointe introuvable ({str(ref)[:40]})",
                code="notification_attachment_not_found",
                params={"node": node_id, "ref": str(ref)[:40]},
            ) from None
        total += int(meta.get("size") or 0)
        metas.append(meta)
    if total > MAX_EMAIL_ATTACHMENT_BYTES:
        raise GraphError(
            f"{node_id} : pièces jointes de {total} octets, max {MAX_EMAIL_ATTACHMENT_BYTES}",
            code="notification_attachments_too_large",
            params={"node": node_id, "max": str(MAX_EMAIL_ATTACHMENT_BYTES)},
        )
    files = []
    for meta in metas:
        with open(meta["path"], "rb") as f:
            files.append(
                (
                    meta["name"],
                    meta.get("content_type") or "application/octet-stream",
                    f.read(),
                )
            )
    return files


def _reserve_sends(owner_email: str, node_id: str, count: int) -> None:
    """Réserve ``count`` envois pour ``owner_email`` ou refuse tout le lot.

    Tout ou rien : un nœud qui enverrait 5 emails ne doit pas en envoyer 3
    puis échouer sur le 4e, ce qui rendrait ``sent`` menteur.
    """
    now = time.monotonic()
    history = _send_history.setdefault(owner_email, [])
    history[:] = [t for t in history if now - t < _SEND_WINDOW_S]
    if len(history) + count > _SEND_LIMIT:
        raise GraphError(
            f"{node_id} : limite de {_SEND_LIMIT} envois par heure dépassée",
            code="notification_rate_limited",
            params={"node": node_id, "limit": str(_SEND_LIMIT)},
        )
    history.extend([now] * count)


def _checked_email(node_id: str, address: str) -> str:
    """``address`` si c'est une adresse plausible, sinon lève le code produit."""
    from pydantic import EmailStr, TypeAdapter
    from pydantic import ValidationError as _PydanticValidationError

    try:
        return TypeAdapter(EmailStr).validate_python(address)
    except _PydanticValidationError:
        raise GraphError(
            f"{node_id} : destinataire invalide ({address!r})",
            code="notification_bad_recipient",
            params={"node": node_id, "recipient": str(address)},
        ) from None


async def _notify_owner_in_app(owner_email: str, title: str, message: str) -> None:
    """Notification en base + poussée SSE, même schéma que
    ``webhook_handlers._common.create_webhook_notification`` et
    ``bug_reports.tracking._notify_in_app`` : on réutilise le modèle et le bus
    existants, on n'invente pas un second mécanisme de notification."""
    from apowerb.helpers.database import sessionmanager
    from apowerb.helpers.notification_bus import notify as push_notification
    from apowerb.models import Notification
    from apowerb.users.service import get_user_by_email

    async with sessionmanager.session() as db:
        user = await get_user_by_email(owner_email, db)
        notification = Notification(
            user_id=user.user_id,
            title=title[:255],
            message=message,
            type="workflow",
            link=None,
            metadata_json=json.dumps({"source": "workflow"}),
            is_read=False,
        )
        db.add(notification)
        await db.commit()
        await db.refresh(notification)
        await push_notification(
            user.user_id,
            {
                "id": notification.id,
                "title": notification.title,
                "message": notification.message,
                "type": notification.type,
                "link": notification.link,
                "is_read": False,
                "created_at": (
                    notification.created_at.isoformat()
                    if notification.created_at
                    else None
                ),
            },
        )


def _teams_card(subject: str, body: str) -> dict:
    """Corps POST au format Workflows (Power Automate) : une Adaptive Card
    minimale, titre + texte, aucune mise en forme superflue."""
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "type": "AdaptiveCard",
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "version": "1.4",
                    "body": [
                        {
                            "type": "TextBlock",
                            "text": subject,
                            "weight": "Bolder",
                            "size": "Medium",
                            "wrap": True,
                        },
                        {"type": "TextBlock", "text": body, "wrap": True},
                    ],
                },
            }
        ],
    }


async def _teams_webhook_url(owner_email: str):
    """URL déchiffrée (jamais loguée) du webhook Teams du propriétaire, ou
    ``None`` si l'intégration n'est pas configurée. Fonction à part pour que
    les tests substituent la résolution sans monter de session DB."""
    from apowerb.integrations.teams import get_teams_webhook_url_for_owner

    return await get_teams_webhook_url_for_owner(owner_email)


async def _notify_teams(
    owner_email: str, node_id: str, subject: str, body: str
) -> None:
    """POST la carte sur le webhook Teams du propriétaire.

    Revalide l'URL à l'envoi (même liste blanche qu'à l'enregistrement, voir
    ``apowerb.integrations.teams.validate_teams_webhook_url``) : une
    intégration enregistrée avant un durcissement de la liste, ou dont la
    résolution DNS a changé depuis, ne doit pas rester utilisable
    silencieusement. httpx, 10 s, aucune redirection suivie : un webhook
    Teams ne redirige jamais légitimement, un saut serait un signe de
    détournement plutôt qu'un cas à servir.
    """
    import httpx

    from apowerb.integrations.teams import (
        TeamsWebhookRefused,
        validate_teams_webhook_url,
    )

    url = await _teams_webhook_url(owner_email)
    if not url:
        raise GraphError(
            f"{node_id} : aucun webhook Teams configuré",
            code="teams_not_configured",
            params={"node": node_id},
        )
    try:
        url = validate_teams_webhook_url(url)
    except TeamsWebhookRefused:
        raise GraphError(
            f"{node_id} : webhook Teams refusé",
            code="teams_failed",
            params={"node": node_id, "status": None},
        ) from None

    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            resp = await client.post(url, json=_teams_card(subject, body))
    except httpx.TimeoutException:
        raise GraphError(
            f"{node_id} : délai Teams dépassé",
            code="teams_failed",
            params={"node": node_id, "status": None},
        ) from None
    except httpx.HTTPError:
        # Erreur réseau : jamais le message brut (peut porter l'hôte visé).
        raise GraphError(
            f"{node_id} : échec réseau Teams",
            code="teams_failed",
            params={"node": node_id, "status": None},
        ) from None
    if not (200 <= resp.status_code < 300):
        raise GraphError(
            f"{node_id} : Teams a refusé l'envoi",
            code="teams_failed",
            params={"node": node_id, "status": resp.status_code},
        ) from None


def _notify_for(owner_email: str):
    """Le callback ``run_notify`` injecté dans le compilateur pour ce propriétaire."""

    async def run_notify(
        node_id: str,
        channel: str,
        to: list,
        subject: str,
        body: str,
        attachments: Optional[list] = None,
    ) -> int:
        from apowerb.helpers.email_sender import send_email

        if attachments and channel != "email":
            raise GraphError(
                f"{node_id} : seules les notifications email ont des pièces jointes",
                code="notification_attachments_email_only",
                params={"node": node_id},
            )
        if channel == "app":
            _reserve_sends(owner_email, node_id, 1)
            await _notify_owner_in_app(owner_email, subject, body)
            return 1

        if channel == "teams":
            _reserve_sends(owner_email, node_id, 1)
            await _notify_teams(owner_email, node_id, subject, body)
            return 1

        addresses = [_checked_email(node_id, addr) for addr in to]
        files = (
            await asyncio.to_thread(
                _read_attachments, owner_email, node_id, attachments
            )
            if attachments
            else []
        )
        _reserve_sends(owner_email, node_id, len(addresses))
        for addr in addresses:
            if files:
                await send_email(to=addr, subject=subject, body=body, attachments=files)
            else:
                await send_email(to=addr, subject=subject, body=body)
        return len(addresses)

    return run_notify


_SECTION_HEADER = re.compile(
    r"^(args?|arguments|returns?|raises?|yields?|examples?|note|notes|attributes):\s*$",
    re.IGNORECASE,
)
_ARG_LINE = re.compile(r"^(\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$")


def _tool_description(doc: str) -> Optional[str]:
    """Premier paragraphe de la docstring, avant une éventuelle section Args."""
    if not doc:
        return None
    before_args = re.split(
        r"\n[ \t]*Args:[ \t]*\n", doc, maxsplit=1, flags=re.IGNORECASE
    )[0]
    paragraph = before_args.strip().split("\n\n", 1)[0].strip()
    return paragraph or None


def _parse_google_args(doc: str) -> dict[str, str]:
    """Description de chaque paramètre depuis la section ``Args:`` (style Google)."""
    lines = doc.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^\s*Args:\s*$", line, re.IGNORECASE):
            start = i + 1
            break
    if start is None:
        return {}

    result: dict[str, str] = {}
    current: Optional[str] = None
    item_indent: Optional[int] = None
    for line in lines[start:]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        stripped = line.strip()
        if indent == 0 and _SECTION_HEADER.match(stripped):
            break
        if item_indent is None:
            item_indent = indent
        match = _ARG_LINE.match(stripped) if indent <= item_indent else None
        if match:
            current = match.group(1)
            result[current] = match.group(2).strip()
        elif current is not None:
            result[current] = (result[current] + " " + stripped).strip()
    return result


def _json_type(annotation: Any) -> tuple[str, Optional[list]]:
    """Type JSON (« string », « integer »...) et énumération éventuelle.

    Couvre les cas demandés par le studio : types simples, ``Optional``/
    ``Union`` avec ``None``, ``list[...]``/``dict[...]``, ``Literal[...]``
    (→ enum) et les ``Enum``. Tout le reste (types custom, ``ToolContext``
    laissé par erreur, etc.) retombe sur « any » plutôt que d'échouer.
    """
    if annotation is inspect.Parameter.empty or annotation is None:
        return "any", None
    if annotation is type(None):
        return "any", None

    origin = get_origin(annotation)

    if origin in _UNION_ORIGINS:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return _json_type(args[0])
        return "any", None

    if origin is Literal:
        values = list(get_args(annotation))
        if values and all(isinstance(v, bool) for v in values):
            base = "boolean"
        elif values and all(
            isinstance(v, int) and not isinstance(v, bool) for v in values
        ):
            base = "integer"
        else:
            base = "string"
        return base, values

    if inspect.isclass(annotation) and issubclass(annotation, enum.Enum):
        return "string", [member.value for member in annotation]

    if origin in (list, tuple, set) or annotation in (list, tuple, set):
        return "array", None
    if origin is dict or annotation is dict:
        return "object", None
    if annotation is bool:
        return "boolean", None
    if annotation is int:
        return "integer", None
    if annotation is float:
        return "number", None
    if annotation is str:
        return "string", None
    return "any", None


def _jsonable(value: Any) -> Any:
    """Une valeur par défaut sous une forme sérialisable en JSON."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return str(value)


def tool_arg_schema(func) -> dict:
    """Schéma des arguments d'un outil, pour que le studio de workflows
    demande automatiquement les bons champs selon l'outil choisi.

    Introspection pure — ne modifie ni n'appelle ``func`` — et cohérente
    avec ``call_tool`` : les mêmes paramètres injectés (``tool_context``) en
    sont exclus, et ``needs_agent_context`` reflète exactement la condition
    qui ferait échouer un appel réel avec ``tool_needs_agent_context``.

    Retourne ``{"description", "params", "accepts_kwargs",
    "needs_agent_context"}`` ; c'est à l'appelant (la route) d'ajouter
    ``"tool"``, qui n'est pas une propriété de la fonction elle-même.
    """
    doc = inspect.getdoc(func) or ""
    description = _tool_description(doc)
    arg_docs = _parse_google_args(doc)

    signature = inspect.signature(func)
    try:
        hints = get_type_hints(func)
    except Exception:
        # Annotation non résolvable (forward ref exotique, dépendance
        # absente...) : on retombe sur les annotations brutes plutôt que de
        # faire échouer tout le schéma pour un seul paramètre.
        hints = {}

    params: list[dict] = []
    accepts_kwargs = False
    needs_agent_context = _tool_context_required(signature.parameters)

    for name, param in signature.parameters.items():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            accepts_kwargs = True
            continue
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            continue
        if name in _INJECTED_PARAMS:
            continue

        annotation = hints.get(name, param.annotation)
        type_str, enum_values = _json_type(annotation)
        required = param.default is inspect.Parameter.empty
        params.append(
            {
                "name": name,
                "type": type_str,
                "required": required,
                "default": None if required else _jsonable(param.default),
                "description": arg_docs.get(name),
                "enum": enum_values,
            }
        )

    return {
        "description": description,
        "params": params,
        "accepts_kwargs": accepts_kwargs,
        "needs_agent_context": needs_agent_context,
    }


def _bind_owner_identity(owner_email: str) -> None:
    """Un nœud outil agit au nom du propriétaire du workflow, sans agent.

    Les outils lisent leur identité dans ``invocation_context`` (intégrations
    mail via l'invoker, MCP/BI/S3/Odoo via le propriétaire). Non liée, elle
    retombait sur ``AGENT_OWNER``/``ROOT_AGENT_ID`` du processus : un autre
    compte. Pas d'agent racine dans un workflow : ``""``, jamais l'env.
    """
    from apowerb.core.invocation_context import (
        bind_agent_identity,
        set_current_invoker,
    )

    set_current_invoker(owner_email)
    bind_agent_identity(
        owner=owner_email,
        organization_id=None,
        project_id=None,
        agent_id="",
        invocation_id=f"workflow:{owner_email}:{time.monotonic_ns()}",
    )


# Un agent de workflow ne parle à personne : sa réponse part vers le nœud
# suivant. Sans cette consigne, un agent conversationnel finit souvent par une
# question (« Que souhaitez-vous faire ? ») que l'agent aval prend pour une
# demande (cas réel 21/10/26, business_analyst -> forecasting).
WORKFLOW_AGENT_NOTE = (
    "[Automated workflow step: no human will read or answer this reply, it is "
    "passed to the next step. Do not ask questions; if something is missing, "
    "state your assumption and carry on. Return the concrete results (values, "
    "tables or JSON), not only a commentary.]"
)


def bindings_for(owner_email: str, plan: Optional[str]):
    """(run_agent, run_tool, run_rag, run_notify) pour exécuter un graphe au nom
    de ``owner_email``."""
    token_factory = access_token_factory(owner_email)

    async def run_agent(agent_id: str, message: str) -> Any:
        folder = check_agent_owner(agent_id, owner_email)
        if isinstance(message, AgentNodeMessage):
            message = f"{WORKFLOW_AGENT_NOTE}\n\n{message}"
        return await run_agent_message(
            folder,
            message,
            owner_email=owner_email,
            plan=plan,
            token_factory=token_factory,
        )

    async def run_tool(tool_ref: str, args: dict) -> Any:
        # Contexte copié : l'identité liée ici ne survit pas à l'appel.
        return await contextvars.copy_context().run(
            asyncio.create_task, _call_as_owner(tool_ref, args)
        )

    async def _call_as_owner(tool_ref: str, args: dict) -> Any:
        _bind_owner_identity(owner_email)
        return await call_tool(resolve_tool(tool_ref, owner_email), args or {})

    async def run_rag(agent_id: str, query: str, top_k: int) -> dict:
        folder = check_agent_owner(agent_id, owner_email)
        return await asyncio.to_thread(_search_rag, folder, agent_id, query, top_k)

    return run_agent, run_tool, run_rag, _notify_for(owner_email)


# --- Nœuds document, classifier (Jev) et db_write ---------------------------


def _read_document(ref: str, owner_email: str) -> dict:
    """OCR d'une pièce jointe du propriétaire.

    Le fournisseur est choisi par ``ocr.tool_ocr_document`` (``auto``) : le
    premier configuré qui répond (Mistral, puis Azure Document Intelligence).

    La ref est résolue par ``workflow_attachments`` (propriétaire contrôlé,
    chemin sous la racine) : l'outil OCR ne reçoit jamais un chemin venu du
    graphe. ``ocr_trusted_file`` lève, pour ce seul fichier et cet appel,
    la restriction de l'OCR aux uploads de l'agent.
    """
    from apowerb.core import workflow_attachments
    from apowerb.tools_store.portfolio import ocr

    meta = workflow_attachments.resolve(ref, owner_email)
    result = ocr.ocr_trusted_file(meta["path"], provider="auto")
    if result.get("status") != "success":
        # Le détail (URL de l'endpoint, variables) reste dans les journaux.
        logger.warning(
            "[workflow document] OCR en échec pour %s : %s",
            ref,
            result.get("error_message"),
        )
        raise GraphError(
            f"lecture de {meta['name']} impossible : aucun service OCR configuré "
            "n'a pu lire le document (détail dans les journaux du serveur)",
            code="document_failed",
            params={"name": str(meta["name"])},
        )
    return {
        "name": meta["name"],
        "text": result.get("markdown") or "",
        "page_count": result.get("page_count"),
    }


def _jev_classify(
    labels: dict,
    text: str,
    instructions: str,
    min_confidence: float,
    audit_rate: float = 0.0,
    seed: int | None = None,
) -> dict:
    from apowerb.tools_store.portfolio import jev

    if audit_rate == 0.0:
        result = jev.tool_jev_classify(
            labels=labels,
            items=[text],
            instructions=instructions,
            min_confidence=min_confidence,
        )
    else:
        result = jev.tool_jev_classify(
            labels=labels,
            items=[text],
            instructions=instructions,
            min_confidence=min_confidence,
            audit_rate=audit_rate,
            seed=seed,
        )
    rows = result.get("results") or []
    if result.get("status") != "success" or not rows or rows[0].get("error"):
        reason = result.get("message") or (rows[0].get("error") if rows else "")
        raise GraphError(
            f"classification Jev impossible : {str(reason)[:300]}",
            code="jev_failed",
        )
    row = rows[0]
    classification = {
        "label": row.get("label"),
        "confidence": row.get("confidence"),
        "uncertain": bool(row.get("uncertain")),
        "best_guess": row.get("best_guess"),
        "usage": row.get("usage"),
    }
    if row.get("audit") is True:
        classification["audit"] = True
    return classification


def _db_params(connection: str, owner_email: str) -> dict:
    """Paramètres d'une connexion base du PROPRIÉTAIRE (jamais ``system``,
    jamais les ``DB_*`` du processus, qui visent la base de la plateforme)."""
    from apowerb.tools_store.tools_helpers import (
        fetch_tool_configs,
        normalize_db_params,
    )

    config = fetch_tool_configs(connection, owner_id=owner_email)
    if (
        not config
        or config.get("status") == 404
        or config.get("owner_id") != owner_email
        or config.get("tool_category") != "database"
    ):
        raise GraphError(
            f"connexion {connection} introuvable",
            code="db_connection_not_found",
            params={"connection": connection},
        )
    params = normalize_db_params(config.get("tool_config_params") or {})
    allowed = {
        op.strip().upper() for op in str(params.get("DB_ALLOWED_OPS") or "").split(",")
    }
    if "INSERT" not in allowed:
        raise GraphError(
            f"la connexion {connection} n'autorise pas l'écriture : ajoutez INSERT "
            "à DB_ALLOWED_OPS dans sa configuration",
            code="db_write_not_allowed",
            params={"connection": connection},
        )
    if not params.get("DB_NAME") or not params.get("DB_USER"):
        raise GraphError(
            f"connexion {connection} incomplète (DB_NAME, DB_USER)",
            code="db_connection_incomplete",
            params={"connection": connection},
        )
    return params


def insert_row(params: dict, table: str, row: dict) -> int:
    """INSERT d'une ligne, identifiants cités et valeurs LIÉES (PostgreSQL)."""
    db_type = str(params.get("DB_TYPE") or "postgresql").lower()
    if db_type not in ("postgresql", "postgres"):
        raise GraphError(
            f"écriture non disponible pour {db_type} (PostgreSQL seulement)",
            code="db_type_unsupported",
            params={"type": db_type},
        )
    import psycopg2
    from psycopg2 import sql

    parts = table.split(".")
    if len(parts) == 1 and params.get("DB_SCHEMA"):
        parts = [str(params["DB_SCHEMA"]), parts[0]]
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.SQL(".").join(sql.Identifier(p) for p in parts),
        sql.SQL(", ").join(sql.Identifier(c) for c in row),
        sql.SQL(", ").join(sql.Placeholder() for _ in row),
    )
    try:
        conn = psycopg2.connect(
            host=params.get("DB_HOST", "localhost"),
            port=int(params.get("DB_PORT") or 5432),
            dbname=params["DB_NAME"],
            user=params["DB_USER"],
            password=params.get("DB_PASSWORD"),
            connect_timeout=10,
        )
    except (psycopg2.Error, ValueError) as exc:
        logger.warning("[workflow db_write] connexion impossible : %s", exc)
        raise GraphError(
            "connexion à la base impossible (hôte, port ou identifiants ; "
            "détail dans les journaux du serveur)",
            code="db_connection_failed",
        ) from None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(statement, list(row.values()))
            return cur.rowcount
    except psycopg2.Error as exc:
        # pgerror peut citer la ligne refusée (le contenu du mail) : journaux
        # seulement ; l'utilisateur reçoit le code SQLSTATE.
        logger.warning("[workflow db_write] insertion refusée dans %s : %s", table, exc)
        raise GraphError(
            f"écriture dans {table} refusée par la base "
            f"(SQLSTATE {exc.pgcode or 'inconnu'})",
            code="db_write_failed",
            params={"table": table, "sqlstate": str(exc.pgcode or "")},
        ) from None
    finally:
        conn.close()


def _upload_to_onedrive(owner_email: str, path: str, dest: str, conflict: str) -> dict:
    """Dépôt sous l'identité du propriétaire (son intégration Microsoft).

    Exécuté dans le thread de ``asyncio.to_thread``, qui travaille sur une
    copie du contexte : l'identité liée ici ne survit pas à l'appel.
    """
    from apowerb.tools_store.portfolio import onedrive_write

    _bind_owner_identity(owner_email)
    return onedrive_write.tool_upload_file(
        local_file_path=path, destination_path=dest, conflict_behavior=conflict
    )


def files_produced(state: Optional[dict]) -> int:
    """Fichiers déjà produits par le run que reprend ``state`` (instantané
    dune pause ou dun échec) : les nœuds file rejoués ne les reproduisent
    pas, mais ils comptent dans ``MAX_RUN_FILES``."""
    artifacts = (state or {}).get("artifacts") or []
    return sum(1 for a in artifacts if isinstance(a, dict) and a.get("file_ref"))


def services_for(owner_email: str, files_already: int = 0) -> NodeServices:
    """Services des nœuds document / classifier Jev / db_write / file /
    file_save pour ``owner_email`` ; appels bloquants exécutés dans un thread.

    Construit pour UN run : le compteur de fichiers produits lui est propre ;
    une reprise lui passe ``files_already`` (``files_produced``).
    """
    from apowerb.core import workflow_attachments

    produced = files_already

    async def document(ref: str) -> dict:
        return await asyncio.to_thread(_read_document, ref, owner_email)

    async def jev_classify(
        labels,
        text,
        instructions,
        min_confidence,
        audit_rate=0.0,
        seed=None,
    ) -> dict:
        return await asyncio.to_thread(
            _jev_classify,
            labels,
            text,
            instructions,
            min_confidence,
            audit_rate,
            seed,
        )

    async def db_write(connection: str, table: str, row: dict) -> dict:
        params = await asyncio.to_thread(_db_params, connection, owner_email)
        inserted = await asyncio.to_thread(insert_row, params, table, row)
        return {"inserted": inserted}

    async def save_file(name: str, content_type: str, data: bytes) -> dict:
        nonlocal produced
        if produced >= MAX_RUN_FILES:
            raise GraphError(
                f"plus de {MAX_RUN_FILES} fichiers produits dans ce run",
                code="file_run_limit",
                params={"max": str(MAX_RUN_FILES)},
            )
        produced += 1
        return await asyncio.to_thread(
            workflow_attachments.store_generated, owner_email, name, content_type, data
        )

    async def save_to_drive(
        provider: str, ref: str, folder: str, conflict: str
    ) -> dict:
        try:
            meta = await asyncio.to_thread(
                workflow_attachments.resolve, ref, owner_email
            )
        except workflow_attachments.AttachmentError:
            raise GraphError(
                f"fichier introuvable ({str(ref)[:40]})",
                code="file_save_not_found",
                params={"ref": str(ref)[:40]},
            ) from None
        dest = f"{folder}/{meta['name']}" if folder else meta["name"]
        result = await asyncio.to_thread(
            _upload_to_onedrive, owner_email, meta["path"], dest, conflict
        )
        if not isinstance(result, dict) or result.get("status") != "success":
            # Le message de l'outil peut citer des chemins du serveur :
            # journaux seulement.
            reason = str((result or {}).get("message") or "")[:300]
            logger.warning("[workflow file_save] OneDrive : %s", reason)
            raise GraphError(
                "dépôt sur OneDrive impossible",
                code="file_save_failed",
                params={"provider": provider},
            )
        return {
            "name": result.get("name") or meta["name"],
            "path": dest,
            "web_url": result.get("webUrl"),
        }

    return NodeServices(
        document=document,
        jev_classify=jev_classify,
        db_write=db_write,
        save_file=save_file,
        save_to_drive=save_to_drive,
    )


def resolve_workflow_for(owner_email: str) -> ResolveWorkflow:
    """``run_subworkflow`` de production : même filtre propriétaire que ``/run``.

    ``workflow_main.get_workflow`` ne renvoie rien pour un workflow d'autrui
    (même filtre que ``get_agent``, ``check_agent_owner``) : un identifiant
    inaccessible se comporte donc comme un identifiant inconnu — le graphe ne
    confirme jamais l'existence d'un workflow d'autrui. Bloquant (moteur de
    stockage synchrone) : déporté dans un thread pour ne pas geler la boucle
    d'événements pendant un run.
    """

    async def _resolve(workflow_id: str) -> Optional[WorkflowGraph]:
        from apowerb.core import workflow_main

        wf = await asyncio.to_thread(
            workflow_main.get_workflow, workflow_id, owner_id=owner_email
        )
        if wf is None:
            return None
        return WorkflowGraph.model_validate(wf["graph"])

    return _resolve
