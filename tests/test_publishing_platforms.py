import json

import httpx
import pytest

from services.publishing import engine
from tests.publishing_helpers import Provider, connection, due_now, media, post, run, targets, user

R = httpx.Response


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_URL", "https://gootier.biztek.io")
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path))


def send(db, row):
    for t in targets(db, row):
        due_now(db, t)
    run(engine.process_due(db))
    return targets(db, row)[0]


# ---- Instagram

def test_instagram_waits_for_finished_before_publishing(db, monkeypatch):
    api = Provider(("GET", "content_publishing_limit", R(200, json={"data": [{"quota_usage": 1, "config": {"quota_total": 100}}]})),
                   ("POST", "/123/media_publish", R(200, json={"id": "m1"})),
                   ("POST", "/123/media", R(200, json={"id": "c1"})),
                   ("GET", "/c1", [R(200, json={"status_code": "IN_PROGRESS"}), R(200, json={"status_code": "FINISHED"})]),
                   ("GET", "/m1", R(200, json={"permalink": "https://instagram.com/p/1"}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "instagram")], video=media(db, owner))
    assert send(db, row).status == "processing"
    assert send(db, row).status == "processing"
    assert not any("media_publish" in str(c.url) for c in api.calls)
    done = send(db, row)
    assert (done.status, done.url) == ("published", "https://instagram.com/p/1")


@pytest.mark.parametrize("state", ["ERROR", "EXPIRED", "SOMETHING_NEW"])
def test_instagram_never_publishes_a_bad_container(db, monkeypatch, state):
    Provider(("GET", "content_publishing_limit", R(400, json={})), ("POST", "/123/media", R(200, json={"id": "c1"})),
             ("GET", "/c1", R(200, json={"status_code": state}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "instagram")], video=media(db, owner))
    send(db, row)
    assert send(db, row).error_code == "media_rejected"


# ---- Facebook

def test_facebook_video_uses_our_own_url(db, monkeypatch):
    api = Provider(("POST", "/123/videos", R(200, json={"id": "v1"}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "facebook")], video=media(db, owner))
    assert send(db, row).status == "published"
    assert b"gootier.biztek.io%2Fmedia%2Ftokvideo.mp4" in api.calls[0].content
    assert "access_token" not in str(api.calls[0].url)


def test_facebook_dead_token_asks_for_a_reconnect(db, monkeypatch):
    Provider(("POST", "/feed", R(400, json={"error": {"code": 190, "error_subcode": 463}}))).install(monkeypatch)
    owner = user(db)
    assert send(db, post(db, owner, [connection(db, owner, "facebook")])).error_code == "reconnect"


def test_facebook_timeout_is_not_retried(db, monkeypatch):
    Provider(("POST", "/feed", httpx.ReadTimeout("slow"))).install(monkeypatch)
    owner = user(db)
    assert send(db, post(db, owner, [connection(db, owner, "facebook")])).error_code == "outcome_unknown"


# ---- LinkedIn: the documented "Share on LinkedIn" calls (/v2/assets, /v2/ugcPosts)

def _registered(url="https://up/1", asset="urn:li:digitalmediaAsset:A1"):
    mechanism = {"com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest": {"uploadUrl": url, "headers": {"media-type-family": "X"}}}
    return R(200, json={"value": {"asset": asset, "uploadMechanism": mechanism}})


POSTED = R(201, headers={"x-restli-id": "urn:li:share:9"})


def _share(call):
    return json.loads(call.content)["specificContent"]["com.linkedin.ugc.ShareContent"]


def test_linkedin_text_goes_through_ugc_posts_untouched(db, monkeypatch):
    api = Provider(("POST", "/v2/ugcPosts", POSTED)).install(monkeypatch)
    owner = user(db)
    done = send(db, post(db, owner, [connection(db, owner, "linkedin")], text="Save (50%) #launch a_b"))
    assert (done.status, done.url) == ("published", "https://www.linkedin.com/feed/update/urn:li:share:9")
    assert str(api.calls[0].url) == "https://api.linkedin.com/v2/ugcPosts"
    assert "linkedin-version" not in api.calls[0].headers
    assert _share(api.calls[0]) == {"shareCommentary": {"text": "Save (50%) #launch a_b"}, "shareMediaCategory": "NONE"}


def test_linkedin_link_is_shared_as_an_article(db, monkeypatch):
    api = Provider(("POST", "/v2/ugcPosts", POSTED)).install(monkeypatch)
    owner = user(db)
    send(db, post(db, owner, [connection(db, owner, "linkedin")], link="https://example.com/a"))
    share = _share(api.calls[0])
    assert (share["shareMediaCategory"], share["media"]) == ("ARTICLE", [{"status": "READY", "originalUrl": "https://example.com/a"}])


def test_linkedin_image_is_really_uploaded(db, monkeypatch, tmp_path):
    api = Provider(("POST", "/v2/assets", _registered()), ("PUT", "https://up/1", R(201)),
                   ("POST", "/v2/ugcPosts", POSTED)).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")], image=media(db, owner, "image", b"JPEG", tmp_path),
               link="https://example.com/a")
    done = send(db, row)
    assert (done.status, done.external_id) == ("published", "urn:li:share:9")
    wanted = json.loads(api.calls[0].content)["registerUploadRequest"]
    assert wanted["recipes"] == ["urn:li:digitalmediaRecipe:feedshare-image"]
    assert wanted["supportedUploadMechanism"] == ["SYNCHRONOUS_UPLOAD"]
    put = api.calls[1]
    assert put.content == b"JPEG" and put.headers["authorization"] == "Bearer tok" and put.headers["media-type-family"] == "X"
    share = _share(api.calls[2])
    assert share["media"] == [{"status": "READY", "media": "urn:li:digitalmediaAsset:A1"}]
    assert share["shareCommentary"]["text"] == "Hello\n\nhttps://example.com/a"


