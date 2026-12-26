"""Keeps "your last try did not connect" on the Connections page until one succeeds."""
import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import ConnectFailure

logger = logging.getLogger("gootier.connect")


def _mine(db: Session, user_id: int, platform: str):
    return db.query(ConnectFailure).filter(ConnectFailure.user_id == user_id, ConnectFailure.platform == platform)


def record(db: Session, user_id: int, platform: str, reason: str) -> None:
    """Commits. Drops whatever the failed try had not saved, and never raises:
    the person still has to get back to the page."""
    try:
        db.rollback()
        row = _mine(db, user_id, platform).first()
        if row is None:
            db.add(ConnectFailure(user_id=user_id, platform=platform, reason=reason))
        else:
            row.reason = reason
        db.commit()
    except IntegrityError:          # a simultaneous try stored one first
        db.rollback()
    except Exception as exc:
        db.rollback()
        logger.error("connect %s: the failure could not be stored (%s)", platform, type(exc).__name__)


def clear(db: Session, user_id: int, platform: str) -> None:
    """The caller commits."""
    _mine(db, user_id, platform).delete()


def reasons(db: Session, user_id: int) -> dict[str, str]:
    return {f.platform: f.reason for f in db.query(ConnectFailure).filter(ConnectFailure.user_id == user_id)}
