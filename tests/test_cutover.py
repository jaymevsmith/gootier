"""Sending once: across two workers, a deploy that overlaps the previous version, and a rollback."""
import asyncio
import json
import os
import threading
from datetime import datetime, timedelta

import httpx
import pytest

from models import EmailBlast, PostTarget, SocialConnection, SocialPost
from services import posts, scheduler
from services.publishing import engine
from services.publishing.types import Result
from tests import publishing_helpers as publishing
from tests.publishing_helpers import Provider, connection, post, run, targets, user
from tests.test_publishing_engine import Fake
from tests.web_helpers import APP, browser, person

PAST = datetime(2020, 1, 1)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_URL", APP)
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(engine, "hold_until", None)


@pytest.fixture
def linkedin(monkeypatch):
    fake = Fake(*[Result("published", external_id="urn:li:share:1")] * 5)
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", fake)
    return fake


@pytest.fixture
def mail(monkeypatch):
    sent, debits = [], []
    monkeypatch.setattr(scheduler, "send_blast_email", lambda s, b, r: (sent.append(s), (len(r), 0))[1])
    monkeypatch.setattr(scheduler, "debit_sent", lambda db, owner, **kw: debits.append(kw))
    return sent, debits


def old_would_send(db):
    """The one question the previous version's scheduler asks."""
    db.expire_all()
    return db.query(SocialPost).filter(SocialPost.status == "pending", SocialPost.scheduled_at <= datetime.utcnow()).all()


def old_post(db, owner, conns, **kw):
    """A post as the previous version saved it: no targets."""
    row = SocialPost(**{"user_id": owner.id, "content": "Hello", "status": "pending", "scheduled_at": PAST,
                        "connection_ids": ",".join(str(c.id) for c in conns), **kw})
    db.add(row)
    db.commit()
    return row


def blast(db, owner, **kw):
    row = EmailBlast(**{"user_id": owner.id, "subject": "S", "body_html": "b", "recipient_list": "a@x.co\nb@x.co",
                        "recipient_count": 2, "scheduled_at": PAST, "status": "pending", **kw})
    db.add(row)
    db.commit()
    return row


def two_at_once(*jobs):
    gate, errors = threading.Barrier(len(jobs)), []

    def go(job):
        gate.wait()
        try:
            job()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=go, args=(j,)) for j in jobs]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert errors == []


# ---- two workers

def test_two_schedulers_send_one_due_post_once(db, linkedin):
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")], when=PAST)
    two_at_once(lambda: asyncio.run(scheduler._process_due_posts()), lambda: asyncio.run(scheduler._process_due_posts()))
    db.expire_all()
    assert (linkedin.calls, db.get(SocialPost, row.id).status) == (1, "published")


def test_two_schedulers_send_and_charge_a_blast_once(db, mail):
    owner = user(db)
    row = blast(db, owner)
    two_at_once(scheduler._process_due_blasts, scheduler._process_due_blasts)
    db.expire_all()
    assert (len(mail[0]), len(mail[1]), db.get(EmailBlast, row.id).status) == (1, 1, "sent")


@pytest.fixture
def postgres():
    if not os.getenv("TEST_POSTGRES_URL"):
        pytest.skip("needs TEST_POSTGRES_URL")
    from sqlalchemy import create_engine

    import database
    from database import Base
    pg = create_engine(os.environ["TEST_POSTGRES_URL"], pool_size=10)
    Base.metadata.drop_all(pg)
    Base.metadata.create_all(pg)
    before = database.SessionLocal.kw["bind"]
    database.SessionLocal.configure(bind=pg)
    try:
        yield database.SessionLocal
    finally:
        database.SessionLocal.configure(bind=before)
        pg.dispose()


def test_four_schedulers_send_each_post_and_blast_once_on_postgres(postgres, monkeypatch, mail):
    sent = []

    class Slow(Fake):
        async def start(self, job):
            sent.append(job.text)
            await asyncio.sleep(0.01)
            return Result("published", external_id="x")

    monkeypatch.setitem(engine.PLATFORMS, "linkedin", Slow())
    monkeypatch.setattr(scheduler, "send_blast_email", lambda s, b, r: (mail[0].append(s), (len(r), 0))[1])
    with postgres() as db:
        owner = user(db)
        conn = connection(db, owner, "linkedin")
        for i in range(8):
            post(db, owner, [conn], when=PAST, text=f"new {i}")
            old_post(db, owner, [conn], content=f"old {i}")
            blast(db, owner, subject=f"blast {i}")

    def worker():
        asyncio.run(scheduler._process_due_posts())
        scheduler._process_due_blasts()

    two_at_once(worker, worker, worker, worker)
    assert sorted(sent) == sorted([f"new {i}" for i in range(8)] + [f"old {i}" for i in range(8)])
    assert sorted(mail[0]) == sorted(f"blast {i}" for i in range(8))
    assert len(mail[1]) == 8
    with postgres() as db:
        assert {p.status for p in db.query(SocialPost)} == {"published"}
        assert db.query(PostTarget).count() == 16


