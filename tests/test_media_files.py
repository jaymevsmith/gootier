"""Real files through real ffmpeg: what is accepted, how it is served, who can touch it."""
import asyncio
import re
import struct
import subprocess
import zlib
from datetime import datetime, timedelta

import httpx
import pytest

from models import MediaFile, MediaUploadLink, SocialPost
from services import media_library
from services.media_library import MediaProblem
from services.storage import LocalStorage, get_storage
from tests.web_helpers import APP, browser, person


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_URL", APP)
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path / "store"))


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")

    def make(name, *args):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", *args, str(d / name)], check=True)
    make("wide.png", "color=red:s=3000x1500", "-frames:v", "1")
    make("clip.mp4", "color=blue:s=320x240:d=1:r=25", "-c:v", "libx264", "-pix_fmt", "yuv420p")
    make("clip.avi", "color=blue:s=320x240:d=1:r=25", "-c:v", "mpeg4")
    (d / "page.jpg").write_text("<html>not a picture</html>")
    return d


def upload(site, path, url="/api/media/files", name=None):
    with open(path, "rb") as fh:
        return site.post(url, files={"file": (name or path.name, fh, "application/octet-stream")})


def test_a_png_becomes_a_jpeg_every_platform_takes(test_engine, db, files):
    with browser(test_engine, person(db)) as site:
        got = upload(site, files / "wide.png").json()
        assert (got["kind"], got["width"], got["height"]) == ("image", 1440, 720)
        assert re.fullmatch(re.escape(APP) + r"/media/[\w-]{43}\.jpg", got["url"])
        served = site.get(got["url"].removeprefix(APP))
        assert (served.headers["content-type"], served.content[:2]) == ("image/jpeg", b"\xff\xd8")


def test_a_video_is_kept_as_it_is_and_served_in_ranges(test_engine, db, files):
    raw = (files / "clip.mp4").read_bytes()
    with browser(test_engine, person(db)) as site:
        path = upload(site, files / "clip.mp4").json()["url"].removeprefix(APP)
        site.cookies.clear()                                    # platforms are not signed in
        whole = site.get(path)
        assert (whole.status_code, whole.content) == (200, raw)
        assert whole.headers["x-content-type-options"] == "nosniff"
        head = site.head(path)
        assert (head.status_code, head.headers["content-length"], head.content) == (200, str(len(raw)), b"")
        for asked, start, end in (("bytes=0-9", 0, 9), ("bytes=100-", 100, len(raw) - 1), ("bytes=-5", len(raw) - 5, len(raw) - 1)):
            part = site.get(path, headers={"Range": asked})
            assert (part.status_code, part.content) == (206, raw[start:end + 1])
            assert part.headers["content-range"] == f"bytes {start}-{end}/{len(raw)}"
        assert site.get(path, headers={"Range": f"bytes={len(raw)}-"}).status_code == 416


@pytest.mark.parametrize("name", ["page.jpg", "clip.avi"])
def test_the_bytes_decide_not_the_name(test_engine, db, files, name):
    with browser(test_engine, person(db)) as site:
        r = upload(site, files / name, name="innocent.mp4")
    assert r.status_code == 422 and "Gootier can read" in r.json()["detail"] or "Use an MP4" in r.json()["detail"]
    assert db.query(MediaFile).count() == 0


def test_too_big_is_refused_from_the_header_alone(test_engine, db):
    with browser(test_engine, person(db)) as site:
        r = site.post("/api/media/files", content=b"x", headers={"content-length": str(400 * 1024 * 1024), "content-type": "multipart/form-data; boundary=a"})
    assert r.status_code == 413


def test_uploading_needs_a_sign_in(test_engine, files):
    with browser(test_engine) as site:
        assert upload(site, files / "wide.png").status_code == 401


