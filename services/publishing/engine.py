"""Claims, sends, checks and records post targets. The only caller of the platform modules."""
import json
import logging
from datetime import datetime, timedelta
from typing import Iterable, Optional

import httpx
from sqlalchemy import case, or_
from sqlalchemy.orm import Session

from models import MediaJob, SocialConnection, SocialPost, PostTarget, User
from services.connections import ReconnectNeeded, RenewalFailed, fresh_token
from services.friendly_connect import describe
from services.media_library import MediaProblem, find_owned, import_from_url, public_url
from services.publishing import tiktok
from services.publishing.linkedin import LinkedIn
from services.publishing.meta import Facebook, Instagram
from services.publishing.types import Job, OutcomeUnknown, Result, setup_fault
from services.publishing.youtube import YouTube
from services.storage import MissingFile

logger = logging.getLogger("gootier.publishing")

PLATFORMS = {"facebook": Facebook(), "instagram": Instagram(), "linkedin": LinkedIn(),
             "youtube": YouTube(), "tiktok": tiktok.TikTok()}
MAX_ATTEMPTS = 3
STALE_AFTER = timedelta(minutes=15)
PROCESSING_LIMIT = timedelta(minutes=30)
APPROVAL_LIMIT = timedelta(days=7)
# AI video takes minutes and the longest page wait is about six; a job still unfinished
# this long after it was asked for has stalled (or its webhook was lost).
MEDIA_LIMIT = timedelta(hours=2)
MEDIA_RECHECK = timedelta(minutes=1)
DONE_OK = {"published", "delivered"}
OPEN = {"queued", "publishing", "processing", "needs_approval"}
UNKNOWN = "This may have gone out. Check the account before posting again."
FINISHED = ("published", "partial", "failed", "cancelled")

# Set by the scheduler as it starts. Until then nothing with a set time is sent: during a
# deploy the previous process may still be running, and if it is the old kind, which
# claims nothing, it is sending those itself.
hold_until: Optional[datetime] = None


def holding(now: datetime) -> bool:
    return hold_until is not None and now < hold_until


def validate(connections: Iterable[SocialConnection], *, text: str, link_url: Optional[str], image, video,
             options: dict) -> list[str]:
    """Problems to show before saving. Each sentence names its platform."""
    problems = []
    for platform in dict.fromkeys(c.platform for c in connections):
        problems += PLATFORMS[platform].validate(text=text, link_url=link_url, image=image, video=video,
                                                 options=options.get(platform) or {})
    problems += [f"{c.account_name} needs to be reconnected first." for c in connections if c.status != "active"]
    return problems


def create_targets(db: Session, post: SocialPost, connections: Iterable[SocialConnection], options: dict) -> None:
    """One row per channel. The caller commits, together with the post."""
    for conn in connections:
        opts = options.get(conn.platform) or {}
        waiting = conn.platform == "tiktok" and tiktok.needs_approval(opts, db)
        db.add(PostTarget(post_id=post.id, connection_id=conn.id, platform=conn.platform,
                          status="needs_approval" if waiting else "queued", options_json=json.dumps(opts),
                          next_attempt_at=post.scheduled_at or datetime.utcnow()))


def _poll_publishers() -> list[str]:
    """Platforms where checking on a processing post is what publishes it."""
    return [name for name, module in PLATFORMS.items() if getattr(module, "poll_publishes", False)]


def _may_send(from_status: str):
    """A cancelled target is only ever claimed to watch a file the platform already has."""
    wanted = PostTarget.cancel_asked.isnot(True)
    return wanted if from_status == "queued" else or_(wanted, ~PostTarget.platform.in_(_poll_publishers()))


def claim(db: Session, target_id: int, from_status: str, now: datetime) -> bool:
    """True for exactly one caller, however many workers ask.

    The post leaves "pending" in the same transaction, which is the only state the
    previous version of the app sends from, so a rollback cannot send it again.
    """
    post_id = db.query(PostTarget.post_id).filter(PostTarget.id == target_id).scalar_subquery()
    open_post = db.query(SocialPost).filter(
        SocialPost.id == post_id, SocialPost.status.in_(("pending", "publishing")),
    ).update({"status": "publishing"}, synchronize_session=False)
    changed = open_post and db.query(PostTarget).filter(
        PostTarget.id == target_id, PostTarget.status == from_status, PostTarget.next_attempt_at <= now,
        _may_send(from_status),
    ).update({"status": "publishing", "claimed_at": now}, synchronize_session=False)
    if changed != 1:
        db.rollback()
        return False
    db.commit()
    return True


