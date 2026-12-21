"""Enregistrement et rejeu des ex├⌐cutions d'agents.



Ce qui manquait pour rejouer un run n'├⌐tait pas l'observation ΓÇö les spans ADK

partent d├⌐j├á en OTLP et l'usage LLM est compt├⌐ ΓÇö mais **l'entr├⌐e**. Un run se

consigne ici au moment o├╣ il d├⌐marre, avec ce qu'il a re├ºu ; son issue est

├⌐crite quand il se termine. Rejouer, c'est relire cette entr├⌐e et repartir.



Le rejeu cr├⌐e toujours un nouveau run qui cite l'original (``replay_of``) :

l'historique n'est pas r├⌐├⌐crit, et un rejeu rat├⌐ se distingue de l'├⌐chec

d'origine.



Ce qu'un rejeu refait, selon le d├⌐clencheur :



- ``workflow`` : le canvas, avec les agents, la configuration et le fichier

  conserv├⌐s.

- ``schedule`` et ``chat`` : le message conserv├⌐, envoy├⌐ au m├¬me agent, sous

  l'identit├⌐ du propri├⌐taire, dans une session ADK **neuve** ΓÇö la session

  d'origine peut contenir un ├⌐change ├á moiti├⌐ fait, et pour le chat c'est la

  conversation de l'utilisateur, o├╣ un rejeu n'a pas ├á s'├⌐crire. Cons├⌐quence :

  l'historique de la conversation n'est pas rejou├⌐, seul le message l'est.



Les effets de bord : un agent agit par ses outils (envoyer un mail, ├⌐crire en

base). Un run d'agent consigne donc les outils qu'il a appel├⌐s

(``tools_executed``), et un ├⌐chec n'est rejou├⌐ d'office que si l'on sait

qu'aucun outil n'a ├⌐t├⌐ appel├⌐. Si un outil l'a ├⌐t├⌐, ou si on ne peut pas le

savoir (``NULL``), le rejeu est refus├⌐ (409) : rien ne permet de rejouer un

agent en sautant les appels d├⌐j├á faits, donc rejouer referait l'effet. Seul

``force=true`` passe outre, en connaissance de cause.

"""



from __future__ import annotations



import asyncio

import json

from datetime import datetime, timedelta, timezone

from collections.abc import AsyncIterator

from pathlib import Path



from fastapi import HTTPException

from nanoid import generate as nanoid_generate

from sqlalchemy.exc import IntegrityError



from apowerb.agent_store.run_store import RunStore

from apowerb.configs.paths import scope_upload_dir

from apowerb.configs.settings import get_settings

from apowerb.configs.th2logger import setup_logging



logger = setup_logging(__name__)



# DDL au boot, comme les autres stores : importer ce module ne touche pas la base.

run_store = RunStore()



STATUS_RUNNING = "running"

STATUS_SUCCESS = "success"

STATUS_ERROR = "error"

STATUS_CANCELLED = "cancelled"

# Arr├¬t├⌐ sur une d├⌐cision humaine : ni fini, ni en vol, ni orphelin.

STATUS_AWAITING = "awaiting"



# Statuts depuis lesquels un rejeu va de soi. Un run r├⌐ussi a d├⌐j├á produit ses

# effets de bord et un run en vol n'a pas encore rendu son verdict : les deux

# demandent un geste explicite (``force``) ou un refus.

_REPLAYABLE = (STATUS_ERROR, STATUS_CANCELLED)



# D├⌐clencheurs dont le run est un agent ADK, qui agit par ses outils : ceux-l├á

# ne sont rejou├⌐s sans ``force`` que si leurs outils sont connus et vides.

AGENT_TRIGGERS = ("schedule", "chat")



# Un run tu├⌐ en vol (process arr├¬t├⌐, pod red├⌐marr├⌐) ne passe jamais par le

# ``finally`` de ``track_agent_stream`` : il reste ``running`` sans ``finished_at``.

# Pass├⌐ ce d├⌐lai, on le r├¿gle pour qu'il refl├¿te la r├⌐alit├⌐ et redevienne

# rejouable. G├⌐n├⌐reux pour ne jamais clore un vrai run long (m├¬me borne que la

# r├⌐conciliation c├┤t├⌐ d├⌐clencheur schedule).

RUN_STALE_AFTER = timedelta(hours=6)



# ┬½ Reprendre ici ┬╗ : l'instantan├⌐ d'un run en ├⌐chec est gard├⌐ ce temps apr├¿s

# sa fin, puis purg├⌐ ├á la lecture. Une semaine laisse corriger le n┼ôud fautif

# apr├¿s un week-end sans garder ind├⌐finiment des sorties (jusqu'├á 8 Mio).

RETRY_STATE_TTL = timedelta(days=7)





def _now() -> str:

    """Horodatage ├á la microseconde pr├¿s.



    Les autres tables s'arr├¬tent ├á la seconde, ce qui suffit ├á afficher une

    date. Ici l'horodatage sert aussi ├á **ordonner** : deux runs lanc├⌐s dans

    la m├¬me seconde ΓÇö un rejeu juste apr├¿s son original, par exemple ΓÇö

    ressortiraient dans un ordre ind├⌐termin├⌐. Le format reste triable

    lexicographiquement.

    """

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")





def _run_input_dir(run_id: str) -> Path:

    """O├╣ l'entr├⌐e d'un run est conserv├⌐e sur disque.



    Passe par ``scope_upload_dir`` plut├┤t que par un chemin en dur : c'est ce

    qui rend le dossier configurable comme le reste du runtime.

    """

    return scope_upload_dir(f"run_{run_id}")





def _store_input_file(run_id: str, file_bytes: bytes, file_name: str) -> str:

    """├ëcrit le fichier d'entr├⌐e et renvoie son chemin.



    Sans cette copie, rejouer un run dont le fichier a disparu de la machine

    de l'utilisateur est impossible ΓÇö c'est la lecon du chemin Outlook, qui

    garde ses pi├¿ces jointes pour pouvoir rejouer un mail supprim├⌐ depuis.

    """

    directory = _run_input_dir(run_id)

    directory.mkdir(parents=True, exist_ok=True)

    # ``Path(...).name`` : un nom de fichier venu du client ne doit pas pouvoir

    # remonter l'arborescence.

    target = directory / Path(file_name).name

    target.write_bytes(file_bytes)

    return str(target)





def start_run(

    trigger: str,

    owner_id: str,

    agent_ids: list | None = None,

    config: dict | None = None,

    file_bytes: bytes | None = None,

    file_name: str | None = None,

    run_id: str | None = None,

    organization_id: str | None = None,

    replay_of: str | None = None,

) -> str:

    """Consigne un run qui d├⌐marre et renvoie son identifiant."""

    run_id = run_id or nanoid_generate(size=21)



    input_file_path = None

    if file_bytes is not None and file_name:

        try:

            input_file_path = _store_input_file(run_id, file_bytes, file_name)

        except OSError as exc:

            # Un run qui ne peut pas conserver son entr├⌐e reste un run : on

            # perd le rejeu, pas l'ex├⌐cution. Mais on le dit.

            logger.warning(

                "[RUNS] run_id=%s : entr├⌐e non conserv├⌐e (%s) ΓÇö rejeu indisponible",

                run_id,

                exc,

            )



    # Audit ┬½ quelle d├⌐finition d'agent a produit ce run ┬╗ (demande Dipankar) :

    # on ├⌐pingle l'empreinte des agents dans config, comme un run de workflow y

    # ├⌐pingle d├⌐j├á sa version. Dans config (JSON), pas en colonne : create_all

    # n'ajoute pas de colonne ├á une table existante (jamais en prod). Best-effort

    # et jamais bloquant ; on ├⌐crase toujours la cl├⌐ pour qu'un rejeu n'h├⌐rite

    # pas des versions du run d'origine.

    cfg = dict(config or {})

    cfg.pop("_agent_versions", None)

    try:

        from apowerb.core.agent_runtime_sync import agent_version_records



        versions = agent_version_records(agent_ids or [])

    except Exception:  # l'audit ne doit jamais emp├¬cher un run de partir

        versions = {}

    if versions:

        cfg["_agent_versions"] = versions



    values = dict(

        trigger=trigger,

        owner_id=owner_id,

        organization_id=organization_id,

        agent_ids=json.dumps(agent_ids or []),

        config=json.dumps(cfg),

        input_file_name=file_name,

        input_file_path=input_file_path,

        status=STATUS_RUNNING,

        attempts=1,

        created_at=_now(),

        replay_of=replay_of,

        workflow_id=str(cfg["workflow_id"]) if cfg.get("workflow_id") else None,

    )

    try:

        with run_store.engine.begin() as conn:

            conn.execute(run_store.run_table.insert().values(run_id=run_id, **values))

    except IntegrityError:

        # L'identifiant vient du client : rien ne garantit qu'il soit neuf, et

        # un run refus├⌐ pour cause de doublon serait une panne visible l├á o├╣

        # un identifiant de secours suffit.

        fresh_id = nanoid_generate(size=21)

        logger.warning(

            "[RUNS] run_id=%s deja pris ΓÇö le run est consigne sous %s",

            run_id,

            fresh_id,

        )

        with run_store.engine.begin() as conn:

            conn.execute(run_store.run_table.insert().values(run_id=fresh_id, **values))

        run_id = fresh_id

    return run_id





