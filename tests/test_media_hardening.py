"""Failure paths around uploads, disconnect, deletion and publishing."""
import asyncio
import json
import logging
import subprocess
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from models import (MediaFile, MediaUploadLink, PendingFileDeletion, SocialConnection, SocialPost, User)
from routes import media_file_routes
from services import analytics, file_cleanup, media_library, meta_graph, scheduler, social_publish
from services.account_deletion import delete_account
from services.storage import get_storage
from tests.test_connection_health import make, signed
from tests.web_helpers import APP, browser, person


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_URL", APP)
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("META_APP_SECRET", "shh")


@pytest.fixture(scope="module")
def picture(tmp_path_factory):
    path = tmp_path_factory.mktemp("m") / "p.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", str(path)], check=True)
    return path


def keep(db, user, picture):
    return asyncio.run(media_library.store_file(db, user, str(picture), source="upload"))


def stored(tmp_path):
    return [p for p in (tmp_path / "store").rglob("*") if p.is_file()]


class Down:
    def put(self, *a):
        raise OSError("bucket secret-bucket unreachable")

    def delete(self, key):
        raise OSError("bucket secret-bucket unreachable")


def break_storage(monkeypatch):
    for module in (media_library, file_cleanup):
        monkeypatch.setattr(module, "get_storage", lambda db=None: Down())


def send(site, picture, url="/api/media/files", **kw):
    with open(picture, "rb") as fh:
        return site.post(url, files={"file": ("p.png", fh, "image/png")}, **kw)


# ---- account deletion keeps a record of what storage could not remove

def test_a_file_that_outlives_its_account_is_retried(db, picture, tmp_path, monkeypatch):
    ann = person(db)
    keep(db, ann, picture)
    with monkeypatch.context() as broken:
        break_storage(broken)
        delete_account(db, ann)
    assert db.query(User).count() == 0 and len(stored(tmp_path)) == 1
    assert db.query(PendingFileDeletion).count() == 1
    now = datetime.utcnow()
    assert file_cleanup.sweep(db, now=now) == 0                    # claimed: another worker leaves it alone
    assert file_cleanup.sweep(db, now=now + timedelta(hours=1)) == 1
    assert stored(tmp_path) == [] and db.query(PendingFileDeletion).count() == 0


def test_a_successful_deletion_leaves_no_record(db, picture, tmp_path):
    ann = person(db)
    keep(db, ann, picture)
    delete_account(db, ann)
    assert stored(tmp_path) == [] and db.query(PendingFileDeletion).count() == 0


def test_an_account_is_deleted_even_when_storage_is_not_set_up(db, picture, monkeypatch):
    ann = person(db)
    keep(db, ann, picture)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    delete_account(db, ann)
    assert db.query(PendingFileDeletion).count() == 1


def test_a_stored_file_without_a_row_is_removed(db, picture, tmp_path, monkeypatch):
    ann = person(db)
    real = db.commit
    calls = []

    def once():
        if not calls:
            calls.append(1)
            raise RuntimeError("database went away")
        real()
    monkeypatch.setattr(db, "commit", once)
    with pytest.raises(RuntimeError):
        keep(db, ann, picture)
    assert stored(tmp_path) == []


def test_the_scheduler_runs_the_retry(db, picture, tmp_path):
    ann = person(db)
    row = keep(db, ann, picture)
    db.add(PendingFileDeletion(storage_key=row.storage_key))
    db.commit()
    scheduler._file_deletion_pass()
    assert stored(tmp_path) == []


# ---- a storage failure is a sentence

def test_delete_says_so_when_storage_is_down(test_engine, db, picture, monkeypatch, caplog):
    ann = person(db)
    row = keep(db, ann, picture)
    break_storage(monkeypatch)
    with browser(test_engine, ann) as site:
        r = site.delete(f"/api/media/files/{row.id}")
    assert r.status_code == 503 and "try again" in r.json()["detail"]
    assert "secret-bucket" not in r.text + caplog.text
    db.expire_all()
    assert db.get(MediaFile, row.id).deleted_at is None


def test_upload_says_so_when_storage_is_down(test_engine, db, picture, monkeypatch):
    ann = person(db)
    _, url = media_library.new_upload_link(db, ann)
    break_storage(monkeypatch)
    with browser(test_engine, ann) as site:
        r = send(site, picture)
        assert r.status_code == 503 and "try again" in r.json()["detail"]
        r = send(site, picture, url.removeprefix(APP))
        assert r.status_code == 503 and "try again" in r.text and "<form" in r.text
    db.expire_all()
    assert db.query(MediaUploadLink).one().used_at is None


# ---- upload checks