def old_outcome(entry: dict, platform: str) -> dict:
    """What a result saved by the previous version of the app means. Its errors are the
    platform's own text, which is never shown."""
    label = PLATFORMS[platform].label if platform in PLATFORMS else "The platform"
    error = str(entry.get("error") or "")
    if entry.get("success"):
        external = entry.get("post_id")
        url = entry.get("url")
        if not url and str(external).startswith("urn:li:"):
            url = f"https://www.linkedin.com/feed/update/{external}"
        return {"status": "published", "error_code": None, "message": None, "external_id": external, "url": url}
    if "DUPLICATE_POST" in error:
        return {"status": "published", "error_code": "already_there", "external_id": None, "url": None,
                "message": f"This is already on {label}. A second copy was refused."}
    code, message = "outcome_unknown", f"{label} did not take this, or did not answer. Check the account before posting again."
    if entry.get("plain"):
        code, message = "refused", str(entry["plain"])
    elif "requires an image or video" in error:
        code, message = "refused", "It needs a picture or a video."
    elif "requires a video" in error:
        code, message = "refused", "It needs a video."
    elif error.startswith("Reconnect"):
        code, message = "reconnect", f"{label} needs to be connected again."
    elif "no longer connected" in error:
        code, message = "reconnect", "This channel was disconnected before the post was due."
    return {"status": "failed", "error_code": code, "message": message, "external_id": None, "url": None}


def old_results(post: SocialPost) -> dict:
    try:
        results = json.loads(post.publish_results or "{}")
    except ValueError:
        return {}
    return results if isinstance(results, dict) else {}


def reconcile(db: Session) -> None:
    """A finished post with a channel still waiting was finished by the previous version
    of the app (during a deploy, or after a rollback). Record that; never send it again."""
    rows = db.query(PostTarget, SocialPost).join(SocialPost, SocialPost.id == PostTarget.post_id).filter(
        PostTarget.status.in_(("queued", "needs_approval")), SocialPost.status.in_(FINISHED)).all()
    for target, post in rows:
        if post.status == "cancelled":
            changes = {"status": "cancelled"}
        else:
            changes = old_outcome(old_results(post).get(str(target.connection_id)) or {}, target.platform)
            if changes["status"] == "published":
                changes["published_at"] = post.published_at
        db.query(PostTarget).filter(PostTarget.id == target.id, PostTarget.status == target.status).update(
            changes, synchronize_session=False)
    db.commit()


def rollup(db: Session, post: SocialPost) -> None:
    # One worker at a time per post: two finishing different channels together would
    # otherwise each read the other as unfinished.
    post = db.query(SocialPost).filter(SocialPost.id == post.id).with_for_update().populate_existing().one()
    targets = (db.query(PostTarget).filter(PostTarget.post_id == post.id)
               .order_by(PostTarget.id).populate_existing().all())
    live = [t for t in targets if t.status != "cancelled"]
    if not live:
        post.status = "cancelled" if targets else "failed"
    elif any(t.status in OPEN for t in live):
        post.status = "pending" if all(t.status in ("queued", "needs_approval") for t in live) else "publishing"
    else:
        good = sum(t.status in DONE_OK for t in live)
        post.status = "published" if good == len(live) else "partial" if good else "failed"
        post.published_at = post.published_at or datetime.utcnow()
    post.publish_results = json.dumps({str(t.connection_id): {
        "success": t.status in DONE_OK, "platform": t.platform, "post_id": t.external_id,
        "url": t.url, "error": t.message if t.status == "failed" else None} for t in live})
    db.commit()


