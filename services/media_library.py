"""Customer media: check it, normalise it, store it, and copy it in from a link."""
import asyncio
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import tempfile
from datetime import datetime, timedelta
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from models import MediaFile, MediaUploadLink, User
from services import file_cleanup
from services.env_config import get_env
from services.storage import get_storage

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 300 * 1024 * 1024
MAX_REDIRECTS = 5
DOWNLOAD_SECONDS = 300          # the whole copy, however slowly the other end sends
MAX_PIXELS = 64_000_000         # a few kilobytes can unpack into gigabytes of picture
VIDEO_CODECS = {"h264", "hevc"}
IMAGE_CODECS = {"png", "mjpeg", "webp", "gif"}
# The files a customer may send, and nothing else. Without this ffmpeg follows
# playlists (concat, HLS), which open other files on this server.
FORMATS = "mov,image2,png_pipe,jpeg_pipe,webp_pipe,gif"
SAFE_INPUT = ("-protocol_whitelist", "file", "-format_whitelist", FORMATS, "-max_pixels", str(MAX_PIXELS))
STILL_BRANDS = {"heic", "heix", "hevc", "hevx", "heim", "heis", "mif1", "msf1", "avif", "avis"}
UNREADABLE = "That file is not a picture or video Gootier can read."
WHITE_BEHIND = ("format=rgba,split[a][b];[a]drawbox=c=white:t=fill:replace=1[bg];"
                "[bg][b]overlay=format=auto,scale='min(1440,iw)':-2")


class MediaProblem(ValueError):
    """The message is written for the customer."""


async def _run(*args: str) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
    except asyncio.TimeoutError:
        raise MediaProblem("That file took too long to check. Try a smaller one.")
    finally:
        if proc.returncode is None:     # timed out, or the request was dropped
            proc.kill()
            await proc.wait()
    return proc.returncode, out


async def _probe(path: str) -> dict:
    code, out = await _run("ffprobe", "-v", "error", *SAFE_INPUT,
                           "-show_entries", "format=format_name,duration:format_tags=major_brand",
                           "-show_entries", "stream=codec_type,codec_name,width,height",
                           "-of", "json", path)
    if code != 0:
        raise MediaProblem(UNREADABLE)
    data = json.loads(out or b"{}")
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not video:
        raise MediaProblem(UNREADABLE)
    fmt = data.get("format", {})
    if str(fmt.get("tags", {}).get("major_brand", "")).strip() in STILL_BRANDS:
        raise MediaProblem("HEIC and AVIF photos are not supported yet. Save it as a JPEG and try again.")
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    if not width or not height or width * height > MAX_PIXELS:
        raise MediaProblem("That picture or video is too large or damaged. Try a smaller one.")
    return {"codec": video.get("codec_name"), "width": width, "height": height,
            "format": fmt.get("format_name", ""), "duration": float(fmt.get("duration") or 0)}


async def store_file(db: Session, user: User, path: str, *, source: str, name: str = "") -> MediaFile:
    """Checks the bytes themselves (never the file name or claimed type) and saves them."""
    info = await _probe(path)
    size = os.path.getsize(path)
    converted = None
    try:
        if info["codec"] in IMAGE_CODECS and "mp4" not in info["format"]:
            if size > MAX_IMAGE_BYTES:
                raise MediaProblem("That picture is over 20 MB. Try a smaller one.")
            kind, mime, ext = "image", "image/jpeg", "jpg"
            fd, converted = tempfile.mkstemp(suffix=".jpg")
            os.close(fd)
            code, _ = await _run("ffmpeg", "-y", "-v", "error", *SAFE_INPUT, "-i", path,
                                 "-frames:v", "1", "-map_metadata", "-1", "-vf", WHITE_BEHIND, "-q:v", "3", converted)
            if code != 0:
                raise MediaProblem("That picture could not be read. Try saving it as a JPEG.")
            info = {**await _probe(converted), "duration": 0}
            path, size = converted, os.path.getsize(converted)
        elif info["codec"] in VIDEO_CODECS and "mp4" in info["format"]:
            if size > MAX_VIDEO_BYTES:
                raise MediaProblem("That video is over 300 MB. Export a smaller version and try again.")
            kind, mime, ext = "video", "video/mp4", "mp4"
        else:
            raise MediaProblem("Use an MP4 or MOV video (H.264 or HEVC), or a JPEG, PNG, WebP or GIF picture.")
        token = secrets.token_urlsafe(32)
        key = f"u/{user.id}/{token}.{ext}"
        await asyncio.to_thread(get_storage(db).put, key, path, mime)
        row = MediaFile(user_id=user.id, public_token=token, storage_key=key, kind=kind, mime_type=mime,
                        ext=ext, size_bytes=size, width=info["width"], height=info["height"],
                        duration_seconds=info["duration"], source=source, name=(name or "")[:120],
                        created_at=datetime.utcnow())
        try:
            db.add(row)
            db.commit()
        except Exception:                       # no row, so nothing else would ever remove the bytes
            db.rollback()
            file_cleanup.queue(db, key)
            db.commit()
            file_cleanup.sweep(db, keys=[key])
            raise
        db.refresh(row)
        return row
    finally:
        if converted:
            os.unlink(converted)


def public_url(media: MediaFile, db: Optional[Session] = None) -> str:
    return f"{get_env('APP_URL', '', db=db).rstrip('/')}/media/{media.public_token}.{media.ext}"


def find_owned(db: Session, user_id: int, url: str) -> Optional[MediaFile]:
    prefix = f"{get_env('APP_URL', '', db=db).rstrip('/')}/media/"
    if not url.startswith(prefix):
        return None
    token = url[len(prefix):].rsplit(".", 1)[0]
    return db.query(MediaFile).filter(MediaFile.public_token == token, MediaFile.user_id == user_id,
                                      MediaFile.deleted_at.is_(None)).first()


