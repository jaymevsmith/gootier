"""Creating, changing and describing posts. Compose, the campaign builder and AI
assistants all come through here, so they follow the same rules."""
import json
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import SessionLocal
from models import PostTarget, SocialConnection, SocialPost, User
from services.env_config import get_env
from services.friendly_connect import describe as describe_error
from services.media_library import MediaProblem, find_owned, import_from_url, public_url
from services.publishing import engine

logger = logging.getLogger("gootier.posts")
WAITING = ("queued", "needs_approval")
# Not retryable: the post may already be live, so sending again could double it.
UNSURE = {"outcome_unknown", "timeout"}
SAYS = {"queued": "Scheduled", "publishing": "Sending", "processing": "Processing", "needs_approval": "Needs your approval",
        "published": "Published", "delivered": "Sent to your TikTok inbox", "failed": "Not published", "cancelled": "Cancelled"}


class PostProblem(ValueError):
    """`problems` are sentences for the customer; `code` is for programs."""

    def __init__(self, problems: list[str], code: str = "post_problems"):
        super().__init__(" ".join(problems))
        self.problems, self.code = problems, code


def owned_connections(db: Session, user: User, ids: list[int]) -> list[SocialConnection]:
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise PostProblem(["Choose at least one channel."], "invalid_connections")
    rows = db.query(SocialConnection).filter(SocialConnection.id.in_(ids), SocialConnection.user_id == user.id,
                                             SocialConnection.is_active.is_(True)).order_by(SocialConnection.id).all()
    if len(rows) != len(ids):
        raise PostProblem(["One or more connections invalid"], "invalid_connections")
    return rows


def _clean(options: dict) -> dict:
    """Only YouTube takes choices here, each of its own type. TikTok's come from the
    approval screen alone: TikTok wants the person, not a program, to make them."""
    sent = options.get("youtube") or {}
    types = {"title": str, "privacy": str, "made_for_kids": bool, "ai_generated": bool}
    return {"youtube": {k: v for k, v in sent.items() if k in types and isinstance(v, types[k])}}


async def _file(db: Session, user: User, url: Optional[str], kind: str):
    if not url:
        return None
    try:
        media = find_owned(db, user.id, url) or await import_from_url(db, user, url)
    except MediaProblem as exc:
        raise PostProblem([str(exc)], "media")
    if media.kind != kind:
        raise PostProblem([f"That link is a {media.kind}, not {'an image' if kind == 'image' else 'a video'}."], "media")
    return media


async def create_post(db: Session, user: User, *, text: str, connection_ids: list[int], image_url: Optional[str] = None,
                      video_url: Optional[str] = None, link_url: Optional[str] = None,
                      scheduled_at: Optional[datetime] = None, options: Optional[dict] = None) -> SocialPost:
    """Saves the post with one target per channel, or raises PostProblem and saves nothing.
    `scheduled_at` is naive UTC; None means now, and the caller then runs `send_now`."""
    conns, options = owned_connections(db, user, connection_ids), _clean(options or {})
    image, video = await _file(db, user, image_url, "image"), await _file(db, user, video_url, "video")
    problems = engine.validate(conns, text=text, link_url=link_url, image=image, video=video, options=options)
    if problems:
        raise PostProblem(problems)
    post = SocialPost(user_id=user.id, content=text, link_url=link_url, scheduled_at=scheduled_at, status="pending",
                      image_url=public_url(image, db) if image else None, video_url=public_url(video, db) if video else None,
                      connection_ids=",".join(str(c.id) for c in conns))
    db.add(post)
    db.flush()
    engine.create_targets(db, post, conns, options)
    db.commit()
    return post


async def send_now(post_id: int) -> None:
    """Background task: do not make the customer wait for the next scheduler tick.
    Safe beside the scheduler, because each target is claimed first."""
    db = SessionLocal()
    try:
        ids = [i for (i,) in db.query(PostTarget.id).filter(PostTarget.post_id == post_id, PostTarget.status == "queued")]
        for target_id in ids:
            try:
                await engine.run_target(db, target_id, "queued")
            except Exception as exc:            # the scheduler looks again; the other channels still go now
                db.rollback()
                logger.error("could not send target %s: %s", target_id, describe_error(exc))
    finally:
        db.close()


def reschedule(db: Session, post: SocialPost, when: datetime) -> None:
    """Moves what has not been sent yet. The caller has checked the owner and the time."""
    post.scheduled_at = when
    db.query(PostTarget).filter(PostTarget.post_id == post.id, PostTarget.status.in_(WAITING)).update(
        {"next_attempt_at": when}, synchronize_session=False)
    db.commit()


def cancel(db: Session, post: SocialPost) -> int:
    """Cancels the channels that have not been sent. Returns how many."""
    # A channel being sent right now is only marked: if it comes back unsent it is not tried
    # again. The mark comes first, so its worker cannot slip in between the two updates.
    mine = db.query(PostTarget).filter(PostTarget.post_id == post.id)
    mine.filter(PostTarget.status.in_(WAITING + ("publishing", "processing"))).update(
        {"cancel_asked": True}, synchronize_session=False)
    stopped = mine.filter(PostTarget.status.in_(WAITING)).update({"status": "cancelled"}, synchronize_session=False)
    if stopped:
        db.commit()
    else:
        db.rollback()      # "already sent" is the answer, so nothing may change
    if stopped:
        engine.rollup(db, post)
    elif not db.query(PostTarget.id).filter(PostTarget.post_id == post.id).first():
        stopped = db.query(SocialPost).filter(SocialPost.id == post.id, SocialPost.status == "pending").update(
            {"status": "cancelled"}, synchronize_session=False)       # from before targets, not adopted yet
        db.commit()
    return stopped


