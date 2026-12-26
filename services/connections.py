"""The only code that creates, refreshes, retires or erases a social connection."""
import asyncio
import html
import json
import logging
from datetime import datetime, timedelta
from typing import Iterable, Optional

import httpx
from sqlalchemy.orm import Session

from models import PostTarget, SocialConnection, SocialPost, User
from services.email_utils import send_blast_email
from services.env_config import get_env
from services.provider_faults import classify
from services.secrets import pinned_key

logger = logging.getLogger("gootier.connections")
YT_TOKEN = "https://oauth2.googleapis.com/token"
TT_TOKEN = "https://open.tiktokapis.com/v2/oauth/token/"
YT_REVOKE = "https://oauth2.googleapis.com/revoke"
TT_REVOKE = "https://open.tiktokapis.com/v2/oauth/revoke/"
LABELS = {"facebook": "Facebook", "instagram": "Instagram", "linkedin": "LinkedIn", "youtube": "YouTube", "tiktok": "TikTok"}
NOTICE_DAYS = 7
REFRESH_EARLY = {"youtube": timedelta(minutes=2), "tiktok": timedelta(minutes=10)}


class ReconnectNeeded(Exception):
    final = False       # True: the platform also says this post failed

    def __init__(self, reason: str = "expired"):
        super().__init__(reason)
        self.reason = reason


class RenewalFailed(httpx.HTTPError):
    """Busy provider, unreadable answer or our own app settings: try again later.
    The customer's connection is fine and stays as it is."""

    def __init__(self, message: str, setup_code: str = ""):
        super().__init__(message)
        self.setup_code = setup_code        # set when our own settings are the reason


def upsert(db: Session, user: User, *, platform: str, external_id: str, name: str, access_token: str,
           refresh_token: Optional[str] = None, expires_at: Optional[datetime] = None,
           refresh_expires_at: Optional[datetime] = None, scopes: Iterable[str] = (),
           provider_user_id: Optional[str] = None) -> SocialConnection:
    """Create or renew. The caller commits."""
    conn = db.query(SocialConnection).filter(
        SocialConnection.user_id == user.id, SocialConnection.platform == platform,
        SocialConnection.page_id == external_id).first()
    if conn is None:
        conn = SocialConnection(user_id=user.id, platform=platform, page_id=external_id,
                                account_name=name, access_token=access_token)
        db.add(conn)
    conn.account_name = name
    conn.access_token = access_token
    if refresh_token:                       # Google omits it on some renewals: keep the old one
        conn.refresh_token = refresh_token
        conn.refresh_expires_at = refresh_expires_at
    conn.expires_at = expires_at
    conn.scopes = ",".join(sorted(scopes))
    conn.provider_user_id = provider_user_id
    conn.is_active = True
    conn.status, conn.status_reason, conn.expiry_notice_at = "active", None, None
    return conn


def mark_needs_reconnect(db: Session, conn: SocialConnection, reason: str) -> None:
    conn.status, conn.status_reason = "needs_reconnect", reason
    db.commit()


def erase(conn: SocialConnection) -> None:
    """Forget the credentials. The row stays so old posts still name the channel."""
    conn.access_token = ""                  # NOT NULL column
    conn.refresh_token = None
    conn.expires_at = conn.refresh_expires_at = None
    conn.is_active = False
    conn.status, conn.status_reason = "disconnected", None


def _forget_youtube(db: Session, conn: SocialConnection) -> None:
    """The privacy page promises that stored YouTube data goes after a disconnect:
    the channel's name and ID, and the video IDs and links of what was published."""
    conn.account_name, conn.page_id = "YouTube channel", None
    db.query(PostTarget).filter(PostTarget.connection_id == conn.id).update(
        {"external_id": None, "url": None, "provider_ref": None})
    for post in db.query(SocialPost).filter(SocialPost.user_id == conn.user_id,
                                            SocialPost.publish_results.isnot(None)):
        results = json.loads(post.publish_results)
        entry = results.get(str(conn.id))
        if entry:
            results[str(conn.id)] = {k: entry[k] for k in ("success", "platform") if k in entry}
            post.publish_results = json.dumps(results)


async def disconnect(db: Session, conn: SocialConnection) -> None:
    """Ask the platform to cancel the access, then forget it whatever it answered.
    Facebook, Instagram and LinkedIn offer no call for the tokens we hold."""
    try:
        async with _new_client() as client:
            if conn.platform == "youtube" and conn.access_token:
                await client.post(YT_REVOKE, data={"token": conn.refresh_token or conn.access_token})
            elif conn.platform == "tiktok" and conn.access_token:
                await client.post(TT_REVOKE, data={"client_key": get_env("TIKTOK_CLIENT_KEY", db=db),
                                                   "client_secret": get_env("TIKTOK_CLIENT_SECRET", db=db),
                                                   "token": conn.access_token})
    except Exception as exc:            # whatever goes wrong, the customer's tokens still go
        logger.warning("revoke failed for connection %s: %s", conn.id, type(exc).__name__)
    erase(conn)
    if conn.platform == "youtube":
        _forget_youtube(db, conn)
    db.commit()


def lapses_at(conn: SocialConnection) -> Optional[datetime]:
    """When the customer has to sign in again, if we know. YouTube and TikTok
    access tokens renew themselves, so their short expiry does not count."""
    return conn.expires_at if conn.platform == "linkedin" else conn.refresh_expires_at