def test_customers_only_see_and_delete_their_own(test_engine, db, files):
    ann, bob = person(db), person(db, "bob")
    with browser(test_engine, ann) as site:
        made = upload(site, files / "wide.png").json()
    with browser(test_engine, bob) as site:
        assert site.get("/api/media/files").json() == []
        assert site.delete(f"/api/media/files/{made['id']}").status_code == 404
    with browser(test_engine, ann) as site:
        db.add(SocialPost(user_id=ann.id, content="x", connection_ids="1", image_url=made["url"], status="pending"))
        db.commit()
        assert site.delete(f"/api/media/files/{made['id']}").status_code == 409
        db.query(SocialPost).delete()
        db.commit()
        assert site.delete(f"/api/media/files/{made['id']}").status_code == 200
        assert site.get(made["url"].removeprefix(APP)).status_code == 404


def test_an_upload_link_takes_one_file_once(test_engine, db, files):
    ann = person(db)
    link, url = media_library.new_upload_link(db, ann)
    path = url.removeprefix(APP)
    with browser(test_engine) as site:
        assert "Choose one file" in site.get(path).text
        bad = upload(site, files / "page.jpg", path)
        assert bad.status_code == 422 and "Choose one file" in bad.text     # still usable
        assert "Your file is ready" in upload(site, files / "wide.png", path).text
        assert upload(site, files / "wide.png", path).status_code == 410
    db.expire_all()
    assert db.query(MediaFile).one().user_id == ann.id
    assert db.query(MediaUploadLink).one().media_file_id == db.query(MediaFile).one().id


def test_an_old_upload_link_is_over(test_engine, db):
    link, url = media_library.new_upload_link(db, person(db))
    link.expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    with browser(test_engine) as site:
        assert "This link has ended" in site.get(url.removeprefix(APP)).text


# ---- copying from a link must not reach inside our own network

def fetch(db, user, url, handler, monkeypatch, resolves):
    monkeypatch.setattr(media_library.socket, "getaddrinfo",
                        lambda host, port, **kw: [(2, 1, 6, "", (ip, port)) for ip in resolves[host]])
    return asyncio.run(media_library.import_from_url(db, user, url, transport=httpx.MockTransport(handler)))


