"""Shared by the publishing tests: rows, a fake provider, and a fixed APP_URL."""
import asyncio
from datetime import datetime

import httpx

from models import MediaFile, PostTarget, SocialConnection, SocialPost, User
from services.publishing import engine

APP = "https://gootier.biztek.io"


def run(coro):
    return asyncio.run(coro)


def user(db, name="ann"):
    row = User(username=name, email=f"{name}@example.com", hashed_password="x", is_active=True, is_verified=True)
    db.add(row)
    db.commit()
    return row


def connection(db, owner, platform, **kw):
    row = SocialConnection(user_id=owner.id, platform=platform, account_name=f"{platform} account",
                           access_token="tok", page_id="123", is_active=True, status="active", **kw)
    db.add(row)
    db.commit()
    return row


def media(db, owner, kind="video", body=b"0123456789", root=None, **kw):
    ext = "mp4" if kind == "video" else "jpg"
    values = {"width": 1080, "height": 1080, "duration_seconds": 10.0 if kind == "video" else 0, **kw}
    row = MediaFile(user_id=owner.id, public_token=f"tok{kind}", storage_key=f"u/{owner.id}/{kind}.{ext}", kind=kind,
                    mime_type="video/mp4" if kind == "video" else "image/jpeg", ext=ext, size_bytes=len(body),
                    source="upload", **values)
    db.add(row)
    db.commit()
    if root is not None:
        path = root / row.storage_key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return row


def post(db, owner, conns, *, image=None, video=None, options=None, text="Hello", link=None, when=None):
    row = SocialPost(user_id=owner.id, content=text, link_url=link, connection_ids=",".join(str(c.id) for c in conns),
                     image_url=f"{APP}/media/{image.public_token}.jpg" if image else None,
                     video_url=f"{APP}/media/{video.public_token}.mp4" if video else None,
                     scheduled_at=when, status="pending")
    db.add(row)
    db.flush()
    engine.create_targets(db, row, conns, options or {})
    db.commit()
    return row


def targets(db, row):
    db.expire_all()
    return db.query(PostTarget).filter(PostTarget.post_id == row.id).order_by(PostTarget.id).all()


def due_now(db, target):
    target.next_attempt_at = datetime(2020, 1, 1)
    db.commit()


class Provider:
    """Answers requests from a list of (method, url fragment, response or exception) in order of match."""

    def __init__(self, *rules):
        self.rules, self.calls = list(rules), []

    def __call__(self, request):
        self.calls.append(request)
        for i, (method, fragment, answer) in enumerate(self.rules):
            if request.method == method and fragment in str(request.url):
                if isinstance(answer, list):
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected call {request.method} {request.url}")

    def install(self, monkeypatch):
        transport = httpx.MockTransport(self)
        for name in ("meta", "linkedin", "youtube", "tiktok"):
            monkeypatch.setattr(f"services.publishing.{name}.http_client",
                                lambda timeout=60.0: httpx.AsyncClient(transport=transport, timeout=timeout))
        return self
