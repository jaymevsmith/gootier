"""Verifies Meta's signed_request (data deletion and deauthorize callbacks)."""
import base64
import hashlib
import hmac
import json
from typing import Optional


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def parse_signed_request(signed: str, app_secret: str) -> Optional[dict]:
    """The payload, or None when unsigned, forged or malformed. An empty app
    secret always refuses: HMAC with an empty key is something anyone can forge."""
    if not app_secret or (signed or "").count(".") != 1:
        return None
    sig_part, payload_part = signed.split(".")
    try:
        given = _unb64(sig_part)
        expected = hmac.new(app_secret.encode(), payload_part.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(given, expected):
            return None
        payload = json.loads(_unb64(payload_part))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict) or payload.get("algorithm", "HMAC-SHA256").upper() != "HMAC-SHA256":
        return None
    return payload
