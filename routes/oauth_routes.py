"""OAuth-based social-account connections.

One connect-via-login flow per platform. State is HMAC-signed and binds the
authenticated session to the callback, for 15 minutes. PKCE is not used:
every platform here treats Gootier as a confidential web client.
"""
import functools
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session, object_session

from auth import SECRET_KEY, get_current_user_optional
from database import get_db
from models import User, log_action
from services import connect_notices, connections, meta_graph
from services.account_reclaim import reclaim
from services.platform_cards import may_connect
from services.env_config import get_env
from services.flash import set_flash
from services.friendly_connect import (
    ConnectProblem, describe, friendly, reason_for_error, refused_reason,
)
from services.provider_faults import SETUP_MESSAGE
from services.next_page import signed_in_redirect

router = APIRouter(prefix="/oauth")
logger = logging.getLogger("gootier.connect")


# --------------------------------------------------------------------------- #
# State helpers (HMAC-signed)
# --------------------------------------------------------------------------- #

STATE_SECONDS = 15 * 60


def _state_signature(payload: str) -> str:
    return hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()[:24]


def _sign_state(purpose: str, user_id: int) -> str:
    """State = `<purpose>:<user_id>:<issued_at>:<nonce>:<sig>`."""
    payload = f"{purpose}:{user_id}:{int(time.time())}:{secrets.token_urlsafe(16)}"
    return f"{payload}:{_state_signature(payload)}"


def _state_ok(state: str, purpose: str, expected_user_id: int) -> bool:
    """False if forged, made for another platform or person, or over 15 minutes old."""
    payload, _, sig = (state or "").rpartition(":")
    parts = payload.split(":")
    if len(parts) != 4 or not hmac.compare_digest(sig.encode(), _state_signature(payload).encode()):
        return False
    return (parts[:2] == [purpose, str(expected_user_id)]
            and 0 <= time.time() - int(parts[2]) <= STATE_SECONDS)


def _state_user(state: str, purpose: str) -> Optional[int]:
    """Who a state was made for, if it is one of ours and still fresh."""
    owner = (state or "").split(":")[1:2]
    return int(owner[0]) if owner and owner[0].isdigit() and _state_ok(state, purpose, int(owner[0])) else None


def _expiry(token: dict, key: str = "expires_in") -> Optional[datetime]:
    return datetime.utcnow() + timedelta(seconds=int(token[key])) if token.get(key) else None


def _connected(db: Session, user: User, platform: str, names: list[str]) -> RedirectResponse:
    connect_notices.clear(db, user.id, platform)
    log_action(db, user, "CREATE", "SocialConnection", detail=f"{platform}: {len(names)} connected")
    response = RedirectResponse(url="/connections", status_code=303)
    response.headers["Cache-Control"] = "no-store"
    set_flash(response, "success", "Connected: " + ", ".join(names))
    return response


def _connect_user(user: Optional[User], platform: str = "") -> User:
    if user is None:
        raise ConnectProblem("signed_out")
    if platform and not may_connect(object_session(user), user, platform):
        raise ConnectProblem("not_configured")
    return user


def _check_callback(platform: str, user: Optional[User], code: str, state: str, error: str) -> None:
    """Every connect callback starts here."""
    if user is None:
        raise ConnectProblem("signed_out", user_id=_state_user(state, platform))
    if error:
        raise ConnectProblem(reason_for_error(error, platform))
    if not code or not _state_ok(state, platform, user.id):
        raise ConnectProblem("expired")


# --------------------------------------------------------------------------- #
# Facebook + Instagram (one Meta app, two platforms)
# --------------------------------------------------------------------------- #

def _meta_app_id() -> str:     return get_env("META_APP_ID", "")
def _meta_app_secret() -> str: return get_env("META_APP_SECRET", "")
def _meta_redirect() -> str:
    return get_env("META_OAUTH_REDIRECT", "http://localhost:8000/oauth/facebook/callback")

