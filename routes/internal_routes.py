"""routes/internal_routes.py

POST /internal/handoff -- resolves a Backoffice customer into a Gootier
session, keyed by email (person-shaped, unlike Cloud Storage's domain-keyed
org resolution). See
docs/superpowers/specs/2026-09-01-gootier-connected-app-design.md in the
jhome-backoffice repo for the full requirement list this implements.
"""
import logging
import re
import secrets
from datetime import datetime
from typing import List, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import hash_password
from database import get_db
from models import EmailBlast, HandoffToken, MediaFile, SocialConnection, SocialPost, User, log_action
from routes.oauth_routes import _unique_username_from_email
from services.account_reclaim import reclaim
from services.ai_generator import generate_campaign
from services.env_config import get_env
from services.email_utils import send_blast_email
from services.handoff import generate_token, hash_token, default_expiry
from services import media_library, posts
from services.times import MissingZone, to_utc_naive
from services import token_wallet

log = logging.getLogger("gootier.internal_handoff")

router = APIRouter()

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class HandoffRequest(BaseModel):
    email: str
    name: str | None = None
    jhome_sub: str | None = None
    # The Backoffice's assertion that IT has proof of this address. Defaults
    # False so a caller that omits it fails closed -- refused rather than
    # silently vouching for an address nobody verified. Only gates binding an
    # EXISTING account by email (see the check in handoff()); creating a brand
    # new account is not a bind, so it stays reachable.
    email_verified: bool = False


def require_internal_key(x_internal_key: str = Header(default="")) -> None:
    expected = get_env("GOOTIER_INTERNAL_KEY", "")
    # Fail CLOSED on an unset key. Compare as bytes, not str:
    # secrets.compare_digest raises TypeError on non-ASCII str operands, and
    # Starlette decodes headers as latin-1, so any byte >= 0x80 reaches here.
    if not expected or not secrets.compare_digest(
        x_internal_key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="invalid internal key")


def require_mcp_internal_key(x_internal_key: str = Header(default="")) -> None:
    given = x_internal_key.encode("utf-8")
    for name in ("GOOTIER_MCP_INTERNAL_KEY", "MCP_SERVER_INTERNAL_KEY"):
        expected = get_env(name, "")
        if expected and secrets.compare_digest(given, expected.encode("utf-8")):
            return
    raise HTTPException(status_code=401, detail="invalid internal key")


def _mcp_purchase_url(user: User) -> str:
    """Where a 402 sends the MCP caller: the Backoffice token page for a
    Backoffice-linked account, otherwise Gootier's own billing page."""
    if user.jhome_sub:
        bo = get_env("BACKOFFICE_BILLING_URL", "")
        if bo:
            return bo
    return get_env("APP_URL", "").rstrip("/") + "/billing"


def _create_user(db: Session, email: str, jhome_sub: str | None, name: str | None) -> User:
    """Find-or-create with a bounded retry for the rare concurrent-username
    race: two handoffs for different brand-new emails that happen to derive
    the same base username, racing on the same candidate slot."""
    for attempt in range(3):
        username = _unique_username_from_email(db, email)
        user = User(
            username=username,
            email=email,
            hashed_password=hash_password(secrets.token_urlsafe(32)),
            role="client",
            is_active=True,
            is_verified=True,
            nickname=name or username,
            jhome_sub=jhome_sub,
        )
        db.add(user)
        try:
            db.commit()
            db.refresh(user)
            log_action(db, user, "SIGNUP", "User", str(user.id),
                       detail="Backoffice handoff -- new account")
            return user
        except IntegrityError:
            db.rollback()
            if attempt == 2:
                raise HTTPException(status_code=500, detail="could not allocate a username")
    raise HTTPException(status_code=500, detail="could not allocate a username")


