import calendar as pycal
import re
from datetime import date, datetime, timedelta

import httpx
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from auth import COOKIE_NAME, get_current_user_optional
from database import get_db
from display import connect_ai_config, install_filters
from models import DataDeletionRequest, EmailBlast, MediaJob, SocialConnection, SocialPost, User
from services.account_deletion import delete_account
from services.connections import disconnect
from services.csrf import get_or_create_token, verify_csrf
from services.env_config import get_env
from services.flash import set_flash
from services.next_page import sign_in_first

router = APIRouter()
templates = install_filters(Jinja2Templates(directory="templates"))

# Bump this string whenever the privacy or terms copy materially changes — it
# renders on both pages and signals to users that the policy was revised.
_LEGAL_LAST_UPDATED = "December 24, 2026"
# The registered business name, exactly as on the documents given to Meta and Google.
_OPERATOR = "Biztek.io"


def _ctx(user: User, **extra) -> dict:
    return {"user": user, **extra}


@router.get("/")
async def root(request: Request, user: User = Depends(get_current_user_optional)):
    """The public homepage. App reviewers need a real page here, not a sign-in form."""
    if user:
        return RedirectResponse(url="/dashboard", status_code=303)
    return templates.TemplateResponse(request, "home.html", {"user": None})


@router.get("/data-deletion", include_in_schema=False)
async def data_deletion_page(request: Request, code: str = "", user: User = Depends(get_current_user_optional),
                             db: Session = Depends(get_db)):
    """Instructions, plus the status of one request made through Facebook."""
    done = db.query(DataDeletionRequest).filter(DataDeletionRequest.code == code).first() if code else None
    return templates.TemplateResponse(request, "data_deletion.html", {"user": user, "code": code, "done": done})


@router.post("/profile/delete", include_in_schema=False)
async def delete_my_account(
    confirm: str = Form(""),
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    if not user:                        # the session ran out while the page was open
        return RedirectResponse(url="/login", status_code=303)
    back = RedirectResponse(url="/profile?tab=delete", status_code=303)
    if confirm.strip() != "DELETE":
        set_flash(back, "error", "Type DELETE to confirm. Nothing was deleted.")
        return back
    if user.has_role("admin"):
        set_flash(back, "error", "Administrator accounts cannot be deleted here.")
        return back
    for conn in db.query(SocialConnection).filter(SocialConnection.user_id == user.id).all():
        await disconnect(db, conn)
    delete_account(db, user)
    response = RedirectResponse(url="/", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@router.get("/sw.js", include_in_schema=False)
async def service_worker():
    """Serve the PWA service worker at the origin root.

    The service worker's *scope* (which pages it controls) is bounded by
    the URL path it's served from — `/static/sw.js` would only control
    `/static/*`, which is useless.  Serving it at `/sw.js` lets it
    control the entire origin.  Cache headers stay short so SW updates
    pick up quickly on the next page load.
    """
    from fastapi.responses import FileResponse
    return FileResponse(
        "static/sw.js",
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "public, max-age=0, must-revalidate",
        },
    )


@router.get("/privacy", include_in_schema=False)
async def privacy_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
):
    """Public privacy policy.  Required by every social OAuth provider's
    app-review process — Facebook, Instagram, LinkedIn, TikTok, and
    YouTube all ask for a privacy URL.  Intentionally unauthenticated, but
    we still pass `user` so the public layout can swap Sign in → Dashboard
    when a logged-in user happens to land here."""
    return templates.TemplateResponse(request, "privacy.html", {
        "user": user,
        "updated_date": _LEGAL_LAST_UPDATED,
        "operator": _OPERATOR,
    })


@router.get("/terms", include_in_schema=False)
async def terms_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
):
    """Public terms of service.  Linked from sign-up + the footer."""
    return templates.TemplateResponse(request, "terms.html", {
        "user": user,
        "updated_date": _LEGAL_LAST_UPDATED,
        "operator": _OPERATOR,
    })