@router.get("/facebook/start")
@friendly("facebook")
async def facebook_start(user: User = Depends(get_current_user_optional), db: Session = Depends(get_db)):
    user = _connect_user(user, "facebook")
    if not _meta_app_id():
        raise ConnectProblem("not_configured")
    params = {"client_id": _meta_app_id(), "redirect_uri": _meta_redirect(), "response_type": "code",
              "state": _sign_state("facebook", user.id)}
    config_id = get_env("META_LOGIN_CONFIG_ID", "", db=db)
    if config_id:                       # Facebook Login for Business: the permissions live in the configuration
        params["config_id"] = config_id
    else:
        params["scope"] = ",".join(meta_graph.SCOPES)
        params["auth_type"] = "rerequest"   # ask again for anything they turned down before
    return RedirectResponse(url=f"{meta_graph.DIALOG}?{urlencode(params)}", status_code=303)


@router.get("/facebook/callback")
@friendly("facebook")
async def facebook_callback(
    code: str = "",
    state: str = "",
    error: str = "",
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    _check_callback("facebook", user, code, state, error)

    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await meta_graph.long_lived_user_token(
            client, app_id=_meta_app_id(), app_secret=_meta_app_secret(), code=code, redirect_uri=_meta_redirect())
        granted = await meta_graph.granted_scopes(client, token)
        if not meta_graph.FACEBOOK_NEEDS <= granted:
            raise ConnectProblem("missing_permission")
        person = await meta_graph.user_id(client, token)
        pages = await meta_graph.list_pages(client, token)
    if not pages:
        raise ConnectProblem("no_pages")

    names = []
    for page in pages:
        common = {"access_token": page["access_token"], "scopes": granted, "provider_user_id": person}
        name = page.get("name") or page["id"]
        connections.upsert(db, user, platform="facebook", external_id=page["id"], name=name, **common)
        names.append(name)
        ig = page.get("instagram_business_account") or {}
        if ig.get("id") and "instagram_content_publish" in granted:
            handle = f"@{ig.get('username') or ig['id']}"
            connections.upsert(db, user, platform="instagram", external_id=ig["id"], name=handle, **common)
            names.append(handle)
    db.commit()
    return _connected(db, user, "facebook", names)


# --------------------------------------------------------------------------- #
# LinkedIn — OAuth 2.0 (no PKCE required for confidential clients)
# --------------------------------------------------------------------------- #

def _li_client_id() -> str:     return get_env("LINKEDIN_CLIENT_ID", "")
def _li_client_secret() -> str: return get_env("LINKEDIN_CLIENT_SECRET", "")
def _li_redirect() -> str:
    return get_env("LINKEDIN_OAUTH_REDIRECT", "http://localhost:8000/oauth/linkedin/callback")

LI_AUTHORIZE = "https://www.linkedin.com/oauth/v2/authorization"
LI_TOKEN     = "https://www.linkedin.com/oauth/v2/accessToken"
LI_USERINFO  = "https://api.linkedin.com/v2/userinfo"
LI_SCOPES    = "openid profile email w_member_social"


@router.get("/linkedin/start")
@friendly("linkedin")
async def linkedin_start(user: User = Depends(get_current_user_optional)):
    user = _connect_user(user, "linkedin")
    if not _li_client_id():
        raise ConnectProblem("not_configured")
    params = {
        "response_type": "code",
        "client_id": _li_client_id(),
        "redirect_uri": _li_redirect(),
        "scope": LI_SCOPES,
        "state": _sign_state("linkedin", user.id),
    }
    return RedirectResponse(url=f"{LI_AUTHORIZE}?{urlencode(params)}", status_code=303)


@router.get("/linkedin/callback")
@friendly("linkedin")
async def linkedin_callback(
    code: str = "",
    state: str = "",
    error: str = "",
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    _check_callback("linkedin", user, code, state, error)

    async with httpx.AsyncClient(timeout=30.0) as client:
        token_resp = await client.post(LI_TOKEN, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": _li_redirect(),
            "client_id": _li_client_id(), "client_secret": _li_client_secret()})
        token_resp.raise_for_status()
        token = token_resp.json()
        scopes = set(re.split(r"[ ,]+", token.get("scope", "")))
        if "w_member_social" not in scopes:
            raise ConnectProblem("missing_permission")
        me_resp = await client.get(LI_USERINFO, headers={"Authorization": f"Bearer {token['access_token']}"})
        me_resp.raise_for_status()
        me = me_resp.json()
    name = me.get("name") or "LinkedIn profile"
    connections.upsert(db, user, platform="linkedin", external_id=me["sub"], name=name, access_token=token["access_token"],
                       expires_at=_expiry(token), scopes=scopes, provider_user_id=me["sub"])
    db.commit()
    return _connected(db, user, "linkedin", [name])


# --------------------------------------------------------------------------- #
# YouTube — Google OAuth 2.0 (sensitive scope: youtube.upload)
# --------------------------------------------------------------------------- #

def _yt_client_id() -> str:     return get_env("YOUTUBE_CLIENT_ID", "")
def _yt_client_secret() -> str: return get_env("YOUTUBE_CLIENT_SECRET", "")
def _yt_redirect() -> str:
    return get_env("YOUTUBE_OAUTH_REDIRECT", "http://localhost:8000/oauth/youtube/callback")

YT_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
YT_TOKEN     = "https://oauth2.googleapis.com/token"
YT_CHANNELS  = "https://www.googleapis.com/youtube/v3/channels"
YT_SCOPES    = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"


@router.get("/youtube/start")
@friendly("youtube")
async def youtube_start(user: User = Depends(get_current_user_optional)):
    user = _connect_user(user, "youtube")
    if not _yt_client_id():
        raise ConnectProblem("not_configured")
    params = {
        "client_id": _yt_client_id(),
        "redirect_uri": _yt_redirect(),
        "response_type": "code",
        "scope": YT_SCOPES,
        "state": _sign_state("youtube", user.id),
        # access_type=offline + prompt=consent forces Google to return a
        # refresh_token. Without prompt=consent on re-auth Google withholds
        # the refresh_token and breaks scheduled uploads.
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
    }
    return RedirectResponse(url=f"{YT_AUTHORIZE}?{urlencode(params)}", status_code=303)


@router.get("/youtube/callback")
@friendly("youtube")
async def youtube_callback(
    code: str = "",
    state: str = "",
    error: str = "",
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    _check_callback("youtube", user, code, state, error)

    async with httpx.AsyncClient(timeout=30.0) as client:
        token_resp = await client.post(YT_TOKEN, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": _yt_redirect(),
            "client_id": _yt_client_id(), "client_secret": _yt_client_secret()})
        token_resp.raise_for_status()
        token = token_resp.json()
        scopes = set(token.get("scope", "").split())
        if not set(YT_SCOPES.split()) <= scopes:        # Google lets people untick each one
            raise ConnectProblem("missing_permission")
        ch_resp = await client.get(YT_CHANNELS, params={"mine": "true", "part": "snippet"},
                                   headers={"Authorization": f"Bearer {token['access_token']}"})
        ch_resp.raise_for_status()
        channels = ch_resp.json().get("items") or []
    if not channels:
        raise ConnectProblem("no_channel")
    names = []
    for channel in channels:
        name = channel["snippet"].get("title") or "YouTube channel"
        connections.upsert(db, user, platform="youtube", external_id=channel["id"], name=name,
                           access_token=token["access_token"], refresh_token=token.get("refresh_token"),
                           expires_at=_expiry(token), refresh_expires_at=_expiry(token, "refresh_token_expires_in"), scopes=scopes)
        names.append(name)
    db.commit()
    return _connected(db, user, "youtube", names)


# --------------------------------------------------------------------------- #
# TikTok — OAuth 2.0
# --------------------------------------------------------------------------- #

def _tt_client_key() -> str:    return get_env("TIKTOK_CLIENT_KEY", "")
def _tt_client_secret() -> str: return get_env("TIKTOK_CLIENT_SECRET", "")
def _tt_redirect() -> str:
    return get_env("TIKTOK_OAUTH_REDIRECT", "http://localhost:8000/oauth/tiktok/callback")

TT_AUTHORIZE = "https://www.tiktok.com/v2/auth/authorize/"
TT_TOKEN     = "https://open.tiktokapis.com/v2/oauth/token/"
TT_USERINFO  = "https://open.tiktokapis.com/v2/user/info/"


@router.get("/tiktok/start")
@friendly("tiktok")
async def tiktok_start(user: User = Depends(get_current_user_optional)):
    user = _connect_user(user, "tiktok")
    if not _tt_client_key():
        raise ConnectProblem("not_configured")
    params = {
        "client_key": _tt_client_key(),
        "response_type": "code",
        "scope": get_env("TIKTOK_SCOPES", "") or "user.info.basic,video.upload",
        "redirect_uri": _tt_redirect(),
        "state": _sign_state("tiktok", user.id),
    }
    return RedirectResponse(url=f"{TT_AUTHORIZE}?{urlencode(params)}", status_code=303)


@router.get("/tiktok/callback")
@friendly("tiktok")
async def tiktok_callback(
    code: str = "",
    state: str = "",
    error: str = "",
    user: User = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    _check_callback("tiktok", user, code, state, error)

    async with httpx.AsyncClient(timeout=30.0) as client:
        token_resp = await client.post(TT_TOKEN, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": _tt_redirect(),
            "client_key": _tt_client_key(), "client_secret": _tt_client_secret()})
        token_resp.raise_for_status()
        token = token_resp.json()                       # errors can arrive with HTTP 200: no open_id then
        if isinstance(token, dict) and not token.get("open_id") and (reason := refused_reason("tiktok", token_resp)):
            raise ConnectProblem(reason)
        scopes = set(token.get("scope", "").split(","))
        if token["open_id"] and not scopes & {"video.upload", "video.publish"}:
            raise ConnectProblem("missing_permission")
        me_resp = await client.get(TT_USERINFO, params={"fields": "open_id,display_name"},
                                   headers={"Authorization": f"Bearer {token['access_token']}"})
        me = ((me_resp.json().get("data") or {}).get("user") or {}) if me_resp.status_code == 200 else {}
    name = me.get("display_name") or "TikTok account"
    connections.upsert(db, user, platform="tiktok", external_id=token["open_id"], name=name,
                       access_token=token["access_token"], refresh_token=token["refresh_token"],
                       expires_at=_expiry(token), refresh_expires_at=_expiry(token, "refresh_expires_in"), scopes=scopes)
    db.commit()
    return _connected(db, user, "tiktok", [name])


# --------------------------------------------------------------------------- #
# "Sign in with Google" — identity-only OAuth (NOT a social connection).
#
# Reuses the YouTube OAuth client by default (Google's developer console
# issues one client ID per project; you just register multiple redirect URIs
# under it).  Setting GOOGLE_AUTH_CLIENT_ID/SECRET overrides that fallback
# if you'd rather use a dedicated client for sign-in.
# --------------------------------------------------------------------------- #

def _google_auth_client_id() -> str:
    return get_env("GOOGLE_AUTH_CLIENT_ID", "") or get_env("YOUTUBE_CLIENT_ID", "")


def _google_auth_client_secret() -> str:
    return get_env("GOOGLE_AUTH_CLIENT_SECRET", "") or get_env("YOUTUBE_CLIENT_SECRET", "")


def _google_auth_redirect() -> str:
    return get_env(
        "GOOGLE_AUTH_REDIRECT",
        "http://localhost:8000/oauth/google/callback",
    )


GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN     = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO  = "https://openidconnect.googleapis.com/v1/userinfo"
# openid -> get a stable Google account ID in the `sub` claim
# email   -> read the user's email address + email_verified
# profile -> read display name (used as nickname)
GOOGLE_AUTH_SCOPES = "openid email profile"

RECLAIMED = ("This email had never been confirmed, so for your safety we removed the old password, "
             "disconnected social accounts and cancelled scheduled posts and emails. Connect your accounts again.")

# There is no signed-in user to bind the state to, so it is bound to the browser
# instead. Without this, someone could send a visitor a callback link that signs
# them into the sender's account.
GOOGLE_STATE_COOKIE = "g_signin_state"
_GOOGLE_AGAIN = "Sign-in with Google did not finish. Please try again."


def _sign_in_page(handler):
    """Any unexpected failure ends on the sign-in page, never on an error dump."""
    @functools.wraps(handler)
    async def inner(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except Exception as exc:
            logger.error("google sign-in failed: %s", describe(exc))
            ours = isinstance(exc, httpx.HTTPStatusError) and refused_reason("google", exc.response) == "setup"
            return _google_auth_fail(kwargs["request"], SETUP_MESSAGE if ours else _GOOGLE_AGAIN)
    return inner


@router.get("/google/start", include_in_schema=False)
@_sign_in_page
async def google_auth_start(request: Request):
    """Kicks off "Sign in with Google".  Unauthenticated — that's the point."""
    if not _google_auth_client_id():
        return _google_auth_fail(request, "Sign-in with Google is not available right now.")
    # No user yet (we're signing IN), so user id 0 and a cookie on this browser.
    state = _sign_state("google", 0)
    params = {
        "client_id": _google_auth_client_id(),
        "redirect_uri": _google_auth_redirect(),
        "response_type": "code",
        "scope": GOOGLE_AUTH_SCOPES,
        "state": state,
        "access_type": "online",            # no refresh token needed — we just want identity
        "include_granted_scopes": "true",
        "prompt": "select_account",         # always show the account picker
    }
    response = RedirectResponse(url=f"{GOOGLE_AUTHORIZE}?{urlencode(params)}", status_code=303)
    response.set_cookie(GOOGLE_STATE_COOKIE, state, max_age=STATE_SECONDS, path="/oauth/google",
                        httponly=True, samesite="lax",
                        secure=os.getenv("ENV", "").lower() in {"prod", "production"})
    return response


@router.get("/google/callback", include_in_schema=False)
@_sign_in_page
async def google_auth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
):
    """Receives Google's callback, finds-or-creates the User, sets the JWT
    cookie, and redirects to /dashboard.  Renders the sign-in page with a 400 on
    any forged or malformed input so a stray callback URL never auto-creates an
    account."""
    import secrets as _py_secrets
    from auth import create_access_token, hash_password, set_session_cookie
    from services.flash import set_flash

    if error:
        cancelled = reason_for_error(error) == "cancelled"
        return _google_auth_fail(
            request, "Sign-in with Google was cancelled." if cancelled else _GOOGLE_AGAIN)
    started_here = hmac.compare_digest(
        state.encode(), request.cookies.get(GOOGLE_STATE_COOKIE, "").encode())
    if not code or not started_here or not _state_ok(state, "google", 0):
        return _google_auth_fail(request, "That sign-in link expired. Please try again.")

    async with httpx.AsyncClient(timeout=30.0) as client:
        token_resp = await client.post(
            GOOGLE_TOKEN,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "code": code,
                "client_id": _google_auth_client_id(),
                "client_secret": _google_auth_client_secret(),
                "redirect_uri": _google_auth_redirect(),
                "grant_type": "authorization_code",
            },
        )
        token_resp.raise_for_status()
        access_token = (token_resp.json() or {}).get("access_token")
        if not access_token:
            return _google_auth_fail(request, _GOOGLE_AGAIN)

        info_resp = await client.get(
            GOOGLE_USERINFO,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        info_resp.raise_for_status()
        info = info_resp.json() or {}

    sub = (info.get("sub") or "").strip()
    email = (info.get("email") or "").strip().lower()
    name = (info.get("name") or "").strip()
    email_verified = bool(info.get("email_verified"))
    if not sub or not email:
        return _google_auth_fail(request, "Google didn't return an email — can't sign you in.")
    if not email_verified:
        return _google_auth_fail(request, "Google reports this email as unverified.")

    removed = False
    # 1) Match by google_sub first (stable even if the user changes email).
    user = db.query(User).filter(User.google_sub == sub).first()
    is_new = False
    if not user:
        # 2) Fall back to email — links Google to an existing password account.
        user = db.query(User).filter(User.email == email).first()
        if user and user.is_active:
            if not user.is_verified:
                removed = reclaim(db, user, proof="Google sign-in", google_sub=sub)
            user.google_sub = sub
            db.commit()
    if not user:
        # 3) New account — provision with a random unguessable password.
        # The user can use "Forgot password" later if they want password auth.
        username = _unique_username_from_email(db, email)
        user = User(
            username=username,
            email=email,
            hashed_password=hash_password(_py_secrets.token_urlsafe(32)),
            role="client",
            tier="trial",
            is_active=True,
            is_verified=True,           # Google has verified the email
            nickname=name or username,
            google_sub=sub,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        is_new = True
        log_action(db, user, "SIGNUP", "User", str(user.id),
                   detail="Sign in with Google — new account")
        # Best-effort welcome email; never block sign-in.
        try:
            from services.onboarding import send_welcome_email
            send_welcome_email(user)
        except Exception:
            pass
    else:
        log_action(db, user, "LOGIN", "User", str(user.id),
                   detail="Sign in with Google")

    if not user.is_active:
        return _google_auth_fail(request, "This account is disabled.")

    token = create_access_token(user.id, user.session_epoch)
    response = signed_in_redirect(request)
    set_session_cookie(response, token)
    response.delete_cookie(GOOGLE_STATE_COOKIE, path="/oauth/google")
    set_flash(
        response,
        "success",
        f"Welcome to Gootier, {user.nickname or user.username}!" if is_new
        else RECLAIMED if removed
        else f"Welcome back, {user.nickname or user.username}!",
    )
    return response


def _google_auth_fail(request: Request, message: str):
    """Helper: render the login page with a flash error.  Used everywhere
    in the callback that we want to bail out cleanly without 5xx-ing."""
    from fastapi.templating import Jinja2Templates
    from services.csrf import get_or_create_token
    _t = Jinja2Templates(directory="templates")
    return _t.TemplateResponse(
        request, "login.html",
        {"error": message, "csrf_token": get_or_create_token(request)},
        status_code=400, headers={"Cache-Control": "no-store"},
    )


def _unique_username_from_email(db, email: str) -> str:
    """Derives a username from the local part of the email, appending a
    numeric suffix on collision (e.g. jaymev, jaymev2, jaymev3, …).

    Matches the existing username constraints: 3-20 chars, letters / digits /
    underscore / hyphen.  Anything outside that set is dropped.
    """
    import re as _re
    base = _re.sub(r"[^a-zA-Z0-9_-]", "", (email.split("@", 1)[0] or "").lower())[:18]
    if len(base) < 3:
        base = (base + "user")[:18]
    candidate = base
    suffix = 2
    while db.query(User).filter(User.username == candidate).first():
        tail = str(suffix)
        candidate = (base[: 20 - len(tail)] + tail)
        suffix += 1
        if suffix > 999:  # defence-in-depth, never expected to hit
            candidate = base[:16] + secrets.token_urlsafe(3).lower()
            break
    return candidate
