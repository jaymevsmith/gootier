"""Email blast metering: one Token Service unit per recipient actually sent."""
from fastapi import HTTPException
from sqlalchemy.orm import Session

from display import format_tokens
from models import User
from services.env_config import get_env
from services.media import JTS_RATE_KEY, estimate_tokens
from services.token_wallet import debit_after_success

RATE = "email-recipient"
DEFAULT_MAX_RECIPIENTS = 25_000


def estimate_tokens_for(recipients: int) -> int:
    return estimate_tokens(RATE, units=recipients)


def max_recipients(db: Session | None = None) -> int:
    raw = get_env("MAX_BLAST_RECIPIENTS", "", db=db)
    try:
        return int(raw) if raw else DEFAULT_MAX_RECIPIENTS
    except ValueError:
        return DEFAULT_MAX_RECIPIENTS


def check_cap(db: Session, recipients: int) -> None:
    cap = max_recipients(db)
    if recipients > cap:
        raise HTTPException(status_code=400, detail={
            "error": "too_many_recipients",
            "message": f"A single blast can go to at most {format_tokens(cap)} recipients."})


def debit_sent(db: Session, user: User, *, blast_id: int, sent: int) -> None:
    if sent <= 0:
        return
    debit_after_success(db, user, JTS_RATE_KEY[RATE], f"gootier-blast-{blast_id}",
                        summary=f"Email blast, {sent} recipients", units=sent)