def resolve_or_create_gootier_user(
    db: Session, *, jhome_sub: str | None, email: str, email_verified: bool,
    name: str | None = None, link_wallet: bool = True,
) -> User:
    """Find-or-create a Gootier user by email -- every one of the 5
    /internal/mcp/* routes calls this directly (not only ensure-account), so
    the system works correctly even if a customer's AI client never calls
    ensure-account first, matching MidCanvas's generate_image_for_mcp
    precedent.

    `email` must already be normalized (.strip().lower()) by the caller.

    `link_wallet` defaults True to preserve handoff()'s existing behavior.
    _resolve_mcp_identity passes link_wallet=False: the free MCP routes make
    no wallet call at all, and the billed ones (draft-campaign,
    schedule-email-blast) link the shared wallet through require_tokens'
    wallet_status call (customer_ref=jhome_sub), so no extra round trip.
    """
    matches = db.query(User).filter(func.lower(User.email) == email).order_by(User.id).all()
    if len(matches) > 1:
        log.warning("mcp identity refused: %d case-variant accounts for email %s", len(matches), email)
        raise HTTPException(status_code=409, detail={"error": "ambiguous_identity"})
    user = matches[0] if matches else None

    if user is not None and not user.is_active:
        log.warning("mcp identity refused: user %s is deactivated", user.id)
        raise HTTPException(status_code=403, detail={"error": "account_inactive"})

    if user is not None and not email_verified:
        log.warning("mcp identity refused: caller did not assert email_verified for user %s", user.id)
        raise HTTPException(status_code=409, detail={"error": "unverified_caller_email"})

    if user is not None and user.has_role("admin"):
        log.warning("mcp identity refused: user %s has platform admin access", user.id)
        raise HTTPException(status_code=403, detail={"error": "admin_account_not_supported"})

    if jhome_sub and (user is None or not user.jhome_sub):
        existing_sub_holder = db.query(User).filter(User.jhome_sub == jhome_sub).first()
        if existing_sub_holder is not None:
            log.warning(
                "mcp identity refused: jhome_sub %s already belongs to a different user (%s), "
                "but the request's email does not match that user",
                jhome_sub, existing_sub_holder.id,
            )
            raise HTTPException(status_code=409, detail={"error": "linked_elsewhere"})

    # An address nobody proved: whoever typed it in may not be its owner. A
    # caller that names the person takes the account over, emptied; one that
    # does not (no sign-in id) is not handed it at all.
    if user is not None and not user.is_verified and not user.jhome_sub:
        if not jhome_sub:
            log.warning("mcp identity refused: user %s is unverified and the caller has no sign-in id", user.id)
            raise HTTPException(status_code=409, detail={
                "error": "unverified_account",
                "message": "Verify your email address in Gootier first, then try again."})
        reclaim(db, user, proof="Backoffice", jhome_sub=jhome_sub)

    if user is None:
        user = _create_user(db, email, jhome_sub, name)
    elif jhome_sub and not user.jhome_sub:
        # NOTE: deliberately not committed here. A caller-side refusal that
        # fires later in this function (e.g. the admin check below) must
        # leave zero DB side effects -- see
        # test_admin_jhome_sub_adoption_does_not_persist_on_refusal in
        # tests/test_internal_handoff.py. The caller (handoff() or an
        # /internal/mcp/* route) is responsible for committing once identity
        # resolution has fully succeeded.
        user.jhome_sub = jhome_sub
    elif jhome_sub and user.jhome_sub and user.jhome_sub != jhome_sub:
        log.warning(
            "mcp identity refused: user %s carried jhome_sub %s but it already has %s",
            user.id, jhome_sub, user.jhome_sub,
        )
        raise HTTPException(status_code=409, detail={"error": "linked_elsewhere"})

    if user.jhome_sub and link_wallet:
        try:
            token_wallet.link_wallet_to_customer(db, user)
        except Exception:  # noqa: BLE001 -- must never fail an identity resolution on this
            log.exception("could not link wallet for user %s", user.id)

    return user


class _McpIdentityRequest(BaseModel):
    jhome_sub: str | None = None
    email: str
    email_verified: bool = False