def start_run_safely(**kwargs) -> str | None:

    """``start_run``, sans jamais emp├¬cher le run de partir.



    M├¬me politique que ``/workflows/run-sse`` : une base indisponible d├⌐grade

    le suivi, pas l'ex├⌐cution. Le run part sans trace ΓÇö donc sans rejeu ΓÇö et

    on le dit au niveau qui r├⌐veille quelqu'un.

    """

    try:

        return start_run(**kwargs)

    except Exception:  # la trace ne doit pas arr├¬ter le run

        logger.exception(

            "[RUNS] run %s non consigne ΓÇö il s'execute sans trace, donc sans rejeu",

            kwargs.get("trigger"),

        )

        return None





def settle_run(

    run_id: str | None,

    status: str,

    error_message: str | None = None,

    tools_executed: list[str] | None = None,

) -> None:

    """├ëcrit l'issue d'un run et ses outils, sans jamais masquer cette issue."""

    if run_id is None:

        return

    try:

        finish_run(run_id, status=status, error_message=error_message)

        record_tools_executed(run_id, tools_executed)

    except Exception:  # la trace ne doit pas masquer l'issue

        logger.exception("[RUNS] issue du run_id=%s non consignee", run_id)

        return

    _learn_case(run_id)





def _learn_case(run_id: str) -> None:

    """Range dans la banque de cas ce que ce run apprend (agent volontaire seulement)."""

    from apowerb.memory.case_bank import (

        default_case_bank,

        record_run_case,

        resolve_agent_from_store,

    )



    try:

        with run_store.engine.begin() as conn:

            row = conn.execute(

                run_store.run_table.select().where(run_store.run_table.c.run_id == run_id)

            ).fetchone()

        if row is None:

            return

        record_run_case(

            _row_to_dict(row), bank=default_case_bank(), resolve_agent=resolve_agent_from_store

        )

    except Exception:  # un cas perdu ne doit pas co├╗ter l'issue du run

        logger.warning("[RUNS] cas du run_id=%s non range", run_id, exc_info=True)





def failure_cause(exc: BaseException) -> str:

    """La cause consign├⌐e d'un ├⌐chec.



    Un routeur traduit l'exception d'origine en ``HTTPException`` au message

    g├⌐n├⌐rique, pour ne rien divulguer au client ; la trace, elle, est lue par

    le propri├⌐taire du run et doit dire ce qui s'est pass├⌐.

    """

    origin = (

        exc.__context__ if isinstance(exc, HTTPException) and exc.__context__ else exc

    )

    return f"{type(origin).__name__}: {origin}"





def finish_run(run_id: str, status: str, error_message: str | None = None) -> None:
    """Writes run outcome.

    No owner filter: the caller is the code that started the run, not a user request.
    """
    t = run_store.run_table
    with run_store.engine.begin() as conn:
        if status == STATUS_CANCELLED:
            _give_back_retry(conn, run_id)
        result = conn.execute(
            t.update()
            # A recorded pause (``pause_run``) is never a finish: only resume
            # or abandon moves it out of ``awaiting``.
            .where(t.c.run_id == run_id, t.c.status != STATUS_AWAITING)
            .values(
                status=status,
                error_message=error_message,
                error_info=None,
                finished_at=_now(),
                paused_state=None,
                assignee=None,
                decision=None,
                # Only an error is resumable: the snapshot written by
                # ``save_failure`` (or inherited by a resume) survives only for it.
                **(
                    {}
                    if status == STATUS_ERROR
                    else {"failure_state": None, "failure_node": None}
                ),
            )
        )
        rowcount = getattr(result, "rowcount", 0)
        try:
            changed = int(rowcount) > 0
        except Exception:
            changed = False
        trigger = None
        if changed > 0:
            row = conn.execute(
                t.select().where(t.c.run_id == run_id)
            ).fetchone()
            trigger = row._mapping.get("trigger") if row is not None else None
    if changed > 0:
        try:
            from apowerb.helpers.metrics import record_agent_run

            record_agent_run(str(trigger or "unknown"), status)
        except Exception:
            logger.warning("[RUNS] agent run metric not recorded (run_id=%s)", run_id, exc_info=True)

def safe_error_params(params: object) -> dict | None:

    """Les param├¿tres d'une erreur, ceux qui portent des donn├⌐es du run masqu├⌐s."""

    if not isinstance(params, dict):

        return None

    return {

        k: v if k in _STRUCTURAL_PARAMS else MASKED_PARAM for k, v in params.items()

    }





def record_failure(run_id: str, error: dict | None) -> None:

    """Ajoute ├á un run ├⌐chou├⌐ son ├⌐chec structur├⌐.



    ``error`` : ce que :meth:`RunTrace.failure` lit dans l'├⌐v├⌐nement ``error``

    du moteur. ``error_info`` n'en garde, en clair, que ``code``, ``ref``, le

    n┼ôud en ├⌐chec (``failed_node``) et les param├¿tres structurels

    (:func:`safe_error_params`). ``failure_node`` n'est pas ├⌐crit ici : il dit

    qu'un instantan├⌐ de reprise a ├⌐t├⌐ enregistr├⌐, et seul :func:`save_failure`

    le sait. ├ëcrit apr├¿s :func:`finish_run`, qui remet ``error_info`` ├á z├⌐ro.

    """

    if not error:

        return

    info = {k: error[k] for k in ("code", "ref", "failed_node") if error.get(k) is not None}

    params = safe_error_params(error.get("params"))

    if params:

        info["params"] = params

    if not info:

        return

    t = run_store.run_table

    with run_store.engine.begin() as conn:

        conn.execute(

            t.update()

            .where(t.c.run_id == run_id, t.c.status == STATUS_ERROR)

            .values(error_info=json.dumps(info, ensure_ascii=False, default=str))

        )





def record_tools_executed(run_id: str, tools: list[str] | None) -> None:

    """Consigne les outils qu'un run a appel├⌐s. ``None`` laisse ┬½ inconnu ┬╗."""

    if tools is None:

        return

    with run_store.engine.begin() as conn:

        conn.execute(

            run_store.run_table.update()

            .where(run_store.run_table.c.run_id == run_id)

            .values(tools_executed=json.dumps(tools))

        )





def executed_tools(events) -> list[str]:

    """Les outils appel├⌐s dans une liste d'├⌐v├⌐nements ADK, dans l'ordre.



    C'est l'appel (``functionCall``) qui compte, pas la r├⌐ponse : un outil

    qui plante ├á mi-course a pu agir sans jamais r├⌐pondre.

    """

    names: list[str] = []

    for event in events if isinstance(events, list) else []:

        content = event.get("content") if isinstance(event, dict) else None

        for part in (content or {}).get("parts") or []:

            call = part.get("functionCall") or part.get("function_call")

            if isinstance(call, dict) and call.get("name"):

                names.append(call["name"])

    return names





async def executed_tools_in_session(

    agent_name: str, user_id: str, session_id: str, token: str | None

) -> list[str] | None:

    """Les outils appel├⌐s dans une session ADK, ou ``None`` si illisible.



    Sert apr├¿s un ├⌐chec : l'appel ``/run`` a lev├⌐, sa r├⌐ponse est perdue,

    mais la session a gard├⌐ ce qui s'est pass├⌐ avant. Seul compte ce qui suit

    le dernier message de l'utilisateur : une conversation porte les outils

    de ses tours pr├⌐c├⌐dents, qui ne sont pas des effets de celui-ci.

    """

    from apowerb.core import adk_runner



    try:

        session = await adk_runner.get_adk_session(

            agent_name=agent_name, user_id=user_id, session_id=session_id, token=token

        )

    except Exception as exc:  # noqa: BLE001 - inconnu, pas ┬½ aucun ┬╗

        logger.warning(

            "[RUNS] session %s illisible (%s) ΓÇö outils appel├⌐s inconnus",

            session_id,

            exc.__class__.__name__,

        )

        return None

    events = (session or {}).get("events") or []

    last_user_turn = max(

        (

            i

            for i, e in enumerate(events)

            if isinstance(e, dict) and e.get("author") == "user"

        ),

        default=-1,

    )

    return executed_tools(events[last_user_turn + 1 :])