def _record(db: Session, target: PostTarget, result: Result, now: datetime) -> None:
    """Writes the result only if the target is still ours: it may have been cancelled or swept
    while the platform was answering. Something that did go out is recorded whatever happened."""
    changes = {"message": result.message, "error_code": result.code,
               "provider_ref": result.ref or target.provider_ref, "status": result.state}
    if result.state == "retry":
        changes.update(attempts=target.attempts + 1, processing_since=None)
        if changes["attempts"] >= MAX_ATTEMPTS:
            changes.update(status="failed",
                           message=f"This could not be sent after {MAX_ATTEMPTS} tries. Please post it again later.")
        else:
            wait = timedelta(hours=24) if result.code == "daily_limit" else timedelta(minutes=5 * 3 ** target.attempts)
            changes.update(status="queued", next_attempt_at=now + wait)
    elif result.state == "processing":
        since = target.processing_since or now
        changes.update(processing_since=since, next_attempt_at=now + timedelta(seconds=50))
        if now - since > PROCESSING_LIMIT:
            changes.update(status="failed", error_code="timeout", message=UNKNOWN)
    elif result.state == "needs_approval":
        opts = json.loads(target.options_json or "{}")
        opts.pop("privacy_level", None)
        changes.update(approved_at=None, processing_since=None, options_json=json.dumps(opts))
    elif result.state in DONE_OK:
        changes.update(external_id=result.external_id, url=result.url, published_at=now)
    row = db.query(PostTarget).filter(PostTarget.id == target.id)
    # Decided inside the UPDATE: Cancel may arrive while this is being written.
    unsent = result.state in ("retry", "needs_approval") or (
        result.state == "processing" and target.platform in _poll_publishers())
    if unsent:
        changes["status"] = case((PostTarget.cancel_asked.is_(True), "cancelled"), else_=changes["status"])
    if result.state not in DONE_OK:
        row = row.filter(PostTarget.status == "publishing")
    row.update(changes, synchronize_session=False)


async def prepare_media(db: Session, post: SocialPost):
    """(image, video), "wait" while AI media is still rendering, or MediaProblem."""
    for slot in ("image", "video"):
        job_id = getattr(post, f"{slot}_job_id")
        if not job_id or getattr(post, f"{slot}_url"):
            continue
        job = db.get(MediaJob, job_id)
        if job is not None and job.status in ("queued", "running"):
            if datetime.utcnow() - job.created_at < MEDIA_LIMIT:
                return "wait"
            raise MediaProblem("The picture or video for this post was not ready in time, so nothing was posted. "
                               "Check your library, then post it again.")
        if job is None or job.status != "done" or not job.result_url:
            raise MediaProblem("The picture or video for this post could not be made, so nothing was posted.")
        setattr(post, f"{slot}_url", job.result_url)
    owner, found = db.get(User, post.user_id), []
    for slot in ("image", "video"):
        url = getattr(post, f"{slot}_url")
        media = None
        if url:
            media = find_owned(db, post.user_id, url)
            if media is None:
                media = await import_from_url(db, owner, url, source="generated")
                setattr(post, f"{slot}_url", public_url(media, db))
        found.append(media)
    db.commit()
    return tuple(found)


async def run_target(db: Session, target_id: int, from_status: str, now: Optional[datetime] = None) -> None:
    now = now or datetime.utcnow()
    target = db.get(PostTarget, target_id)
    post = db.get(SocialPost, target.post_id)
    if from_status == "queued" and post.scheduled_at is not None:
        if holding(now):
            return
        if post.scheduled_at > now:             # moved by a process that does not know about targets
            target.next_attempt_at = post.scheduled_at
            db.commit()
            return
    if target.cancel_asked and (from_status == "queued" or target.platform in _poll_publishers()):
        if db.query(PostTarget).filter(PostTarget.id == target_id, PostTarget.status == from_status).update(
                {"status": "cancelled"}, synchronize_session=False):
            db.commit()
            rollup(db, post)
        return
    media, problem = (None, None), ""
    if from_status != "processing":     # the platform has the file by then; it may be gone here
        try:
            media = await prepare_media(db, post)
            if media == "wait":     # not claimed; moved back so it does not hold the head of the queue
                db.query(PostTarget).filter(PostTarget.id == target_id, PostTarget.status == from_status,
                                            PostTarget.next_attempt_at <= now).update(
                    {"next_attempt_at": now + MEDIA_RECHECK}, synchronize_session=False)
                db.commit()
                return
            problem = " ".join(PLATFORMS[target.platform].validate(     # AI media was not there to check at save time
                text=post.content, link_url=post.link_url, image=media[0], video=media[1],
                options=json.loads(target.options_json or "{}")))
        except MediaProblem as exc:
            media, problem = (None, None), str(exc)
        except Exception as exc:        # left queued it would be tried for ever, ahead of everything else
            db.rollback()
            logger.error("target %s: preparing media failed (%s)", target_id, type(exc).__name__)
            media, problem = (None, None), ("The picture or video for this post could not be prepared, "
                                            "so nothing was posted. Please add it again.")
    if not claim(db, target_id, from_status, now):
        return                                      # another worker has it
    db.refresh(target)
    if problem:
        result = Result("failed", code="media", message=problem)
    else:
        result = await _attempt(db, target, post, media, from_status)
    _record(db, target, result, now)
    db.commit()
    rollup(db, post)