def _is_public(address: str) -> bool:
    if "%" in address:                                  # a link-local scope
        return False
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        # Only ordinary global addresses. Mapped, compatible and translated forms
        # carry an IPv4 address inside that is_global does not look at.
        return ip in ipaddress.ip_network("2000::/3") and ip.is_global and not (ip.sixtofour or ip.teredo)
    return ip.is_global and not ip.is_multicast


def _public_ips(host: str, port: int) -> list[str]:
    try:
        found = {i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise MediaProblem("That link could not be opened.")
    # Every address must be public: one private answer is enough to refuse.
    if not found or not all(_is_public(ip) for ip in found):
        raise MediaProblem("That link could not be opened.")
    return sorted(found, key=lambda ip: (":" in ip, ip))     # IPv4 first: not every host can reach IPv6


def _plain_https(url: str) -> httpx.URL:
    """One parser for both the check and the request."""
    try:
        link = httpx.URL(url)
        ok = link.scheme == "https" and link.raw_host and not link.userinfo and b"%" not in link.raw_host and 0 < (link.port or 443) < 65536
    except (httpx.InvalidURL, ValueError, TypeError):
        ok = False
    if not ok:
        raise MediaProblem("Use a link that starts with https:// and opens without signing in.")
    return link


async def _open(client: httpx.AsyncClient, link: httpx.URL) -> httpx.Response:
    """Resolves, checks and then dials by address, so a name cannot point somewhere
    else between the check and the request. The certificate is checked against the name."""
    host = link.raw_host.decode()
    ips = await asyncio.to_thread(_public_ips, host, link.port or 443)
    for n, ip in enumerate(ips, 1):
        request = client.build_request(
            "GET", link.copy_with(host=ip), headers={"Host": link.netloc.decode(), "Accept-Encoding": "identity"},
            extensions={"sni_hostname": host})
        try:
            return await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if n == len(ips):
                raise


async def _download(url: str, path: str, transport=None) -> None:
    # No kept-alive connections: they are keyed by address, so a second name on the
    # same address would ride on the first name's certificate.
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=False, transport=transport, trust_env=False,
                                 limits=httpx.Limits(max_keepalive_connections=0)) as client:
        for _ in range(MAX_REDIRECTS + 1):
            link = _plain_https(url)
            resp = await _open(client, link)
            try:
                if resp.is_redirect:
                    url = str(link.join(resp.headers.get("location", "")))
                    continue
                if resp.status_code != 200:
                    raise MediaProblem("That link did not return a file. It may have expired or need a sign-in.")
                # Unpacking as it arrives would let a small answer fill memory.
                if resp.headers.get("content-encoding", "identity").lower() != "identity":
                    raise MediaProblem("That link sends a packed file. Use a direct link to the picture or video.")
                length = resp.headers.get("content-length", "")
                total = 0
                if length.isdigit() and int(length) > MAX_VIDEO_BYTES:
                    raise MediaProblem("That file is over 300 MB. Use a smaller version.")
                with open(path, "wb") as fh:
                    async for block in resp.aiter_bytes():
                        total += len(block)
                        if total > MAX_VIDEO_BYTES:
                            raise MediaProblem("That file is over 300 MB. Use a smaller version.")
                        fh.write(block)
                return
            finally:
                await resp.aclose()
    raise MediaProblem("That link redirects too many times.")


async def import_from_url(db: Session, user: User, url: str, *, source: str = "link", transport=None) -> MediaFile:
    owned = find_owned(db, user.id, url)
    if owned:
        return owned
    fd, path = tempfile.mkstemp()
    os.close(fd)
    try:
        try:
            await asyncio.wait_for(_download(url, path, transport), DOWNLOAD_SECONDS)
        except asyncio.TimeoutError:
            raise MediaProblem("That link took too long to download.")
        except (httpx.HTTPError, httpx.InvalidURL):
            raise MediaProblem("That link could not be opened.")
        return await store_file(db, user, path, source=source)
    finally:
        os.unlink(path)


UPLOAD_LINK_MINUTES = 30


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_upload_link(db: Session, user: User) -> tuple[MediaUploadLink, str]:
    """(row, url). The page needs no sign-in, so the link lives 30 minutes and takes one file."""
    token = secrets.token_urlsafe(32)
    row = MediaUploadLink(user_id=user.id, token_hash=_hash(token),
                          expires_at=datetime.utcnow() + timedelta(minutes=UPLOAD_LINK_MINUTES))
    db.add(row)
    db.commit()
    return row, f"{get_env('APP_URL', '', db=db).rstrip('/')}/u/{token}"


def open_upload_link(db: Session, token: str) -> Optional[MediaUploadLink]:
    return db.query(MediaUploadLink).filter(
        MediaUploadLink.token_hash == _hash(token), MediaUploadLink.used_at.is_(None),
        MediaUploadLink.expires_at > datetime.utcnow()).first()


def take_upload_link(db: Session, row: MediaUploadLink) -> bool:
    """True for one caller only."""
    taken = db.query(MediaUploadLink).filter(MediaUploadLink.id == row.id, MediaUploadLink.used_at.is_(None)).update(
        {"used_at": datetime.utcnow()}, synchronize_session=False)
    db.commit()
    return taken == 1


def delete_file(db: Session, media: MediaFile) -> None:
    """The bytes first: if storage fails, the row stays and the customer can try
    again. Removing an object that is already gone is fine, so a retry is safe."""
    get_storage(db).delete(media.storage_key)
    media.deleted_at = datetime.utcnow()
    db.commit()
