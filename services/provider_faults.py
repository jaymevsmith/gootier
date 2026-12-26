"""Sorts a provider's refusal: our own setup, a permission the customer left off, or neither.

Only short reason codes ever leave here. Never the body, a URL or a token.
"""
import logging
import re
from typing import Optional

import httpx

logger = logging.getLogger("gootier.provider")

SETUP_MESSAGE = "This is a problem on our side, not with your account. We have logged it."

_SAFE = re.compile(r"[A-Za-z0-9_.-]{1,60}")
# The customer left a box unticked. Google also answers 403 for this.
SCOPE_REASONS = ("ACCESS_TOKEN_SCOPE_INSUFFICIENT", "insufficientPermissions", "insufficient_scope")
# The API is switched off, the app is not approved, or our client details are wrong.
SETUP_REASONS = (
    "SERVICE_DISABLED", "accessNotConfigured", "API_KEY_INVALID",                       # Google
    "invalid_client", "invalid_client_id", "invalid_client_secret", "unauthorized_client",
    "deleted_client", "org_internal", "invalid_scope", "unauthorized_scope_error",      # OAuth
    "redirect_uri_mismatch",
    "url_ownership_unverified", "unaudited_client_can_only_post_to_private_accounts",   # TikTok
)
# Meta answers with numbers: 3 the app lacks the capability, 101 bad app id or secret, 191 bad redirect.
META_SETUP = ("3", "101", "191")
# Meta reuses 1, 100 and 200 for other things, so for these the wording decides.
META_SETUP_WORDING = (("1", "validating client secret"), ("100", "redirect_uri is identical"),
                      ("200", "api access blocked"))


def safe_code(value) -> str:
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return text if _SAFE.fullmatch(text) else ""


def reason_codes(resp: httpx.Response) -> list[str]:
    """Every short code in the body, the most telling first."""
    try:
        body = resp.json()
        error = body.get("error")
        found = []
        if isinstance(error, dict):
            for part in ("details", "errors"):
                rows = error.get(part)
                found += [row.get("reason") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
            found += [error.get("status"), error.get("code")]
        else:
            found += [error, body.get("code")]
    except (ValueError, AttributeError, TypeError):
        return []
    return [code for code in map(safe_code, found) if code]


def classify_codes(codes: list[str], platform: str = "") -> tuple[Optional[str], str]:
    """("scope" | "setup" | None, the code that says so)."""
    setup = SETUP_REASONS + (META_SETUP if platform in ("facebook", "instagram") else ())
    for kind, wanted in (("scope", SCOPE_REASONS), ("setup", setup)):
        for code in codes:
            if code in wanted:
                return kind, code
    return None, ""


def classify(resp: httpx.Response, platform: str = "") -> tuple[Optional[str], str]:
    found = classify_codes(reason_codes(resp), platform)
    if found[0] is None and platform in ("facebook", "instagram"):
        code = _meta_wording(resp)
        if code:
            return "setup", code
    return found


def _meta_wording(resp: httpx.Response) -> str:
    try:
        error = resp.json()["error"]
        code, message = safe_code(error.get("code")), str(error.get("message", "")).lower()
    except (ValueError, KeyError, AttributeError, TypeError):
        return ""
    return code if any(code == c and words in message for c, words in META_SETUP_WORDING) else ""


def log_setup(platform: str, code: str) -> None:
    logger.error("setup fault: %s refused because of our settings (%s)", platform, safe_code(code) or "unknown")
