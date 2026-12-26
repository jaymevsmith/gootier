import json
import time
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, false, inspect, text,
)
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import relationship

from database import Base, engine
# NOTE: services.secrets is imported lazily inside _encrypt_existing_tokens to
# avoid a circular import (services.secrets reads from env_config which reads
# from models).


def _EncryptedText():
    """Lazy proxy — at class-definition time we can't import services.secrets
    (circular). At the moment the SocialConnection columns are *bound* by
    SQLAlchemy, we need the actual TypeDecorator. Solution: a function we call
    once at module-load time AFTER everything is wired up. We call it here at
    import end after models classes are declared."""
    from services.secrets import EncryptedString
    return EncryptedString()


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False, index=True)
    email = Column(String, unique=True, nullable=False, index=True)
    hashed_password = Column(String, nullable=False)
    role = Column(String, default="client", nullable=False)
    # Unused since 2026-12-19 (tokens only). Kept so inserts satisfy the existing
    # NOT NULL column; drop in a later cleanup.
    tier = Column(String, default="trial", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    is_verified = Column(Boolean, default=False, nullable=False)
    trial_started_at = Column(DateTime, default=datetime.utcnow)
    subscribed_until = Column(DateTime, nullable=True)
    stripe_customer_id = Column(String, nullable=True)
    jts_wallet_id = Column(Integer, nullable=True)
    nickname = Column(String, nullable=True)
    reset_token = Column(String, nullable=True, index=True)
    reset_token_expires_at = Column(DateTime, nullable=True)
    verify_token = Column(String, nullable=True, index=True)
    verify_token_expires_at = Column(DateTime, nullable=True)
    calendar_token = Column(String, nullable=True, index=True)
    # Stable Google account ID for users who signed in via "Continue with Google".
    # Populated on first Google-auth callback; used to re-link the account if the
    # user later changes the email on their Google profile.
    google_sub = Column(String, nullable=True, index=True, unique=True)
    # Stable subject id from Jhome Auth, set the first time a Backoffice
    # handoff resolves to this user. Unique where set, same convention as
    # google_sub -- see POST /internal/handoff in routes/internal_routes.py.
    jhome_sub = Column(String, nullable=True, index=True, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    # Jhome Affiliates referral code captured from ?ref= at signup (nullable —
    # most users won't have one). See routes/auth_routes.py signup_submit.
    referral_code = Column(String, nullable=True)
    # Raised to end every session issued before it (see auth._get_user_from_token).
    session_epoch = Column(Integer, nullable=False, default=0, server_default="0")

    permissions: dict = {}

    def has_role(self, role: str) -> bool:
        return role in (self.role or "").split(",")

    def is_staff(self) -> bool:
        return any(self.has_role(r) for r in ("admin", "tech", "strategist"))

    def is_marketing(self) -> bool:
        return self.has_role("marketing")

    def perm(self, key: str) -> bool:
        if self.is_staff():
            return True
        return bool(self.permissions.get(key, False))


class RoleConfig(Base):
    __tablename__ = "role_configs"

    id = Column(Integer, primary_key=True)
    role = Column(String, unique=True, nullable=False)
    perms_json = Column(Text, default="{}", nullable=False)

    def perms_dict(self) -> dict:
        try:
            return json.loads(self.perms_json or "{}")
        except json.JSONDecodeError:
            return {}


class SocialConnection(Base):
    __tablename__ = "social_connections"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    platform = Column(String, nullable=False)
    account_name = Column(String, nullable=False)
    # Encrypted at rest. EncryptedString transparently encrypts on write and
    # decrypts on read; legacy plaintext rows keep working until rewritten.
    access_token = Column("access_token", _EncryptedText(), nullable=False)
    refresh_token = Column("refresh_token", _EncryptedText(), nullable=True)
    token_secret = Column(String, nullable=True)
    page_id = Column(String, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    status = Column(String, nullable=False, default="active", server_default="active")
    status_reason = Column(String, nullable=True)
    scopes = Column(Text, nullable=True)
    refresh_expires_at = Column(DateTime, nullable=True)
    provider_user_id = Column(String, nullable=True, index=True)
    expiry_notice_at = Column(DateTime, nullable=True)

    user = relationship("User", backref="social_connections")


class SocialPost(Base):
    __tablename__ = "social_posts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    content = Column(Text, nullable=False)
    image_url = Column(String, nullable=True)
    video_url = Column(String, nullable=True)
    link_url = Column(String, nullable=True)
    image_job_id = Column(Integer, ForeignKey("media_jobs.id"), nullable=True)
    video_job_id = Column(Integer, ForeignKey("media_jobs.id"), nullable=True)
    analytics_json = Column(Text, nullable=True)  # latest per-connection metrics snapshot
    analytics_fetched_at = Column(DateTime, nullable=True)
    connection_ids = Column(String, nullable=False)  # comma-separated
    scheduled_at = Column(DateTime, nullable=True)
    status = Column(String, default="pending", nullable=False)
    publish_results = Column(Text, nullable=True)
    published_at = Column(DateTime, nullable=True)
    ai_generated = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User", backref="social_posts")


class EmailBlast(Base):
    __tablename__ = "email_blasts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    subject = Column(String, nullable=False)
    body_html = Column(Text, nullable=False)
    recipient_list = Column(Text, nullable=False)  # newline-separated emails
    recipient_count = Column(Integer, default=0)
    sent_count = Column(Integer, default=0)
    failed_count = Column(Integer, default=0)
    scheduled_at = Column(DateTime, nullable=True)
    status = Column(String, default="pending", nullable=False)  # ... | sending | interrupted
    claimed_at = Column(DateTime, nullable=True)  # when a worker started sending
    ai_generated = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User", backref="email_blasts")


class CampaignContext(Base):
    __tablename__ = "campaign_contexts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    plan_text = Column(Text, nullable=False)
    schedule_text = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User", backref="campaign_contexts")


class ActionLog(Base):
    __tablename__ = "action_logs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    user_name = Column(String, nullable=True)
    action = Column(String, nullable=False)
    entity_type = Column(String, nullable=True)
    entity_id = Column(String, nullable=True)
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class MediaAsset(Base):
    """User-owned reference images (mascot / person / product) reused across generations."""
    __tablename__ = "media_assets"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    kind = Column(String, default="other", nullable=False)  # mascot | person | product | other
    file_url = Column(String, nullable=False)
    file_size_bytes = Column(Integer, nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    mime_type = Column(String, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User", backref="media_assets")


class MediaJob(Base):
    """Async media generation job tracked from fal.ai webhook callbacks."""
    __tablename__ = "media_jobs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)  # image | video
    provider = Column(String, default="fal", nullable=False)
    model_key = Column(String, nullable=False)        # short key into MEDIA_MODEL_CATALOG
    model_endpoint = Column(String, nullable=False)   # fal endpoint id, e.g. fal-ai/kling-video/...
    prompt = Column(Text, nullable=False)
    ref_asset_ids = Column(String, nullable=True)     # comma-separated MediaAsset ids
    aspect_ratio = Column(String, nullable=True)
    duration_seconds = Column(Integer, nullable=True)
    status = Column(String, default="queued", nullable=False)  # queued|running|done|failed|cancelled
    fal_request_id = Column(String, nullable=True, index=True)
    result_url = Column(String, nullable=True)
    thumbnail_url = Column(String, nullable=True)
    error = Column(Text, nullable=True)
    cost_credits = Column(Integer, default=0, nullable=False)
    webhook_token = Column(String, nullable=True, index=True)
    compose_meta_json = Column(Text, nullable=True)  # JSON for video-compose jobs
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at = Column(DateTime, nullable=True)

    user = relationship("User", backref="media_jobs")


class MediaFile(Base):
    """A customer's picture or video, kept in Gootier's own storage and served
    from /media/<public_token>.<ext> so every platform can fetch it."""
    __tablename__ = "media_files"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    public_token = Column(String, unique=True, nullable=False, index=True)
    storage_key = Column(String, nullable=False)
    kind = Column(String, nullable=False)          # image | video
    mime_type = Column(String, nullable=False)
    ext = Column(String, nullable=False)
    size_bytes = Column(Integer, nullable=False)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    duration_seconds = Column(Float, nullable=True)
    source = Column(String, nullable=False)        # upload | link | assistant | generated
    name = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class MediaUploadLink(Base):
    """One-file upload link handed to an AI assistant. Hash only."""
    __tablename__ = "media_upload_links"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    token_hash = Column(String, unique=True, nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    media_file_id = Column(Integer, ForeignKey("media_files.id"), nullable=True)


class PostTarget(Base):
    """One post on one channel: the unit that is claimed, sent and reported."""
    __tablename__ = "post_targets"
    __table_args__ = (UniqueConstraint("post_id", "connection_id", name="uq_post_target"),)

    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("social_posts.id"), nullable=False, index=True)
    connection_id = Column(Integer, ForeignKey("social_connections.id"), nullable=False, index=True)
    platform = Column(String, nullable=False)
    status = Column(String, nullable=False, default="queued", index=True)
    options_json = Column(Text, nullable=True)     # title, privacy, disclosure choices
    approved_at = Column(DateTime, nullable=True)  # TikTok Direct Post only
    next_attempt_at = Column(DateTime, nullable=False, index=True)
    claimed_at = Column(DateTime, nullable=True)
    processing_since = Column(DateTime, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    provider_ref = Column(String, nullable=True)   # container id, publish id, video urn
    external_id = Column(String, nullable=True)
    url = Column(String, nullable=True)
    error_code = Column(String, nullable=True)
    message = Column(Text, nullable=True)          # customer-safe sentence
    published_at = Column(DateTime, nullable=True)
    cancel_asked = Column(Boolean, nullable=False, default=False, server_default=false())  # Cancel pressed mid-send
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class ConnectFailure(Base):
    """The last try to connect a platform, when it failed. Gone once one succeeds."""
    __tablename__ = "connect_failures"
    __table_args__ = (UniqueConstraint("user_id", "platform", name="uq_connect_failure"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    platform = Column(String, nullable=False)      # the sign-in flow: facebook covers Instagram
    reason = Column(String, nullable=False)        # a key of friendly_connect.MESSAGES, never provider text
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class DataDeletionRequest(Base):
    __tablename__ = "data_deletion_requests"

    id = Column(Integer, primary_key=True)
    code = Column(String, unique=True, nullable=False, index=True)
    source = Column(String, nullable=False)        # facebook
    connections_deleted = Column(Integer, nullable=False, default=0)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class PendingFileDeletion(Base):
    """A stored file that still has to be removed. No link to a user on purpose:
    it must outlive the account whose deletion created it."""
    __tablename__ = "pending_file_deletions"

    id = Column(Integer, primary_key=True)
    storage_key = Column(String, nullable=False)
    claimed_at = Column(DateTime, nullable=True)   # last attempt, by any worker
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class EnvConfig(Base):
    """Runtime env-var overrides editable from the admin panel.

    Values stored here supersede `os.environ` for known keys; the helper in
    services/env_config.py falls back to the OS env when a row is empty.
    """
    __tablename__ = "env_configs"

    id = Column(Integer, primary_key=True)
    key = Column(String, unique=True, nullable=False, index=True)
    value = Column(Text, nullable=True)
    is_secret = Column(Boolean, default=False, nullable=False)
    is_locked = Column(Boolean, default=False, nullable=False)
    group_name = Column(String, default="other", nullable=False)
    description = Column(String, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_by_name = Column(String, nullable=True)


class HandoffToken(Base):
    """Single-use token minted by POST /internal/handoff, redeemed by
    GET /sso/consume. Hash-only -- see services/handoff.py."""
    __tablename__ = "handoff_tokens"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String, unique=True, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User", backref="handoff_tokens")


# --------------------------------------------------------------------------- #
# Idempotent migrations + seeds (run on every startup)
# --------------------------------------------------------------------------- #

KNOWN_ENV_KEYS = [
    ("APP_URL",                "core",    False, False, "Public base URL for OAuth callbacks and email links. No trailing slash."),
    ("ALLOWED_ORIGINS",        "core",    False, False, "Comma-separated CORS origins."),
    ("SECRET_KEY",             "core",    True,  True,  "JWT signing secret. Locked — rotate via deploy only (changing invalidates all sessions)."),
    ("DATABASE_URL",           "core",    True,  True,  "SQLAlchemy connection string. Locked — changing live would break the app."),
    ("TOKEN_ENCRYPTION_KEY",   "core",    True,  True,  "Fernet key for at-rest encryption of OAuth tokens. Locked — rotating without re-encrypting existing rows will lock you out of every social connection. Defaults to a value derived from SECRET_KEY when unset."),

    ("SMTP_HOST",              "email",   False, False, "SMTP server hostname (e.g. smtp.sendgrid.net)."),
    ("SMTP_PORT",              "email",   False, False, "SMTP port (587 for STARTTLS, 465 for SSL)."),
    ("SMTP_USERNAME",          "email",   False, False, "SMTP login username."),
    ("SMTP_PASSWORD",          "email",   True,  False, "SMTP login password."),
    ("FROM_EMAIL",             "email",   False, False, "Sender address used for verification, reset, and blast emails."),

    ("ANTHROPIC_API_KEY",      "ai",      True,  False, "Anthropic API key powering the AI campaign builder."),

    ("STRIPE_SECRET_KEY",      "billing", True,  False, "Stripe API secret key (server-side)."),
    ("STRIPE_PUBLISHABLE_KEY", "billing", False, False, "Stripe publishable key (safe for client-side)."),
    ("STRIPE_WEBHOOK_SECRET",  "billing", True,  False, "Stripe webhook signing secret for /webhooks/stripe."),
    ("MAX_BLAST_RECIPIENTS",  "billing", False, False, "Safety ceiling on recipients in one email blast. Same for everyone; not a plan limit."),

    ("META_APP_ID",            "social",  False, False, "Facebook/Meta developer app ID (used for Facebook + Instagram OAuth)."),
    ("META_APP_SECRET",        "social",  True,  False, "Facebook/Meta developer app secret."),
    ("META_OAUTH_REDIRECT",    "social",  False, False, "Facebook OAuth redirect URI registered with Meta. Must match exactly."),

    ("LINKEDIN_CLIENT_ID",     "social",  False, False, "LinkedIn OAuth 2.0 client ID."),
    ("LINKEDIN_CLIENT_SECRET", "social",  True,  False, "LinkedIn OAuth 2.0 client secret."),
    ("LINKEDIN_OAUTH_REDIRECT","social",  False, False, "LinkedIn OAuth redirect URI, e.g. https://yourhost/oauth/linkedin/callback"),

    ("TIKTOK_CLIENT_KEY",      "social",  False, False, "TikTok developer client key."),
    ("TIKTOK_CLIENT_SECRET",   "social",  True,  False, "TikTok developer client secret."),
    ("TIKTOK_OAUTH_REDIRECT",  "social",  False, False, "TikTok OAuth redirect URI, e.g. https://yourhost/oauth/tiktok/callback"),

    ("YOUTUBE_CLIENT_ID",      "social",  False, False, "Google OAuth 2.0 client ID for YouTube uploads. From Google Cloud Console → Credentials."),
    ("YOUTUBE_CLIENT_SECRET",  "social",  True,  False, "Google OAuth 2.0 client secret."),
    ("YOUTUBE_OAUTH_REDIRECT", "social",  False, False, "YouTube OAuth redirect URI, e.g. https://yourhost/oauth/youtube/callback"),

    ("GOOGLE_AUTH_CLIENT_ID",     "auth",   False, False, "Google OAuth client ID for Sign in with Google (account auth, NOT YouTube uploads). If blank, falls back to YOUTUBE_CLIENT_ID. From Google Cloud Console → Credentials."),
    ("GOOGLE_AUTH_CLIENT_SECRET", "auth",   True,  False, "Google OAuth client secret for Sign in with Google. Falls back to YOUTUBE_CLIENT_SECRET if blank."),
    ("GOOGLE_AUTH_REDIRECT",      "auth",   False, False, "Sign in with Google redirect URI, e.g. https://yourhost/oauth/google/callback. Must be registered in Google Cloud Console alongside the YouTube redirect."),
    ("GOOTIER_INTERNAL_KEY",      "auth",   True,  False, "Shared secret the Backoffice presents as X-Internal-Key on POST /internal/handoff. Empty = the endpoint fails closed (401 on every call)."),
    ("GOOTIER_MCP_INTERNAL_KEY",  "auth",   True,  False, "Shared secret the Gootier-MCP-Server presents as X-Internal-Key on POST /internal/mcp/*. Empty = every MCP route fails closed (401 on every call)."),
    ("MCP_SERVER_INTERNAL_KEY",   "auth",   True,  False, "Second shared secret, presented by the MCP Server as X-Internal-Key on POST /internal/mcp/*. Empty = not accepted."),
    ("GOOTIER_MCP_URL",           "integrations", False, False, "Base URL of the Gootier MCP (Connect your AI). Empty = the link is hidden."),
    ("GOOTIER_HANDOFF_KEY",       "auth",   True,  False, "Shared secret Gootier presents to the Gootier MCP's /internal/handoff. Empty = the link is hidden."),
    ("BACKOFFICE_BILLING_URL",    "billing", False, False, "Backoffice token purchase page, sent as purchase_url to MCP callers linked to the Backoffice."),

    ("META_LOGIN_CONFIG_ID",   "social",  False, False, "Facebook Login for Business configuration ID. When set, it replaces the permission list in the sign-in link."),
    ("TIKTOK_SCOPES",          "social",  False, False, "TikTok permissions to ask for. Default user.info.basic,video.upload. Add video.publish only after TikTok approves it."),
    ("OPEN_PLATFORMS",         "social",  False, False, "Platforms customers may connect, comma separated: facebook,instagram,linkedin,youtube,tiktok. Default linkedin. The rest say Coming soon; administrators can always connect."),
    ("TIKTOK_POST_MODE",       "social",  False, False, "inbox (default) sends a draft to the customer's TikTok inbox. direct posts it after the customer approves; only after TikTok's audit."),
    ("MEDIA_BUCKET",           "core",    False, False, "Private S3 bucket for customers' pictures and videos."),
    ("MEDIA_BUCKET_REGION",    "core",    False, False, "Region of MEDIA_BUCKET. Default us-east-1."),

    ("FAL_API_KEY",            "ai",      True,  False, "fal.ai API key powering image + video generation."),
]


def _column_exists(conn, table: str, column: str) -> bool:
    inspector = inspect(conn)
    if table not in inspector.get_table_names():
        return False
    return column in {c["name"] for c in inspector.get_columns(table)}


def _safe_add_column(conn, table: str, column: str, ddl_type: str) -> None:
    """Race-safe `ALTER TABLE table ADD COLUMN column ddl_type`.

    Postgres 9.6+ supports `ADD COLUMN IF NOT EXISTS` — use it directly.
    SQLite (which doesn't) is single-process so the existence check is safe.
    """
    if conn.dialect.name == "postgresql":
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl_type}"))
    else:
        if not _column_exists(conn, table, column):
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))


def _upgrade_users(conn):
    _safe_add_column(conn, "users", "stripe_customer_id",        "VARCHAR")
    _safe_add_column(conn, "users", "subscribed_until",          "TIMESTAMP")
    _safe_add_column(conn, "users", "reset_token",               "VARCHAR")
    _safe_add_column(conn, "users", "reset_token_expires_at",    "TIMESTAMP")
    _safe_add_column(conn, "users", "verify_token",              "VARCHAR")
    _safe_add_column(conn, "users", "verify_token_expires_at",   "TIMESTAMP")
    _safe_add_column(conn, "users", "calendar_token",            "VARCHAR")
    _safe_add_column(conn, "users", "google_sub",                "VARCHAR")
    _safe_add_column(conn, "users", "jhome_sub",                 "VARCHAR")
    _safe_add_column(conn, "users", "referral_code",             "VARCHAR")
    _safe_add_column(conn, "users", "jts_wallet_id",             "INTEGER")
    _safe_add_column(conn, "users", "session_epoch",             "INTEGER NOT NULL DEFAULT 0")


def _upgrade_social_connections(conn):
    _safe_add_column(conn, "social_connections", "refresh_token", "TEXT")
    _safe_add_column(conn, "social_connections", "status", "VARCHAR NOT NULL DEFAULT 'active'")
    _safe_add_column(conn, "social_connections", "status_reason", "VARCHAR")
    _safe_add_column(conn, "social_connections", "scopes", "TEXT")
    _safe_add_column(conn, "social_connections", "refresh_expires_at", "TIMESTAMP")
    _safe_add_column(conn, "social_connections", "provider_user_id", "VARCHAR")
    _safe_add_column(conn, "social_connections", "expiry_notice_at", "TIMESTAMP")
    # create_all never adds an index to a table that already exists.
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_social_connections_provider_user_id "
                      "ON social_connections (provider_user_id)"))
    # LinkedIn tokens last 60 days and older rows recorded no expiry.
    conn.execute(text(
        "UPDATE social_connections SET status='needs_reconnect', status_reason='expired' "
        "WHERE platform='linkedin' AND expires_at IS NULL AND status='active' AND is_active"))


def _upgrade_media(conn):
    _safe_add_column(conn, "social_posts", "video_url",            "VARCHAR")
    _safe_add_column(conn, "social_posts", "image_job_id",         "INTEGER")
    _safe_add_column(conn, "social_posts", "video_job_id",         "INTEGER")
    _safe_add_column(conn, "media_jobs",   "webhook_token",        "VARCHAR")
    _safe_add_column(conn, "media_jobs",   "compose_meta_json",    "TEXT")
    _safe_add_column(conn, "social_posts", "analytics_json",       "TEXT")
    _safe_add_column(conn, "social_posts", "analytics_fetched_at", "TIMESTAMP")
    _safe_add_column(conn, "email_blasts", "claimed_at",           "TIMESTAMP")
    _safe_add_column(conn, "post_targets", "cancel_asked",         "BOOLEAN NOT NULL DEFAULT FALSE")


def _seed_env_configs(db) -> None:
    """Ensure a row exists for every KNOWN_ENV_KEYS entry. Doesn't overwrite
    user-edited values. Pulls initial value from os.environ on first seed.

    Multi-worker safe: each row is committed in its own transaction, and a
    UniqueViolation from a racing worker is caught + rolled back rather than
    nuking the whole startup (which is what brought down the previous deploy
    when two gunicorn workers both tried to seed fresh env keys at once).
    """
    import os as _os
    from sqlalchemy.exc import IntegrityError

    for key, group, is_secret, is_locked, desc in KNOWN_ENV_KEYS:
        try:
            existing = db.query(EnvConfig).filter(EnvConfig.key == key).first()
            if existing:
                # Refresh metadata (description / group / locked / secret) in
                # case we change them in code — but never overwrite the value.
                existing.group_name = group
                existing.is_secret = is_secret
                existing.is_locked = is_locked
                existing.description = desc
            else:
                db.add(EnvConfig(
                    key=key,
                    value=_os.getenv(key, "") or None,
                    is_secret=is_secret,
                    is_locked=is_locked,
                    group_name=group,
                    description=desc,
                ))
            db.commit()
        except IntegrityError:
            # A sibling worker won the race for this key. Rollback our pending
            # insert and move on — the row exists, that's what we wanted.
            db.rollback()
            continue
        except Exception:
            db.rollback()
            raise


_CLIENT_OPEN_PERMS = ("marketing.view", "marketing.social_connect", "marketing.social_post",
                      "marketing.email_blast", "marketing.ai_generate")


def _seed_role_configs(db) -> None:
    """Seed role permissions. Gootier is tokens-only: every feature is open to
    clients, so their marketing perms are forced True (an old explicit False
    from the plan era is overwritten). Other roles keep admin edits."""
    from sqlalchemy.exc import IntegrityError
    defaults = {
        "admin":      {"marketing.view": True, "marketing.email_blast": True, "marketing.social_post": True, "marketing.ai_generate": True, "admin.view": True},
        "marketing":  {"marketing.view": True, "marketing.email_blast": True, "marketing.social_post": True, "marketing.ai_generate": True},
        "tech":       {"admin.view": True},
        "strategist": {},
        "client":     {k: True for k in _CLIENT_OPEN_PERMS},
    }
    for role, perms in defaults.items():
        try:
            existing = db.query(RoleConfig).filter(RoleConfig.role == role).first()
            if existing is None:
                db.add(RoleConfig(role=role, perms_json=json.dumps(perms)))
            else:
                current = existing.perms_dict()
                for k, v in perms.items():
                    if role == "client":
                        current[k] = v
                    else:
                        current.setdefault(k, v)
                existing.perms_json = json.dumps(current)
            db.commit()
        except IntegrityError:
            db.rollback()
            continue


def _create_tables() -> None:
    """create_all looks first and creates second, so two workers starting on a
    deploy that adds a table can both try. The loser looks again and finds it."""
    for attempt in range(5):
        try:
            Base.metadata.create_all(bind=engine)
            return
        except (IntegrityError, ProgrammingError):
            if attempt == 4:
                raise
            time.sleep(0.5)


def init_db() -> None:
    """Race-safe migrations + seeds.

    The advisory-lock approach I tried earlier hung Railway healthchecks for
    reasons I couldn't pin down without dashboard access, so we go simpler:
    every individual step is idempotent on its own.

      * `Base.metadata.create_all` is already idempotent (CREATE TABLE IF NOT
        EXISTS under the hood).
      * `_safe_add_column` uses Postgres's native `ADD COLUMN IF NOT EXISTS`,
        which is safe to run concurrently.
      * Each seed wraps its per-row insert in try/except IntegrityError so a
        worker that loses a unique-key race just rolls back its insert and
        continues — the row exists, which is the post-condition we wanted.
    """
    print("[init_db] starting", flush=True)
    _create_tables()
    print("[init_db] create_all done", flush=True)
    with engine.begin() as conn:
        _upgrade_users(conn)
        _upgrade_social_connections(conn)
        _upgrade_media(conn)
    print("[init_db] migrations done", flush=True)
    from database import SessionLocal
    db = SessionLocal()
    try:
        _seed_role_configs(db)
        _seed_env_configs(db)
        _encrypt_existing_tokens(db)
    finally:
        db.close()
    print("[init_db] complete", flush=True)


def _encrypt_existing_tokens(db) -> None:
    """One-shot: rewrite any plaintext access_token / refresh_token rows so they
    pick up the encrypted prefix. Safe to run repeatedly — encrypt() is idempotent."""
    try:
        from services.secrets import PREFIX
    except Exception:
        return  # cryptography not available — skip
    rows = db.query(SocialConnection).all()
    touched = 0
    for r in rows:
        # The TypeDecorator decrypts on read, so r.access_token is plaintext
        # regardless of what's stored. Setting it back through process_bind_param
        # will encrypt + persist.
        if r.access_token:
            r.access_token = r.access_token  # noqa — triggers TypeDecorator on commit
            touched += 1
        if r.refresh_token:
            r.refresh_token = r.refresh_token  # noqa — same
    if touched:
        db.commit()


def log_action(db, user: Optional[User], action: str, entity_type: str = None,
               entity_id: str = None, detail: str = None) -> None:
    db.add(ActionLog(
        user_id=user.id if user else None,
        user_name=user.username if user else None,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        detail=detail,
    ))
    db.commit()
