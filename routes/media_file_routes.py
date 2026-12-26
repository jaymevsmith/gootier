"""Customers' own pictures and videos: upload, list, delete, and the public
address the social platforms fetch them from."""
import logging
import os
import re
import shutil
import tempfile
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUpload
from starlette.exceptions import HTTPException as StarletteHTTPException

from auth import get_current_user
from database import get_db
from display import install_filters
from models import MediaFile, SocialPost, User
from services.media_library import (
    MAX_VIDEO_BYTES, MediaProblem, delete_file, open_upload_link, public_url, store_file, take_upload_link,
)
from services.storage import MissingFile, error_code, get_storage

router = APIRouter()
logger = logging.getLogger("gootier.media")
templates = install_filters(Jinja2Templates(directory="templates"))
TOO_BIG = "That file is over 300 MB. Export a smaller version and try again."
NOT_SAVED = "We could not save that file just now. Please try again in a few minutes."
NOT_DELETED = "We could not delete that file just now. Please try again in a few minutes."


def describe(media: MediaFile, db: Session) -> dict:
    return {"id": media.id, "kind": media.kind, "url": public_url(media, db), "name": media.name or "",
            "width": media.width, "height": media.height, "seconds": media.duration_seconds, "size_bytes": media.size_bytes}


async def _save(db: Session, user: User, file: UploadFile, source: str) -> MediaFile:
    fd, path = tempfile.mkstemp()
    try:
        with os.fdopen(fd, "wb") as out:
            await run_in_threadpool(shutil.copyfileobj, file.file, out, 1024 * 1024)
        return await store_file(db, user, path, source=source, name=file.filename or "")
    finally:
        os.unlink(path)


def _same_site(request: Request) -> None:
    """Stops another website using a signed-in visitor's cookie. Browsers name the
    calling site on every POST and DELETE; other programs send nothing and have no cookie."""
    origin = request.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(status_code=403, detail="Refresh the page and try again.")


def _capped(request: Request) -> Request:
    """The same request, cut off if the body outgrows the limit, whatever the header said."""
    seen = 0

    async def receive():
        nonlocal seen
        message = await request.receive()
        seen += len(message.get("body", b""))
        if seen > MAX_VIDEO_BYTES + 1024 * 1024:
            raise HTTPException(status_code=413, detail=TOO_BIG)
        return message
    return Request(request.scope, receive)


async def _incoming(request: Request) -> UploadFile:
    """The uploaded file. Read by hand: a File() parameter would make FastAPI take in
    the whole body before any check, sign-in included, had run."""
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        raise HTTPException(status_code=411, detail="The upload did not say how big it is.")
    if int(length) > MAX_VIDEO_BYTES + 1024 * 1024:
        raise HTTPException(status_code=413, detail=TOO_BIG)
    file = (await _capped(request).form(max_files=1, max_fields=5)).get("file")
    if not isinstance(file, StarletteUpload):
        raise HTTPException(status_code=422, detail="Choose a file to upload.")
    return file


