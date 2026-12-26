"""Refusals that are not the customer's fault, and failures that must not lie."""
import json
import logging
from datetime import datetime, timedelta
from urllib.parse import unquote

import httpx
import pytest

from models import SocialPost
from routes import oauth_routes
from services.provider_faults import SETUP_MESSAGE, classify
from services.publishing import engine
from services.publishing.types import Result
from tests.publishing_helpers import Provider, connection, due_now, media, post, run, targets, user
from tests.test_connect_repair import _signed, provider, said, web  # noqa: F401 — fixtures

R = httpx.Response
YT = {"youtube": {"title": "Launch", "privacy": "unlisted", "made_for_kids": False}}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_URL", "https://gootier.biztek.io")
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr("services.publishing.youtube._pause", _no_wait)


async def _no_wait(seconds):
    return None


def google(reason, detail=None, status=403):
    error = {"code": status, "message": "BODY-DETAIL https://secret.example/?access_token=T", "status": "PERMISSION_DENIED",
             "errors": [{"reason": reason}]}
    if detail:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": detail}]
    return R(status, json={"error": error})


def send(db, row):
    for t in targets(db, row):
        due_now(db, t)
    run(engine.process_due(db))
    return targets(db, row)[0]


# ---- the one place that sorts refusals

@pytest.mark.parametrize("resp,platform,kind,code", [
    (google("accessNotConfigured", "SERVICE_DISABLED"), "youtube", "setup", "SERVICE_DISABLED"),
    (google("accessNotConfigured"), "youtube", "setup", "accessNotConfigured"),
    (google("insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"), "youtube", "scope", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"),
    (google("insufficientPermissions"), "youtube", "scope", "insufficientPermissions"),
    (google("forbidden"), "youtube", None, ""),
    (R(401, json={"error": "invalid_client"}), "linkedin", "setup", "invalid_client"),
    (R(200, json={"error": "invalid_client", "log_id": "x"}), "tiktok", "setup", "invalid_client"),
    (R(400, json={"error": {"code": 101, "type": "OAuthException"}}), "facebook", "setup", "101"),
    (R(403, json={"error": {"code": 3}}), "instagram", "setup", "3"),
    (R(403, json={"error": {"code": 200}}), "facebook", None, ""),
    (R(403, json={"error": {"code": 3}}), "linkedin", None, ""),
    (R(400, json={"error": "invalid_grant"}), "youtube", None, ""),
    (R(403, text="<html>"), "youtube", None, ""),
    (R(403, json=["x"]), "youtube", None, ""),
    (R(403, json={"error": {"errors": "x", "details": [1], "code": {"a": 1}}}), "youtube", None, ""),
])
def test_refusals_are_sorted(resp, platform, kind, code):
    assert classify(resp, platform) == (kind, code)


@pytest.mark.parametrize("unsafe", ["https://x/?t=1", "a b", "SERVICE_DISABLED\nforged", "x" * 61])
def test_only_short_codes_are_ever_returned(unsafe):
    assert classify(R(403, json={"error": {"errors": [{"reason": unsafe}]}}), "youtube") == (None, "")


# ---- publishing

def test_youtube_switched_off_is_our_problem_and_is_logged_by_code_only(db, monkeypatch, caplog, tmp_path):
    Provider(("POST", "upload/youtube", google("accessNotConfigured", "SERVICE_DISABLED"))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    with caplog.at_level(logging.INFO, logger="gootier"):
        done = send(db, row)
    assert (done.status, done.error_code, done.message) == ("failed", "setup", SETUP_MESSAGE)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "SERVICE_DISABLED" in logged
    assert "BODY-DETAIL" not in logged and "secret.example" not in logged


def test_youtube_unticked_box_asks_for_a_reconnect_and_a_tick(db, monkeypatch, tmp_path):
    Provider(("POST", "upload/youtube", google("insufficientPermissions"))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    done = send(db, row)
    assert done.error_code == "permission" and "Reconnect" in done.message and "tick" in done.message


@pytest.mark.parametrize("platform,rule", [
    ("linkedin", ("POST", "/v2/ugcPosts", R(401, json={"error": "invalid_client"}))),
    ("facebook", ("POST", "/feed", R(400, json={"error": {"code": 3}}))),
])
def test_setup_faults_on_other_platforms(db, monkeypatch, platform, rule):
    Provider(rule).install(monkeypatch)
    owner = user(db)
    done = send(db, post(db, owner, [connection(db, owner, platform)]))
    assert (done.error_code, done.message) == ("setup", SETUP_MESSAGE)


@pytest.mark.parametrize("code", ["url_ownership_unverified", "unaudited_client_can_only_post_to_private_accounts", "invalid_client"])
def test_tiktok_setup_faults(db, monkeypatch, code):
    Provider(("POST", "inbox/video/init", R(403, json={"error": {"code": code}}))).install(monkeypatch)
    owner = user(db)
    done = send(db, post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner)))
    assert (done.error_code, done.message) == ("setup", SETUP_MESSAGE)


def test_bad_client_secret_at_renewal_says_our_problem_and_keeps_the_account(db, monkeypatch, tmp_path):
    monkeypatch.setattr("services.connections._new_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: R(401, json={"error": "invalid_client"}))))
    owner = user(db)
    conn = connection(db, owner, "youtube", refresh_token="r", expires_at=datetime.utcnow() - timedelta(hours=1))
    done = send(db, post(db, owner, [conn], video=media(db, owner, root=tmp_path), options=YT))
    assert (done.status, done.error_code) == ("failed", "setup")
    db.refresh(conn)
    assert conn.status == "active"


def test_a_provider_outage_during_renewal_is_retried_not_called_unknown(db, monkeypatch, tmp_path):
    monkeypatch.setattr("services.connections._new_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: R(503))))
    owner = user(db)
    conn = connection(db, owner, "youtube", refresh_token="r", expires_at=datetime.utcnow() - timedelta(hours=1))
    done = send(db, post(db, owner, [conn], video=media(db, owner, root=tmp_path), options=YT))
    assert (done.status, done.error_code) == ("queued", "busy")


def test_a_missing_file_is_not_called_unknown(db, monkeypatch):
    Provider(("POST", "upload/youtube", R(200, headers={"location": "https://session/1"}))).install(monkeypatch)
    owner = user(db)
    done = send(db, post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner), options=YT))  # no bytes on disk
    assert (done.status, done.error_code) == ("failed", "media")


# ---- engine

class Fake:
    label = "LinkedIn"

    def __init__(self, *answers):
        self.answers = list(answers)

    def validate(self, **kw):
        return []

    async def start(self, job):
        return self.answers.pop(0)

    poll = start


def test_giving_up_does_not_promise_another_try(db, monkeypatch):
    busy = Result("retry", code="busy", message="Gootier will try again shortly.")
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", Fake(busy, busy, busy))
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")])
    for _ in range(3):
        done = send(db, row)
    assert done.status == "failed" and "will try again" not in done.message


def test_a_retry_starts_the_processing_clock_again(db, monkeypatch):
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", Fake(Result("processing", ref="a"), Result("retry", code="busy", message="x")))
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")])
    send(db, row)
    assert send(db, row).processing_since is None


def test_a_file_deleted_while_the_platform_processes_does_not_fail_the_post(db, monkeypatch):
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", Fake(Result("processing", ref="a"), Result("published")))
    owner = user(db)
    video = media(db, owner)
    row = post(db, owner, [connection(db, owner, "linkedin")], video=video)
    send(db, row)
    video.deleted_at = datetime.utcnow()
    db.commit()
    assert send(db, row).status == "published"


def test_another_customers_channel_is_never_used(db, monkeypatch):
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", Fake(Result("published")))
    ann, bob = user(db), user(db, "bob")
    row = post(db, ann, [connection(db, bob, "linkedin")])
    assert send(db, row).status == "failed"
    assert engine.PLATFORMS["linkedin"].answers, "nothing was sent"


def test_a_crash_is_logged_without_its_message(db, monkeypatch, caplog):
    class Boom(Fake):
        async def start(self, job):
            raise RuntimeError("https://graph.facebook.com/?access_token=SECRET")
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", Boom())
    owner = user(db)
    with caplog.at_level(logging.INFO, logger="gootier"):
        send(db, post(db, owner, [connection(db, owner, "linkedin")]))
    assert "SECRET" not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.skipif(not __import__("os").getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL")
def test_two_workers_finishing_one_post_leave_the_right_status_on_postgres():
    """rollup() must wait for the other worker, or the post stays 'publishing' for ever."""
    import os
    import threading
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database import Base
    pg = create_engine(os.environ["TEST_POSTGRES_URL"])
    Base.metadata.drop_all(pg)
    Base.metadata.create_all(pg)
    Session = sessionmaker(bind=pg)
    with Session() as s:
        owner = user(s)
        row = post(s, owner, [connection(s, owner, "linkedin"), connection(s, owner, "facebook")])
        post_id, (first, second) = row.id, [t.id for t in targets(s, row)]
    with Session() as a, Session() as b:
        from models import PostTarget
        for t in a.query(PostTarget).all():
            t.status = "publishing"
        a.commit()
        a.get(PostTarget, first).status = "published"
        a.commit()
        # FOR KEY SHARE stops another FOR UPDATE but not a plain UPDATE, so only rollup's own
        # lock can make worker B wait here.
        a.query(SocialPost).filter(SocialPost.id == post_id).with_for_update(read=True, key_share=True).one()
        b.get(PostTarget, second).status = "published"
        b.commit()
        other = threading.Thread(target=lambda: engine.rollup(b, b.get(SocialPost, post_id)))
        other.start()
        other.join(1.0)
        assert other.is_alive(), "rollup did not wait for the lock"
        a.commit()
        other.join(10)
    with Session() as s:
        assert s.get(SocialPost, post_id).status == "published"
    pg.dispose()


# ---- platform details

def test_instagram_limits_cover_the_whole_caption(db):
    owner = user(db)
    conns = [connection(db, owner, "instagram")]
    picture = media(db, owner, "image")

    def said(**kw):
        return " ".join(engine.validate(conns, link_url=kw.pop("link", None), image=picture, video=None, options={}, **kw))

    assert "2,200" in said(text="x" * 2195, link="https://example.com")
    assert "30 hashtags" in said(text="#a " * 31)
    assert "20" in said(text="@a " * 21)
    picture.size_bytes = 8 * 1024 * 1024 + 1
    assert "8 MB" in said(text="hi")


def test_instagram_published_container_is_not_called_a_bad_file(db, monkeypatch):
    Provider(("GET", "content_publishing_limit", R(400, json={})), ("POST", "/123/media", R(200, json={"id": "c1"})),
             ("GET", "/c1", R(200, json={"status_code": "PUBLISHED"}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "instagram")], video=media(db, owner))
    send(db, row)
    assert send(db, row).status == "published"


def test_instagram_rate_limit_while_checking_does_not_upload_again(db, monkeypatch):
    api = Provider(("GET", "content_publishing_limit", R(400, json={})), ("POST", "/123/media", R(200, json={"id": "c1"})),
                   ("GET", "/c1", R(400, json={"error": {"code": 4}}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "instagram")], video=media(db, owner))
    send(db, row)
    assert send(db, row).status == "processing"
    assert sum(c.method == "POST" for c in api.calls) == 1


def test_tiktok_internal_error_while_checking_does_not_upload_again(db, monkeypatch):
    Provider(("POST", "inbox/video/init", R(200, json={"data": {"publish_id": "p"}, "error": {"code": "ok"}})),
             ("POST", "status/fetch", R(500, json={"error": {"code": "internal_error"}}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner))
    send(db, row)
    assert send(db, row).status == "processing"


def test_tiktok_busy_at_the_creator_check_is_retried(db, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")
    Provider(("POST", "creator_info", R(503, text="down"))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner),
               options={"tiktok": {"privacy_level": "SELF_ONLY"}})
    assert send(db, row).status == "queued"


def test_tiktok_unreadable_publish_answer_is_never_sent_again(db, monkeypatch):
    Provider(("POST", "inbox/video/init", R(200, text="<html>"))).install(monkeypatch)
    owner = user(db)
    done = send(db, post(db, owner, [connection(db, owner, "tiktok")], video=media(db, owner)))
    assert done.error_code == "outcome_unknown"


def test_tiktok_counts_utf16_as_tiktok_does(db):
    owner = user(db)
    said = engine.validate([connection(db, owner, "tiktok")], text="\U0001F600" * 1101, link_url=None, image=None,
                           video=media(db, owner), options={})
    assert any("2,200" in line for line in said)


def test_youtube_lost_session_before_the_last_part_starts_over(db, monkeypatch, tmp_path):
    monkeypatch.setattr("services.publishing.youtube.CHUNK", 4)
    Provider(("POST", "upload/youtube", R(200, headers={"location": "https://session/1"})),
             ("PUT", "https://session/1", R(404))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    assert send(db, row).status == "queued"


def test_youtube_lost_session_on_the_last_part_may_have_gone_out(db, monkeypatch, tmp_path):
    Provider(("POST", "upload/youtube", R(200, headers={"location": "https://session/1"})),
             ("PUT", "https://session/1", [httpx.ReadError("gone"), R(404)])).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    assert send(db, row).error_code == "outcome_unknown"


def test_youtube_status_query_sends_an_empty_put(db, monkeypatch, tmp_path):
    api = Provider(("POST", "upload/youtube", R(200, headers={"location": "https://session/1"})),
                   ("PUT", "https://session/1", [R(503), R(308), R(201, json={"id": "y"})])).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    assert send(db, row).status == "published"
    assert (api.calls[2].headers["content-range"], api.calls[2].headers["content-length"]) == ("bytes */10", "0")


def test_youtube_account_without_a_channel_is_told_so(db, monkeypatch, tmp_path):
    Provider(("POST", "upload/youtube", google("youtubeSignupRequired", status=401))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "youtube")], video=media(db, owner, root=tmp_path), options=YT)
    done = send(db, row)
    assert done.error_code == "no_channel" and "channel" in done.message


# ---- connecting an account

def _youtube_channels_refused(refusal):
    def answer(request):
        if "token" in request.url.path:
            return R(200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": oauth_routes.YT_SCOPES})
        return refusal
    return answer


def test_connect_says_our_problem_when_the_api_is_off(web, provider, caplog):
    provider(_youtube_channels_refused(google("accessNotConfigured", "SERVICE_DISABLED")))
    with caplog.at_level(logging.INFO, logger="gootier"):
        r = web.get("/oauth/youtube/callback", params=_signed(web, "youtube"))
    assert said(r) == SETUP_MESSAGE
    logged = "\n".join(x.getMessage() for x in caplog.records if x.name.startswith("gootier"))
    assert "SERVICE_DISABLED" in logged and "BODY-DETAIL" not in logged


def test_connect_says_tick_the_box_when_a_permission_is_missing(web, provider):
    provider(_youtube_channels_refused(google("insufficientPermissions")))
    assert "leave every box ticked" in said(web.get("/oauth/youtube/callback", params=_signed(web, "youtube")))


@pytest.mark.parametrize("platform", ["facebook", "linkedin", "youtube", "tiktok"])
def test_connect_with_bad_client_credentials(web, provider, platform):
    body = {"error": {"code": 101}} if platform == "facebook" else {"error": "invalid_client"}
    provider(lambda request: R(200 if platform == "tiktok" else 401, json=body))
    assert said(web.get(f"/oauth/{platform}/callback", params=_signed(web, platform))) == SETUP_MESSAGE


@pytest.mark.parametrize("error", ["unauthorized_scope_error", "invalid_scope"])
def test_an_app_without_the_product_is_our_problem(web, error):
    assert said(web.get(f"/oauth/linkedin/callback?error={error}")) == SETUP_MESSAGE


def test_google_sign_in_with_bad_credentials_is_our_problem(web, provider, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_CLIENT_ID", "cid")
    web.cookies.clear()
    r = web.get("/oauth/google/start")
    state = dict(httpx.URL(r.headers["location"]).params)["state"]
    provider(lambda request: R(401, json={"error": "invalid_client"}))
    r = web.get("/oauth/google/callback", params={"code": "x", "state": state})
    assert r.status_code == 400 and SETUP_MESSAGE in unquote(r.text).replace("&#39;", "'")


# ---- older clean-up code must know about targets

def test_reclaiming_an_account_cancels_its_waiting_channels(db):
    from services.account_reclaim import reclaim
    owner = user(db)
    owner.is_verified = False
    db.commit()
    later = datetime.utcnow() + timedelta(days=1)
    waiting = post(db, owner, [connection(db, owner, "linkedin")], when=later)
    half = post(db, owner, [connection(db, owner, "facebook"), connection(db, owner, "youtube")], when=later)
    targets(db, half)[0].status = "published"
    half.status = "publishing"
    db.commit()
    assert reclaim(db, owner)
    assert [t.status for t in targets(db, waiting)] == ["cancelled"]
    assert [t.status for t in targets(db, half)] == ["published", "cancelled"]
    assert db.get(SocialPost, waiting.id).status == "cancelled"
    assert db.get(SocialPost, half.id).status == "published"


def test_disconnecting_youtube_forgets_the_video_ids_in_targets_too(db, monkeypatch):
    from services import connections
    monkeypatch.setattr(connections, "_new_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: R(200))))
    monkeypatch.setitem(engine.PLATFORMS, "youtube", Fake(Result("published", external_id="yt1", url="https://youtu.be/yt1", ref="r")))
    owner = user(db)
    conn = connection(db, owner, "youtube")
    row = post(db, owner, [conn], options=YT)
    send(db, row)
    run(connections.disconnect(db, conn))
    gone = targets(db, row)[0]
    assert (gone.status, gone.external_id, gone.url, gone.provider_ref) == ("published", None, None, None)