async def track_agent_stream(

    run_id: str | None, stream: AsyncIterator[str]

) -> AsyncIterator[str]:

    """Relaie un flux SSE d'agent tel quel et consigne son issue.



    Le relais transmet des octets bruts : un ├⌐v├⌐nement peut ├¬tre coup├⌐

    n'importe o├╣, d'o├╣ le tampon d├⌐coup├⌐ sur ``\n\n``. Le flux se termine

    normalement m├¬me quand l'agent a ├⌐chou├⌐ ΓÇö sur une enveloppe

    ``{"error": ...}`` ΓÇö et c'est elle qui fait l'├⌐chec. Un client qui ferme

    le flux annule le run.

    """

    status, error, tools, buffer = STATUS_SUCCESS, None, [], ""

    try:

        async for chunk in stream:

            yield chunk

            buffer += chunk.decode() if isinstance(chunk, bytes) else chunk

            *blocks, buffer = buffer.split("\n\n")

            for block in blocks:

                event = _sse_event(block)

                if event is None:

                    continue

                if event.get("error"):

                    status, error = STATUS_ERROR, str(event["error"])

                elif not event.get("partial"):

                    # Un ├⌐v├⌐nement partiel est r├⌐p├⌐t├⌐ en entier ensuite.

                    tools.extend(executed_tools([event]))

    except (GeneratorExit, asyncio.CancelledError):

        status = STATUS_CANCELLED

        raise

    except Exception as exc:

        status, error = STATUS_ERROR, failure_cause(exc)

        raise

    finally:

        settle_run(run_id, status, error, tools)





def _sse_event(block: str) -> dict | None:

    data = "".join(

        line[len("data:") :].strip()

        for line in block.splitlines()

        if line.startswith("data:")

    )

    try:

        event = json.loads(data) if data else None

    except ValueError:

        return None

    return event if isinstance(event, dict) else None





def _give_back_retry(conn, run_id: str) -> None:

    """Rend ├á l'original l'instantan├⌐ d'une reprise qui n'a pas abouti.



    La reprise a consomm├⌐ l'├⌐chec de l'original (``prepare_retry``) et en

    porte la copie. Arr├¬t├⌐e (Stop, coupure) avant une vraie fin, elle ne doit

    pas emporter la seule possibilit├⌐ de reprendre : l'original redevient

    reprenable. Seulement s'il est toujours en ├⌐chec et sans instantan├⌐

    (idempotent). Une reprise qui r├⌐ussit ou ├⌐choue ├á son tour ne rend rien :

    l'├⌐chec est alors le sien.

    """

    t = run_store.run_table

    row = conn.execute(

        t.select()

        .with_only_columns(t.c.replay_of, t.c.config, t.c.failure_state, t.c.failure_node)

        .where(t.c.run_id == run_id)

    ).fetchone()

    if row is None or not row.replay_of or not row.failure_state:

        return

    if "retry_from" not in json.loads(row.config or "{}"):

        return

    conn.execute(

        t.update()

        .where(

            t.c.run_id == row.replay_of,

            t.c.status == STATUS_ERROR,

            t.c.failure_state.is_(None),

        )

        .values(failure_state=row.failure_state, failure_node=row.failure_node)

    )





def _reconcile_if_orphaned(conn, row):

    """R├¿gle un run rest├⌐ ``running`` faute d'avoir pu consigner son issue.



    ``settle_run`` vit dans un ``finally`` : un arr├¬t brutal ne l'ex├⌐cute

    jamais, et le run reste ``running`` ├á vie. Pass├⌐ ``RUN_STALE_AFTER``, on

    l'├⌐crit ``error`` (dans ``_REPLAYABLE``, et ``cancelled`` mentirait sur la

    cause) avec un ``finished_at`` et un message explicite. Le ``WHERE status``

    rend l'├⌐criture idempotente et s├╗re entre r├⌐plicas ; la ligne est relue

    pour refl├⌐ter l'├⌐criture. Sans ``created_at`` lisible, on ne touche rien

    (repli vers l'inaction). Op├¿re dans la transaction de lecture de l'appelant.

    """

    if row is None:

        return row

    data = row._asdict()

    if data.get("status") != STATUS_RUNNING:

        return row

    # Un run repris apr├¿s une d├⌐cision a pu attendre des jours : son ├óge

    # compte depuis la reprise.

    created = data.get("resumed_at") or data.get("created_at")

    if not created:

        return row

    try:

        age = datetime.now() - datetime.fromisoformat(created)

    except ValueError:

        return row

    if age < RUN_STALE_AFTER:

        return row

    if data.get("paused_state"):

        # Repris puis arr├¬t├⌐ avant que la r├⌐ponse soit prise (l'instantan├⌐

        # n'est effac├⌐ qu'├á ce moment, voir ``mark_decided``) : rien n'a ├⌐t├⌐

        # fait apr├¿s la pause, le run attend toujours sa d├⌐cision.

        conn.execute(

            run_store.run_table.update()

            .where(

                run_store.run_table.c.run_id == data["run_id"],

                run_store.run_table.c.status == STATUS_RUNNING,

            )

            .values(status=STATUS_AWAITING, resumed_at=None)

        )

        return conn.execute(

            run_store.run_table.select().where(

                run_store.run_table.c.run_id == data["run_id"]

            )

        ).fetchone()

    hours = int(RUN_STALE_AFTER.total_seconds() // 3600)

    message = (

        "Run settled by reconciliation: no completion was recorded within "

        f"{hours}h; its actual outcome is unknown."

    )

    # Une reprise coup├⌐e net : on ignore jusqu'o├╣ elle est all├⌐e, sa copie de

    # l'instantan├⌐ ne dit plus la v├⌐rit├⌐. L'├⌐chec revient ├á l'original.

    retry = "retry_from" in json.loads(data.get("config") or "{}")

    if retry:

        _give_back_retry(conn, data["run_id"])

    conn.execute(

        run_store.run_table.update()

        .where(

            run_store.run_table.c.run_id == data["run_id"],

            run_store.run_table.c.status == STATUS_RUNNING,

        )

        .values(

            status=STATUS_ERROR,

            error_message=message,

            finished_at=_now(),

            **({"failure_state": None, "failure_node": None} if retry else {}),

        )

    )

    return conn.execute(

        run_store.run_table.select().where(

            run_store.run_table.c.run_id == data["run_id"]

        )

    ).fetchone()





# Le d├⌐clencheur consign├⌐ est soit un nom (``workflow``, ``schedule``ΓÇª), soit

# le JSON ``{"kind", "detail"}`` d'un trigger de workflow : l'interface re├ºoit

# un nom stable, sans rien avoir ├á analyser.

_TRIGGER_ALIASES = {

    "workflow": "manual",

    "workflow_simulated_email": "simulated_email",

}





def _trigger_kind(trigger: str | None) -> tuple[str | None, dict | None]:

    if trigger and trigger.startswith("{"):

        try:

            parsed = json.loads(trigger)

        except json.JSONDecodeError:

            parsed = None

        if isinstance(parsed, dict) and parsed.get("kind"):

            detail = parsed.get("detail")

            return str(parsed["kind"]), detail if isinstance(detail, dict) else None

    return _TRIGGER_ALIASES.get(trigger, trigger), None





def _duration_ms(created_at: str | None, finished_at: str | None) -> int | None:

    """Dur├⌐e d'un run fini. Pour un run repris apr├¿s une d├⌐cision, l'attente compte."""

    if not created_at or not finished_at:

        return None

    try:

        delta = datetime.fromisoformat(finished_at) - datetime.fromisoformat(created_at)

    except ValueError:

        return None

    return max(0, round(delta.total_seconds() * 1000))





def _row_to_dict(row) -> dict:

    run = row._asdict()

    # L'instantan├⌐ d'une pause peut peser plusieurs Mio et ne regarde que la

    # reprise : on n'expose que la question en attente.

    run.pop("paused_state", None)

    # M├¬me chose pour l'├⌐chec : on dit seulement o├╣, et si l'on peut reprendre.

    run["retry_available"] = bool(run.pop("failure_state", None)) and (

        run.get("status") == STATUS_ERROR

    )

    run.pop("assignee", None)

    run.pop("resumed_at", None)

    decision = run.pop("decision", None)

    if run.get("status") == STATUS_AWAITING and decision:

        run["decision"] = json.loads(decision)

    run["agent_ids"] = json.loads(run.get("agent_ids") or "[]")

    error_info = run.pop("error_info", None)

    try:

        run["error"] = json.loads(error_info) if error_info else None

    except json.JSONDecodeError:

        run["error"] = None

    run["trigger_kind"], run["trigger_detail"] = _trigger_kind(run.get("trigger"))

    run["duration_ms"] = _duration_ms(run.get("created_at"), run.get("finished_at"))

    # Stock├⌐es en heure locale du serveur, sans fuseau : le navigateur les

    # lirait dans le sien. Il re├ºoit l'instant en UTC.

    for field in ("created_at", "finished_at"):

        run[field] = _utc_iso(run.get(field))

    tools = run.get("tools_executed")

    run["tools_executed"] = json.loads(tools) if tools else None

    try:

        run["config"] = json.loads(run.get("config") or "{}")

    except json.JSONDecodeError:

        run["config"] = {}

    # Le chemin disque ne regarde pas l'appelant : il dit o├╣ vivent les donn├⌐es

    # sur le serveur. On expose seulement s'il reste rejouable.

    has_file = bool(run.pop("input_file_path", None))

    if run.get("trigger") in AGENT_TRIGGERS:

        # Un run d'agent garde son entr├⌐e dans ``config``, jamais sur disque :

        # c'est ce que relit le rejeu (_agent_replay_runner).

        config = run["config"]

        run["input_available"] = bool(

            config.get("agent_name") and config.get("new_message")

        )

    elif (

        not run["agent_ids"]

        and "workflow_id" in run["config"]

        and "version" in run["config"]

    ):

        # Un run de workflow persist├⌐ se rejoue depuis le graphe de sa version

        # (m├¬me crit├¿re que routers.workflows._is_graph_run).

        run["input_available"] = True

    else:

        run["input_available"] = has_file

    return run





def get_run(run_id: str, owner_id: str) -> dict | None:

    """Un run donn├⌐, ├á condition qu'il appartienne ├á ce propri├⌐taire."""

    with run_store.engine.begin() as conn:

        _expire_due(conn)

        _purge_failure_states(conn)

        row = conn.execute(

            run_store.run_table.select().where(

                run_store.run_table.c.run_id == run_id,

                run_store.run_table.c.owner_id == owner_id,

            )

        ).fetchone()

        row = _reconcile_if_orphaned(conn, row)

    return _row_to_dict(row) if row else None





RUN_STATUSES = (

    STATUS_RUNNING,

    STATUS_SUCCESS,

    STATUS_ERROR,

    STATUS_CANCELLED,

    STATUS_AWAITING,

)





def list_runs(

    owner_id: str,

    limit: int = 50,

    *,

    offset: int = 0,

    workflow_id: str | None = None,

    statuses: list[str] | None = None,

) -> list[dict]:

    """Les runs d'un propri├⌐taire, du plus r├⌐cent au plus ancien.



    ``workflow_id`` et ``statuses`` restreignent la liste (l'historique d'un

    workflow, ses seuls ├⌐checs) ; ``offset`` la pagine. Un statut inconnu

    l├¿ve ``ValueError`` plut├┤t que de rendre une liste vide trompeuse.



    Limite : le filtre de statut porte sur ce qui est ├⌐crit. Un run tu├⌐ en vol

    reste ``running`` jusqu'├á ce qu'une lecture le r├⌐concilie

    (``_reconcile_if_orphaned``) ΓÇö il n'appara├«t parmi les ├⌐checs qu'apr├¿s.

    """

    unknown = [s for s in statuses or [] if s not in RUN_STATUSES]

    if unknown:

        raise ValueError(f"unknown run status: {', '.join(unknown)}")

    t = run_store.run_table

    conds = [t.c.owner_id == owner_id]

    if workflow_id is not None:

        conds.append(t.c.workflow_id == workflow_id)

    if statuses:

        conds.append(t.c.status.in_(statuses))

    with run_store.engine.begin() as conn:

        _expire_due(conn)

        _purge_failure_states(conn)

        rows = conn.execute(

            t.select()

            .where(*conds)

            .order_by(t.c.created_at.desc(), t.c.run_id.desc())

            .limit(limit)

            .offset(offset)

        ).fetchall()

        rows = [_reconcile_if_orphaned(conn, row) for row in rows]

    return [_row_to_dict(row) for row in rows]





# --- Le d├⌐roul├⌐ d'un run, pour le rouvrir plus tard ---------------------------

#

# Le panneau Test rejoue un run ├á partir de ses ├⌐v├⌐nements SSE ; l'historique

# rouvre un run pass├⌐ de la m├¬me fa├ºon. Les ├⌐v├⌐nements sont ceux que le

# propri├⌐taire a d├⌐j├á vus en direct (entr├⌐es, sorties, appels d'outils) : rien

# de plus n'est expos├⌐, mais ils sont plafonn├⌐s pour qu'un run bavard ne p├¿se

# pas des m├⌐gaoctets en base.



# Au-del├á, un champ volumineux (sortie, entr├⌐e, appels d'outils) est remplac├⌐

# par un aper├ºu dans la trace ΓÇö jamais dans le run lui-m├¬me.

TRACE_FIELD_MAX_CHARS = 8_000

# Budget de la trace enti├¿re. Pass├⌐ ce cap, seuls les ├⌐v├⌐nements qui disent

# l'issue (terminaux, erreurs de n┼ôud) sont encore retenus, sans leurs champs

# volumineux.

TRACE_MAX_BYTES = 512 * 1024

_TRACE_BULKY_FIELDS = ("output", "input", "tool_calls")

_TRACE_ENDINGS = ("node_error", "error", "done", "cancelled", "awaiting_input")





def _parse_sse(chunk) -> dict | None:

    text = chunk.decode() if isinstance(chunk, bytes) else chunk

    if not isinstance(text, str) or not text.startswith("data: "):

        return None

    try:

        payload = json.loads(text[len("data: ") :])

    except ValueError:

        return None

    return payload if isinstance(payload, dict) and payload.get("event") else None





def _clip(value) -> tuple[object, bool]:

    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)

    if len(text) <= TRACE_FIELD_MAX_CHARS:

        return value, False

    return text[:TRACE_FIELD_MAX_CHARS] + "ΓÇª", True





