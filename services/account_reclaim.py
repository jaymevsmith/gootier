"""Hands a never-verified account to the person who has now proved they own its email.

Whoever registered it first may not be that person, so everything that would
let them back in, or keep acting through the account, is ended. Nothing is
deleted: posts and emails are cancelled, connections lose their credentials.
"""
import secrets
from datetime import datetime

from sqlalchemy.orm import Session

from auth import hash_password
from models import EmailBlast, HandoffToken, MediaUploadLink, SocialConnection, SocialPost, User, log_action
from services.connections import erase


def reclaim(db: Session, user: User) -> None:
    """The caller has proof of the email address. Commits."""
    now = datetime.utcnow()
    user.hashed_password = hash_password(secrets.token_urlsafe(32))
    user.session_epoch = (user.session_epoch or 0) + 1
    user.is_verified = True
    user.reset_token = user.reset_token_expires_at = None
    user.verify_token = user.verify_token_expires_at = None
    user.calendar_token = None                       # a fresh one is made when the calendar is next opened
    for conn in db.query(SocialConnection).filter(SocialConnection.user_id == user.id):
        erase(conn)
    for model in (SocialPost, EmailBlast):
        db.query(model).filter(model.user_id == user.id, model.status == "pending").update({"status": "cancelled"})
    for model in (MediaUploadLink, HandoffToken):
        db.query(model).filter(model.user_id == user.id, model.used_at.is_(None)).update({"used_at": now})
    db.commit()
    log_action(db, user, "ACCOUNT_RECLAIMED", "User", str(user.id),
               detail="Google sign-in proved an unverified email: password, sessions, links, connections and pending sends ended")
