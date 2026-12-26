"""Meta calls these when someone removes Gootier, or asks for deletion, inside Facebook."""
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException
from sqlalchemy.orm import Session

from database import get_db
from models import DataDeletionRequest, SocialConnection
from services.connections import erase
from services.env_config import get_env
from services.meta_signed_request import parse_signed_request

router = APIRouter()


def _meta_user(signed_request: str, db: Session) -> str:
    payload = parse_signed_request(signed_request, get_env("META_APP_SECRET", "", db=db))
    if not payload or not payload.get("user_id"):
        raise HTTPException(status_code=400, detail="invalid signed_request")
    return str(payload["user_id"])


def _connections(db: Session, meta_user_id: str):
    return db.query(SocialConnection).filter(SocialConnection.platform.in_(("facebook", "instagram")),
                                             SocialConnection.provider_user_id == meta_user_id).all()


@router.post("/oauth/facebook/deauthorize", include_in_schema=False)
def deauthorize(signed_request: str = Form(""), db: Session = Depends(get_db)):
    for conn in _connections(db, _meta_user(signed_request, db)):
        erase(conn)
    db.commit()
    return {"ok": True}


@router.post("/oauth/facebook/data-deletion", include_in_schema=False)
def data_deletion(signed_request: str = Form(""), db: Session = Depends(get_db)):
    found = _connections(db, _meta_user(signed_request, db))
    for conn in found:
        erase(conn)
        conn.account_name, conn.page_id, conn.provider_user_id = "Removed account", None, None
    row = DataDeletionRequest(code=secrets.token_urlsafe(12), source="facebook",
                              connections_deleted=len(found), completed_at=datetime.utcnow())
    db.add(row)
    db.commit()
    base = get_env("APP_URL", "", db=db).rstrip("/")
    return {"url": f"{base}/data-deletion?code={row.code}", "confirmation_code": row.code}