def test_another_site_cannot_upload_or_delete(test_engine, db, picture):
    ann = person(db)
    row = keep(db, ann, picture)
    with browser(test_engine, ann) as site:
        for origin in ("https://evil.example", "null", "https://other.biztek.io"):
            assert send(site, picture, headers={"Origin": origin}).status_code == 403
            assert site.delete(f"/api/media/files/{row.id}", headers={"Origin": origin}).status_code == 403
        assert send(site, picture, headers={"Origin": "http://testserver"}).status_code == 200
    assert db.query(MediaFile).count() == 2


def test_a_body_longer_than_it_said_is_cut_off(monkeypatch):
    monkeypatch.setattr(media_file_routes, "MAX_VIDEO_BYTES", 10)
    body = (b'--a\r\nContent-Disposition: form-data; name="file"; filename="x"\r\n\r\n'
            + b"x" * (2 * 1024 * 1024) + b"\r\n--a--\r\n")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    scope = {"type": "http", "method": "POST", "path": "/", "query_string": b"",
             "headers": [(b"content-length", b"5"), (b"content-type", b"multipart/form-data; boundary=a")]}
    with pytest.raises(HTTPException) as stop:
        asyncio.run(media_file_routes._incoming(Request(scope, receive)))
    assert stop.value.status_code == 413


def test_a_bad_form_on_an_upload_link_is_a_page(test_engine, db):
    _, url = media_library.new_upload_link(db, person(db))
    with browser(test_engine) as site:
        r = site.post(url.removeprefix(APP), data={"nothing": "1"})
    assert r.status_code == 422 and "Choose a file" in r.text and "text/html" in r.headers["content-type"]


def test_a_disabled_account_cannot_be_uploaded_into(test_engine, db, picture):
    ann = person(db)
    _, url = media_library.new_upload_link(db, ann)
    ann.is_active = False
    db.commit()
    with browser(test_engine) as site:
        assert "This link has ended" in site.get(url.removeprefix(APP)).text
        assert send(site, picture, url.removeprefix(APP)).status_code == 410
    assert db.query(MediaFile).count() == 0


# ---- Meta, on the old host

def test_meta_callbacks_work_through_the_old_host(test_engine, db):
    make(db, person(db), "facebook", provider_user_id="U1")
    with browser(test_engine) as site:
        for path in ("deauthorize", "data-deletion"):
            r = site.post(f"/oauth/facebook/{path}", data={"signed_request": signed({"user_id": "U1"})},
                          headers={"host": "gootier.jhomeautomation.com"})
            assert r.status_code == 200


# ---- publishing

def test_a_connection_that_ended_is_not_published_to(monkeypatch):
    monkeypatch.setattr(social_publish, "publish_linkedin", lambda *a, **kw: pytest.fail("must not post"))
    conn = SocialConnection(id=7, platform="linkedin", status="needs_reconnect")
    got = asyncio.run(social_publish.publish_to_connections([conn], "hi"))
    assert got[7]["success"] is False and "Reconnect" in got[7]["error"]


def test_a_scheduled_post_reports_a_channel_that_was_disconnected(db, monkeypatch):
    ann = person(db)
    live, gone = make(db, ann, "facebook"), make(db, ann, "facebook")
    gone.is_active = False
    post = SocialPost(user_id=ann.id, content="x", connection_ids=f"{live.id},{gone.id}", status="pending")
    db.add(post)
    db.commit()

    async def sent(conn, *a, **kw):
        return {"success": True, "platform": "facebook"}
    monkeypatch.setattr(social_publish, "publish_facebook_page", sent)
    asyncio.run(scheduler._publish_post(db, post))
    assert post.status == "partial"
    assert json.loads(post.publish_results)[str(gone.id)]["success"] is False


def test_every_graph_call_uses_one_version():
    assert social_publish.GRAPH_API == analytics.GRAPH_API == meta_graph.GRAPH


def test_a_failed_statistics_call_does_not_log_the_token(monkeypatch, caplog):
    real = httpx.AsyncClient
    def broken(request):
        raise httpx.ConnectError(f"could not reach {request.url}")
    monkeypatch.setattr(analytics.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(broken)))
    conn = SocialConnection(access_token="TOP-SECRET")
    with caplog.at_level(logging.WARNING):
        asyncio.run(analytics.fetch_facebook_metrics(conn, "1"))
        asyncio.run(analytics.fetch_instagram_metrics(conn, "1"))
    assert "metrics fetch failed" in caplog.text and "TOP-SECRET" not in caplog.text


def test_privacy_names_where_uploads_are_kept(test_engine):
    with browser(test_engine) as site:
        assert "Cloud storage provider" in site.get("/privacy").text
