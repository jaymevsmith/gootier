"""Posts from the page and from an AI assistant, through to the Posts page and TikTok approval."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from models import MediaFile, PostTarget, RoleConfig, SocialConnection, SocialPost
from routes import post_routes
from services import posts
from tests.web_helpers import APP, browser, person

KEY = {"X-Internal-Key": "k"}
SOON = "2030-01-01T09:00:00Z"
INFO = {"creator_nickname": "Ann on TikTok", "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
        "comment_disabled": False, "duet_disabled": True, "stitch_disabled": False, "max_video_post_duration_sec": 60}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("APP_URL", APP)
    monkeypatch.setenv("GOOTIER_MCP_INTERNAL_KEY", "k")


@pytest.fixture
def ann(db):
    db.add(RoleConfig(role="client", perms_json='{"marketing.social_post": true}'))
    return person(db, role="client", tier="trial", jhome_sub="sub-ann")


@pytest.fixture
def channels(db, ann):
    for platform in ("linkedin", "youtube", "tiktok"):
        db.add(SocialConnection(user_id=ann.id, platform=platform, account_name=f"Ann {platform}", page_id="1", access_token="t", is_active=True))
        db.commit()
    return {c.platform: c.id for c in db.query(SocialConnection)}


@pytest.fixture
def clip(db, ann):
    db.add(MediaFile(user_id=ann.id, public_token="v" * 43, kind="video", mime_type="video/mp4", ext="mp4", storage_key="k",
                     size_bytes=9, duration_seconds=10, width=320, height=240, source="upload", name="clip.mp4"))
    db.commit()
    return f"{APP}/media/{'v' * 43}.mp4"


def body(**kw):
    return {"content": "Hello", "scheduled_at": SOON, **kw}


def mcp(site, path, **kw):
    return site.post(f"/internal/mcp/{path}", headers=KEY,
                     json={"email": "ann@example.com", "jhome_sub": "sub-ann", "email_verified": True, **kw})


def test_a_post_gets_one_target_per_channel(test_engine, db, ann, channels, clip):
    with browser(test_engine, ann) as site:
        r = site.post("/api/social/posts", json=body(
            connection_ids=[channels["linkedin"], channels["youtube"]], video_url=clip,
            options={"youtube": {"title": "Hi", "privacy": "unlisted", "made_for_kids": False}}))
    assert r.status_code == 200, r.text
    assert [(c["platform"], c["status"]) for c in r.json()["channels"]] == [("linkedin", "queued"), ("youtube", "queued")]
    assert {t.next_attempt_at for t in db.query(PostTarget)} == {datetime(2030, 1, 1, 9)}


def test_problems_are_explained_and_nothing_is_saved(test_engine, db, ann, channels):
    with browser(test_engine, ann) as site:
        r = site.post("/api/social/posts", json=body(connection_ids=[channels["youtube"]]))
    assert r.status_code == 400 and "YouTube needs a video." in r.json()["detail"] and "YouTube needs a title." in r.json()["detail"]
    assert (db.query(SocialPost).count(), db.query(PostTarget).count()) == (0, 0)


def test_someone_elses_channel_or_post_is_out_of_reach(test_engine, db, ann, channels):
    bob = person(db, "bob", role="client", tier="trial")
    with browser(test_engine, ann) as site:
        made = site.post("/api/social/posts", json=body(connection_ids=[channels["linkedin"]])).json()
    with browser(test_engine, bob) as site:
        assert site.post("/api/social/posts", json=body(connection_ids=[channels["linkedin"]])).status_code == 400
        assert site.get(f"/api/social/posts/{made['id']}").status_code == 404
        assert site.post(f"/api/social/posts/{made['id']}/targets/{made['channels'][0]['target_id']}/retry").status_code == 404
        assert "Hello" not in site.get("/scheduled").text


def test_cancel_and_reschedule_move_the_targets(test_engine, db, ann, channels):
    with browser(test_engine, ann) as site:
        made = site.post("/api/social/posts", json=body(connection_ids=[channels["linkedin"]])).json()
        assert site.patch(f"/api/social/posts/{made['id']}/reschedule", json={"scheduled_at": "2030-02-01T09:00:00Z"}).status_code == 200
        db.expire_all()
        assert db.query(PostTarget).one().next_attempt_at == datetime(2030, 2, 1, 9)
        assert site.delete(f"/api/social/posts/{made['id']}/cancel").status_code == 200
        assert site.delete(f"/api/social/posts/{made['id']}/cancel").status_code == 400
    db.expire_all()
    assert (db.query(PostTarget).one().status, db.query(SocialPost).one().status) == ("cancelled", "cancelled")


@pytest.mark.parametrize("code,status", [("refused", 200), ("outcome_unknown", 409), ("timeout", 409)])
def test_only_a_sure_failure_can_be_sent_again(test_engine, db, ann, channels, monkeypatch, code, status):
    async def quiet(post_id):
        return None
    monkeypatch.setattr(posts, "send_now", quiet)
    with browser(test_engine, ann) as site:
        made = site.post("/api/social/posts", json=body(connection_ids=[channels["linkedin"]])).json()
        db.query(PostTarget).update({"status": "failed", "error_code": code, "message": "Why it failed."})
        db.commit()
        page = site.get("/scheduled?tab=failed").text
        assert "Why it failed." in page and ("Try again" in page) == (status == 200)
        assert site.post(f"/api/social/posts/{made['id']}/targets/{made['channels'][0]['target_id']}/retry").status_code == status


def test_the_tabs_count_what_they_list(test_engine, db, ann, channels):
    with browser(test_engine, ann) as site:
        for _ in range(2):
            site.post("/api/social/posts", json=body(connection_ids=[channels["linkedin"]]))
        page = site.get("/scheduled").text
    assert "Upcoming <span>2</span>" in page and page.count('class="card-x post-row"') == 2


# ---- TikTok approval

@pytest.fixture
def waiting(test_engine, db, ann, channels, clip, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")

    async def info(token):
        return INFO, None

    async def token(db, conn_id):
        return "t"
    monkeypatch.setattr(post_routes.tiktok, "creator_info", info)
    monkeypatch.setattr(post_routes, "fresh_token", token)
    with browser(test_engine, ann) as site:
        made = site.post("/api/social/posts", json=body(connection_ids=[channels["tiktok"]], video_url=clip)).json()
        assert made["channels"][0]["status"] == "needs_approval"
        yield site, made["channels"][0]["approve_url"].removeprefix(APP)


def send(site, path, **form):
    site.get(path)
    from services.csrf import CSRF_COOKIE
    return site.post(path, data={"csrf_token": site.cookies[CSRF_COOKIE], "title": "Hello", **form})


def test_the_approval_page_has_what_tiktok_requires(waiting):
    site, path = waiting
    page = site.get(path).text
    for words in ("Ann on TikTok", "Music Usage Confirmation", "Branded Content Policy", 'value="" selected disabled',
                  "Everyone", "Only you", 'name="allow_duet" value="1"  disabled'):
        assert words in page, words
    assert "checked>" not in page and "Followers" not in page         # nothing chosen for them; only the levels TikTok offers


def test_approving_stores_the_choices_and_queues_the_post(waiting, db):
    site, path = waiting
    assert send(site, path).status_code == 422                         # no audience chosen
    assert send(site, path, privacy_level="SELF_ONLY", disclose="1", branded_content="1").status_code == 422
    r = send(site, path, privacy_level="PUBLIC_TO_EVERYONE", allow_comment="1", allow_duet="1")
    assert r.status_code == 303
    db.expire_all()
    target = db.query(PostTarget).one()
    choices = json.loads(target.options_json)
    assert (target.status, choices["allow_comment"], choices["allow_duet"], choices["allow_stitch"]) == ("queued", True, False, False)
    assert target.next_attempt_at == datetime(2030, 1, 1, 9)
    assert site.get(path).headers["location"] == "/scheduled"           # a second visit has nothing to approve


# ---- AI assistants

def test_an_assistant_cannot_make_tiktoks_choices(test_engine, db, ann, channels, clip, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")
    with browser(test_engine) as site:
        r = mcp(site, "schedule-post", content="Hi", connection_ids=[channels["tiktok"]], video_url=clip, scheduled_at=SOON,
                options={"tiktok": {"privacy_level": "PUBLIC_TO_EVERYONE", "title": "Hi"}}).json()
    assert r["channels"][0]["status"] == "needs_approval" and "/tiktok/" in r["channels"][0]["approve_url"]


def test_the_assistant_routes(test_engine, db, ann, channels, clip):
    person(db, "bob", role="client", tier="trial", jhome_sub="sub-bob")
    with browser(test_engine) as site:
        assert mcp(site, "connect-link", platform="tiktok").json() == {"url": f"{APP}/connections?connect=tiktok"}
        assert mcp(site, "connect-link", platform="myspace").status_code == 422
        assert mcp(site, "upload-link").json()["url"].startswith(f"{APP}/u/")
        assert mcp(site, "media").json()["files"][0]["url"] == clip
        made = mcp(site, "schedule-post", content="Hi", connection_ids=[channels["linkedin"]], scheduled_at=SOON).json()
        assert mcp(site, "post", post_id=made["id"]).json()["channels"][0]["label"] == "Scheduled"
        assert [p["id"] for p in mcp(site, "posts").json()["posts"]] == [made["id"]]
        other = {"email": "bob@example.com", "jhome_sub": "sub-bob"}
        assert mcp(site, "post", post_id=made["id"], **other).json()["detail"]["error"] == "post_not_found"
        assert mcp(site, "cancel-post", post_id=made["id"], **other).status_code == 404
        assert mcp(site, "cancel-post", post_id=made["id"]).json()["status"] == "cancelled"
        assert mcp(site, "cancel-post", post_id=made["id"]).json()["detail"]["error"] == "already_sent"
        assert site.post("/internal/mcp/posts", json={}).status_code in (401, 403)


def test_connections_say_when_they_need_reconnecting(test_engine, db, ann, channels):
    db.query(SocialConnection).filter_by(platform="linkedin").update({"status": "needs_reconnect"})
    db.commit()
    with browser(test_engine) as site:
        rows = {c["platform"]: c for c in mcp(site, "social-connections").json()["connections"]}
    assert rows["linkedin"]["reconnect_url"] == f"{APP}/connections?connect=linkedin" and rows["youtube"]["reconnect_url"] is None


# ---- the rest

def test_posts_from_before_this_change_are_adopted_once(db, ann, channels):
    db.add(SocialPost(user_id=ann.id, content="old", connection_ids=str(channels["linkedin"]), status="pending",
                      scheduled_at=datetime(2030, 1, 1)))
    db.commit()
    assert (posts.adopt_old_posts(db), posts.adopt_old_posts(db)) == (1, 0)
    assert db.query(PostTarget).one().next_attempt_at == datetime(2030, 1, 1)


def test_only_open_platforms_can_be_connected(test_engine, db, ann, monkeypatch):
    for key in ("LINKEDIN_CLIENT_ID", "TIKTOK_CLIENT_KEY"):
        monkeypatch.setenv(key, "x")
    admin = person(db, "root", role="admin")
    with browser(test_engine, ann) as site:
        page = site.get("/connections?connect=linkedin").text
        assert "Connect LinkedIn" in page and "/oauth/tiktok/start" not in page and "Coming soon." in page
        assert site.get("/oauth/tiktok/start").headers["location"].startswith("/connections")
    with browser(test_engine, admin) as site:
        assert site.get("/oauth/tiktok/start").headers["location"].startswith("https://www.tiktok.com/")


def test_deleting_an_account_with_posts(db, ann, channels):
    from services.account_deletion import delete_account
    asyncio.run(posts.create_post(db, ann, text="x", connection_ids=[channels["linkedin"]], scheduled_at=datetime.utcnow() + timedelta(days=1)))
    delete_account(db, ann)
    assert (db.query(SocialPost).count(), db.query(PostTarget).count()) == (0, 0)