def expiry_pass(db: Session, now: Optional[datetime] = None) -> int:
    """Flags lapsed connections and emails each customer once, a week ahead."""
    now, told = now or datetime.utcnow(), 0
    rows = db.query(SocialConnection).filter(SocialConnection.is_active.is_(True), SocialConnection.status == "active").all()
    for conn in rows:
        lapses = lapses_at(conn)
        if lapses is None or lapses > now + timedelta(days=NOTICE_DAYS):
            continue
        if lapses <= now:
            conn.status, conn.status_reason = "needs_reconnect", "expired"
        claimed = db.query(SocialConnection).filter(        # two workers run this pass
            SocialConnection.id == conn.id, SocialConnection.expiry_notice_at.is_(None),
        ).update({"expiry_notice_at": now}, synchronize_session=False)
        db.commit()
        owner = db.get(User, conn.user_id)
        if claimed != 1 or not owner.is_active:
            continue
        label, name = LABELS[conn.platform], html.escape(conn.account_name)
        url = f"{get_env('APP_URL', '', db=db).rstrip('/')}/connections?connect={conn.platform}"
        send_blast_email(f"Reconnect {label} to keep posting",
                         f"<p>{label} asks you to sign in again from time to time. The connection for {name} "
                         f"{'has ended' if lapses <= now else 'ends on ' + lapses.strftime('%B %d')}.</p>"
                         f'<p><a href="{html.escape(url)}">Reconnect {label}</a>. It takes under a minute, and your scheduled posts stay in place.</p>',
                         [owner.email])
        told += 1
    return told


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20.0)


async def fresh_token(db: Session, conn_id: int) -> str:
    """A token good for the next few minutes, or ReconnectNeeded. Commits `db`.

    The renewal runs on its own thread, loop and session. It holds a row lock across
    a network call, and anything else touching the row waits for that lock without
    yielding: on the same event loop, neither side could ever move again.
    """
    db.commit()
    bind = db.get_bind()
    return await asyncio.to_thread(lambda: asyncio.run(_renew(bind, conn_id)))


async def _renew(bind, conn_id: int) -> str:
    """The row is locked for the whole refresh. TikTok kills the old refresh token as
    soon as it is used, so two workers refreshing together would lose the account.
    """
    with Session(bind=bind, autoflush=False) as db, pinned_key(db):
        rotated = False
        conn = (db.query(SocialConnection).filter(SocialConnection.id == conn_id)
                .with_for_update().populate_existing().one())
        try:
            if not conn.is_active or conn.status != "active" or not conn.access_token:
                raise ReconnectNeeded(conn.status_reason or "expired")
            now = datetime.utcnow()
            early = REFRESH_EARLY.get(conn.platform, timedelta(0))
            if conn.expires_at is None or conn.expires_at > now + early:
                return conn.access_token
            if conn.platform not in REFRESH_EARLY or not conn.refresh_token:
                raise ReconnectNeeded("expired")
            if conn.platform == "youtube":
                url, data = YT_TOKEN, {"client_id": get_env("YOUTUBE_CLIENT_ID", db=db),
                                       "client_secret": get_env("YOUTUBE_CLIENT_SECRET", db=db)}
            else:
                url, data = TT_TOKEN, {"client_key": get_env("TIKTOK_CLIENT_KEY", db=db),
                                       "client_secret": get_env("TIKTOK_CLIENT_SECRET", db=db)}
            async with _new_client() as client:
                resp = await client.post(url, data={**data, "grant_type": "refresh_token",
                                                    "refresh_token": conn.refresh_token})
            if resp.status_code >= 500:
                resp.raise_for_status()         # the provider is down: retry later, keep the account
            try:
                body = resp.json()
            except ValueError:
                body = None
            body = body if isinstance(body, dict) else {}
            # invalid_grant is how Google and TikTok say the refresh token is expired or
            # revoked (TikTok sometimes with HTTP 200). Anything else may be our fault.
            if body.get("error") == "invalid_grant":
                logger.warning("refresh refused for connection %s: invalid_grant", conn.id)
                raise ReconnectNeeded("expired")
            if resp.status_code != 200 or not body.get("access_token"):
                logger.warning("refresh failed for connection %s: status %s %.40r",
                               conn.id, resp.status_code, body.get("error"))
                kind, code = classify(resp, conn.platform)
                raise RenewalFailed(f"status {resp.status_code}", code if kind == "setup" else "")
            conn.access_token = body["access_token"]
            conn.expires_at = now + timedelta(seconds=int(body.get("expires_in") or 3600))
            if body.get("refresh_token"):
                conn.refresh_token = body["refresh_token"]
                rotated = True
            if body.get("refresh_expires_in"):
                conn.refresh_expires_at = now + timedelta(seconds=int(body["refresh_expires_in"]))
            return conn.access_token
        except ReconnectNeeded as exc:
            if conn.is_active:
                conn.status, conn.status_reason = "needs_reconnect", exc.reason
            raise
        finally:
            try:
                db.commit()                     # saves any change and releases the lock
            except Exception as exc:
                if rotated:                     # TikTok has already retired the old one
                    logger.error("connection %s: the new refresh token could not be saved (%s); "
                                 "the customer may have to reconnect", conn_id, type(exc).__name__)
                raise