@router.post("/api/media/files")
async def upload_media(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _same_site(request)
    db.commit()                             # no database connection held while a big file arrives
    file = await _incoming(request)
    try:
        return describe(await _save(db, user, file, "upload"), db)
    except MediaProblem as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        logger.error("upload failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=NOT_SAVED)


@router.get("/api/media/files")
def list_media(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(MediaFile).filter(MediaFile.user_id == user.id, MediaFile.deleted_at.is_(None)).order_by(
        MediaFile.id.desc()).limit(100).all()
    return [describe(m, db) for m in rows]


@router.delete("/api/media/files/{media_id}")
def remove_media(media_id: int, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _same_site(request)
    media = db.query(MediaFile).filter(MediaFile.id == media_id, MediaFile.user_id == user.id,
                                       MediaFile.deleted_at.is_(None)).first()
    if not media:
        raise HTTPException(status_code=404, detail="File not found")
    name = f"/media/{media.public_token}.{media.ext}"     # not the whole address: APP_URL can change
    waiting = db.query(SocialPost).filter(SocialPost.user_id == user.id, SocialPost.status.in_(("pending", "publishing")),
                                          SocialPost.image_url.endswith(name, autoescape=True)
                                          | SocialPost.video_url.endswith(name, autoescape=True)).count()
    if waiting:
        raise HTTPException(status_code=409, detail="A scheduled post uses this file. Cancel the post first.")
    try:
        delete_file(db, media)
    except Exception as exc:                # the row stays, so they can try again
        db.rollback()
        logger.error("delete failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=NOT_DELETED)
    return {"ok": True}


class _FileResponse(StreamingResponse):
    """Closes the open file however the response ends, even if it never started."""
    def __init__(self, stored, **kw):
        super().__init__(stored, **kw)
        self.stored = stored

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stored.close()


def _no_file(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers={"Cache-Control": "no-store"})


_NAME = re.compile(r"([A-Za-z0-9_-]{20,64})\.(jpg|mp4)")


@router.api_route("/media/{name}", methods=["GET", "HEAD"], include_in_schema=False)
def serve_media(name: str, request: Request, db: Session = Depends(get_db)):
    """Public on purpose: Facebook, Instagram and TikTok fetch from here. Never redirects (TikTok refuses them)."""
    match = _NAME.fullmatch(name)
    media = match and db.query(MediaFile).filter(MediaFile.public_token == match[1], MediaFile.ext == match[2],
                                                 MediaFile.deleted_at.is_(None)).first()
    if not media:
        raise HTTPException(status_code=404, detail="Not found")
    size, start, end, status = media.size_bytes, 0, media.size_bytes - 1, 200
    headers = {"Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex",
               "Cache-Control": "public, max-age=3600"}
    wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("range", ""))
    if wanted and any(wanted.groups()):
        first, last = wanted.groups()
        start = int(first) if first else max(0, size - int(last))
        end = min(int(last), size - 1) if first and last else size - 1
        if start > end:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
        status, headers["Content-Range"] = 206, f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type=media.mime_type)
    key, mime = media.storage_key, media.mime_type
    try:
        storage = get_storage(db)
        db.close()                          # storage can be slow: hold no database connection
        stored = storage.read(key, start, end)      # before any status goes out
    except MissingFile:
        return _no_file(404, "Not found")
    except Exception as exc:                # type and code only: the text can carry the key
        logger.error("media read failed: %s", f"{type(exc).__name__} {error_code(exc)}".rstrip())
        return _no_file(503, "That file is not available just now.")
    return _FileResponse(stored, status_code=status, headers=headers, media_type=mime)


# ---- the one-file link an AI assistant hands to its customer

def _upload_page(request: Request, status: int = 200, **ctx):
    response = templates.TemplateResponse(request, "upload_link.html", {"user": None, **ctx}, status_code=status)
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"})
    return response


def _open_link(db: Session, token: str):
    """The link and its owner, or (None, None): used, expired, or the account is off."""
    link = open_upload_link(db, token)
    owner = db.get(User, link.user_id) if link else None
    return (link, owner) if owner and owner.is_active else (None, None)


@router.get("/u/{token}", include_in_schema=False)
def upload_link_page(token: str, request: Request, db: Session = Depends(get_db)):
    return _upload_page(request, state="ready" if _open_link(db, token)[0] else "gone")


@router.post("/u/{token}", include_in_schema=False)
async def upload_link_submit(token: str, request: Request, db: Session = Depends(get_db)):
    """No same-site check: the secret in the address is the permission, and this
    page's no-referrer rule makes browsers send "Origin: null"."""
    if not _open_link(db, token)[0]:
        return _upload_page(request, 410, state="gone")
    db.commit()                             # no database connection held while a big file arrives
    try:
        file = await _incoming(request)
    except StarletteHTTPException as exc:            # a sentence on the page, not raw JSON
        return _upload_page(request, exc.status_code, state="ready", problem=exc.detail)
    link, owner = _open_link(db, token)
    if not link or not take_upload_link(db, link):
        return _upload_page(request, 410, state="gone")
    try:
        media = await _save(db, owner, file, "assistant")
    except Exception as exc:
        db.rollback()
        link.used_at = None                 # a file we could not take does not spend the link
        db.commit()
        if isinstance(exc, MediaProblem):
            return _upload_page(request, 422, state="ready", problem=str(exc))
        logger.error("upload by link failed: %s", type(exc).__name__)
        return _upload_page(request, 503, state="ready", problem=NOT_SAVED)
    link.media_file_id = media.id
    db.commit()
    return _upload_page(request, state="done", media=describe(media, db))