class RunTrace:

    """Les ├⌐v├⌐nements d'un run, plafonn├⌐s, et le n┼ôud qui l'a fait ├⌐chouer."""



    def __init__(self) -> None:

        self.events: list[dict] = []

        self.truncated = False

        self._size = 0



    def add(self, chunk) -> None:

        event = _parse_sse(chunk)

        if event is None:

            return

        event = dict(event)

        for field in _TRACE_BULKY_FIELDS:

            if field in event:

                event[field], cut = _clip(event[field])

                if cut:

                    event[f"{field}_truncated"] = True

                    self.truncated = True

        size = len(json.dumps(event, ensure_ascii=False, default=str))

        if self._size + size > TRACE_MAX_BYTES:

            self.truncated = True

            if event["event"] not in _TRACE_ENDINGS:

                return

            event = {k: v for k, v in event.items() if k not in _TRACE_BULKY_FIELDS}

            size = len(json.dumps(event, ensure_ascii=False, default=str))

        self.events.append(event)

        self._size += size



    def failure(self) -> dict | None:

        """L'├⌐chec du run tel que le moteur le dit : ``code``, ``params``,

        ``ref`` et ``failed_node``, le n┼ôud en ├⌐chec calcul├⌐ par ``run_graph``

        (┬½ Reprendre ici ┬╗). Rien n'est recalcul├⌐ depuis les ``node_error``.

        """

        terminal = next(

            (e for e in reversed(self.events) if e["event"] == "error"), None

        )

        if terminal is None:

            return None

        return {

            k: terminal[k]

            for k in ("code", "params", "ref", "failed_node")

            if terminal.get(k) is not None

        }





def save_trace(run_id: str, trace: RunTrace) -> None:

    """Remplace la trace d'un run (une reprise r├⌐├⌐met tout le d├⌐roul├⌐).



    Elle porte les entr├⌐es, sorties et appels d'outils du run : chiffr├⌐e

    comme l'instantan├⌐ d'une pause (``_seal``). Sans ``ENCRYPT_KEY`` le

    chiffrement l├¿ve et rien n'est ├⌐crit : jamais de repli en clair.

    """

    from apowerb.helpers.encryptor import encrypt_value



    t = run_store.trace_table

    values = dict(

        events=encrypt_value(json.dumps(trace.events, ensure_ascii=False, default=str)),

        truncated=1 if trace.truncated else 0,

        updated_at=_now(),

    )

    with run_store.engine.begin() as conn:

        updated = conn.execute(t.update().where(t.c.run_id == run_id).values(**values))

        if not updated.rowcount:

            conn.execute(t.insert().values(run_id=run_id, **values))





def _open_trace(raw: str | None) -> list | None:

    """Les ├⌐v├⌐nements d'une trace stock├⌐e ; ``None`` si elle n'est plus lisible."""

    from cryptography.fernet import InvalidToken



    from apowerb.helpers.encryptor import decrypt_value



    if not raw:

        return []

    try:

        # Jamais en clair : une trace qui n'est pas un jeton est illisible.

        return json.loads(decrypt_value(raw))

    except (InvalidToken, RuntimeError, ValueError) as exc:

        logger.warning("[RUNS] d├⌐roul├⌐ illisible (%s)", type(exc).__name__)

        return None