def _resolve_mcp_identity(db: Session, req: "_McpIdentityRequest") -> User:
    email = req.email.strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=422, detail={"error": "invalid_email"})
    user = resolve_or_create_gootier_user(
        db, jhome_sub=req.jhome_sub, email=email,
        email_verified=req.email_verified, name=None, link_wallet=False,
    )
    # See Task 1's note: resolve_or_create_gootier_user does NOT commit a
    # jhome_sub binding itself. By the time this call returns successfully,
    # every identity-related refusal has already passed -- a route-level
    # refusal AFTER this point is orthogonal to identity
    # and must not roll the binding back. So this is the right place to
    # commit it, once, for all 5 routes.
    db.commit()
    return user


class MissingZoneRefusal(HTTPException):
    pass


def missing_zone_response(request: Request, exc: MissingZoneRefusal) -> JSONResponse:
    """The reason goes under `detail` and also at the top level, which is the
    only place the Gootier MCP in use today looks. Registered in main.py."""
    return JSONResponse({"detail": exc.detail, **exc.detail}, status_code=exc.status_code)


def _utc(value: datetime | None) -> datetime | None:
    """A time without a zone is refused: guessing would post at the wrong hour."""
    try:
        return to_utc_naive(value, require_zone=True)
    except MissingZone as exc:
        raise MissingZoneRefusal(status_code=422, detail={"error": "missing_timezone", "message": str(exc)})


class EnsureAccountRequest(_McpIdentityRequest):
    pass


