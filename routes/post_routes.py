"""The Posts page and the TikTok approval screen."""
import logging
from datetime import datetime
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from auth import get_current_user_optional
from database import get_db
from display import install_filters
from models import EmailBlast, PostTarget, SocialConnection, SocialPost, User, log_action
from services import posts
from services.connections import ReconnectNeeded, fresh_token
from services.csrf import get_or_create_token, verify_csrf
from services.flash import set_flash
from services.media_library import MediaProblem, find_owned
from services.next_page import sign_in_first
from services.publishing import engine, tiktok

logger = logging.getLogger("gootier.posts")
OLD = {"published": ("published",), "failed": ("failed", "partial")}

router = APIRouter()
templates = install_filters(Jinja2Templates(directory="templates"))

TABS = {
    "upcoming": ("Upcoming", PostTarget.status.in_(("queued", "publishing", "processing"))),
    "needs-you": ("Needs you", (PostTarget.status == "needs_approval") | ((PostTarget.status == "failed") & (PostTarget.error_code == "reconnect"))),
    "published": ("Published", PostTarget.status.in_(("published", "delivered"))),
    "failed": ("Failed", PostTarget.status == "failed"),
}


@router.get("/scheduled")
def posts_page(request: Request, tab: str = "upcoming", user: User = Depends(get_current_user_optional), db: Session = Depends(get_db)):
    if not user:
        return sign_in_first(request)
    tab = tab if tab in TABS else "upcoming"

    def matching(key):
        found = SocialPost.id.in_(db.query(PostTarget.post_id).filter(TABS[key][1]))
        if key in OLD:      # sent before each channel had its own row
            found = found | (SocialPost.status.in_(OLD[key]) & ~SocialPost.id.in_(db.query(PostTarget.post_id)))
        return db.query(SocialPost).filter(SocialPost.user_id == user.id, found)
    waiting = db.query(EmailBlast).filter(EmailBlast.user_id == user.id, EmailBlast.status.in_(("pending", "sending"))).order_by(
        EmailBlast.scheduled_at.asc()).all()
    # A campaign email saved without a time is never sent, so it is not "upcoming".
    untimed = [b for b in waiting if b.status == "pending" and b.scheduled_at is None]
    blasts = {"upcoming": [b for b in waiting if b not in untimed], "needs-you": untimed}
    tabs = [{"key": key, "label": label, "count": matching(key).count() + len(blasts.get(key, []))}
            for key, (label, _) in TABS.items()]
    found = matching(tab)
    order = SocialPost.scheduled_at.asc() if tab == "upcoming" else SocialPost.id.desc()
    return templates.TemplateResponse(request, "scheduled.html", {
        "user": user, "tab": tab, "tabs": tabs, "posts": [posts.describe(db, p) for p in found.order_by(order).limit(100)],
        "blasts": blasts.get(tab, [])})


def _waiting(db: Session, user: User, post_id: int, target_id: int):
    row = db.query(PostTarget, SocialPost, SocialConnection).join(SocialPost, SocialPost.id == PostTarget.post_id).join(
        SocialConnection, SocialConnection.id == PostTarget.connection_id).filter(
        PostTarget.id == target_id, PostTarget.post_id == post_id, SocialPost.user_id == user.id,
        PostTarget.platform == "tiktok").first()
    if not row:
        raise HTTPException(status_code=404, detail="Post not found")
    return row


def _leave(kind: str, message: str, url: str = "/scheduled?tab=needs-you") -> RedirectResponse:
    response = RedirectResponse(url=url, status_code=303)
    set_flash(response, kind, message)
    return response


async def _media_not_ready(db: Session, post: SocialPost) -> Optional[RedirectResponse]:
    """Brings in finished AI media (nothing is sent before approval, so this is where it
    first arrives). A redirect that explains, or None when the post has what it needs."""
    try:
        if await engine.prepare_media(db, post) == "wait":
            return _leave("info", "The picture or video is still being made. Come back in a few minutes.")
    except MediaProblem as exc:
        db.rollback()
        return _leave("error", str(exc))
    except Exception as exc:
        db.rollback()
        logger.error("post %s: preparing media failed (%s)", post.id, type(exc).__name__)
        return _leave("error", "The picture or video for this post could not be prepared. Please try again.")
    return None


async def _account(db: Session, conn: SocialConnection):
    """(what TikTok says about the account right now, None) or (None, a redirect that explains)."""
    try:
        info, code = await tiktok.creator_info(await fresh_token(db, conn.id))
        if info:
            return info, None
        return None, _leave("error", tiktok.refusal(code).message)
    except ReconnectNeeded:
        return None, _leave("error", "TikTok needs to be connected again first.", "/connections?connect=tiktok")
    except httpx.HTTPError:
        return None, _leave("error", "TikTok is not answering. Please try again in a few minutes.")


def _screen(request, user, post, target, conn, info, video, choices, problems, status=200):
    return templates.TemplateResponse(request, "tiktok_approve.html", {
        "user": user, "post": post, "target": target, "conn": conn, "info": info, "video": video, "choices": choices,
        "problems": problems, "now": datetime.utcnow, "csrf_token": get_or_create_token(request)}, status_code=status)


@router.get("/posts/{post_id}/tiktok/{target_id}")
async def approve_page(post_id: int, target_id: int, request: Request,
                       user: User = Depends(get_current_user_optional), db: Session = Depends(get_db)):
    if not user:
        return sign_in_first(request)
    target, post, conn = _waiting(db, user, post_id, target_id)
    if target.status != "needs_approval":
        return _leave("info", "This post does not need approval any more.", "/scheduled")
    away = await _media_not_ready(db, post)
    if away:
        return away
    info, away = await _account(db, conn)
    if away:
        return away
    video = find_owned(db, user.id, post.video_url or "")
    return _screen(request, user, post, target, conn, info, video, {}, [])


@router.post("/posts/{post_id}/tiktok/{target_id}")
async def approve(post_id: int, target_id: int, request: Request, title: str = Form("", max_length=2200),
                  privacy_level: str = Form(""), allow_comment: Optional[str] = Form(None), allow_duet: Optional[str] = Form(None),
                  allow_stitch: Optional[str] = Form(None), disclose: Optional[str] = Form(None),
                  your_brand: Optional[str] = Form(None), branded_content: Optional[str] = Form(None),
                  ai_generated: Optional[str] = Form(None), user: User = Depends(get_current_user_optional),
                  db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    if not user:
        return sign_in_first(request)
    target, post, conn = _waiting(db, user, post_id, target_id)
    away = await _media_not_ready(db, post)
    if away:
        return away
    info, away = await _account(db, conn)
    if away:
        return away
    choices = {"title": title.strip(), "privacy_level": privacy_level, "disclose": bool(disclose),
               "your_brand": bool(your_brand), "branded_content": bool(branded_content), "ai_generated": bool(ai_generated),
               "allow_comment": bool(allow_comment) and not info.get("comment_disabled"),
               "allow_duet": bool(allow_duet) and not info.get("duet_disabled"),
               "allow_stitch": bool(allow_stitch) and not info.get("stitch_disabled")}
    video = find_owned(db, user.id, post.video_url or "")
    problems = tiktok.approval_problems(choices, info, video)
    if problems:
        return _screen(request, user, post, target, conn, info, video, choices, problems, 422)
    if not posts.approve(db, post, target, choices):
        return _leave("info", "This post does not need approval any more.", "/scheduled")
    log_action(db, user, "APPROVE", "SocialPost", str(post.id), detail="TikTok")
    return _leave("success", "Approved. TikTok can take a few minutes to show the post after it goes out.", "/scheduled")