def get_trace(run_id: str, owner_id: str) -> dict | None:

    """La trace d'un run, ├á son seul propri├⌐taire. ``None`` : run inconnu ou d'autrui.



    Une trace absente (run d'avant la trace, purg├⌐e) ou illisible (cl├⌐

    chang├⌐e) est dite indisponible.

    """

    runs, traces = run_store.run_table, run_store.trace_table

    with run_store.engine.begin() as conn:

        owned = conn.execute(

            runs.select()

            .with_only_columns(runs.c.run_id)

            .where(runs.c.run_id == run_id, runs.c.owner_id == owner_id)

        ).fetchone()

        if owned is None:

            return None

        row = conn.execute(

            traces.select().where(traces.c.run_id == run_id)

        ).fetchone()

    events = _open_trace(row.events) if row is not None else None

    if events is None:

        return {"events": [], "truncated": False, "available": False}

    return {"events": events, "truncated": bool(row.truncated), "available": True}





def forget_workflow_traces(workflow_id: str, owner_id: str) -> int:

    """Oublie les traces des runs d'un workflow supprim├⌐. Rend leur nombre.



    Les runs eux-m├¬mes restent (statut, erreur, rejeu refus├⌐ faute de

    graphe) ; leurs sorties n'ont plus de raison d'├¬tre gard├⌐es.

    """

    runs, traces = run_store.run_table, run_store.trace_table

    owned = (

        runs.select()

        .with_only_columns(runs.c.run_id)

        .where(runs.c.workflow_id == workflow_id, runs.c.owner_id == owner_id)

    )

    with run_store.engine.begin() as conn:

        result = conn.execute(traces.delete().where(traces.c.run_id.in_(owned)))

    return result.rowcount or 0





TRACE_RETENTION_DEFAULT_DAYS = 30





def trace_retention_days() -> int:

    """Dur├⌐e de vie d'une trace, de ``RUN_TRACE_RETENTION_DAYS`` (30 jours par d├⌐faut)."""

    raw = get_settings().run_trace_retention_days

    if raw is None:

        return TRACE_RETENTION_DEFAULT_DAYS

    try:

        days = int(raw)

    except ValueError:

        days = 0

    if days < 1:

        logger.warning(

            "[RUNS] RUN_TRACE_RETENTION_DAYS=%r invalide, %d jours retenus",

            raw,

            TRACE_RETENTION_DEFAULT_DAYS,

        )

        return TRACE_RETENTION_DEFAULT_DAYS

    return days





def purge_old_traces(days: int | None = None) -> int:

    """Supprime les traces plus vieilles que la r├⌐tention. Rend leur nombre.



    Un run en attente d'une d├⌐cision garde la sienne : sa reprise la

    remplacera, et son ├⌐ch├⌐ance borne d├⌐j├á son ├óge.

    """

    days = days or trace_retention_days()

    # ``updated_at`` suit le format de ``_now`` : la comparaison de cha├«nes

    # vaut comparaison de dates.

    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S.%f")

    runs, traces = run_store.run_table, run_store.trace_table

    waiting = (

        runs.select()

        .with_only_columns(runs.c.run_id)

        .where(runs.c.status == STATUS_AWAITING)

    )

    with run_store.engine.begin() as conn:

        result = conn.execute(

            traces.delete().where(

                traces.c.updated_at < cutoff, traces.c.run_id.not_in(waiting)

            )

        )

    deleted = result.rowcount or 0

    if deleted:

        logger.info("[RUNS] %d d├⌐roul├⌐(s) de plus de %d jours purg├⌐(s)", deleted, days)

    return deleted





def _refuse_if_side_effects(tools_executed: str | None) -> None:

    """409 si l'├⌐chec a pu laisser un effet de bord qu'un rejeu referait."""

    if tools_executed is None:

        raise HTTPException(

            status_code=409,

            detail=(

                "It is unknown whether this run called any tool before failing, "

                "so a replay could repeat a side effect. Pass force=true to "

                "run it again anyway."

            ),

        )

    tools = json.loads(tools_executed or "[]")

    if tools:

        raise HTTPException(

            status_code=409,

            detail=(

                f"This run already called {', '.join(tools)} before failing: "

                "a replay would call them again. Pass force=true to run it "

                "again anyway."

            ),

        )





def prepare_replay(run_id: str, owner_id: str, force: bool = False) -> dict:

    """Ouvre un nouveau run ├á partir de l'entr├⌐e conserv├⌐e par un run pass├⌐.



    Renvoie de quoi relancer : ``run_id`` (le neuf), ``agent_ids``, ``config``,

    ``file_bytes`` et ``file_name``. Le run d'origine n'est pas modifi├⌐.

    """

    with run_store.engine.begin() as conn:

        _expire_due(conn)

        row = conn.execute(

            run_store.run_table.select().where(

                run_store.run_table.c.run_id == run_id,

                run_store.run_table.c.owner_id == owner_id,

            )

        ).fetchone()

        row = _reconcile_if_orphaned(conn, row)



    if row is None:

        raise HTTPException(

            status_code=404,

            detail="Run not found, or you do not have permission to replay it.",

        )



    original = row._asdict()

    status = original.get("status")

    if status == STATUS_AWAITING:

        # Rejouer referait tout ce que la reprise rejouera sans l'ex├⌐cuter.

        raise HTTPException(

            status_code=409,

            detail="This run is waiting for a human decision ΓÇö answer or abandon it.",

        )

    if status not in _REPLAYABLE and not force:

        if status == STATUS_RUNNING:

            raise HTTPException(

                status_code=409,

                detail="This run is still in flight ΓÇö wait for it to settle.",

            )

        raise HTTPException(

            status_code=409,

            detail=(

                f"This run ended in '{status}': its side effects already "

                "happened. Pass force=true to run it again anyway."

            ),

        )



    if (

        not force

        and status in _REPLAYABLE

        and original.get("trigger") in AGENT_TRIGGERS

    ):

        _refuse_if_side_effects(original.get("tools_executed"))



    file_bytes = None

    file_name = original.get("input_file_name")

    stored_path = original.get("input_file_path")

    if stored_path:

        try:

            file_bytes = Path(stored_path).read_bytes()

        except OSError as exc:

            # L'entr├⌐e a disparu du disque. On ne rejoue pas ┬½ presque ┬╗ :

            # relancer sans le fichier donnerait un run silencieusement

            # diff├⌐rent de celui qu'on croit reproduire.

            raise HTTPException(

                status_code=410,

                detail=(

                    "The preserved input for this run is no longer on disk "

                    f"({exc.__class__.__name__}) ΓÇö it cannot be replayed."

                ),

            )



    agent_ids = json.loads(original.get("agent_ids") or "[]")

    try:

        config = json.loads(original.get("config") or "{}")

    except json.JSONDecodeError:

        config = {}

    # Un rejeu refait tout, m├¬me celui d'une reprise.

    config.pop("retry_from", None)



    new_run_id = start_run(

        trigger=original.get("trigger") or "workflow",

        owner_id=owner_id,

        agent_ids=agent_ids,

        config=config,

        file_bytes=file_bytes,

        file_name=file_name,

        organization_id=original.get("organization_id"),

        replay_of=run_id,

    )



    logger.info("[RUNS] rejeu de run_id=%s -> nouveau run_id=%s", run_id, new_run_id)



    return {

        "run_id": new_run_id,

        "replay_of": run_id,

        "trigger": original.get("trigger") or "workflow",

        "agent_ids": agent_ids,

        "config": config,

        "file_bytes": file_bytes,

        "file_name": file_name,

    }





# --- D├⌐cision humaine ---------------------------------------------------------

#

# Un run arr├¬t├⌐ sur un n┼ôud ``approval`` garde son ``run_id`` : la pause ├⌐crit

# l'instantan├⌐ et le statut ``awaiting``, la reprise le reprend atomiquement

# (``awaiting`` -> ``running``) puis le run finit comme n'importe quel autre.





EXPIRED_MESSAGE = "D├⌐cision humaine expir├⌐e : personne n'a r├⌐pondu avant l'├⌐ch├⌐ance."

UNREADABLE_MESSAGE = (

    "D├⌐cision humaine illisible : l'instantan├⌐ ne se d├⌐chiffre plus "

    "(ENCRYPT_KEY chang├⌐e depuis la pause ?)."

)

ABANDONED_MESSAGE = "D├⌐cision humaine abandonn├⌐e"

STOPPED_MESSAGE = "D├⌐cision humaine abandonn├⌐e : run arr├¬t├⌐ avant que la r├⌐ponse soit prise."

# ``end_notice`` d'une fin sans r├⌐ponse que ``core.decision_notices`` annonce.

END_NOTICE_PENDING = "pending"

# Runs clos sans r├⌐ponse possible : un retardataire apprend pourquoi (409).

_CLOSED_DECISIONS = {

    EXPIRED_MESSAGE: "decision_expired",

    UNREADABLE_MESSAGE: "decision_state_unreadable",

}





def _instant(stamp: str) -> datetime:

    """Une ├⌐ch├⌐ance stock├⌐e, en instant avec fuseau.



    Les pauses ├⌐crivent de l'ISO UTC. Celles d'avant gardent le format

    ``_now``, en heure locale du serveur : lue avec les r├¿gles de la date

    elle-m├¬me, elle reste juste de part et d'autre d'un changement d'heure.

    """

    if "T" in stamp:

        moment = datetime.fromisoformat(stamp)

        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S.%f").astimezone()