def test_a_public_link_is_copied_in(db, files, monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return httpx.Response(200, content=(files / "wide.png").read_bytes())
    got = fetch(db, person(db), "https://cdn.example.com/a", handler, monkeypatch, {"cdn.example.com": ["93.184.216.34"]})
    assert got.kind == "image"
    assert seen == [("93.184.216.34", "cdn.example.com", "cdn.example.com")]        # dials the address it checked


@pytest.mark.parametrize("ips", [["127.0.0.1"], ["10.0.0.5"], ["169.254.169.254"], ["fd12::1"], ["93.184.216.34", "10.0.0.5"]])
def test_private_addresses_are_refused(db, monkeypatch, ips):
    with pytest.raises(MediaProblem):
        fetch(db, person(db), "https://sneaky.example/a", lambda r: pytest.fail("must not connect"), monkeypatch, {"sneaky.example": ips})


def test_a_redirect_to_a_private_address_is_refused(db, monkeypatch):
    def handler(request):
        assert request.url.host == "93.184.216.34"
        return httpx.Response(302, headers={"location": "https://inside.example/secret"})
    with pytest.raises(MediaProblem):
        fetch(db, person(db), "https://ok.example/a", handler, monkeypatch, {"ok.example": ["93.184.216.34"], "inside.example": ["10.0.0.5"]})


@pytest.mark.parametrize("url", ["http://ok.example/a", "file:///etc/passwd", "https://user:pw@ok.example/a", "nonsense"])
def test_only_plain_https_links(db, monkeypatch, url):
    with pytest.raises(MediaProblem):
        fetch(db, person(db), url, lambda r: pytest.fail("must not connect"), monkeypatch, {"ok.example": ["93.184.216.34"]})


# ---- hostile links

@pytest.mark.parametrize("ip", ["::ffff:127.0.0.1", "::ffff:169.254.169.254", "::127.0.0.1", "64:ff9b::a9fe:a9fe",
                                "2002:7f00:1::1", "fe80::1%en0", "::1", "224.0.0.1", "100.64.0.1", "0.0.0.0"])
def test_disguised_private_addresses_are_refused(db, monkeypatch, ip):
    with pytest.raises(MediaProblem):
        fetch(db, person(db), "https://sneaky.example/a", lambda r: pytest.fail("must not connect"), monkeypatch,
              {"sneaky.example": [ip]})


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", "127.1", "[::1]", "[::ffff:10.0.0.1]"])
def test_numbers_in_place_of_a_name_are_resolved_then_refused(db, host):
    """The real resolver, which understands decimal and hex addresses. No network needed."""
    with pytest.raises(MediaProblem):
        asyncio.run(media_library.import_from_url(db, person(db), f"https://{host}/a",
                                                  transport=httpx.MockTransport(lambda r: pytest.fail("must not connect"))))


@pytest.mark.parametrize("url", ["https://ok.example:99999999/a", "https://[bad/a", "https://ok.example/\x00",
                                 "https://:pw@ok.example/a"])
def test_a_broken_link_is_a_message_not_a_crash(db, monkeypatch, url):
    with pytest.raises(MediaProblem):
        fetch(db, person(db), url, lambda r: pytest.fail("must not connect"), monkeypatch, {"ok.example": ["93.184.216.34"]})


def test_ipv4_is_tried_first_and_the_next_address_if_it_fails(db, files, monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if len(seen) == 1:
            raise httpx.ConnectError("no route")
        return httpx.Response(200, content=(files / "wide.png").read_bytes())
    ips = ["2606:4700::1111", "93.184.216.34"]
    assert fetch(db, person(db), "https://two.example/a", handler, monkeypatch, {"two.example": ips}).kind == "image"
    assert seen == ["93.184.216.34", "2606:4700::1111"]


@pytest.mark.parametrize("headers", [{"content-encoding": "gzip"}, {"content-length": str(400 * 1024 * 1024)}])
def test_a_packed_or_oversized_answer_is_refused_before_reading(db, monkeypatch, headers):
    def handler(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(b"x"))
    with pytest.raises(MediaProblem):
        fetch(db, person(db), "https://ok.example/a", handler, monkeypatch, {"ok.example": ["93.184.216.34"]})


def test_the_size_limit_holds_while_streaming(db, monkeypatch):
    monkeypatch.setattr(media_library, "MAX_VIDEO_BYTES", 10)
    with pytest.raises(MediaProblem, match="over"):
        fetch(db, person(db), "https://ok.example/a", lambda r: httpx.Response(200, stream=httpx.ByteStream(b"x" * 11)),
              monkeypatch, {"ok.example": ["93.184.216.34"]})


def test_a_link_that_trickles_is_given_up_on(db, monkeypatch):
    monkeypatch.setattr(media_library, "DOWNLOAD_SECONDS", 0.05)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, content=b"x")
    with pytest.raises(MediaProblem, match="too long"):
        fetch(db, person(db), "https://ok.example/a", slow, monkeypatch, {"ok.example": ["93.184.216.34"]})


# ---- hostile files

def keep(db, path):
    return asyncio.run(media_library.store_file(db, person(db), str(path), source="upload"))


def test_a_playlist_cannot_pull_in_another_file(db, files, tmp_path):
    (tmp_path / "other.png").write_bytes((files / "wide.png").read_bytes())      # somebody else's upload
    (tmp_path / "mine").write_text("ffconcat version 1.0\nfile other.png\n")
    with pytest.raises(MediaProblem):
        keep(db, tmp_path / "mine")
    assert db.query(MediaFile).count() == 0


def _png(width, height):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(100000))) + chunk(b"IEND", b""))


def test_a_tiny_file_that_unpacks_into_a_huge_picture_is_refused(db, tmp_path):
    (tmp_path / "bomb").write_bytes(_png(30000, 30000))
    with pytest.raises(MediaProblem, match="too large"):
        keep(db, tmp_path / "bomb")


