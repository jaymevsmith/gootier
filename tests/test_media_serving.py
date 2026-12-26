"""/media/ opens the stored file before it promises it, and closes it after."""
import asyncio
import logging

import boto3
import pytest
from botocore.exceptions import ClientError

from models import MediaFile
from routes.media_file_routes import serve_media
from tests.web_helpers import browser, person

TOKEN = "t" * 43
PATH = f"/media/{TOKEN}.mp4"
KEY = "u/1/secret-key.mp4"
DATA = b"0123456789" * 3


class Body:
    def __init__(self, data):
        self.data, self.closed = data, False

    def iter_chunks(self, size):
        for i in range(0, len(self.data), 4):
            yield self.data[i:i + 4]

    def close(self):
        self.closed = True


class S3:
    def __init__(self, fail=None):
        self.fail, self.calls, self.bodies = fail, 0, []

    def get_object(self, Bucket, Key, Range):
        self.calls += 1
        if self.fail:
            raise self.fail
        start, end = map(int, Range.removeprefix("bytes=").split("-"))
        self.bodies.append(Body(DATA[start:end + 1]))
        return {"Body": self.bodies[-1]}


def refusal(code, status):
    return ClientError({"Error": {"Code": code, "Message": f"no {KEY}"},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")


@pytest.fixture
def row(db):
    db.add(MediaFile(user_id=person(db).id, public_token=TOKEN, storage_key=KEY, kind="video",
                     mime_type="video/mp4", ext="mp4", size_bytes=len(DATA), source="upload"))
    db.commit()


def bucket(monkeypatch, **kw):
    s3 = S3(**kw)
    monkeypatch.setenv("MEDIA_BUCKET", "b")
    monkeypatch.setattr(boto3, "client", lambda *a, **k: s3)
    return s3


def test_full_range_and_head(test_engine, row, monkeypatch):
    s3 = bucket(monkeypatch)
    with browser(test_engine) as site:
        whole = site.get(PATH)
        part = site.get(PATH, headers={"Range": "bytes=5-12"})
        head = site.head(PATH)
    assert (whole.status_code, whole.content, whole.headers["content-length"]) == (200, DATA, "30")
    assert (part.status_code, part.content, part.headers["content-range"]) == (206, DATA[5:13], "bytes 5-12/30")
    assert (head.status_code, head.headers["content-length"], s3.calls) == (200, "30", 2)
    assert [b.closed for b in s3.bodies] == [True, True]


@pytest.mark.parametrize("fail,status,logged", [
    (refusal("NoSuchKey", 404), 404, None),
    (refusal("404", 404), 404, None),
    (refusal("AccessDenied", 403), 503, "ClientError AccessDenied"),
    (refusal("NoSuchBucket", 404), 503, "ClientError NoSuchBucket"),
    (ConnectionError(f"cannot reach {KEY}"), 503, "ConnectionError"),
])
@pytest.mark.parametrize("headers", [{}, {"Range": "bytes=0-4"}])
def test_a_refused_file_is_never_a_success(test_engine, row, monkeypatch, caplog, fail, status, logged, headers):
    bucket(monkeypatch, fail=fail)
    with browser(test_engine) as site, caplog.at_level(logging.INFO, logger="gootier.media"):
        got = site.get(PATH, headers=headers)
    assert (got.status_code, got.headers["cache-control"]) == (status, "no-store")
    assert "location" not in got.headers and "content-range" not in got.headers
    said = [r for r in caplog.records if r.name == "gootier.media"]
    assert [(r.levelname, r.getMessage()) for r in said] == ([("ERROR", f"media read failed: {logged}")] if logged else [])
    assert KEY not in caplog.text and TOKEN not in "".join(r.getMessage() for r in said)


def test_a_file_missing_from_the_disk_is_404(test_engine, row, monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path))
    with browser(test_engine) as site:
        got = site.get(PATH)
    assert (got.status_code, got.headers["cache-control"]) == (404, "no-store")


def test_no_bucket_in_production_is_503(test_engine, row, monkeypatch):
    monkeypatch.delenv("MEDIA_BUCKET", raising=False)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    with browser(test_engine) as site:
        assert site.get(PATH).status_code == 503


@pytest.mark.parametrize("breaks_at", ["http.response.start", "http.response.body"])
@pytest.mark.parametrize("spec", ["2.0", "2.4"])
def test_the_file_is_closed_when_the_client_goes_away(db, row, monkeypatch, breaks_at, spec):
    """Also the case where the response never starts to stream."""
    s3 = bucket(monkeypatch)
    request = type("R", (), {"headers": {}, "method": "GET"})()
    response = serve_media(f"{TOKEN}.mp4", request, db)

    async def receive():
        await asyncio.sleep(10)

    async def send(message):
        if message["type"] == breaks_at:
            raise OSError("gone")

    with pytest.raises(BaseException):
        asyncio.run(response({"type": "http", "asgi": {"spec_version": spec}}, receive, send))
    assert s3.bodies[0].closed