def _iso(stamp: str | None) -> str | None:

    """Une ├⌐ch├⌐ance stock├⌐e en ISO avec fuseau, pour le navigateur."""

    if not stamp:

        return stamp

    return _instant(stamp).isoformat()





def _utc_iso(stamp: str | None) -> str | None:

    """Un horodatage stock├⌐, en ISO UTC ├á la milliseconde pour le navigateur."""

    if not stamp:

        return stamp

    try:

        return _instant(stamp).astimezone(timezone.utc).isoformat(timespec="milliseconds")

    except ValueError:

        return stamp





def _decision_of(state: dict) -> dict:

    return {"node_id": state.get("node_id"), **(state.get("prompt") or {})}





def _seal(state: dict) -> str:

    """L'instantan├⌐ au repos : il porte les sorties du run, chiffr├⌐ (Fernet).



    Sans ``ENCRYPT_KEY`` le chiffrement l├¿ve, la pause ├⌐choue

    (``decision_not_saved``) : jamais de repli en clair.

    """

    from apowerb.helpers.encryptor import encrypt_value



    return encrypt_value(json.dumps(state, ensure_ascii=False, default=str))





def _unseal(raw: str) -> dict:

    from apowerb.helpers.encryptor import decrypt_value



    # Pauses ├⌐crites en clair avant le chiffrement : un JSON, pas un jeton.

    return json.loads(raw if raw.lstrip().startswith("{") else decrypt_value(raw))





def _expire_due(conn, now: datetime | None = None) -> None:

    """Cl├┤t en ``error`` les d├⌐cisions dont l'├⌐ch├⌐ance est pass├⌐e.



    Appliqu├⌐e ├á la lecture (listes, run, reprise, abandon, rejeu), donc

    avant que quiconque s'appuie sur le statut ΓÇö le planificateur compris ;

    ``core.decision_notices`` l'applique aussi ├á chaque passage pour

    annoncer l'expiration. La comparaison se fait en instants, pas en

    cha├«nes : les ├⌐ch├⌐ances anciennes (heure locale) et nouvelles (UTC)

    n'ont pas le m├¬me format. Les d├⌐cisions en attente sont peu nombreuses.

    Le ``WHERE status`` et l'├⌐ch├⌐ance lue rendent l'├⌐criture idempotente

    entre r├⌐plicas.

    """

    t = run_store.run_table

    now = now or datetime.now(timezone.utc)

    pending = conn.execute(

        t.select()

        .with_only_columns(t.c.run_id, t.c.expires_at)

        .where(t.c.status == STATUS_AWAITING, t.c.expires_at.isnot(None))

    ).fetchall()

    for run_id, expires_at in pending:

        try:

            due = _instant(expires_at) <= now

        except ValueError:

            # Une ├⌐ch├⌐ance illisible ne doit pas casser toutes les lectures.

            logger.error("[RUNS] ├⌐ch├⌐ance illisible pour run_id=%s : %r", run_id, expires_at)

            continue

        if not due:

            continue

        conn.execute(

            t.update()

            .where(

                t.c.run_id == run_id,

                t.c.status == STATUS_AWAITING,

                t.c.expires_at == expires_at,

            )

            .values(

                status=STATUS_ERROR,

                error_message=EXPIRED_MESSAGE,

                finished_at=_now(),

                paused_state=None,

                decision=None,

                end_notice=END_NOTICE_PENDING,

                # L'assign├⌐ reste : sa r├⌐ponse tardive s'entend dire

                # ┬½ expir├⌐e ┬╗ (409), pas ┬½ inconnue ┬╗ (404).

            )

        )





def _release_dead_resumptions(conn) -> None:

    """Remet en attente les reprises mortes avant d'avoir pris la d├⌐cision.



    M├¬me r├¿gle que ``_reconcile_if_orphaned`` (instantan├⌐ encore l├á, ├óge

    compt├⌐ depuis la reprise), appliqu├⌐e sans que le propri├⌐taire ouvre le

    run : la liste de l'assign├⌐, la reprise et l'abandon en d├⌐pendent.

    """

    t = run_store.run_table

    stale = (datetime.now() - RUN_STALE_AFTER).strftime("%Y-%m-%d %H:%M:%S.%f")

    conn.execute(

        t.update()

        .where(

            t.c.status == STATUS_RUNNING,

            t.c.paused_state.isnot(None),

            t.c.resumed_at.isnot(None),

            t.c.resumed_at <= stale,

        )

        .values(status=STATUS_AWAITING, resumed_at=None)

    )





def remind_moment(paused: datetime, expires: datetime) -> datetime:

    """Quand rappeler la d├⌐cision : 24 h avant l'├⌐ch├⌐ance, ├á mi-d├⌐lai si

    le d├⌐lai ne laisse pas 48 h."""

    delay = expires - paused

    return expires - min(timedelta(hours=24), delay / 2)





def pause_run(run_id: str, snapshot: dict, now: datetime | None = None) -> None:

    """Consigne un run arr├¬t├⌐ sur une d├⌐cision humaine, avec son instantan├⌐.



    L'├⌐ch├⌐ance est calcul├⌐e et stock├⌐e en UTC : une heure locale ├á d├⌐calage

    fig├⌐ se tromperait d'une heure ├á travers un changement d'heure.

    """

    from apowerb.core.workflow_graph import DEFAULT_DECISION_HOURS



    prompt = snapshot.get("prompt") or {}

    assignee = prompt.get("assignee")

    hours = prompt.get("expires_after_hours") or DEFAULT_DECISION_HOURS

    paused = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    expires = paused + timedelta(hours=hours)

    snapshot = {**snapshot, "paused_at": paused.isoformat()}

    decision = {

        **_decision_of(snapshot),

        "paused_at": snapshot["paused_at"],

        "expires_at": expires.isoformat(),

    }

    with run_store.engine.begin() as conn:

        result = conn.execute(

            run_store.run_table.update()

            .where(run_store.run_table.c.run_id == run_id)

            .values(

                status=STATUS_AWAITING,

                paused_state=_seal(snapshot),

                decision=json.dumps(decision, ensure_ascii=False, default=str),

                assignee=assignee.strip().lower() if isinstance(assignee, str) else None,

                expires_at=expires.isoformat(),

                finished_at=None,

                resumed_at=None,

                # Une nouvelle d├⌐cision : elle sera annonc├⌐e, puis rappel├⌐e.

                remind_at=remind_moment(paused, expires).isoformat(),

                notified_at=None,

                reminded_at=None,

                end_notice=None,

            )

        )

    if result.rowcount != 1:

        # Un run sans ligne ne pourrait jamais ├¬tre repris : mieux vaut un

        # ├⌐chec visible (``decision_not_saved``) qu'une attente sans fin.

        raise LookupError(f"run {run_id} non consign├⌐ : pause impossible")





def _may_decide(row: dict, user: str) -> bool:

    return row["owner_id"] == user or (row.get("assignee") or "") == user.lower()





def _awaiting_row(conn, run_id: str, user: str) -> dict:

    row = conn.execute(

        run_store.run_table.select().where(run_store.run_table.c.run_id == run_id)

    ).fetchone()

    # 404 pour un tiers comme pour un run inconnu : ne pas r├⌐v├⌐ler qu'il existe.

    if row is None or not _may_decide(row._asdict(), user):

        raise HTTPException(status_code=404, detail=f"Unknown run: {run_id}")

    data = row._asdict()

    closed = _CLOSED_DECISIONS.get(data.get("error_message") or "")

    if data["status"] == STATUS_ERROR and closed:

        detail = {"code": closed}

        if closed == "decision_expired":

            detail["expires_at"] = _iso(data.get("expires_at"))

        raise HTTPException(status_code=409, detail=detail)

    if data["status"] != STATUS_AWAITING or not data.get("paused_state"):

        raise HTTPException(

            status_code=409,

            detail={"code": "decision_already_answered", "status": data["status"]},

        )

    return data





def list_awaiting(user: str) -> list[dict]:

    """Les runs en attente d'une d├⌐cision de ``user`` (propri├⌐taire ou assign├⌐)."""

    t = run_store.run_table

    with run_store.engine.begin() as conn:

        _release_dead_resumptions(conn)

        _expire_due(conn)

        # Jamais ``paused_state`` ici : l'instantan├⌐ peut peser des Mio.

        rows = conn.execute(

            t.select()

            .with_only_columns(t.c.run_id, t.c.owner_id, t.c.config, t.c.decision)

            .where(

                t.c.status == STATUS_AWAITING,

                (t.c.owner_id == user) | (t.c.assignee == user.lower()),

            )

            .order_by(t.c.created_at.desc())

        ).fetchall()

    out = []

    for row in rows:

        data = row._asdict()

        config = json.loads(data.get("config") or "{}")

        out.append(

            {

                "run_id": data["run_id"],

                # Interne (nom du workflow) : la route le retire, l'assign├⌐

                # n'a pas ├á conna├«tre l'adresse du propri├⌐taire.

                "owner_id": data["owner_id"],

                "mine": data["owner_id"] == user,

                "workflow_id": config.get("workflow_id"),

                **json.loads(data.get("decision") or "{}"),

            }

        )

    return out





