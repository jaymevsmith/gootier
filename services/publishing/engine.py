"""Claims, sends, checks and records post targets. The only caller of the platform modules."""
import json
import logging
from datetime import datetime, timedelta
from typing import Iterable, Optional

import httpx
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
DONE_OK = {"published", "delivered"}
OPEN = {"queued", "publishing", "processing", "needs_approval"}
UNKNOWN = "This may have gone out. Check the account before posting again."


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


def claim(db: Session, target_id: int, from_status: str, now: datetime) -> bool:
    """True for exactly one caller, however many workers ask."""
    changed = db.query(PostTarget).filter(
        PostTarget.id == target_id, PostTarget.status == from_status, PostTarget.next_attempt_at <= now,
    ).update({"status": "publishing", "claimed_at": now}, synchronize_session=False)
    db.commit()
    return changed == 1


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
    target.message, target.error_code = result.message, result.code
    target.provider_ref = result.ref or target.provider_ref
    if result.state == "retry":
        target.attempts += 1
        target.processing_since = None
        if target.attempts >= MAX_ATTEMPTS:
            target.status = "failed"
            target.message = f"This could not be sent after {MAX_ATTEMPTS} tries. Please post it again later."
        else:
            wait = timedelta(hours=24) if result.code == "daily_limit" else timedelta(minutes=5 * 3 ** (target.attempts - 1))
            target.status, target.next_attempt_at = "queued", now + wait
        return
    target.status = result.state
    if result.state == "processing":
        target.processing_since = target.processing_since or now
        target.next_attempt_at = now + timedelta(seconds=50)
        if now - target.processing_since > PROCESSING_LIMIT:
            target.status, target.error_code, target.message = "failed", "timeout", UNKNOWN
    elif result.state == "needs_approval":
        target.approved_at = target.processing_since = None
        opts = json.loads(target.options_json or "{}")
        opts.pop("privacy_level", None)
        target.options_json = json.dumps(opts)
    elif result.state in DONE_OK:
        target.external_id, target.url, target.published_at = result.external_id, result.url, now


async def _media(db: Session, post: SocialPost):
    """(image, video), "wait" while AI media is still rendering, or MediaProblem."""
    for slot in ("image", "video"):
        job_id = getattr(post, f"{slot}_job_id")
        if not job_id or getattr(post, f"{slot}_url"):
            continue
        job = db.get(MediaJob, job_id)
        if job is not None and job.status in ("queued", "running"):
            return "wait"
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
    media, problem = (None, None), ""
    if from_status != "processing":     # the platform has the file by then; it may be gone here
        try:
            media = await _media(db, post)
            if media == "wait":
                return                                  # not claimed: next tick looks again
            problem = " ".join(PLATFORMS[target.platform].validate(     # AI media was not there to check at save time
                text=post.content, link_url=post.link_url, image=media[0], video=media[1],
                options=json.loads(target.options_json or "{}")))
        except MediaProblem as exc:
            media, problem = (None, None), str(exc)
    if not claim(db, target_id, from_status, now):
        return                                      # another worker has it
    db.refresh(target)
    if problem:
        result = Result("failed", code="media", message=problem)
    else:
        result = await _attempt(db, target, post, media, from_status)
    db.refresh(target)          # a long upload may have been swept meanwhile; the real result wins
    _record(db, target, result, now)
    db.commit()
    rollup(db, post)


async def _attempt(db, target, post, media, from_status) -> Result:
    module, conn = PLATFORMS[target.platform], db.get(SocialConnection, target.connection_id)
    if conn is None or conn.user_id != post.user_id:
        return Result("failed", code="reconnect", message=f"{module.label} needs to be connected again.")
    busy = Result("retry", code="busy", message=f"{module.label} is not answering. Gootier will try again shortly.")
    if from_status == "processing":                     # keep watching; never start a second upload
        busy = Result("processing", ref=target.provider_ref)
    try:
        token = await fresh_token(db, conn.id)
        job = Job(connection=conn, token=token, text=post.content, link_url=post.link_url, image=media[0],
                  video=media[1], options=json.loads(target.options_json or "{}"), ref=target.provider_ref)
        return await (module.poll(job) if from_status == "processing" else module.start(job))
    except ReconnectNeeded as exc:
        db.refresh(conn)
        if conn.is_active:
            conn.status, conn.status_reason = "needs_reconnect", exc.reason
        return Result("failed", code="reconnect", message=f"{module.label} needs to be connected again. Reconnect it, then retry this post.")
    except OutcomeUnknown:
        return Result("failed", code="outcome_unknown", message=UNKNOWN)
    except RenewalFailed as exc:                        # before anything was sent
        return setup_fault(target.platform, exc.setup_code) if exc.setup_code else busy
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
    stale = db.query(PostTarget).filter(PostTarget.status == "publishing", PostTarget.claimed_at < now - STALE_AFTER).all()
    late = db.query(PostTarget).filter(PostTarget.status == "needs_approval", PostTarget.next_attempt_at < now - APPROVAL_LIMIT).all()
    for target in stale:
        target.status, target.error_code, target.message = "failed", "outcome_unknown", UNKNOWN
    for target in late:
        target.status, target.error_code = "failed", "approval_expired"
        target.message = "This TikTok post was never approved, so it was not sent."
    db.commit()
    for post_id in {t.post_id for t in stale + late}:
        rollup(db, db.get(SocialPost, post_id))


async def process_due(db: Session, limit: int = 20) -> None:
    now = datetime.utcnow()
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