@router.get("/offline", include_in_schema=False)
async def offline_page(request: Request):
    """Static offline fallback served by the SW when navigation fails.

    Auth-optional on purpose so it works even if the user's session is
    stale.  Kept extremely lightweight so it's quick to cache.
    """
    return templates.TemplateResponse(request, "offline.html", {"user": None})


@router.get("/dashboard")
async def dashboard(
    request: Request,
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)
    connections = db.query(SocialConnection).filter(
        SocialConnection.user_id == user.id, SocialConnection.is_active == True,  # noqa: E712
    ).count()
    pending_posts = db.query(SocialPost).filter(
        SocialPost.user_id == user.id, SocialPost.status == "pending",
    ).count()
    pending_blasts = db.query(EmailBlast).filter(
        EmailBlast.user_id == user.id, EmailBlast.status == "pending",
    ).count()
    from datetime import timedelta
    from services.analytics import summarise_metrics
    media_in_flight = db.query(MediaJob).filter(
        MediaJob.user_id == user.id,
        MediaJob.status.in_(("queued", "running")),
    ).order_by(MediaJob.created_at.desc()).limit(8).all()
    # Performance from last 30 days of published posts that have analytics.
    cutoff = datetime.utcnow() - timedelta(days=30)
    analytics_posts = db.query(SocialPost).filter(
        SocialPost.user_id == user.id,
        SocialPost.status.in_(("published", "partial")),
        SocialPost.created_at >= cutoff,
    ).all()
    performance = summarise_metrics(analytics_posts)
    recent_media = db.query(MediaJob).filter(
        MediaJob.user_id == user.id,
        MediaJob.status == "done",
        MediaJob.result_url != None,  # noqa: E711
    ).order_by(MediaJob.completed_at.desc().nullslast()).limit(8).all()
    from services.token_wallet import balance_tokens_or_none, to_display
    raw_balance = balance_tokens_or_none(db, user)
    credit_balance = None if raw_balance is None else to_display(raw_balance)
    return templates.TemplateResponse(request, "dashboard.html", _ctx(
        user,
        connections=connections,
        pending_posts=pending_posts,
        pending_blasts=pending_blasts,
        media_in_flight=media_in_flight,
        recent_media=recent_media,
        credit_balance=credit_balance,
        performance=performance,
    ))


@router.get("/connections")
async def connections_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)
    items = db.query(SocialConnection).filter(
        SocialConnection.user_id == user.id, SocialConnection.is_active == True,  # noqa: E712
    ).all()
    # Tell the template which OAuth flows are configured so we can grey out
    # the rest (with a hint pointing the admin at /admin/env).
    from services.env_config import get_env
    platform_status = {
        "meta_configured":     bool(get_env("META_APP_ID")),
        "linkedin_configured": bool(get_env("LINKEDIN_CLIENT_ID")),
        "tiktok_configured":   bool(get_env("TIKTOK_CLIENT_KEY")),
        "youtube_configured":  bool(get_env("YOUTUBE_CLIENT_ID")),
    }
    return templates.TemplateResponse(request, "connections.html", _ctx(
        user, connections=items, platform_status=platform_status,
    ))


@router.get("/compose")
async def compose_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)
    items = db.query(SocialConnection).filter(
        SocialConnection.user_id == user.id, SocialConnection.is_active == True,  # noqa: E712
    ).all()
    return templates.TemplateResponse(request, "compose.html", _ctx(user, connections=items))


@router.get("/ai-builder")
async def ai_builder_page(request: Request, user: User = Depends(get_current_user_optional)):
    if not user:
        return sign_in_first(request)
    return templates.TemplateResponse(request, "ai_builder.html", _ctx(user))


@router.get("/scheduled")
async def scheduled_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)
    posts = db.query(SocialPost).filter(
        SocialPost.user_id == user.id, SocialPost.status == "pending",
    ).order_by(SocialPost.scheduled_at.asc()).all()
    blasts = db.query(EmailBlast).filter(
        EmailBlast.user_id == user.id, EmailBlast.status == "pending",
    ).order_by(EmailBlast.scheduled_at.asc()).all()
    return templates.TemplateResponse(request, "scheduled.html", _ctx(
        user, posts=posts, blasts=blasts,
    ))