def claim_paused_run(run_id: str, user: str, choice, text) -> dict:

    """Prend la d├⌐cision pour ``user`` : la ligne repasse ``running``.



    404 (inconnu ou pas ├á lui), 409 (d├⌐j├á repris, abandonn├⌐, ou pris par un

    double clic concurrent : l'``UPDATE ... WHERE status='awaiting'`` ne

    r├⌐ussit qu'une fois), 422 (r├⌐ponse non permise). Renvoie la ligne, son

    instantan├⌐ (``state``) et la r├⌐ponse (``answer``).

    """

    from cryptography.fernet import InvalidToken



    from apowerb.core.workflow_graph import GraphError, check_decision_answer



    t = run_store.run_table

    with run_store.engine.begin() as conn:

        # Valid├⌐es avant un refus qui annulerait la transaction.

        _release_dead_resumptions(conn)

        _expire_due(conn)

    resumed_at = _now()

    with run_store.engine.begin() as conn:

        data = _awaiting_row(conn, run_id, user)

        try:

            state = _unseal(data["paused_state"])

        except (InvalidToken, ValueError):

            # Cl├⌐ chang├⌐e, jeton ab├«m├⌐ ou ancien instantan├⌐ en clair corrompu

            # (``JSONDecodeError`` est une ``ValueError``) : aucune reprise

            # possible. Le run est clos ici plut├┤t que laiss├⌐ en attente

            # jusqu'├á son ├⌐ch├⌐ance ; le refus suit, hors de cette transaction.

            state = None

            conn.execute(

                t.update()

                .where(t.c.run_id == run_id, t.c.status == STATUS_AWAITING)

                .values(

                    status=STATUS_ERROR,

                    error_message=UNREADABLE_MESSAGE,

                    finished_at=_now(),

                    paused_state=None,

                    decision=None,

                    end_notice=END_NOTICE_PENDING,

                )

            )

    if state is None:

        raise HTTPException(status_code=409, detail={"code": "decision_state_unreadable"})

    with run_store.engine.begin() as conn:

        try:

            choice, text = check_decision_answer(state.get("prompt") or {}, choice, text)

        except GraphError as exc:

            raise HTTPException(

                status_code=422, detail={"code": exc.code, "params": exc.params}

            ) from exc

        # L'instantan├⌐ reste en place : si la reprise n'atteint pas la

        # d├⌐cision (client parti, panne au d├⌐marrage), ``release_paused_run``

        # remet le run en attente. ``finish_run`` l'efface ├á la vraie fin.

        claimed = conn.execute(

            t.update()

            .where(t.c.run_id == run_id, t.c.status == STATUS_AWAITING)

            .values(status=STATUS_RUNNING, resumed_at=resumed_at)

        )

        if claimed.rowcount != 1:

            raise HTTPException(

                status_code=409, detail={"code": "decision_already_answered"}

            )

    answer = {

        "node_id": state.get("node_id"),

        "choice": choice,

        "text": text,

        "answered_by": user,

        "answered_at": datetime.now(timezone.utc).isoformat(),

    }

    data["config"] = json.loads(data.get("config") or "{}")

    return {"run": data, "state": state, "answer": answer, "resumed_at": resumed_at}





def mark_decided(run_id: str, resumed_at: str | None = None) -> bool:

    """La r├⌐ponse est prise par le moteur : l'instantan├⌐ ne sert plus.



    Sans instantan├⌐, ni ``release_paused_run`` ni la r├⌐conciliation ne

    remettent le run en attente : la suite a pu agir. ``resumed_at`` est

    celui de la prise : si la ligne a ├⌐t├⌐ remise en attente puis reprise

    ailleurs entre-temps, elle n'est plus la n├┤tre et rien n'est ├⌐crit.

    Renvoie si la d├⌐cision est bien consign├⌐e pour cette reprise.

    """

    t = run_store.run_table

    where = [t.c.run_id == run_id, t.c.status == STATUS_RUNNING]

    if resumed_at is not None:

        where.append(t.c.resumed_at == resumed_at)

    with run_store.engine.begin() as conn:

        done = conn.execute(

            t.update().where(*where).values(paused_state=None, decision=None, assignee=None)

        )

    return done.rowcount == 1





def release_paused_run(run_id: str) -> None:

    """Remet en attente un run repris qui n'a pas atteint sa d├⌐cision."""

    t = run_store.run_table

    with run_store.engine.begin() as conn:

        conn.execute(

            t.update()

            .where(

                t.c.run_id == run_id,

                t.c.status == STATUS_RUNNING,

                t.c.paused_state.isnot(None),

            )

            .values(status=STATUS_AWAITING, resumed_at=None)

        )





def abandon_paused_run(run_id: str, user: str) -> None:

    """Cl├┤t un run en attente sans y r├⌐pondre (``cancelled``).



    R├⌐serv├⌐ au propri├⌐taire : l'assign├⌐ r├⌐pond, il n'annule pas le run d'un

    autre.

    """

    t = run_store.run_table

    with run_store.engine.begin() as conn:

        _release_dead_resumptions(conn)

        _expire_due(conn)

    with run_store.engine.begin() as conn:

        data = _awaiting_row(conn, run_id, user)

        if data["owner_id"] != user:

            raise HTTPException(

                status_code=403, detail="Only the run's owner can abandon it"

            )

        done = conn.execute(

            t.update()

            .where(t.c.run_id == run_id, t.c.status == STATUS_AWAITING)

            .values(

                status=STATUS_CANCELLED,

                paused_state=None,

                decision=None,

                # L'assign├⌐ reste : il est pr├⌐venu du retrait, et sa r├⌐ponse

                # tardive s'entend dire ┬½ d├⌐j├á r├⌐gl├⌐e ┬╗ (409), pas ┬½ inconnue ┬╗.

                error_message=ABANDONED_MESSAGE,

                finished_at=_now(),

                end_notice=END_NOTICE_PENDING,

            )

        )

        if done.rowcount != 1:

            raise HTTPException(

                status_code=409, detail={"code": "decision_already_answered"}

            )





def stop_unanswered_resume(run_id: str, resumed_at: str | None) -> bool:

    """Cl├┤t en ``cancelled`` une reprise arr├¬t├⌐e avant de prendre la r├⌐ponse.



    L'arr├¬t est demand├⌐ par le propri├⌐taire (``POST /{wid}/cancel``) : le

    run s'arr├¬te vraiment, comme un abandon, au lieu de se remettre en

    attente derri├¿re un panneau qui dit ┬½ annul├⌐ ┬╗. ``resumed_at`` est celui

    de la prise : une ligne reprise ailleurs entre-temps n'est pas touch├⌐e.

    Renvoie si la ligne a ├⌐t├⌐ close.

    """

    t = run_store.run_table

    where = [

        t.c.run_id == run_id,

        t.c.status == STATUS_RUNNING,

        t.c.paused_state.isnot(None),

    ]

    if resumed_at is not None:

        where.append(t.c.resumed_at == resumed_at)

    with run_store.engine.begin() as conn:

        done = conn.execute(

            t.update()

            .where(*where)

            .values(

                status=STATUS_CANCELLED,

                paused_state=None,

                decision=None,

                error_message=STOPPED_MESSAGE,

                finished_at=_now(),

                end_notice=END_NOTICE_PENDING,

            )

        )

    return done.rowcount == 1





# --- Reprendre ici -------------------------------------------------------------

#

# Un run de graphe qui ├⌐choue sur un n┼ôud garde l'instantan├⌐ de ce qui ├⌐tait

# fait (``save_failure``). ┬½ Reprendre ici ┬╗ ouvre un NOUVEAU run qui cite

# l'original (``replay_of``) : l'amont est rejou├⌐ depuis l'instantan├⌐, jamais

# r├⌐ex├⌐cut├⌐, le n┼ôud en ├⌐chec et la suite s'ex├⌐cutent. La version est la

# derni├¿re sauvegarde du workflow, brouillon compris (``get_workflow``, comme

# le panneau Test) ΓÇö c'est ce qui permet de corriger le n┼ôud fautif avant de

# reprendre ΓÇö ├á condition que les n┼ôuds rejou├⌐s n'aient pas chang├⌐

# (``workflow_graph.retry_mismatch``). Un run d├⌐clench├⌐ (webhook, planifi├⌐)

# avait tourn├⌐ sur la version publi├⌐e : il reprend sur la version publi├⌐e

# actuelle (un correctif republi├⌐ compte), ou, si le workflow est repass├⌐ en

# brouillon, sur la version qu'il avait ex├⌐cut├⌐e ΓÇö jamais sur un brouillon.

