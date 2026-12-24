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
import re
import traceback

import httpx
from fastapi.responses import RedirectResponse

from services.flash import set_flash
from services.next_page import remember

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
}


class ConnectProblem(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def problem_redirect(platform: str, reason: str) -> RedirectResponse:
    label = LABELS.get(platform, platform)
    url = "/login" if reason == "signed_out" else f"/connections?connect={platform}"
    response = RedirectResponse(url=url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    if reason == "signed_out":
        remember(response, f"/connections?connect={platform}")
    set_flash(response, "error", MESSAGES[reason].format(label=label))
    return response


def describe(exc: Exception) -> str:
    """What went wrong, safe to log."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            error = exc.response.json().get("error")
            if isinstance(error, dict):
                error = error.get("status") or error.get("code")
        except Exception:
            error = None
        code = str(error) if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", str(error or "")) else ""
        return f"provider answered {exc.response.status_code} {code}".rstrip()
    frames = traceback.extract_tb(exc.__traceback__)
    where = f" at {os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else ""
    return type(exc).__name__ + where


def friendly(platform: str):
    def wrap(handler):
        @functools.wraps(handler)
        async def inner(*args, **kwargs):
            try:
                return await handler(*args, **kwargs)
            except ConnectProblem as exc:
                logger.info("connect %s stopped: %s", platform, exc.reason)
                return problem_redirect(platform, exc.reason)
            except Exception as exc:
                logger.error("connect %s failed: %s", platform, describe(exc))
                return problem_redirect(platform, "unavailable")
        return inner
    return wrap


def reason_for_error(error: str) -> str:
    cancelled = ("access_denied", "user_cancelled_login", "user_cancelled_authorize", "user_denied")
    return "cancelled" if (error or "") in cancelled else "unavailable"
