"""Turns every way a connect can go wrong into a sentence on /connections.

A callback handler raises ConnectProblem(reason); @friendly turns that (and any
other failure) into a redirect with a flash. Provider text is never shown.

Logs carry the exception type, the line it came from, and for a provider refusal
the status and short error code. Never the message or the body: request URLs and
responses hold codes, secrets and tokens.
"""
import functools
import logging
import os
import traceback

import httpx
from fastapi.responses import RedirectResponse
from sqlalchemy import inspect
from sqlalchemy.orm import object_session

from services import connect_notices
from services.flash import set_flash
from services.next_page import remember
from services.provider_faults import SETUP_MESSAGE, classify, classify_codes, log_setup, reason_codes

logger = logging.getLogger("gootier.connect")

LABELS = {"facebook": "Facebook and Instagram", "linkedin": "LinkedIn",
          "youtube": "YouTube", "tiktok": "TikTok"}

MESSAGES = {
    "cancelled": "The sign-in was cancelled, so nothing was connected for {label}. You can try again any time.",
    "expired": "That {label} sign-in link expired. Please connect again.",
    "signed_out": "Please sign in to Gootier, then connect {label} again.",
    "not_configured": "Connecting {label} is not open yet.",
    "missing_permission": "A permission was left off, so nothing was connected for {label}. Try again and leave every box ticked.",
    "no_pages": "No Facebook Page was found. Gootier posts to Pages, not personal profiles. Create a Page or ask its owner to give you access, then connect again.",
    "no_channel": "That Google account has no YouTube channel. Create one in YouTube, then connect again.",
    "unavailable": "{label} did not answer properly. Nothing was changed. Please try again in a few minutes.",
    "setup": SETUP_MESSAGE,
}


class ConnectProblem(Exception):
    def __init__(self, reason: str, user_id: int = None):
        super().__init__(reason)
        self.reason = reason
        self.user_id = user_id      # set when nobody is signed in but we know who tried


def sentence(platform: str, reason: str) -> str:
    """Our words for a reason. A reason we do not know is never printed."""
    return MESSAGES.get(reason, MESSAGES["unavailable"]).format(label=LABELS.get(platform, platform))


def _keep(platform: str, reason: str, kwargs: dict, user_id: int = None) -> None:
    """Stores the failure for the Connections page, when we know whose it is."""
    user, db = kwargs.get("user"), kwargs.get("db")
    if user is not None:
        # The identity is read without a query: the session may be in a failed state.
        user_id, db = inspect(user).identity[0], db or object_session(user)
    if user_id and db is not None:
        connect_notices.record(db, user_id, platform, reason)


def problem_redirect(platform: str, reason: str) -> RedirectResponse:
    url = "/login" if reason == "signed_out" else f"/connections?connect={platform}"
    response = RedirectResponse(url=url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    if reason == "signed_out":
        remember(response, f"/connections?connect={platform}")
    set_flash(response, "error", sentence(platform, reason))
    return response


def describe(exc: Exception) -> str:
    """What went wrong, safe to log."""
    if isinstance(exc, httpx.HTTPStatusError):
        codes = reason_codes(exc.response)
        code = classify_codes(codes)[1] or (codes[0] if codes else "")
        return f"provider answered {exc.response.status_code} {code}".rstrip()
    frames = traceback.extract_tb(exc.__traceback__)
    where = f" at {os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else ""
    return type(exc).__name__ + where


def refused_reason(platform: str, resp: httpx.Response):
    """"setup" or "missing_permission" when the refusal says so, else None."""
    kind, code = classify(resp, platform)
    if kind == "setup":
        log_setup(platform, code)
        return "setup"
    return "missing_permission" if kind == "scope" else None


def friendly(platform: str):
    def wrap(handler):
        @functools.wraps(handler)
        async def inner(*args, **kwargs):
            try:
                return await handler(*args, **kwargs)
            except ConnectProblem as exc:
                logger.info("connect %s stopped: %s", platform, exc.reason)
                _keep(platform, exc.reason, kwargs, exc.user_id)
                return problem_redirect(platform, exc.reason)
            except Exception as exc:
                logger.error("connect %s failed: %s", platform, describe(exc))
                reason = refused_reason(platform, exc.response) if isinstance(exc, httpx.HTTPStatusError) else None
                _keep(platform, reason or "unavailable", kwargs)
                return problem_redirect(platform, reason or "unavailable")
        return inner
    return wrap


def reason_for_error(error: str, platform: str = "") -> str:
    kind, code = classify_codes([error or ""], platform)
    if kind == "setup":
        log_setup(platform, code)
        return "setup"
    cancelled = ("access_denied", "user_cancelled_login", "user_cancelled_authorize", "user_denied")
    return "cancelled" if (error or "") in cancelled else "unavailable"