# ---- blasts that are under way

def test_a_blast_whose_worker_died_is_closed_not_resent(db, mail):
    owner = user(db)
    row = blast(db, owner, status="sending", claimed_at=datetime.utcnow() - timedelta(hours=7))
    fresh = blast(db, owner, status="sending", claimed_at=datetime.utcnow())
    scheduler._process_due_blasts()
    db.expire_all()
    assert (mail[0], db.get(EmailBlast, row.id).status, db.get(EmailBlast, fresh.id).status) == ([], "interrupted", "sending")


def test_a_blast_being_sent_cannot_be_cancelled_or_moved(test_engine, db):
    ann = person(db)
    row = blast(db, ann, status="sending", claimed_at=datetime.utcnow())
    with browser(test_engine, ann) as site:
        assert site.delete(f"/api/email-blasts/{row.id}/cancel").status_code == 400
        assert site.patch(f"/api/email-blasts/{row.id}/reschedule",
                          json={"scheduled_at": "2030-01-01T00:00:00Z"}).status_code == 400
        assert "Sending now." in site.get("/scheduled").text


# ---- the deploy, and the previous version running beside this one

def test_nothing_with_a_set_time_goes_while_the_previous_version_may_still_run(db, linkedin, mail, monkeypatch):
    owner = user(db)
    conn = connection(db, owner, "linkedin")
    post(db, owner, [conn], when=PAST)
    blast(db, owner)
    now_row = post(db, owner, [conn])                       # "post now": the previous version never sends these
    monkeypatch.setattr(engine, "hold_until", datetime.utcnow() + timedelta(minutes=3))
    run(engine.process_due(db))
    scheduler._process_due_blasts()
    assert (linkedin.calls, mail[0], targets(db, now_row)[0].status) == (1, [], "published")
    monkeypatch.setattr(engine, "hold_until", datetime.utcnow() - timedelta(seconds=1))
    run(engine.process_due(db))
    scheduler._process_due_blasts()
    assert (linkedin.calls, len(mail[0])) == (2, 1)


def test_the_scheduler_holds_when_it_starts(monkeypatch):
    async def stop(_):
        raise asyncio.CancelledError

    async def nothing():
        return None
    monkeypatch.setattr(scheduler, "_process_due_posts", nothing)
    for name in ("_process_due_blasts", "_connection_expiry_pass", "_file_deletion_pass"):
        monkeypatch.setattr(scheduler, name, lambda: None)
    monkeypatch.setattr(scheduler.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scheduler.scheduler_loop())
    assert engine.holding(datetime.utcnow() + timedelta(minutes=2))


@pytest.mark.parametrize("success,status", [(True, "published"), (False, "failed")])
def test_what_the_previous_version_sent_is_recorded_not_sent_again(db, linkedin, success, status):
    owner = user(db)
    conn = connection(db, owner, "linkedin")
    row = post(db, owner, [conn], when=PAST)
    row.status = "published" if success else "failed"       # as its scheduler leaves it
    row.publish_results = json.dumps({str(conn.id): {"success": success, "platform": "linkedin",
                                                     "post_id": "urn:li:share:9", "error": '{"secret": 1}'}})
    db.commit()
    run(engine.process_due(db))
    target = targets(db, row)[0]
    assert (linkedin.calls, target.status) == (0, status)
    assert "secret" not in (target.message or "")


def test_a_cancel_or_new_time_made_by_the_previous_version_is_honoured(db, linkedin):
    owner = user(db)
    conn = connection(db, owner, "linkedin")
    gone, moved = post(db, owner, [conn], when=PAST), post(db, owner, [conn], when=PAST)
    later = datetime.utcnow() + timedelta(days=1)
    gone.status, moved.scheduled_at = "cancelled", later
    db.commit()
    run(engine.process_due(db))
    assert (linkedin.calls, targets(db, gone)[0].status) == (0, "cancelled")
    assert (targets(db, moved)[0].status, targets(db, moved)[0].next_attempt_at) == ("queued", later)


def test_a_post_once_claimed_is_out_of_the_previous_versions_reach(db, monkeypatch):
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin"), connection(db, owner, "facebook")], when=PAST)
    assert old_would_send(db), "until it is claimed, a rollback still sends it"
    assert engine.claim(db, targets(db, row)[0].id, "queued", datetime.utcnow())
    assert old_would_send(db) == []


def test_a_retry_is_not_mistaken_for_the_previous_versions_work(db, linkedin):
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin"), connection(db, owner, "facebook")], when=PAST)
    first, second = targets(db, row)
    first.status, first.error_code, second.status = "failed", "refused", "published"
    db.commit()
    engine.rollup(db, row)
    assert posts.retry(db, db.get(SocialPost, row.id), targets(db, row)[0])
    run(engine.process_due(db))
    assert (linkedin.calls, [t.status for t in targets(db, row)]) == (1, ["published", "published"])


# ---- posts saved by the previous version