@router.post("/internal/mcp/ensure-account", dependencies=[Depends(require_mcp_internal_key)])
def mcp_ensure_account(req: EnsureAccountRequest, response: Response,
                       db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    user = _resolve_mcp_identity(db, req)
    return {"user_id": user.id}


class SocialConnectionsRequest(_McpIdentityRequest):
    pass


@router.post("/internal/mcp/social-connections", dependencies=[Depends(require_mcp_internal_key)])
def mcp_social_connections(req: SocialConnectionsRequest, response: Response,
                           db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    user = _resolve_mcp_identity(db, req)
    conns = db.query(SocialConnection).filter(
        SocialConnection.user_id == user.id,
        SocialConnection.is_active == True,  # noqa: E712
    ).all()
    base = get_env("APP_URL", "").rstrip("/")
    return {"connections": [
        {"id": c.id, "platform": c.platform, "display_name": c.account_name, "status": c.status,
         "reconnect_url": f"{base}/connections?connect={c.platform}" if c.status == "needs_reconnect" else None}
        for c in conns
    ]}


class SchedulePostRequest(_McpIdentityRequest):
    content: str = Field(..., min_length=1, max_length=5000)
    connection_ids: List[int]
    image_url: str | None = None
    video_url: str | None = None
    link_url: str | None = None
    scheduled_at: datetime | None = None
    options: dict[str, dict] = Field(default_factory=dict)


@router.post("/internal/mcp/schedule-post", dependencies=[Depends(require_mcp_internal_key)])
async def mcp_schedule_post(req: SchedulePostRequest, response: Response, background: BackgroundTasks,
                            db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    user = _resolve_mcp_identity(db, req)
    # TikTok wants the person, not an assistant, to choose who sees a post. Drop anything sent for it.
    options = {k: v for k, v in req.options.items() if k != "tiktok"}
    try:
        post = await posts.create_post(
            db, user, text=req.content, connection_ids=req.connection_ids, image_url=req.image_url,
            video_url=req.video_url, link_url=req.link_url, scheduled_at=_utc(req.scheduled_at), options=options)
    except posts.PostProblem as exc:
        raise HTTPException(status_code=400, detail={"error": exc.code, "message": str(exc)})
    log_action(db, user, "CREATE", "SocialPost", str(post.id), detail="via MCP")
    if post.scheduled_at is None:
        background.add_task(posts.send_now, post.id)
    return {**posts.describe(db, post), "status": post.status if post.scheduled_at else "publishing"}


class ConnectLinkRequest(_McpIdentityRequest):
    platform: Literal["facebook", "instagram", "linkedin", "youtube", "tiktok"]


@router.post("/internal/mcp/connect-link", dependencies=[Depends(require_mcp_internal_key)])
def mcp_connect_link(req: ConnectLinkRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    _resolve_mcp_identity(db, req)
    return {"url": f"{get_env('APP_URL', '').rstrip('/')}/connections?connect={req.platform}"}


@router.post("/internal/mcp/upload-link", dependencies=[Depends(require_mcp_internal_key)])
def mcp_upload_link(req: EnsureAccountRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    _, url = media_library.new_upload_link(db, _resolve_mcp_identity(db, req))
    return {"url": url, "minutes": media_library.UPLOAD_LINK_MINUTES}


@router.post("/internal/mcp/media", dependencies=[Depends(require_mcp_internal_key)])
def mcp_media(req: EnsureAccountRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    user = _resolve_mcp_identity(db, req)
    rows = db.query(MediaFile).filter(MediaFile.user_id == user.id, MediaFile.deleted_at.is_(None)).order_by(
        MediaFile.id.desc()).limit(20).all()
    return {"files": [{"kind": m.kind, "name": m.name or "", "url": media_library.public_url(m, db),
                       "seconds": m.duration_seconds} for m in rows]}


class PostRequest(_McpIdentityRequest):
    post_id: int


def _mcp_post(db: Session, req: PostRequest) -> SocialPost:
    user = _resolve_mcp_identity(db, req)
    post = db.query(SocialPost).filter(SocialPost.id == req.post_id, SocialPost.user_id == user.id).first()
    if not post:
        raise HTTPException(status_code=404, detail={"error": "post_not_found", "message": "There is no post with that number in this Gootier account."})
    return post


@router.post("/internal/mcp/post", dependencies=[Depends(require_mcp_internal_key)])
def mcp_post(req: PostRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return posts.describe(db, _mcp_post(db, req))


@router.post("/internal/mcp/posts", dependencies=[Depends(require_mcp_internal_key)])
def mcp_posts(req: EnsureAccountRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    user = _resolve_mcp_identity(db, req)
    rows = db.query(SocialPost).filter(SocialPost.user_id == user.id).order_by(SocialPost.id.desc()).limit(20).all()
    return {"posts": [posts.describe(db, p) for p in rows]}


@router.post("/internal/mcp/cancel-post", dependencies=[Depends(require_mcp_internal_key)])
def mcp_cancel_post(req: PostRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    post = _mcp_post(db, req)
    if not posts.cancel(db, post):
        raise HTTPException(status_code=409, detail={"error": "already_sent", "message": "That post has already been sent, so it can no longer be cancelled."})
    return posts.describe(db, post)


class ScheduleEmailBlastRequest(_McpIdentityRequest):
    subject: str = Field(..., min_length=1, max_length=200)
    body_html: str = Field(..., min_length=1)
    recipients: List[str]
    scheduled_at: datetime | None = None


@router.post("/internal/mcp/schedule-email-blast", dependencies=[Depends(require_mcp_internal_key)])
def mcp_schedule_email_blast(req: ScheduleEmailBlastRequest, response: Response,
                             db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    user = _resolve_mcp_identity(db, req)

    if not req.recipients:
        # Same reasoning as schedule-post's empty-connection_ids guard: an
        # empty list still passes the recipient cap (0 never exceeds it)
        # and would create a junk EmailBlast row for zero actual communication. Found during
        # the Part A whole-branch review re-examining the per-task
        # conclusion that the status ternary "fails safe" -- it does avoid a
        # false SUCCESS, but not wasted quota or a junk row, which is the
        # same class of harm the connection_ids guard exists to prevent.
        raise HTTPException(status_code=400,
                            detail={"error": "invalid_recipients",
                                    "message": "recipients must not be empty"})

    from services.blast_billing import check_cap, debit_sent, estimate_tokens_for
    check_cap(db, len(req.recipients))
    token_wallet.require_tokens(db, user, estimate_tokens_for(len(req.recipients)),
                                return_to=None, purchase_url=_mcp_purchase_url(user))

    blast = EmailBlast(
        user_id=user.id,
        subject=req.subject,
        body_html=req.body_html,
        recipient_list="\n".join(req.recipients),
        recipient_count=len(req.recipients),
        scheduled_at=_utc(req.scheduled_at),
        # Sent inside this request: never "pending", so it cannot be moved, cancelled or sent twice.
        status="pending" if req.scheduled_at else "sending",
        claimed_at=None if req.scheduled_at else datetime.utcnow(),
    )
    db.add(blast)
    db.commit()
    db.refresh(blast)

    if not req.scheduled_at:
        sent, failed = send_blast_email(blast.subject, blast.body_html, req.recipients)
        blast.sent_count = sent
        blast.failed_count = failed
        blast.status = ("sent" if failed == 0 and sent > 0
                        else "partial" if sent > 0 else "failed")
        db.commit()
        debit_sent(db, user, blast_id=blast.id, sent=sent)

    log_action(db, user, "CREATE", "EmailBlast", str(blast.id), detail="via MCP")
    return {"id": blast.id, "status": blast.status}


class DraftCampaignRequest(_McpIdentityRequest):
    plan: str = Field(..., min_length=10)
    schedule: str = ""
    count: int = Field(5, ge=1, le=20)
    channels: List[str] = ["social_post", "email_blast"]


@router.post("/internal/mcp/draft-campaign", dependencies=[Depends(require_mcp_internal_key)])
def mcp_draft_campaign(req: DraftCampaignRequest, response: Response,
                       db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    user = _resolve_mcp_identity(db, req)

    from services.ai_generator import DEFAULT_MODEL_RATE_KEY
    token_wallet.require_tokens(db, user, 40_000, return_to=None,
                                purchase_url=_mcp_purchase_url(user))

    try:
        result = generate_campaign(plan=req.plan, schedule=req.schedule,
                                   count=req.count, channels=req.channels)
    except Exception:
        # Never relay the raw exception text: a bug inside generate_campaign
        # (a malformed-response KeyError, an SDK error) would otherwise
        # surface verbatim through a 502 an MCP client renders to the
        # customer, and would read as generic upstream-AI flakiness instead
        # of the programming bug it might actually be. The real exception
        # goes to the log, where it belongs.
        log.exception("draft-campaign failed for user %s", user.id)
        raise HTTPException(status_code=502,
                            detail={"error": "ai_generation_failed",
                                    "message": "AI generation failed, please try again."})

    usage = result.pop("_usage", None) or {}
    n = len((result or {}).get("items", []))
    token_wallet.debit_after_success(
        db, user, DEFAULT_MODEL_RATE_KEY,
        f"gootier-aicampaign-{secrets.token_urlsafe(12)}",
        summary=f"AI campaign draft, {n} items", **usage)
    log_action(db, user, "AI_GENERATE", "Campaign",
              detail=f"Generated {n} item(s) via MCP")
    return result


@router.post("/internal/handoff", dependencies=[Depends(require_internal_key)])
def handoff(req: HandoffRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"

    app_url = get_env("APP_URL", "").rstrip("/")
    if not app_url:
        raise HTTPException(status_code=500, detail="APP_URL is not configured")

    email = req.email.strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=422, detail="invalid email")

    user = resolve_or_create_gootier_user(
        db, jhome_sub=req.jhome_sub, email=email,
        email_verified=req.email_verified, name=req.name,
    )

    token = generate_token()
    db.add(HandoffToken(token_hash=hash_token(token), user_id=user.id,
                         expires_at=default_expiry()))
    db.commit()

    log.info("handoff minted token for user %s", user.id)
    log_action(db, user, "BACKOFFICE_HANDOFF", "User", str(user.id))

    return {"consume_url": f"{app_url}/sso/consume?token={token}"}