def test_linkedin_video_waits_until_available_then_posts(db, monkeypatch, tmp_path):
    def state(value):
        return R(200, json={"recipes": [{"status": value}]})
    api = Provider(("POST", "/v2/assets", _registered()), ("PUT", "https://up/1", R(200)),
                   ("GET", "/v2/assets/A1", [state("PROCESSING"), state("AVAILABLE")]),
                   ("POST", "/v2/ugcPosts", POSTED)).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")], video=media(db, owner, root=tmp_path))
    assert [send(db, row).status for _ in range(3)] == ["processing", "processing", "published"]
    put = api.calls[1]
    assert put.content == b"0123456789" and put.headers["content-length"] == "10"
    assert "authorization" not in put.headers          # LinkedIn: no token on a video upload
    assert _share(api.calls[-1])["shareMediaCategory"] == "VIDEO"


@pytest.mark.parametrize("bad", ["CLIENT_ERROR", "SERVER_ERROR", "INCOMPLETE"])
def test_linkedin_video_that_fails_processing_is_never_posted(db, monkeypatch, tmp_path, bad):
    Provider(("POST", "/v2/assets", _registered()), ("PUT", "https://up/1", R(200)),
             ("GET", "/v2/assets/A1", R(200, json={"recipes": [{"status": bad}]}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")], video=media(db, owner, root=tmp_path))
    send(db, row)
    assert send(db, row).error_code == "media_rejected"


def test_linkedin_video_over_the_single_upload_limit_is_refused_up_front(db):
    owner = user(db)
    big = media(db, owner)
    big.size_bytes = 200 * 1024 * 1024 + 1
    said = engine.validate([connection(db, owner, "linkedin")], text="x", link_url=None, image=None, video=big, options={})
    assert any("200 MB" in line for line in said)


# ---- YouTube

YT = {"youtube": {"title": "Launch", "privacy": "unlisted", "made_for_kids": False}}


def test_youtube_sends_the_customers_choices(db, monkeypatch, tmp_path):
    api = Provider(("POST", "upload/youtube", R(200, headers={"location": "https://session/1"})),
                   ("PUT", "https://session/1", R(200, json={"id": "yt1"}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    assert send(db, row).url == "https://youtu.be/yt1"
    body = json.loads(api.calls[0].content)
    assert body["status"] == {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False}
    assert body["snippet"]["title"] == "Launch"


def test_youtube_resumes_after_a_dropped_connection(db, monkeypatch, tmp_path):
    api = Provider(("POST", "upload/youtube", R(200, headers={"location": "https://session/1"})),
                   ("PUT", "https://session/1", [httpx.ReadError("gone"), R(308, headers={"range": "bytes=0-3"}), R(200, json={"id": "yt1"})])).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    assert send(db, row).status == "published"
    assert api.calls[-1].headers["content-range"] == "bytes 4-9/10"


def test_youtube_choices_are_required(db):
    owner = user(db)
    said = " ".join(engine.validate([connection(db, owner, "youtube")], text="x", link_url=None, image=None, video=media(db, owner), options={}))
    assert "title" in said and "who can see" in said and "made for kids" in said


# ---- TikTok

INFO = {"privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"], "max_video_post_duration_sec": 180}
OK = {"code": "ok"}


def test_tiktok_inbox_sends_only_the_source(db, monkeypatch):
    api = Provider(("POST", "inbox/video/init", R(200, json={"data": {"publish_id": "p1"}, "error": OK})),
                   ("POST", "status/fetch", R(200, json={"data": {"status": "SEND_TO_USER_INBOX"}, "error": OK}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner))
    send(db, row)
    assert set(json.loads(api.calls[0].content)) == {"source_info"}
    done = send(db, row)
    assert done.status == "delivered" and "Open TikTok" in done.message


def test_tiktok_direct_uses_the_approved_choices(db, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")
    api = Provider(("POST", "creator_info", R(200, json={"data": INFO, "error": OK})),
                   ("POST", "/video/init", R(200, json={"data": {"publish_id": "p1"}, "error": OK}))).install(monkeypatch)
    owner = user(db)
    choices = {"tiktok": {"privacy_level": "PUBLIC_TO_EVERYONE", "allow_comment": True, "disclose": True, "your_brand": True}}
    row = post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner), options=choices)
    assert send(db, row).status == "processing"
    info = json.loads(api.calls[1].content)["post_info"]
    assert info["privacy_level"] == "PUBLIC_TO_EVERYONE"
    assert (info["disable_comment"], info["disable_duet"], info["disable_stitch"]) == (False, True, True)
    assert (info["brand_organic_toggle"], info["brand_content_toggle"]) == (True, False)


def test_tiktok_asks_again_when_the_privacy_choice_is_gone(db, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")
    Provider(("POST", "creator_info", R(200, json={"data": {**INFO, "privacy_level_options": ["SELF_ONLY"]}, "error": OK}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner), options={"tiktok": {"privacy_level": "PUBLIC_TO_EVERYONE"}})
    waiting = send(db, row)
    assert waiting.status == "needs_approval" and "privacy_level" not in json.loads(waiting.options_json)


def test_tiktok_refusal_inside_http_200_is_a_failure(db, monkeypatch):
    Provider(("POST", "inbox/video/init", R(200, json={"error": {"code": "spam_risk_too_many_pending_share"}}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner))
    assert "5 drafts" in send(db, row).message
