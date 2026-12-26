"""Removes stored files that have lost their owner, and keeps trying until it works."""
import logging
from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from models import PendingFileDeletion
from services.storage import get_storage

logger = logging.getLogger("gootier.files")
RETRY_AFTER = timedelta(minutes=15)
BATCH = 100


def queue(db: Session, key: str) -> None:
    """Write down that this file must go. The caller commits."""
    db.add(PendingFileDeletion(storage_key=key))


def sweep(db: Session, keys: Optional[Iterable[str]] = None, now: Optional[datetime] = None) -> int:
    """Delete what is due. A row is claimed before the call to storage, so two
    workers never take the same one, and removed only once the file is gone."""
    now = now or datetime.utcnow()
    due = or_(PendingFileDeletion.claimed_at.is_(None), PendingFileDeletion.claimed_at <= now - RETRY_AFTER)
    query = db.query(PendingFileDeletion.id, PendingFileDeletion.storage_key).filter(due)
    if keys is not None:
        query = query.filter(PendingFileDeletion.storage_key.in_(list(keys)))
    else:                                       # never tried first, so a stuck file cannot starve the rest
        query = query.order_by(PendingFileDeletion.claimed_at.asc().nullsfirst()).limit(BATCH)
    removed = 0
    for row_id, key in query.all():
        claimed = db.query(PendingFileDeletion).filter(PendingFileDeletion.id == row_id, due).update(
            {"claimed_at": now}, synchronize_session=False)
        db.commit()
        if claimed != 1:
            continue
        try:
            get_storage(db).delete(key)         # deleting what is already gone is fine
        except Exception as exc:
            logger.warning("could not delete stored file (%s); will retry", type(exc).__name__)
            continue
        db.query(PendingFileDeletion).filter(PendingFileDeletion.id == row_id).delete(synchronize_session=False)
        db.commit()
        removed += 1
    return removed
