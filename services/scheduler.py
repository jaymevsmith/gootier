import asyncio
import logging
from datetime import datetime, timedelta

from database import SessionLocal
from models import EmailBlast, SocialPost, User
from services.blast_billing import debit_sent
from services.email_utils import send_blast_email
from services.friendly_connect import describe
from services.handoff import reap_expired_tokens
from services.posts import adopt_old_posts
from services.publishing import engine

logger = logging.getLogger("gootier.scheduler")
INTERVAL_SECONDS = 60
BLAST_STALE_AFTER = timedelta(hours=6)     # 25,000 recipients take well under this
# Longer than a deploy keeps the previous process alive. See engine.hold_until.
START_HOLD = timedelta(minutes=3)


async def _process_due_posts() -> None:
    db = SessionLocal()
    try:
        adopt_old_posts(db)
    except Exception as e:                  # must not stop posts that are ready
        db.rollback()
        logger.error("could not adopt older posts: %s", describe(e))
    try:
        await engine.process_due(db)
    finally:
        db.close()


def _process_due_blasts() -> None:
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        # A worker that died mid-send leaves "sending". Some recipients may have it, so it
        # is closed, never sent again.
        db.query(EmailBlast).filter(EmailBlast.status == "sending", EmailBlast.claimed_at < now - BLAST_STALE_AFTER).update(
            {"status": "interrupted"}, synchronize_session=False)
        db.commit()
        if engine.holding(now):
            return
        due = (EmailBlast.status == "pending", EmailBlast.scheduled_at != None,  # noqa: E711
               EmailBlast.scheduled_at <= now)
        for (blast_id,) in db.query(EmailBlast.id).filter(*due).all():
            try:
                _send_blast(db, blast_id, due)
            except Exception as e:          # one bad blast must not stop the rest
                db.rollback()
                logger.error("blast %s failed: %s", blast_id, describe(e))
    finally:
        db.close()


def _send_blast(db, blast_id: int, due: tuple) -> None:
    # Claim first: every worker runs a scheduler, and only one may send and charge.
    claimed = db.query(EmailBlast).filter(EmailBlast.id == blast_id, *due).update(
        {"status": "sending", "claimed_at": datetime.utcnow()}, synchronize_session=False)
    db.commit()
    if claimed != 1:
        return
    blast = db.get(EmailBlast, blast_id)
    recipients = [r.strip() for r in (blast.recipient_list or "").splitlines() if r.strip()]
    sent, failed = send_blast_email(blast.subject, blast.body_html, recipients)
    blast.sent_count = sent
    blast.failed_count = failed
    if failed == 0 and sent > 0:
        blast.status = "sent"
    elif sent > 0:
        blast.status = "partial"
    else:
        blast.status = "failed"
    db.commit()
    owner = db.get(User, blast.user_id)
    if owner is not None:
        debit_sent(db, owner, blast_id=blast.id, sent=sent)


async def _refresh_recent_analytics() -> None:
    """Walk recently-published posts and refresh per-platform insights.

    Caps the per-tick budget so a quiet account stays cheap; busy accounts
    will catch up across multiple ticks.
    """
    from datetime import timedelta
    from services.analytics import fetch_post_metrics
    cutoff = datetime.utcnow() - timedelta(days=7)
    db = SessionLocal()
    try:
        # Prefer posts whose analytics we've never fetched, then oldest fetched.
        posts = (
            db.query(SocialPost)
            .filter(SocialPost.status.in_(("published", "partial")))
            .filter(SocialPost.created_at >= cutoff)
            .order_by(SocialPost.analytics_fetched_at.asc().nullsfirst())
            .limit(20)
            .all()
        )
        for post in posts:
            try:
                await fetch_post_metrics(db, post)
            except Exception as e:
                logger.warning("analytics refresh failed for post %s: %s", post.id, describe(e))
    finally:
        db.close()


def _process_onboarding_drip() -> None:
    """Run the onboarding email drip — walks users in their first 30 days,
    sends the next due step if its precondition is met."""
    from services.onboarding import process_drip
    db = SessionLocal()
    try:
        summary = process_drip(db)
        if summary["sent"]:
            logger.info("Onboarding drip: sent %d, skipped %d (scanned %d users)",
                        len(summary["sent"]), summary["skipped"], summary["users_scanned"])
    finally:
        db.close()


def _cleanup_expired_handoff_tokens() -> None:
    """Reap used/expired handoff_tokens rows past their retention window —
    otherwise the table grows monotonically with every Backoffice handoff."""
    db = SessionLocal()
    try:
        deleted = reap_expired_tokens(db)
        if deleted:
            logger.info("Reaped %d expired handoff token(s)", deleted)
    finally:
        db.close()


def _connection_expiry_pass() -> None:
    from services.connections import expiry_pass
    db = SessionLocal()
    try:
        expiry_pass(db)
    finally:
        db.close()


def _file_deletion_pass() -> None:
    from services.file_cleanup import sweep
    db = SessionLocal()
    try:
        sweep(db)
    finally:
        db.close()


async def scheduler_loop() -> None:
    logger.info("Gootier scheduler loop starting")
    engine.hold_until = datetime.utcnow() + START_HOLD
    tick = 0
    ANALYTICS_EVERY_TICKS = 10        # 10 min when INTERVAL_SECONDS=60
    ONBOARDING_EVERY_TICKS = 60 * 12  # 12 hours (the daily-ish cadence is fine — preconditions are idempotent)
    HANDOFF_REAP_EVERY_TICKS = 60 * 12  # 12 hours — retention window is 1 day, no need to run often
    CONNECTIONS_EVERY_TICKS = 60 * 24   # daily, and once at every start
    FILES_EVERY_TICKS = 15              # stored files that could not be removed; also at every start
    while True:
        tick += 1
        try:
            await _process_due_posts()
            await asyncio.to_thread(_process_due_blasts)     # SMTP would block the web server
            if tick % ANALYTICS_EVERY_TICKS == 0:
                await _refresh_recent_analytics()
            if tick % ONBOARDING_EVERY_TICKS == 0:
                _process_onboarding_drip()
            if tick % CONNECTIONS_EVERY_TICKS == 1:
                _connection_expiry_pass()
            if tick % FILES_EVERY_TICKS == 1:
                _file_deletion_pass()
            if tick % HANDOFF_REAP_EVERY_TICKS == 0:
                _cleanup_expired_handoff_tokens()
        except Exception as e:
            logger.exception("Scheduler tick failed: %s", e)
        await asyncio.sleep(INTERVAL_SECONDS)
