"""Hands a never-verified account to the person who has now proved they own its email.

Whoever registered it first may not be that person, so everything that would
let them back in, or keep acting through the account, is ended. Nothing is
deleted: posts and emails are cancelled, connections lose their credentials.
"""
import secrets
from datetime import datetime

from sqlalchemy.orm import Session

from auth import hash_password
from models import (
    ConnectFailure, EmailBlast, HandoffToken, MediaUploadLink, PostTarget, SocialConnection, SocialPost, User, log_action,
)
from services.connections import erase
from services.publishing.engine import OPEN, rollup


def reclaim(db: Session, user: User, *, proof: str = "The caller", **link) -> bool:
    """The caller has proof of the email address. Commits.

    `link` is the sign-in identity that came with the proof (jhome_sub or
    google_sub), written together with the claim. False means the account was
    already proved, by an earlier or a simultaneous call, and nothing was done:
    `user` is reloaded and the caller applies its normal rules to it.
    """
    now = datetime.utcnow()
    # The claim is one conditional UPDATE: whoever changes the row does the
    # clean-up, in the same transaction. A simultaneous call waits for the row
    # (Postgres) or the database (SQLite) and then matches nothing.
    claimed = db.query(User).filter(
        User.id == user.id, User.email == user.email, User.is_verified == False,  # noqa: E712
    ).update({"is_verified": True, "session_epoch": User.session_epoch + 1, **link},
             synchronize_session=False)
    if not claimed:
        db.rollback()
        db.refresh(user)
        return False
    db.refresh(user)
    user.hashed_password = hash_password(secrets.token_urlsafe(32))
    # A Google link made by whoever registered it would let them straight back in.
    user.google_sub = link.get("google_sub")
    user.reset_token = user.reset_token_expires_at = None
    user.verify_token = user.verify_token_expires_at = None
    user.calendar_token = None                       # a fresh one is made when the calendar is next opened
    for conn in db.query(SocialConnection).filter(SocialConnection.user_id == user.id):
        erase(conn)
    db.query(ConnectFailure).filter(ConnectFailure.user_id == user.id).delete()
    # Each channel of a post waits on its own: reconnecting one must not send old words.
    mine = db.query(SocialPost.id).filter(SocialPost.user_id == user.id)
    waiting = db.query(PostTarget).filter(PostTarget.post_id.in_(mine.scalar_subquery()), PostTarget.status.in_(OPEN))
    touched = {t.post_id for t in waiting}
    waiting.update({"status": "cancelled"}, synchronize_session=False)
    for model in (SocialPost, EmailBlast):
        db.query(model).filter(model.user_id == user.id, model.status == "pending").update({"status": "cancelled"})
    for model in (MediaUploadLink, HandoffToken):
        db.query(model).filter(model.user_id == user.id, model.used_at.is_(None)).update({"used_at": now})
    db.commit()
    for post_id in touched:
        rollup(db, db.get(SocialPost, post_id))
    log_action(db, user, "ACCOUNT_RECLAIMED", "User", str(user.id),
               detail=f"{proof} proved an unverified email: password, sessions, links, connections and pending sends ended")
    return True