@router.get("/calendar/{token}.ics")
async def calendar_feed(token: str, db: Session = Depends(get_db)):
    """Per-user iCalendar feed. Token in the URL path is the only auth —
    pick it from /calendar's Subscribe panel. Returns text/calendar so
    Google Calendar, Outlook, and Apple Calendar can subscribe directly."""
    from fastapi import Response, HTTPException
    from services.env_config import get_env
    from services.icalendar import build_ics
    user = db.query(User).filter(
        User.calendar_token == token, User.is_active == True,  # noqa: E712
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="Calendar not found")
    app_url = (get_env("APP_URL", "") or "https://gootier.jhomeautomation.com").rstrip("/")
    ics = build_ics(db, user, app_url)
    return Response(
        content=ics,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'inline; filename="gootier.ics"',
            # Short cache so clients pick up new items reasonably fast.
            "Cache-Control": "public, max-age=300",
        },
    )


@router.get("/studio")
async def studio_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)
    from models import MediaJob
    from services.media import tts_catalog
    from services.token_wallet import balance_tokens_or_none, to_display
    clips = db.query(MediaJob).filter(
        MediaJob.user_id == user.id,
        MediaJob.kind == "video",
        MediaJob.status == "done",
        MediaJob.result_url != None,  # noqa: E711
    ).order_by(MediaJob.completed_at.desc().nullslast()).limit(50).all()
    cat = tts_catalog()
    default_model_key = next((k for k, v in cat.items() if v.get("default")), None) or next(iter(cat))
    tts_voices = [v[0] for v in cat[default_model_key]["voices"]] if default_model_key else []
    raw_balance = balance_tokens_or_none(db, user)
    return templates.TemplateResponse(request, "studio.html", _ctx(
        user, clips=clips,
        credit_balance=None if raw_balance is None else to_display(raw_balance),
        tts_voices=tts_voices,
    ))


@router.get("/blasts")
async def blasts_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)
    history = db.query(EmailBlast).filter(
        EmailBlast.user_id == user.id,
    ).order_by(EmailBlast.created_at.desc()).limit(50).all()
    return templates.TemplateResponse(request, "blasts.html", _ctx(user, history=history))


@router.get("/profile")
async def profile_page(
    request: Request,
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)
    connections_count = db.query(SocialConnection).filter(
        SocialConnection.user_id == user.id, SocialConnection.is_active == True,  # noqa: E712
    ).count()
    return templates.TemplateResponse(request, "profile.html", _ctx(
        user, connections_count=connections_count, csrf_token=get_or_create_token(request),
    ))


def _ensure_calendar_token(db: Session, user: User) -> str:
    """Lazy-mint the per-user calendar token on first access."""
    if not user.calendar_token:
        import secrets as _py_secrets
        user.calendar_token = _py_secrets.token_urlsafe(24)
        db.commit()
    return user.calendar_token


