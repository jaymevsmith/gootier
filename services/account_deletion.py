"""Deletes a customer's account and everything that belongs to it."""
import logging

from sqlalchemy import delete, inspect, select, text, update
from sqlalchemy.orm import Session

from database import Base
from models import MediaFile, User
from services import file_cleanup

logger = logging.getLogger("gootier.account")


def delete_account(db: Session, user: User) -> None:
    """Children before parents, then the user, in one transaction.

    Walks the foreign keys instead of a hand-kept list, so a new table cannot be
    forgotten: a required link to the user (or to a row being deleted) deletes the
    row, an optional one is cleared. Payment records live with the payment
    processor and the action log stays, without the name.
    """
    user_id = user.id
    files = [key for (key,) in db.query(MediaFile.storage_key).filter(MediaFile.user_id == user_id)]
    doomed = {"users": select(User.id).where(User.id == user_id)}
    deletes, clears = [], []
    for table in Base.metadata.sorted_tables:                   # parents first
        if table.name == "users":
            continue
        for column in table.columns:
            for fk in column.foreign_keys:
                parent = doomed.get(fk.column.table.name)
                if parent is None:
                    continue
                if column.nullable:
                    clears.append((table, column, parent))
                else:
                    deletes.append((table, column, parent))
                    if table.name not in doomed and "id" in table.columns:
                        doomed[table.name] = select(table.c.id).where(column.in_(parent))
    logs = Base.metadata.tables["action_logs"]
    db.execute(update(logs).where(logs.c.user_id == user_id).values(detail=None, user_name=None))
    # What others logged about them (an administrator's change) names them too.
    db.execute(update(logs).where(logs.c.entity_type == "User", logs.c.entity_id == str(user_id)).values(detail=None))
    env = Base.metadata.tables["env_configs"]
    db.execute(update(env).where(env.c.updated_by_id == user_id).values(updated_by_name=None))
    _delete_old_ledger(db, user_id)
    for table, column, parent in clears:
        db.execute(update(table).where(column.in_(parent)).values({column.name: None}))
    for table, column, parent in reversed(deletes):
        db.execute(delete(table).where(column.in_(parent)))
    db.execute(delete(User).where(User.id == user_id))
    for key in files:                           # in the same transaction: no file is ever forgotten
        file_cleanup.queue(db, key)
    db.commit()
    if files:
        try:
            file_cleanup.sweep(db, keys=files)
        except Exception as exc:                # the account is gone; the scheduler finishes the files
            db.rollback()
            logger.warning("file removal postponed: %s", type(exc).__name__)


def _delete_old_ledger(db: Session, user_id: int) -> None:
    """credit_ledger has no model any more (6bc329a), but the table was never dropped and
    still has foreign keys to users and media_jobs. The walk above cannot see it.
    Inspect the session's own connection: a second one is a second transaction."""
    if inspect(db.connection()).has_table("credit_ledger"):
        db.execute(text("DELETE FROM credit_ledger WHERE user_id = :user_id OR media_job_id IN "
                        "(SELECT id FROM media_jobs WHERE user_id = :user_id)"), {"user_id": user_id})
