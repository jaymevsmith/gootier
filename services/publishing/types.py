from dataclasses import dataclass, field
from typing import Optional

import httpx

from models import MediaFile, SocialConnection
from services.provider_faults import SETUP_MESSAGE, log_setup


@dataclass(frozen=True)
class Job:
    connection: SocialConnection
    token: str
    text: str
    link_url: Optional[str] = None
    image: Optional[MediaFile] = None
    video: Optional[MediaFile] = None
    options: dict = field(default_factory=dict)
    ref: Optional[str] = None


@dataclass(frozen=True)
class Result:
    """state: published | delivered | processing | failed | retry | needs_approval.
    `retry` promises that nothing was posted. `message` is shown to the customer."""
    state: str
    external_id: Optional[str] = None
    url: Optional[str] = None
    ref: Optional[str] = None
    code: Optional[str] = None
    message: Optional[str] = None


def setup_fault(platform: str, code: str) -> Result:
    """The platform refused because of our settings, not the customer's account."""
    log_setup(platform, code)
    return Result("failed", code="setup", message=SETUP_MESSAGE)


class OutcomeUnknown(Exception):
    """The call that makes the post public left us with no answer."""


async def final_call(awaitable) -> httpx.Response:
    """Wrap the ONE request that publishes. No connection means not sent; silence
    or a 5xx means it may have been, and it must not be repeated."""
    try:
        resp = await awaitable
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise
    except httpx.TransportError as exc:
        raise OutcomeUnknown from exc
    if resp.status_code >= 500:
        raise OutcomeUnknown
    return resp


def http_client(timeout: float = 60.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)