async def _attempt(db, target, post, media, from_status) -> Result:
    module, conn = PLATFORMS[target.platform], db.get(SocialConnection, target.connection_id)
    if conn is None or conn.user_id != post.user_id:
        return Result("failed", code="reconnect", message=f"{module.label} needs to be connected again.")
    busy = Result("retry", code="busy", message=f"{module.label} is not answering. Gootier will try again shortly.")
    watching = from_status == "processing"    # the platform has the content: never say it was not sent
    if watching:                              # keep watching; never start a second upload
        busy = Result("processing", ref=target.provider_ref)
    if not conn.is_active and not watching:
        return Result("failed", code="reconnect", message="This channel was disconnected before the post was due, "
                                                          "so it did not get the post. Connect it again, then retry.")
    try:
        token = await fresh_token(db, conn.id)
        job = Job(connection=conn, token=token, text=post.content, link_url=post.link_url, image=media[0],
                  video=media[1], options=json.loads(target.options_json or "{}"), ref=target.provider_ref)
        return await (module.poll(job) if watching else module.start(job))
    except ReconnectNeeded as exc:
        db.refresh(conn)
        if conn.is_active:
            conn.status, conn.status_reason = "needs_reconnect", exc.reason
        if watching and not exc.final:
            return busy
        return Result("failed", code="reconnect", message=f"{module.label} needs to be connected again. Reconnect it, then retry this post.")
    except OutcomeUnknown:
        return Result("failed", code="outcome_unknown", message=UNKNOWN)
    except RenewalFailed as exc:
        if exc.setup_code:
            fault = setup_fault(target.platform, exc.setup_code)
            return busy if watching else fault
        return busy
    except httpx.HTTPStatusError:                       # only the renewal raises these
        return busy
    except httpx.TransportError:
        return busy
    except MissingFile:
        return Result("failed", code="media", message="The file for this post is no longer in Gootier. Add it again.")
    except Exception as exc:
        logger.error("target %s crashed: %s", target.id, describe(exc))
        return Result("failed", code="outcome_unknown", message=UNKNOWN)


def sweep(db: Session, now: Optional[datetime] = None) -> None:
    """Close targets a dead worker left behind and approvals nobody gave."""
    now = now or datetime.utcnow()
    stale = [PostTarget.status == "publishing", PostTarget.claimed_at < now - STALE_AFTER]
    late = [PostTarget.status == "needs_approval", PostTarget.next_attempt_at < now - APPROVAL_LIMIT]
    closed = set()
    for wanted, changes in (
        (stale, {"error_code": "outcome_unknown", "message": UNKNOWN}),
        (late, {"error_code": "approval_expired",
                "message": "This TikTok post was never approved, so it was not sent."}),
    ):
        for target_id, post_id in db.query(PostTarget.id, PostTarget.post_id).filter(*wanted).all():
            # The condition again: its worker may have recorded a result since the list was read.
            if db.query(PostTarget).filter(PostTarget.id == target_id, *wanted).update(
                    {"status": "failed", **changes}, synchronize_session=False):
                closed.add(post_id)
    db.commit()
    for post_id in closed:
        rollup(db, db.get(SocialPost, post_id))


async def process_due(db: Session, limit: int = 20) -> None:
    now = datetime.utcnow()
    reconcile(db)
    sweep(db, now)
    due = db.query(PostTarget.id, PostTarget.status).filter(
        PostTarget.status.in_(("queued", "processing")), PostTarget.next_attempt_at <= now,
    ).order_by(PostTarget.next_attempt_at).limit(limit).all()
    for target_id, status in due:
        try:
            await run_target(db, target_id, status)
        except Exception as exc:                    # one bad post must not stop the rest
            db.rollback()
            logger.error("could not run target %s: %s", target_id, describe(exc))