def can_retry(target: PostTarget) -> bool:
    return target.status == "failed" and target.error_code not in UNSURE


def retry(db: Session, post: SocialPost, target: PostTarget) -> bool:
    if not can_retry(target):
        return False
    # The post opens again in the same transaction: a finished post with a waiting
    # channel is what reconcile() takes for the previous version's work.
    db.query(SocialPost).filter(SocialPost.id == post.id).update({"status": "publishing"}, synchronize_session=False)
    changed = db.query(PostTarget).filter(PostTarget.id == target.id, PostTarget.status == "failed").update(
        {"status": "queued", "attempts": 0, "next_attempt_at": datetime.utcnow(), "error_code": None, "message": None,
         "provider_ref": None, "processing_since": None, "cancel_asked": False}, synchronize_session=False)
    if changed != 1:
        db.rollback()
        return False
    db.commit()
    engine.rollup(db, post)
    return True


def approve(db: Session, post: SocialPost, target: PostTarget, choices: dict) -> bool:
    """Stores the customer's own TikTok choices and lets the target go out at its time."""
    now = datetime.utcnow()
    changed = db.query(PostTarget).filter(PostTarget.id == target.id, PostTarget.status == "needs_approval").update(
        {"status": "queued", "options_json": json.dumps(choices), "approved_at": now, "error_code": None, "message": None,
         "next_attempt_at": max(post.scheduled_at or now, now)}, synchronize_session=False)
    db.commit()
    engine.rollup(db, post)
    return changed == 1


def describe(db: Session, post: SocialPost) -> dict:
    """One post as pages and assistants show it: a line per channel."""
    base = get_env("APP_URL", "", db=db).rstrip("/")
    rows = db.query(PostTarget, SocialConnection).join(SocialConnection, SocialConnection.id == PostTarget.connection_id).filter(
        PostTarget.post_id == post.id).order_by(PostTarget.id).all()
    channels = [{
        "target_id": t.id, "platform": t.platform, "account": c.account_name, "status": t.status, "label": SAYS[t.status],
        "message": t.message if t.status not in ("published", "cancelled") or t.error_code == "already_there" else None,
        "url": t.url, "code": t.error_code, "can_retry": can_retry(t),
        "approve_url": f"{base}/posts/{post.id}/tiktok/{t.id}" if t.status == "needs_approval" else None,
    } for t, c in rows]
    note = None
    if not rows and post.status in ("published", "partial", "failed"):
        channels = _old_channels(db, post)
        if not channels:
            note = "Every channel chosen for this post was disconnected, so it was not published."
    return {"id": post.id, "status": post.status, "text": post.content, "image_url": post.image_url,
            "video_url": post.video_url, "note": note,
            "scheduled_at": f"{post.scheduled_at.isoformat()}Z" if post.scheduled_at else None, "channels": channels}


def _old_channels(db: Session, post: SocialPost) -> list[dict]:
    """Channel lines for a post sent before targets existed, from what was saved then."""
    mine = {str(c.id): c for c in db.query(SocialConnection).filter(SocialConnection.user_id == post.user_id)}
    out = []
    for key, entry in engine.old_results(post).items():
        if key not in mine or not isinstance(entry, dict):
            continue
        conn = mine[key]
        got = engine.old_outcome(entry, conn.platform)
        out.append({"target_id": None, "platform": conn.platform, "account": conn.account_name,
                    "status": got["status"], "label": SAYS[got["status"]], "message": got["message"],
                    "url": got["url"], "code": got["error_code"], "can_retry": False, "approve_url": None})
    return out


def adopt_old_posts(db: Session, now: Optional[datetime] = None) -> int:
    """Gives posts saved by the previous version their targets. Runs at every tick, as
    that version may still be taking posts while this one starts, or after a rollback."""
    now = now or datetime.utcnow()
    # A post with no time was sent inside the request that made it. While it is young that
    # request may still be running, so it is left alone.
    rows = db.query(SocialPost).filter(
        SocialPost.status == "pending", ~SocialPost.id.in_(db.query(PostTarget.post_id)),
        SocialPost.scheduled_at.isnot(None) | (SocialPost.created_at < now - engine.STALE_AFTER)).all()
    adopted = 0
    for post in rows:
        ids = [int(x) for x in (post.connection_ids or "").split(",") if x.strip().isdigit()]
        # Disconnected channels too: each gets its own line saying it missed the post.
        conns = db.query(SocialConnection).filter(SocialConnection.id.in_(ids), SocialConnection.user_id == post.user_id).all()
        try:
            if not conns:
                post.status, post.publish_results = "failed", json.dumps({"error": "No active connections"})
                db.commit()
                continue
            # What the previous version sent to YouTube without asking.
            title = post.content.replace("<", "").replace(">", "").strip()[:100] or "Gootier upload"
            engine.create_targets(db, post, conns, {"youtube": {"title": title, "privacy": "public", "made_for_kids": False}})
            if post.scheduled_at is None:       # never to be sent without the customer asking
                db.flush()
                code, message = "outcome_unknown", engine.UNKNOWN
                if post.ai_generated:           # the campaign builder never sent these
                    code, message = "not_sent", "This post had no time set, so it was never sent. Try again sends it now."
                db.query(PostTarget).filter(PostTarget.post_id == post.id).update(
                    {"status": "failed", "error_code": code, "message": message}, synchronize_session=False)
                db.commit()
                engine.rollup(db, post)
            db.commit()
            adopted += 1
        except IntegrityError:      # the other worker started at the same moment
            db.rollback()
    return adopted