def test_a_request_still_sending_is_not_adopted(db, linkedin):
    owner = user(db)
    conn = connection(db, owner, "linkedin")
    old_post(db, owner, [conn], scheduled_at=None)          # "post now", inside the old request
    assert posts.adopt_old_posts(db) == 0


def test_a_post_left_without_a_time_is_shown_and_never_sent_by_itself(db, linkedin):
    owner = user(db)
    conn = connection(db, owner, "linkedin")
    hour_ago = datetime.utcnow() - timedelta(hours=1)
    lost = old_post(db, owner, [conn], scheduled_at=None, created_at=hour_ago)
    drafted = old_post(db, owner, [conn], scheduled_at=None, created_at=hour_ago, ai_generated=True)
    assert posts.adopt_old_posts(db) == 2
    run(engine.process_due(db))
    assert linkedin.calls == 0
    assert [(t.status, t.error_code) for t in targets(db, lost) + targets(db, drafted)] == [
        ("failed", "outcome_unknown"), ("failed", "not_sent")]
    assert db.get(SocialPost, lost.id).status == "failed"


def test_an_old_youtube_post_goes_out_as_it_would_have(db):
    owner = user(db)
    conn = connection(db, owner, "youtube")
    row = old_post(db, owner, [conn], content="<New> video " + "x" * 200)
    posts.adopt_old_posts(db)
    sent = json.loads(targets(db, row)[0].options_json)
    assert (sent["privacy"], sent["made_for_kids"], len(sent["title"]), "<" in sent["title"]) == ("public", False, 100, False)


def test_posts_sent_before_this_change_still_show_what_happened(test_engine, db):
    ann = person(db)
    li, fb = connection(db, ann, "linkedin"), connection(db, ann, "facebook")
    old_post(db, ann, [li, fb], content="Went partly", status="partial", publish_results=json.dumps({
        str(li.id): {"success": False, "platform": "linkedin", "error": '{"code":"DUPLICATE_POST"}'},
        str(fb.id): {"success": False, "platform": "facebook", "error": '{"fbtrace_id":"zz"}'}}))
    old_post(db, ann, [li], content="Nowhere to go", status="failed",
             publish_results=json.dumps({"error": "No active connections"}))
    with browser(test_engine, ann) as site:
        page = site.get("/scheduled?tab=failed").text
    assert "Failed <span>2</span>" in page and "already on LinkedIn" in page
    assert "did not take this" in page and "fbtrace" not in page and "DUPLICATE" not in page
    assert "Every channel chosen for this post was disconnected" in page


def test_an_old_post_can_be_cancelled_before_it_is_adopted(db):
    owner = user(db)
    row = old_post(db, owner, [connection(db, owner, "linkedin")], scheduled_at=datetime(2030, 1, 1))
    assert posts.cancel(db, row) == 1
    assert db.get(SocialPost, row.id).status == "cancelled"


# ---- LinkedIn refusing a second copy

def test_linkedin_saying_duplicate_means_it_is_there(db, monkeypatch):
    Provider(("POST", "ugcPosts", httpx.Response(422, json={
        "errorDetails": {"inputErrors": [{"code": "DUPLICATE_POST"}]},
        "message": "Content is a duplicate of urn:li:share:7542525141369454592"}))).install(monkeypatch)
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")], when=PAST)
    run(engine.process_due(db))
    line = posts.describe(db, db.get(SocialPost, row.id))["channels"][0]
    assert line["status"] == "published" and line["url"].endswith("urn:li:share:7542525141369454592")
    assert "already has this exact post" in line["message"]


# ---- choices and limits

def test_the_page_cannot_make_tiktoks_choices_either(test_engine, db, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")
    ann = person(db, role="admin")
    conn = connection(db, ann, "tiktok")
    publishing.media(db, ann)
    with browser(test_engine, ann) as site:
        made = site.post("/api/social/posts", json={
            "content": "Hi", "connection_ids": [conn.id], "video_url": f"{APP}/media/tokvideo.mp4",
            "options": {"tiktok": {"privacy_level": "PUBLIC_TO_EVERYONE"}, "youtube": {"title": 5}},
            "scheduled_at": "2030-01-01T00:00:00Z"}).json()
    assert made["channels"][0]["status"] == "needs_approval"


def test_a_closed_platform_still_lets_the_connected_sign_in_again(test_engine, db, monkeypatch):
    for key in ("YOUTUBE_CLIENT_ID", "TIKTOK_CLIENT_KEY", "META_APP_ID"):
        monkeypatch.setenv(key, "x")
    monkeypatch.setenv("OPEN_PLATFORMS", "linkedin")
    ann = person(db, role="client")
    connection(db, ann, "youtube")
    connection(db, ann, "instagram")
    with browser(test_engine, ann) as site:
        for platform in ("youtube", "facebook"):            # Instagram signs in through Facebook
            assert site.get(f"/oauth/{platform}/start").headers["location"].startswith("https://"), platform
        assert site.get("/oauth/tiktok/start").headers["location"].startswith("/connections")
        assert "/oauth/youtube/start" in site.get("/connections").text