@router.get("/calendar")
async def calendar_page(
    request: Request,
    month: str = "",
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if not user:
        return sign_in_first(request)

    today = datetime.utcnow().date()
    anchor = today.replace(day=1)
    if month and re.match(r"^\d{4}-\d{2}$", month):
        try:
            anchor = date(int(month[:4]), int(month[5:7]), 1)
        except ValueError:
            pass

    prev_anchor = (anchor - timedelta(days=1)).replace(day=1)
    if anchor.month == 12:
        next_anchor = date(anchor.year + 1, 1, 1)
    else:
        next_anchor = date(anchor.year, anchor.month + 1, 1)

    cal = pycal.Calendar(firstweekday=6)  # Sunday-first
    weeks = cal.monthdatescalendar(anchor.year, anchor.month)
    range_start = datetime.combine(weeks[0][0], datetime.min.time())
    range_end = datetime.combine(weeks[-1][-1], datetime.max.time())

    posts = db.query(SocialPost).filter(
        SocialPost.user_id == user.id,
        SocialPost.scheduled_at != None,  # noqa: E711
        SocialPost.scheduled_at >= range_start,
        SocialPost.scheduled_at <= range_end,
    ).all()
    blasts = db.query(EmailBlast).filter(
        EmailBlast.user_id == user.id,
        EmailBlast.scheduled_at != None,  # noqa: E711
        EmailBlast.scheduled_at >= range_start,
        EmailBlast.scheduled_at <= range_end,
    ).all()

    items_by_date: dict = {}
    for p in posts:
        items_by_date.setdefault(p.scheduled_at.date(), []).append({
            "kind": "social_post",
            "id": p.id,
            "time": p.scheduled_at.strftime("%H:%M"),
            "iso": p.scheduled_at.strftime("%Y-%m-%d %H:%M UTC"),
            "preview": (p.content or "")[:60],
            "content": p.content or "",
            "subject": None,
            "status": p.status,
            "ai": p.ai_generated,
        })
    for b in blasts:
        items_by_date.setdefault(b.scheduled_at.date(), []).append({
            "kind": "email_blast",
            "id": b.id,
            "time": b.scheduled_at.strftime("%H:%M"),
            "iso": b.scheduled_at.strftime("%Y-%m-%d %H:%M UTC"),
            "preview": b.subject,
            "content": b.body_html or "",
            "subject": b.subject,
            "status": b.status,
            "ai": b.ai_generated,
            "recipients": b.recipient_count,
        })
    for d in items_by_date:
        items_by_date[d].sort(key=lambda x: x["time"])

    # Subscribe-to-calendar — generate the per-user iCal URL so Google /
    # Outlook / Apple Calendar can poll the feed and one-way mirror what's
    # scheduled in Gootier.
    from services.env_config import get_env
    token = _ensure_calendar_token(db, user)
    app_url = (get_env("APP_URL", "") or f"{request.url.scheme}://{request.url.netloc}").rstrip("/")
    https_ics = f"{app_url}/calendar/{token}.ics"
    webcal_ics = https_ics.replace("https://", "webcal://").replace("http://", "webcal://")

    return templates.TemplateResponse(request, "calendar.html", _ctx(
        user,
        anchor=anchor,
        weeks=weeks,
        items_by_date=items_by_date,
        today=today,
        prev_anchor=prev_anchor.strftime("%Y-%m"),
        next_anchor=next_anchor.strftime("%Y-%m"),
        month_label=anchor.strftime("%B %Y"),
        total_items=sum(len(v) for v in items_by_date.values()),
        ics_url=https_ics,
        webcal_url=webcal_ics,
    ))


_AI_UNAVAILABLE = "Connecting your AI isn't available right now. Try again shortly."


async def _post_handoff(url: str, key: str, body: dict) -> tuple[int, dict]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0),
                                 follow_redirects=False) as client:
        resp = await client.post(url, headers={"X-Internal-Key": key}, json=body)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}


@router.get("/connect-ai")
async def connect_ai(request: Request, user: User = Depends(get_current_user_optional)):
    """Hand the signed-in Gootier user to the Gootier MCP's /connect page
    (spec: Biztek-MCP-Server docs/superpowers/specs/
    2026-12-19-gootier-tools-in-mcp-server-design.md, Piece 2)."""
    if not user:
        return sign_in_first(request)
    base, key = connect_ai_config()
    back = RedirectResponse(url="/profile", status_code=303)
    if not base or not key:
        set_flash(back, "error", _AI_UNAVAILABLE)
        return back
    body = {"email": user.email, "name": user.nickname or user.username,
            "jhome_sub": user.jhome_sub, "email_verified": bool(user.is_verified),
            "gootier_user_id": user.id}
    try:
        status, data = await _post_handoff(f"{base}/internal/handoff", key, body)
    except httpx.HTTPError:
        set_flash(back, "error", _AI_UNAVAILABLE)
        return back
    consume = data.get("consume_url")
    if status == 200 and isinstance(consume, str) and consume.startswith(f"{base}/enter?"):
        return RedirectResponse(url=consume, status_code=303)
    detail = data.get("detail")
    message = detail.get("message") if isinstance(detail, dict) else None
    set_flash(back, "error", message[:200] if isinstance(message, str) and message else _AI_UNAVAILABLE)
    return back