def test_a_phone_photo_format_is_not_mistaken_for_a_video(db, tmp_path):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:d=1", "-c:v", "libx265",
                    "-tag:v", "hvc1", "-brand", "heic", "-f", "mp4", str(tmp_path / "x")], check=True)
    with pytest.raises(MediaProblem):
        keep(db, tmp_path / "x")


def test_see_through_pictures_get_a_white_background_and_lose_their_location(db, tmp_path):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=black@0.0:s=16x16,format=rgba",
                    "-frames:v", "1", "-f", "image2", "-c:v", "png", str(tmp_path / "t")], check=True)
    row = keep(db, tmp_path / "t")
    stored = b"".join(get_storage().read(row.storage_key, 0, row.size_bytes - 1))
    pixel = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           input=stored, capture_output=True, check=True).stdout
    assert min(pixel) > 250
    assert b"Exif" not in stored


def test_a_file_storage_cannot_remove_stays_so_it_can_be_tried_again(db, files, monkeypatch):
    row = keep(db, files / "wide.png")
    real = media_library.get_storage

    class Down:
        def delete(self, key):
            raise OSError("storage is down")
    monkeypatch.setattr(media_library, "get_storage", lambda db=None: Down())
    with pytest.raises(OSError):
        media_library.delete_file(db, row)
    db.rollback()
    assert db.get(MediaFile, row.id).deleted_at is None
    monkeypatch.setattr(media_library, "get_storage", real)
    media_library.delete_file(db, row)
    assert row.deleted_at is not None


# ---- storage

def test_storage_keys_cannot_leave_the_folder(tmp_path):
    with pytest.raises(ValueError):
        list(LocalStorage(str(tmp_path / "in")).read("../out", 0, 1))


def test_production_refuses_to_keep_files_on_its_own_disk(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    with pytest.raises(RuntimeError):
        get_storage()


def test_a_real_database_means_production_even_without_the_host_markers(monkeypatch):
    monkeypatch.delenv("MEDIA_LOCAL_DIR")
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_NAME", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.invalid/x")
    with pytest.raises(RuntimeError):
        get_storage()


def test_the_bucket_copy_is_encrypted_and_never_public(monkeypatch, tmp_path):
    import boto3
    sent = []

    class Fake:
        def upload_file(self, *args, **kw):
            sent.append((args, kw))
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: Fake())
    monkeypatch.setenv("MEDIA_BUCKET", "b")
    get_storage().put("u/1/x.jpg", str(tmp_path), "image/jpeg")
    assert sent[0][1]["ExtraArgs"] == {"ContentType": "image/jpeg", "ServerSideEncryption": "AES256"}


def test_deleting_the_account_deletes_the_files(db, files, tmp_path):
    from services.account_deletion import delete_account
    ann = person(db)
    asyncio.run(media_library.store_file(db, ann, str(files / "wide.png"), source="upload"))
    stored = lambda: [p for p in (tmp_path / "store").rglob("*") if p.is_file()]
    assert len(stored()) == 1
    delete_account(db, ann)
    assert stored() == []


def test_a_waiting_post_keeps_its_file_after_the_site_address_changes(test_engine, db, files):
    ann = person(db)
    with browser(test_engine, ann) as site:
        kept = upload(site, files / "wide.png").json()
        db.add(SocialPost(user_id=ann.id, content="hi", connection_ids="1", status="pending",
                          image_url=kept["url"].replace("gootier.biztek.io", "old.example.com")))
        db.commit()
        assert site.delete(f"/api/media/files/{kept['id']}").status_code == 409


def test_a_broken_upload_form_on_a_link_is_a_page_not_raw_data(test_engine, db):
    _, url = media_library.new_upload_link(db, person(db))
    with browser(test_engine) as site:
        r = site.post("/u/" + url.rsplit("/u/", 1)[1], content=b"junk",
                      headers={"content-type": "multipart/form-data"})
    assert r.status_code == 400
    assert r.headers["content-type"].startswith("text/html")