#

# La reprise emporte l'instantan├⌐ de l'original et en garde une copie. Si

# elle n'aboutit pas (Stop, coupure, run r├⌐concili├⌐), elle le lui rend

# (``_give_back_retry``) : l'original redevient reprenable. Elle ne garde

# l'├⌐chec pour elle que si elle ├⌐choue ├á son tour.





def save_failure(run_id: str, snapshot: dict) -> None:

    """Consigne l'instantan├⌐ d'un run en ├⌐chec, scell├⌐ comme une pause.



    Purge au passage les instantan├⌐s ├⌐chus : un run d├⌐clench├⌐ (webhook,

    planifi├⌐) que personne n'ouvre ne garde pas le sien au-del├á du d├⌐lai.

    """

    with run_store.engine.begin() as conn:

        _purge_failure_states(conn)

        result = conn.execute(

            run_store.run_table.update()

            .where(run_store.run_table.c.run_id == run_id)

            .values(failure_state=_seal(snapshot), failure_node=snapshot.get("failed_node"))

        )

    if result.rowcount != 1:

        raise LookupError(f"run {run_id} non consign├⌐ : instantan├⌐ d'├⌐chec perdu")





def _purge_failure_states(conn) -> None:

    """Efface les instantan├⌐s d'├⌐chec plus vieux que ``RETRY_STATE_TTL``.



    Appliqu├⌐ ├á la lecture, comme ``_expire_due``. ``failure_node`` reste : il

    dit encore o├╣ le run a ├⌐chou├⌐, et qu'il a expir├⌐ plut├┤t que jamais exist├⌐.

    """

    t = run_store.run_table

    cutoff = (datetime.now() - RETRY_STATE_TTL).strftime("%Y-%m-%d %H:%M:%S.%f")

    conn.execute(

        t.update()

        .where(

            t.c.failure_state.isnot(None),

            t.c.finished_at.isnot(None),

            t.c.finished_at <= cutoff,

        )

        .values(failure_state=None)

    )





def _retry_refusal(conn, data: dict) -> HTTPException:

    """Pourquoi un run en ├⌐chec n'a plus d'instantan├⌐ ├á reprendre."""

    t = run_store.run_table

    child = conn.execute(

        t.select()

        .with_only_columns(t.c.run_id, t.c.config)

        .where(t.c.replay_of == data["run_id"])

        .order_by(t.c.created_at.desc())

    ).fetchall()

    for row in child:

        if "retry_from" in json.loads(row.config or "{}"):

            return HTTPException(

                status_code=409,

                detail={"code": "retry_already_started", "params": {"run_id": row.run_id}},

            )

    finished = data.get("finished_at")

    cutoff = (datetime.now() - RETRY_STATE_TTL).strftime("%Y-%m-%d %H:%M:%S.%f")

    if data.get("failure_node") and finished and finished <= cutoff:

        days = RETRY_STATE_TTL.days

        return HTTPException(

            status_code=409, detail={"code": "retry_expired", "params": {"days": days}}

        )

    if data.get("failure_node"):

        # Instantan├⌐ consomm├⌐ par une reprise dont le run n'est pas encore

        # ├⌐crit (``start_run`` suit la consommation) : elle est bien partie.

        return HTTPException(status_code=409, detail={"code": "retry_already_started"})

    return HTTPException(status_code=409, detail={"code": "retry_unavailable"})





def _is_triggered(trigger: str | None) -> bool:

    """Run lanc├⌐ par un d├⌐clencheur (webhook, planifi├⌐ΓÇª), pas depuis le Studio."""

    try:

        return isinstance(json.loads(trigger or ""), dict)

    except ValueError:

        return False





def prepare_retry(run_id: str, owner_id: str) -> dict:

    """Ouvre la reprise d'un run en ├⌐chec au n┼ôud fautif.



    404 (inconnu ou pas ├á lui), 409 avec un ``code`` : ``retry_not_failed``,

    ``retry_already_started`` (``params.run_id``), ``retry_expired``,

    ``retry_unavailable`` (├⌐chec avant tout n┼ôud, instantan├⌐ trop lourd),

    ``retry_state_unreadable``, ``retry_workflow_missing``,

    ``retry_graph_changed`` (``params.nodes``) ; 422 si la derni├¿re

    sauvegarde n'est pas valide. L'instantan├⌐ n'est consomm├⌐ qu'apr├¿s tous

    ces contr├┤les, atomiquement : un second appel prend 409. Il est recopi├⌐

    sur le nouveau run, qui reste reprenable s'il ├⌐choue avant d'atteindre

    un n┼ôud.

    """

    from cryptography.fernet import InvalidToken



    from apowerb.core import workflow_graph, workflow_main



    t = run_store.run_table

    with run_store.engine.begin() as conn:

        _purge_failure_states(conn)

    with run_store.engine.begin() as conn:

        row = conn.execute(

            t.select().where(t.c.run_id == run_id, t.c.owner_id == owner_id)

        ).fetchone()

        row = _reconcile_if_orphaned(conn, row)

        if row is None:

            raise HTTPException(status_code=404, detail=f"Unknown run: {run_id}")

        data = row._asdict()

        if data["status"] != STATUS_ERROR:

            raise HTTPException(

                status_code=409,

                detail={"code": "retry_not_failed", "params": {"status": data["status"]}},

            )

        if not data.get("failure_state"):

            raise _retry_refusal(conn, data)

        try:

            state = _unseal(data["failure_state"])

        except (InvalidToken, ValueError):

            # Cl├⌐ chang├⌐e ou instantan├⌐ ab├«m├⌐ : il ne servira jamais.

            state = None

            conn.execute(

                t.update()

                .where(t.c.run_id == run_id)

                .values(failure_state=None, failure_node=None)

            )

    if state is None:

        raise HTTPException(status_code=409, detail={"code": "retry_state_unreadable"})



    config = json.loads(data.get("config") or "{}")

    workflow_id = config.get("workflow_id")

    wf = workflow_main.get_workflow(workflow_id, owner_id=owner_id) if workflow_id else None

    if wf is not None and _is_triggered(data.get("trigger")) and wf.get("status") != "published":

        # Un run d├⌐clench├⌐ tournait sur la version publi├⌐e : il ne reprend

        # jamais sur un brouillon, mais sur la version qu'il avait ex├⌐cut├⌐e.

        raw = workflow_main.get_workflow_graph_at(

            workflow_id, config.get("version"), owner_id=owner_id

        )

        wf = None if raw is None else {**wf, "graph": raw, "version": config.get("version")}

    if wf is None:

        raise HTTPException(status_code=409, detail={"code": "retry_workflow_missing"})

    report = workflow_main.check_workflow(wf["graph"], workflow_id=workflow_id)

    if not report["valid"]:

        codes = report.get("codes")

        detail = {**codes[0], "message": report["errors"][0]} if codes else report["errors"][0]

        raise HTTPException(status_code=422, detail=detail)

    graph = workflow_main.parse_graph(wf["graph"])

    changed = workflow_graph.retry_mismatch(state["graph"], graph, state.get("outputs") or {})

    # Le n┼ôud en ├⌐chec et la borne ┬½ Tester jusqu'ici ┬╗ doivent exister encore :

    # sans eux, la reprise sauterait ├á la suite sans le dire.

    until = state.get("until")

    present = {n.id for n in graph.nodes}

    for node_id in (state.get("failed_node"), until):

        if node_id is not None and node_id not in present and node_id not in changed:

            changed.append(node_id)

    if changed:

        raise HTTPException(

            status_code=409,

            detail={"code": "retry_graph_changed", "params": {"nodes": changed}},

        )



    with run_store.engine.begin() as conn:

        taken = conn.execute(

            t.update()

            .where(t.c.run_id == run_id, t.c.failure_state.isnot(None))

            .values(failure_state=None)

        )

        if taken.rowcount != 1:

            raise _retry_refusal(conn, data)



    new_config = {

        "workflow_id": workflow_id,

        "version": wf["version"],

        "payload": state.get("payload"),

        **({"until": until} if until is not None else {}),

        "retry_from": state.get("failed_node"),

    }

    new_run_id = start_run(

        trigger=data.get("trigger") or "workflow",

        owner_id=owner_id,

        config=new_config,

        organization_id=data.get("organization_id"),

        replay_of=run_id,

    )

    state = {**state, "graph": graph.model_dump(mode="json")}

    try:

        save_failure(new_run_id, state)

    except Exception:  # noqa: BLE001 - la reprise part quand m├¬me

        logger.exception("[RUNS] instantan├⌐ non recopi├⌐ sur la reprise %s", new_run_id)

    logger.info(

        "[RUNS] reprise de run_id=%s au n┼ôud %s -> nouveau run_id=%s",

        run_id,

        state.get("failed_node"),

        new_run_id,

    )

    return {

        "run_id": new_run_id,

        "replay_of": run_id,

        "graph": graph,

        "state": state,

        "config": new_config,

    }

