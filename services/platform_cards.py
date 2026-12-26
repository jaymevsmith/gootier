"""What the Connections page says about each platform."""
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from models import SocialConnection, User
from services import connect_notices
from services.connections import NOTICE_DAYS, lapses_at
from services.env_config import get_env
from services.friendly_connect import sentence

META_STEPS = [
    "Make sure you manage a Facebook Page. Gootier posts to Pages, not personal profiles.",
    "For Instagram, switch the account to Business or Creator and link it to that Page.",
    "Choose Connect, sign in to Facebook, and pick the Page and the Instagram account.",
    "Leave every permission on, then finish.",
]
PLATFORMS = [
    ("facebook", "Facebook", "fab fa-facebook", "META_APP_ID", "/oauth/facebook/start",
     "Posts, pictures and videos on the Pages you manage.", META_STEPS),
    ("instagram", "Instagram", "fab fa-instagram", "META_APP_ID", "/oauth/facebook/start",
     "Pictures and Reels on a Business or Creator account. Connects together with Facebook.", META_STEPS),
    ("linkedin", "LinkedIn", "fab fa-linkedin", "LINKEDIN_CLIENT_ID", "/oauth/linkedin/start",
     "Posts, pictures and videos on your personal profile. Company Pages are not available yet.",
     ["Choose Connect and sign in to LinkedIn.", "Choose Allow.", "LinkedIn asks you to do this again every 60 days. We email you a week before."]),
    ("youtube", "YouTube", "fab fa-youtube", "YOUTUBE_CLIENT_ID", "/oauth/youtube/start",
     "Videos on your channel, with the title and audience you choose. By connecting you agree to the YouTube Terms of Service.",
     ["Make sure your Google account has a YouTube channel.", "Choose Connect and pick that account.", "Leave both YouTube boxes ticked, then continue."]),
    ("tiktok", "TikTok", "fab fa-tiktok", "TIKTOK_CLIENT_KEY", "/oauth/tiktok/start",
     "Videos and pictures sent to your TikTok, where you finish and post them.",
     ["Choose Connect and sign in to TikTok.", "Leave every permission on and choose Continue.", "When a post is due, open TikTok and tap the notification to post it."]),
]
VIDEO = {"facebook": "meta", "instagram": "meta"}
FLOW = {"instagram": "facebook"}        # Instagram is connected by signing in with Facebook


def open_platforms(db: Session, user: User) -> set[str]:
    """Platforms customers may connect. The rest say Coming soon, except to
    administrators, who need them for testing and for the review recordings."""
    if user.has_role("admin"):
        return {p[0] for p in PLATFORMS}
    return {p.strip() for p in get_env("OPEN_PLATFORMS", "linkedin", db=db).split(",")}


def may_connect(db: Session, user: User, platform: str) -> bool:
    """OPEN_PLATFORMS limits new connections only: someone already connected can always
    sign in again, or their posts would stop when the sign-in ends."""
    group = {"facebook", "instagram"} if platform in ("facebook", "instagram") else {platform}
    if group & open_platforms(db, user):
        return True
    return db.query(SocialConnection.id).filter(
        SocialConnection.user_id == user.id, SocialConnection.platform.in_(group),
        SocialConnection.is_active.is_(True)).first() is not None


def _account(conn: SocialConnection, now: datetime) -> dict:
    lapses = lapses_at(conn)
    if conn.status != "active":      # status_reason is a code, never something to print
        state = "reconnect"
        says = ("Your sign-in for this account has ended." if conn.status_reason == "expired"
                else "This account needs signing in again.")
    elif lapses and lapses <= now + timedelta(days=NOTICE_DAYS):
        state, says = "expiring", f"Connected until {lapses.strftime('%B %d')}. Reconnect now to keep posting."
    else:
        state, says = "connected", "Connected"
    return {"id": conn.id, "name": conn.account_name, "state": state, "says": says}


def cards(db: Session, user: User) -> list[dict]:
    now, allowed = datetime.utcnow(), open_platforms(db, user)
    rows = db.query(SocialConnection).filter(SocialConnection.user_id == user.id, SocialConnection.is_active.is_(True)).order_by(
        SocialConnection.id).all()
    failed = connect_notices.reasons(db, user.id)
    out = []
    for key, label, icon, env, start, does, steps in PLATFORMS:
        accounts = [_account(c, now) for c in rows if c.platform == key]
        video = f"/static/videos/connect-{VIDEO.get(key, key)}"
        out.append({"key": key, "label": label, "icon": icon, "start": start, "does": does, "steps": steps, "accounts": accounts,
                    "open": (key in allowed or bool(accounts)) and bool(get_env(env, "", db=db)), "lapsed": any(a["state"] == "reconnect" for a in accounts),
                    "failed": sentence(flow, failed[flow]) if (flow := FLOW.get(key, key)) in failed else None,
                    "video": video if Path(f".{video}.mp4").exists() else None})
    return out
