import enum
from datetime import datetime
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
import uuid
from sqlalchemy.orm import relationship
from apowerb.helpers.database import Base  # or wherever your Base is defined
from apowerb.configs.settings import get_settings


settings = get_settings()


class Sender(enum.Enum):
    USER = "USER"
    SYSTEM = "SYSTEM"


class UserRole(enum.Enum):
    ADMIN = "ADMIN"
    USER = "USER"


class Status(enum.Enum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class User(Base):
    __tablename__ = "user"
    user_id = Column(Integer, primary_key=True)
    first_name = Column(String(100), nullable=False)
    last_name = Column(String(100), nullable=False)
    email = Column(String(255), unique=True, nullable=False)
    username = Column(String(150), nullable=True)
    full_name = Column(String(255), nullable=True)
    password = Column(String(255), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    plan = Column(String(50), nullable=True, default="free")
    role = Column(
        Enum(UserRole, name="role_enum", schema=settings.db_schema),
        nullable=False,
        default=UserRole.USER,
    )
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    # GitHub OAuth
    github_id = Column(String, unique=True, index=True, nullable=True)
    github_login = Column(String, nullable=True)
    github_access_token = Column(String, nullable=True)

    # Google OAuth
    google_id = Column(String, unique=True, index=True, nullable=True)
    google_access_token = Column(String, nullable=True)

    # Microsoft OAuth (NEW)
    microsoft_id = Column(String, unique=True, index=True, nullable=True)
    microsoft_access_token = Column(String, nullable=True)

    # LinkedIn OAuth
    linkedin_id = Column(String, unique=True, index=True, nullable=True)
    linkedin_access_token = Column(String, nullable=True)

    # MFA fields
    mfa_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    # An administrator can demand a second factor. Separate from
    # `mfa_enabled`, which says whether the user has one: the whole point is
    # the state where it is required and not yet set up.
    mfa_required = Column(Boolean, default=False, nullable=False, server_default="false")
    # Tokens minted before this instant are refused. NULL means never
    # revoked, which is every account until an administrator says otherwise.
    sessions_valid_from = Column(DateTime(timezone=True), nullable=True)
    # Shared-model consumption before this instant no longer counts against
    # the quota or the cap. NULL means never reset. The `llm_usage` history
    # itself is never deleted.
    token_usage_reset_at = Column(DateTime(timezone=True), nullable=True)
    mfa_secret = Column(String(255), nullable=True)
    onboarding_completed = Column(Boolean, default=False, nullable=False, server_default="false")
    email_verified = Column(Boolean, default=True, nullable=False, server_default="true")
    mfa_backup_codes = Column(String(1000), nullable=True)

    # Billing fields (NEW)
    credits = Column(Numeric(10, 2), default=0.00)  # User's current credit balance
    stripe_customer_id = Column(String, unique=True, nullable=True, index=True)

    # Relationships
    # conversations = relationship("Conversation", back_populates="user")
    # knowledges = relationship("Knowledge", back_populates="user")
    # datasets = relationship("Dataset", back_populates="user")
    # Relationships
    transactions = relationship("Transaction", back_populates="user")
    credit_packages = relationship("CreditPurchase", back_populates="user")
    integrations = relationship("Integration", back_populates="user", cascade="all, delete-orphan")
    webhook_subscriptions = relationship("WebhookSubscription", back_populates="user", cascade="all, delete-orphan")
    webhook_logs = relationship("WebhookLog", back_populates="user", cascade="all, delete-orphan")
    notifications = relationship("Notification", back_populates="user", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<User(user_id={self.user_id}, email={self.email})>"


class Transaction(Base):
    """Track all credit transactions (purchases, usage, refunds)"""

    __tablename__ = "transactions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.user_id"), nullable=False)

    # Transaction details
    type = Column(String, nullable=False)  # 'purchase', 'usage', 'refund', 'bonus'
    amount = Column(
        Numeric(10, 2), nullable=False
    )  # Positive for credit, negative for debit
    balance_after = Column(
        Numeric(10, 2), nullable=False
    )  # Balance after this transaction

    # Description
    description = Column(String, nullable=True)
    extra_metadata = Column("metadata", JSON, nullable=True)  # Store additional context

    # Stripe reference (if applicable)
    stripe_payment_intent_id = Column(String, nullable=True, index=True)
    stripe_charge_id = Column(String, nullable=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user = relationship("User", back_populates="transactions")


class CreditPurchase(Base):
    """Track credit purchase sessions"""

    __tablename__ = "credit_purchases"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.user_id"), nullable=False)

    # Stripe details
    stripe_checkout_session_id = Column(String, unique=True, index=True)
    stripe_payment_intent_id = Column(String, nullable=True)

    # Purchase details
    credits_amount = Column(Numeric(10, 2), nullable=False)
    price_paid = Column(Numeric(10, 2), nullable=False)  # Amount in USD
    currency = Column(String, default="usd")

    # Status
    status = Column(String, default="pending")  # pending, completed, failed, refunded

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    user = relationship("User", back_populates="credit_packages")

class Integration(Base):
    """Stores third-party integration tokens per user (GitHub, Google, etc.)"""

    __tablename__ = "integrations"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.user_id"), nullable=False)

    # Provider identity
    provider = Column(String(50), nullable=False)          # e.g. "github", "google"
    provider_user_id = Column(String, nullable=True)       # GitHub numeric user id
    provider_username = Column(String, nullable=True)      # GitHub login handle

    # Tokens
    access_token = Column(String, nullable=True)
    refresh_token = Column(String, nullable=True)
    scopes = Column(String, nullable=True)                 # comma-separated granted scopes

    # Extra provider data 
    meta = Column(JSON, nullable=True)

    # Timestamps
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    # Relationships
    user = relationship("User", back_populates="integrations")
    webhook_subscriptions = relationship("WebhookSubscription", back_populates="integration")

    # Unique constraint: one integration per provider per user
    __table_args__ = (
        UniqueConstraint("user_id", "provider", name="uq_integration_user_provider"),
        # Defense in depth: any token persisted here MUST be Fernet ciphertext
        # (prefix gAAAAA, stable until year 2106). Blocks raw INSERT/UPDATE
        # bypassing save_integration_tokens() — root cause of the 2026-05-07
        # plaintext-token incident on one deployment.
        CheckConstraint(
            "access_token IS NULL OR access_token = '' OR access_token LIKE 'gAAAAA%'",
            name="ck_integrations_access_token_fernet",
        ),
        CheckConstraint(
            "refresh_token IS NULL OR refresh_token = '' OR refresh_token LIKE 'gAAAAA%'",
            name="ck_integrations_refresh_token_fernet",
        ),
    )

    def __repr__(self):
        return f"<Integration(user_id={self.user_id}, provider={self.provider}, username={self.provider_username})>"


# Who handles a mail received on a webhook subscription — read from this
# column, never inferred from an empty ``agent_id``:
#   agent    -> the subscription's agent runs (``agent_id`` set)
#   workflow -> the owner's ``email`` workflow triggers run, no agent
#               (``agent_id`` NULL, core/workflow_mail_subscriptions.py)
# A new kind is a new value here, in the CHECK below and in the worker.
WEBHOOK_CONSUMER_AGENT = "agent"
WEBHOOK_CONSUMER_WORKFLOW = "workflow"
WEBHOOK_CONSUMERS = (WEBHOOK_CONSUMER_AGENT, WEBHOOK_CONSUMER_WORKFLOW)
WEBHOOK_CONSUMER_CHECK = (
    "(consumer = 'agent' AND agent_id IS NOT NULL)"
    " OR (consumer = 'workflow' AND agent_id IS NULL)"
)


class WebhookSubscription(Base):
    """Stores Microsoft Graph (and future provider) webhook subscriptions.

    Each row represents an active subscription that, upon receiving a
    notification from the provider (e.g. Outlook new-mail event), will
    trigger the linked agent with an optional message template.

    Lifecycle:
        active   -> subscription registered on Microsoft Graph, receiving events
        expired  -> expiration_datetime reached; must be renewed or deleted
        disabled -> manually paused by the user
        error    -> last renewal / registration attempt failed
    """

    __tablename__ = "webhook_subscriptions"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # Owner
    user_id = Column(Integer, ForeignKey("user.user_id"), nullable=False)

    # Optional link to the OAuth integration that authorised the subscription
    integration_id = Column(Integer, ForeignKey("integrations.id"), nullable=True)

    # Provider identity — "microsoft_outlook" today, extensible to "google_gmail" etc.
    provider = Column(String(50), nullable=False, default="microsoft_outlook")

    # Microsoft Graph subscription ID returned after a successful POST /subscriptions
    subscription_id = Column(String(255), nullable=True, unique=True)

    # Graph resource path being watched, e.g. "me/mailFolders('Inbox')/messages"
    resource = Column(String(500), nullable=False)

    # Comma-separated change types: "created", "updated", "deleted", "created,updated"
    change_type = Column(String(100), nullable=False, default="created")

    # Full URL of our webhook endpoint that Microsoft will POST notifications to
    notification_url = Column(String(1000), nullable=False)

    # Random secret echoed back by Microsoft so we can verify notification authenticity
    client_state = Column(String(255), nullable=False)

    # Microsoft Graph mail subscriptions expire after at most 3 days; must be renewed
    expiration_datetime = Column(DateTime(timezone=True), nullable=True)

    # Who handles the mail: see WEBHOOK_CONSUMERS above.
    consumer = Column(
        String(20), nullable=False, default=WEBHOOK_CONSUMER_AGENT,
        server_default=WEBHOOK_CONSUMER_AGENT,
    )

    # Agent to invoke when a matching notification arrives. Set if and only
    # if consumer == "agent" (CHECK ck_webhook_subscriptions_consumer).
    agent_id = Column(Integer, nullable=True)

    # Jinja-style template rendered into the agent's input message, e.g.:
    # "New email from {sender}: {subject}\n\n{body_preview}"
    agent_message_template = Column(Text, nullable=True)

    # Subscription health
    status = Column(String(20), nullable=False, default="active")  # active/expired/disabled/error

    # Gmail-specific: history cursor used to fetch incremental changes via the
    # Gmail History API.  NULL for non-Gmail providers (e.g. Outlook).
    last_history_id = Column(String(50), nullable=True)

    # Observability: timestamp of the last notification successfully processed
    last_notification_at = Column(DateTime(timezone=True), nullable=True)

    # Audit timestamps (DB-side defaults so they are always set, even via raw SQL)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    user = relationship("User", back_populates="webhook_subscriptions")
    integration = relationship("Integration", back_populates="webhook_subscriptions")

    # Table-level constraints and indexes
    __table_args__ = (
        # Fast lookup when filtering a user's subscriptions by provider and status
        # (the most common query pattern when dispatching incoming notifications)
        Index("ix_webhook_subscriptions_user_provider_status", "user_id", "provider", "status"),
        # At most ONE workflow subscription per owner and provider: two on the
        # same mailbox would deliver every mail twice, so every workflow would
        # run twice. Also the guard when several workers reconcile at once.
        Index(
            "ux_webhook_subscriptions_workflow_owner",
            "user_id", "provider",
            unique=True,
            postgresql_where=text("consumer = 'workflow'"),
            sqlite_where=text("consumer = 'workflow'"),
        ),
        CheckConstraint(WEBHOOK_CONSUMER_CHECK, name="ck_webhook_subscriptions_consumer"),
    )

    def __repr__(self):
        return (
            f"<WebhookSubscription("
            f"id={self.id}, "
            f"user_id={self.user_id}, "
            f"provider={self.provider!r}, "
            f"subscription_id={self.subscription_id!r}, "
            f"status={self.status!r}"
            f")>"
        )


class WebhookLog(Base):
    """Backlog + execution log for webhook-triggered agent runs.

    A row is created the moment a Microsoft Graph notification (or
    equivalent) is received and survives the full lifecycle:

      pending     enqueued, not picked yet
      in_progress worker has picked it and is running the agent
      retrying    failed once with a recoverable error (rate limit, transient
                  network error). next_attempt_at gates when the worker
                  picks it again.
      success     agent completed successfully
      error       failed permanently (max attempts exhausted or hard error)
      skipped     duplicate notification or stale event

    Picking rule for the worker:
      WHERE status IN ('pending', 'retrying')
        AND (next_attempt_at IS NULL OR next_attempt_at <= NOW())
      ORDER BY id ASC
      LIMIT 1

    Dedup is enforced via the unique (subscription_id, resource_id) index.
    Microsoft Graph re-delivers the same message_id on retries, so a
    duplicate INSERT raises IntegrityError and the second handler call is
    silently ignored — the original log is the source of truth.
    """

    __tablename__ = "webhook_logs"

    # Statuses used by the queue + log lifecycle. Listed here so callers
    # can import the symbol instead of free-form strings.
    STATUS_PENDING = "pending"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_RETRYING = "retrying"
    STATUS_SUCCESS = "success"
    STATUS_ERROR = "error"
    STATUS_SKIPPED = "skipped"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("user.user_id", ondelete="CASCADE"), nullable=False)
    subscription_id = Column(
        Integer,
        # SET NULL, not CASCADE: the execution history outlives its
        # subscription (incident 2026-11-09, 11 179 logs deleted with one row).
        ForeignKey("webhook_subscriptions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Copied from the subscription at reception: who handled this mail.
    consumer = Column(
        String(20), nullable=False, default=WEBHOOK_CONSUMER_AGENT,
        server_default=WEBHOOK_CONSUMER_AGENT,
    )
    # Set if and only if consumer == "agent" (CHECK ck_webhook_logs_consumer).
    agent_id = Column(Integer, nullable=True)
    trigger_event = Column(String(50), nullable=False)  # "created", "updated", etc.
    # Microsoft Graph message resource id (or equivalent for other providers).
    # Used both for idempotent dedup and for the worker to re-fetch the
    # email when it picks the row.
    resource_id = Column(String(500))
    # Raw provider notification payload preserved verbatim so the worker
    # can re-pick the row after a restart without re-receiving from the
    # provider. Stored as JSON so SQLite test backends remain compatible.
    payload_json = Column(Text)
    email_subject = Column(String(500))
    email_sender = Column(String(500))
    agent_message = Column(Text)  # The message sent to the agent
    agent_response = Column(Text)  # The agent's response
    status = Column(String(20), nullable=False, default=STATUS_PENDING)
    # Deliberate operator re-processing (set by retrigger_webhook_log).
    # When True, the recorder REPLACES the existing AR row instead of the
    # anti-duplicate no-op, then is reset to False after a successful run.
    force_reprocess = Column(Boolean, nullable=False, default=False, server_default="false")
    error_message = Column(Text)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime(timezone=True))
    started_at = Column(DateTime(timezone=True))
    completed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    duration_ms = Column(Integer)  # How long the agent took to respond
    # Email content captured at webhook reception time so we can
    # rebuild the case file without re-fetching Graph (the message
    # is often deleted by the operator within days, cf incident
    # 2026-05-19 "replay 52 ARs -> 100% 404 ErrorItemNotFound").
    email_body_html = Column(Text)  # raw HTML body from Graph
    email_body_text = Column(Text)  # plain-text strip for search
    # JSONB list of {filename, path, content_type, size} for each PJ
    # stored under the attachment root.
    attachments = Column(JSON)

    # Relationships
    user = relationship("User", back_populates="webhook_logs")
    subscription = relationship("WebhookSubscription")

    __table_args__ = (
        Index("ix_webhook_logs_user_sub", "user_id", "subscription_id"),
        CheckConstraint(WEBHOOK_CONSUMER_CHECK, name="ck_webhook_logs_consumer"),
        # Worker pick scan: find the next pending/retrying row whose
        # next_attempt_at has elapsed. The (status, next_attempt_at, id)
        # composite keeps the oldest-first FIFO ordering cheap.
        Index(
            "ix_webhook_logs_pick",
            "status", "next_attempt_at", "id",
        ),
        # Dedup Graph re-deliveries on the same (subscription, message).
        # NULL resource_id rows (legacy) are allowed to coexist by leaving
        # the constraint plain — Postgres treats NULLs as distinct.
        Index(
            "ux_webhook_logs_sub_resource",
            "subscription_id", "resource_id",
            unique=True,
            postgresql_where=text("resource_id IS NOT NULL"),
            sqlite_where=text("resource_id IS NOT NULL"),
        ),
    )

    def __repr__(self):
        return (
            f"<WebhookLog("
            f"id={self.id}, "
            f"user_id={self.user_id}, "
            f"subscription_id={self.subscription_id}, "
            f"status={self.status!r}, "
            f"attempts={self.attempts}"
            f")>"
        )


class Notification(Base):
    """User notifications for webhook events, system alerts, etc.

    Each notification can optionally link to a specific chat/page via
    the ``link`` field and carry extra context in ``metadata_json``.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notifications_user_read", "user_id", "is_read"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        Integer,
        ForeignKey("user.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    title = Column(String(255), nullable=False)
    message = Column(Text)
    type = Column(String(50), nullable=False, default="info")  # "webhook", "info", "warning", "error"
    # Link to open when notification is clicked
    link = Column(String(500))  # e.g. "/chat?agent=agent201&session=webhook_2_xxx"
    # Metadata for webhook notifications
    metadata_json = Column(Text)  # JSON string with extra data (agent_id, email_subject, etc.)
    is_read = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user = relationship("User", back_populates="notifications")

    def __repr__(self):
        return (
            f"<Notification("
            f"id={self.id}, "
            f"user_id={self.user_id}, "
            f"type={self.type!r}, "
            f"is_read={self.is_read}"
            f")>"
        )
    


class BIItemType(str, enum.Enum):
    CHART = "chart"
    DATA = "data"
    DASHBOARD = "dashboard"


class BIItemStatus(str, enum.Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    DRAFT = "draft"
    DELETED = "deleted"


class BusinessIntelligence(Base):
    __tablename__ = "business_intelligence"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String(255), nullable=False)
    type = Column(String(20), nullable=False)

    children = Column(JSON, nullable=False, default=list)
    parents = Column(JSON, nullable=False, default=list)

    owner = Column(String(255), nullable=False)
    organization_id = Column(String(255), nullable=False)
    project_id = Column(String(255), nullable=False, default="thaink2")

    permissions = Column(JSON, nullable=False, default=list)
    config = Column(JSON, nullable=True)  # Full chart/dashboard JSON config

    status = Column(String(30), nullable=False, default=BIItemStatus.ACTIVE.value)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "name",
            "type",
            "organization_id",
            "project_id",
            name="uq_bi_name_type_org_project",
        ),
        Index("idx_bi_org_project", "organization_id", "project_id"),
        Index("idx_bi_type_org_project", "type", "organization_id", "project_id"),
        Index("idx_bi_owner", "owner"),
        {"schema": settings.db_schema},
    )


class BIForecastSnapshot(Base):
    """Instantané d'une réponse de prévision, pour le suivi en boucle fermée
    (contrat étape 5 §3).

    Un graphique de prévision relié à un `chart_id` voit chacune de ses
    réponses enregistrées ici ; les réels qui arrivent ensuite (dans une
    requête ultérieure) sont comparés au point que l'instantané le plus
    récent, antérieur à leur date, avait prévu. `owner`/`organization_id`
    reprennent le modèle d'accès de `business_intelligence` (propriétaire du
    graphique), pas un droit propre à cette table.
    """

    __tablename__ = "bi_forecast_snapshots"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    chart_id = Column(String(36), nullable=False)
    owner = Column(String(255), nullable=False)
    organization_id = Column(String(255), nullable=False)
    config_hash = Column(String(64), nullable=False)
    history_end = Column(Date, nullable=False)
    frequency = Column(String(20), nullable=True)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "chart_id",
            "config_hash",
            "history_end",
            name="uq_bi_forecast_snapshot_chart_config_history",
        ),
        Index("idx_bi_forecast_snapshot_chart", "chart_id"),
        {"schema": settings.db_schema},
    )


class BIForecastAlert(Base):
    """Reservation de notification de rupture de prevision (contrat etape 7
    SS2c) : une ligne par (chart_id, group_key, level_key, date) deja
    notifiee, pour ne jamais renvoyer deux fois la meme alerte a chaque
    affichage du widget. `group_key`/`level_key` normalisent `None` en
    chaine vide -- deux NULL ne sont jamais egaux dans une
    UniqueConstraint (Postgres comme SQLite), donc les laisser nullable
    romprait le dedoublonnage pour toute serie sans hierarchie.

    Creation idempotente comme `BIForecastSnapshot`, via
    `helpers.core_tables.ensure_core_tables` (`create_all(checkfirst=True)`).
    """

    __tablename__ = "bi_forecast_alerts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    chart_id = Column(String(36), nullable=False)
    group_key = Column(String(255), nullable=False, default="")
    level_key = Column(String(50), nullable=False, default="")
    date = Column(Date, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "chart_id",
            "group_key",
            "level_key",
            "date",
            name="uq_bi_forecast_alert_chart_group_level_date",
        ),
        Index("idx_bi_forecast_alert_chart", "chart_id"),
        {"schema": settings.db_schema},
    )


class BIDashboardDigest(Base):
    """Abonnement d'un proprietaire a un resume periodique (et aux alertes KPI)
    d'un tableau de bord spec v2 : une ligne par (dashboard_id, owner_email).

    Table additive, creee idempotemment par `helpers.core_tables.ensure_core_tables`
    (`create_all(checkfirst=True)`) comme `BIForecastAlert` : aucune table ni
    colonne existante n'est touchee. Retour arriere : `DROP TABLE
    bi_dashboard_digests` (rien d'autre ne la reference).

    `next_digest_at` / `next_alert_check_at` servent de verrou de ligne (UPDATE
    conditionnel) entre repliques, comme `workflow_triggers.next_run_at`.
    `bad_components` (JSON, liste d'ids de composants KPI) memorise les KPI deja
    signales en `bad` : une alerte n'est emise qu'au passage en `bad`.
    """

    __tablename__ = "bi_dashboard_digests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    dashboard_id = Column(String(36), nullable=False)
    owner_email = Column(String(255), nullable=False)
    frequency = Column(String(10), nullable=False, default="weekly")  # weekly | daily
    weekday = Column(Integer, nullable=True)  # 0 = lundi ; None pour daily
    hour = Column(Integer, nullable=False, default=8)
    timezone = Column(String(64), nullable=False, default="Europe/Paris")
    alerts_enabled = Column(Boolean, nullable=False, default=True)
    next_digest_at = Column(DateTime(timezone=True), nullable=False)
    next_alert_check_at = Column(DateTime(timezone=True), nullable=False)
    last_sent_at = Column(DateTime(timezone=True), nullable=True)
    bad_components = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("dashboard_id", "owner_email", name="uq_bi_dashboard_digest_dashboard_owner"),
        Index("idx_bi_dashboard_digest_next", "next_digest_at"),
        {"schema": settings.db_schema},
    )


class OAuthState(Base):
    """One-time CSRF state tokens for OAuth authorisation flows.

    Each row is created when the user hits an ``/integrations/*/connect``
    endpoint and consumed (deleted) when the matching ``/callback`` endpoint
    validates it. Rows expire after ``expires_at`` and a periodic cleanup
    removes stale ones to keep the table bounded.
    """

    __tablename__ = "oauth_states"

    state = Column(String(255), primary_key=True)
    user_id = Column(
        Integer,
        ForeignKey("user.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider = Column(String(100), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)

    __table_args__ = (
        Index("ix_oauth_states_user_provider", "user_id", "provider"),
    )

    def __repr__(self):
        return (
            f"<OAuthState(state={self.state[:8]}…, "
            f"user_id={self.user_id}, provider={self.provider!r})>"
        )


class SharedConversation(Base):
    __tablename__ = "shared_conversations"

    id         = Column(String, primary_key=True)
    title      = Column(String, nullable=False)
    agent_name = Column(String, nullable=True)
    messages   = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)
    # Email of the authenticated user who created the share. Used to enforce
    # ownership on read/delete when the share is not explicitly public.
    owner_id   = Column(String(255), nullable=True, index=True)
    # When True, the share can be fetched by anyone knowing the (unguessable)
    # share id — intended for "public link" sharing with external recipients.
    # When False, only the owner can fetch / delete the share.
    is_public  = Column(Boolean, nullable=False, default=False, server_default="false")

class LlmUsage(Base):
    """One row per completed LLM model turn (see
    ``apowerb.core.agent_helpers.usage_recorder``). Best-effort
    accounting: rows can be missing on DB hiccups, never guaranteed
    exhaustive — used for cost/usage reporting, not billing-grade audit.
    Rows are lost only on DB failure or a process kill mid-write; the
    write task's reference is held in
    ``usage_recorder._pending_writes`` (a done-callback removes it once
    the INSERT completes) so it cannot be silently garbage-collected
    before landing.
    """

    __tablename__ = "llm_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    agent_id = Column(Integer, nullable=False)
    agent_name = Column(String(255), nullable=False)
    owner_id = Column(String(255), nullable=True)
    session_id = Column(String(255), nullable=True)
    # ADK invocation id -- groups the successive model turns of ONE user
    # request together. Null on rows written before the drivers
    # instrumentation shipped (2026-07-20), hence nullable forever.
    invocation_id = Column(String(255), nullable=True)
    # Comma-separated names of the tools this turn ASKED to call. The
    # results of those calls land in the NEXT turn's prompt, which is how
    # a tool's token cost is attributed (cf. the per_tool driver query).
    tool_names = Column(Text, nullable=True)
    invocation_source = Column(String(255), nullable=True)
    model = Column(String(255), nullable=False)
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    thoughts_tokens = Column(Integer, nullable=False, default=0)
    cached_tokens = Column(Integer, nullable=False, default=0)
    cache_write_tokens = Column(Integer, nullable=False, default=0, server_default="0")
    total_tokens = Column(Integer, nullable=False, default=0)
    # True quand le tour a consommé la clé mutualisée thaink2 (agent en
    # `thaink2/default`) : c'est la seule consommation que le quota
    # plafonne, une clé API perso étant payée par son propriétaire.
    # `model` reste le modèle RÉELLEMENT appelé (gemini/…), pas la
    # sentinelle — sinon le calcul de coût par modèle perdrait sa clé de
    # jointure avec la grille tarifaire.
    # False pour les lignes antérieures : aucune ne passait par ce modèle.
    billed_to_thaink2 = Column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    __table_args__ = (
        Index("ix_llm_usage_agent_created", "agent_id", "created_at"),
        Index("ix_llm_usage_owner_created", "owner_id", "created_at"),
        # The drivers queries (turn_profile, per_tool, top_invocations)
        # window over the turns of one invocation, ordered by id.
        Index("ix_llm_usage_invocation", "invocation_id", "id"),
    )

    def __repr__(self):
        return (
            f"<LlmUsage(id={self.id}, agent_id={self.agent_id}, "
            f"model={self.model!r}, total_tokens={self.total_tokens})>"
        )


class BugReport(Base):
    """Un défaut signalé depuis l'application, avec de quoi le reproduire.

    Les colonnes `*_json` portent des listes ou des objets sérialisés
    plutôt que des tables filles : elles ne sont jamais interrogées ligne
    par ligne, seulement lues en bloc avec le signalement qu'elles
    documentent. Trois tables de plus auraient coûté trois jointures pour
    aucune requête existante.

    `user_id` est SET NULL et non CASCADE, et `reporter_email` est
    recopié : un compte supprimé n'efface pas le bug qu'il a trouvé.
    """

    __tablename__ = "bug_reports"
    __table_args__ = (
        Index("ix_bug_reports_status_created", "status", "created_at"),
        Index("ix_bug_reports_fingerprint", "fingerprint"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        Integer,
        ForeignKey("user.user_id", ondelete="SET NULL"),
        nullable=True,
    )
    reporter_email = Column(String(320))

    title = Column(String(200), nullable=False)
    # « Où j'étais », dans les mots de l'utilisateur. Le contexte machine
    # (route, écran, fil de navigation) est dans `context_json` ; celui-ci
    # dit ce que la route ne dit pas — l'onglet, l'agent, l'intention.
    where_i_was = Column(Text)
    what_i_did = Column(Text)
    expected = Column(Text)
    observed = Column(Text)

    # Zone fonctionnelle, déduite de la route puis corrigeable au triage.
    # Colonne texte et non ENUM Postgres : la liste s'allonge à chaque
    # fonctionnalité du produit, et un ALTER TYPE pour ça serait une
    # migration bloquante par nouveauté.
    area = Column(String(40), nullable=False, default="other")
    severity = Column(String(20), nullable=False, default="major")
    status = Column(String(30), nullable=False, default="new")

    # Regroupement : même empreinte = même défaut. `occurrences` ne vit
    # que sur la ligne canonique ; les suivantes portent `duplicate_of`.
    fingerprint = Column(String(32), nullable=False)
    occurrences = Column(Integer, nullable=False, default=1)
    duplicate_of = Column(
        Integer, ForeignKey("bug_reports.id", ondelete="SET NULL"), nullable=True
    )

    route = Column(String(512))
    # De quel processus serveur viennent les lignes de log jointes. Sans
    # lui, un redéploiement rend l'extrait indatable (cf th2logger).
    run_id = Column(String(100))
    server_version = Column(String(50))

    context_json = Column(Text)
    api_calls_json = Column(Text)
    console_json = Column(Text)
    server_logs_json = Column(Text)
    request_ids_json = Column(Text)

    # Chemin dans le storage (S3 ou disque), jamais l'image elle-même :
    # une capture PNG en base gonfle chaque SELECT de la liste.
    screenshot_path = Column(String(500))

    issue_url = Column(String(500))
    issue_number = Column(Integer)
    admin_note = Column(Text)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self):
        return (
            f"<BugReport(id={self.id}, severity={self.severity!r}, "
            f"status={self.status!r}, fingerprint={self.fingerprint!r})>"
        )


class BugReportEvent(Base):
    """Ce qui est arrivé à un signalement, dans l'ordre.

    Une ligne par transition : création, doublon reçu, statut, sévérité ou
    zone changés, note modifiée, issue créée, issue fermée, retard alerté.
    `updated_at` sur le signalement ne disait que « quelque chose a bougé » ;
    ce journal dit quoi, qui, et quand.

    Il sert aussi de mémoire à la veille : la dernière alerte envoyée est lue
    ici, en base, et survit donc aux redémarrages du service — une mémoire en
    processus relancerait une alerte à chaque déploiement.

    Le contenu d'une note d'administrateur n'y est jamais recopié.
    """

    __tablename__ = "bug_report_events"
    # Même convention que `BugReport` : pas de schéma dans le modèle, le
    # `search_path` de la connexion le fournit. Un schéma ici ferait chercher
    # à la clé étrangère une table `schema.bug_reports` que la métadonnée ne
    # connaît que sous le nom `bug_reports`.
    __table_args__ = (
        Index("ix_bug_report_events_report_created", "bug_report_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    bug_report_id = Column(
        Integer,
        ForeignKey("bug_reports.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind = Column(String(40), nullable=False)
    actor_user_id = Column(
        Integer,
        ForeignKey("user.user_id", ondelete="SET NULL"),
        nullable=True,
    )
    from_value = Column(String(60))
    to_value = Column(String(60))
    detail = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

