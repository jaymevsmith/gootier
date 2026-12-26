"""Waiting media, cancelling mid-send, inline email blasts, TikTok approval of AI media."""
from datetime import datetime, timedelta

import pytest

from models import EmailBlast, MediaJob, PostTarget, SocialPost, User
from services import email_utils, posts, token_wallet
from services.publishing import engine, tiktok
from services.publishing.types import Result
from tests.publishing_helpers import APP, connection, due_now, media, post, run, targets, user
from tests.test_cutover import postgres, two_at_once  # noqa: F401
from tests.test_publishing_engine import Fake
from tests.web_helpers import browser

PAST = datetime(2020, 1, 1)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_URL", APP)
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(engine, "hold_until", None)


def job(db, owner, status, **kw):
    row = MediaJob(user_id=owner.id, kind="video", model_key="x", model_endpoint="e", prompt="p", status=status, **kw)
    db.add(row)
    db.commit()
    return row


def with_job(db, owner, conns, made, **kw):
    row = post(db, owner, conns, **kw)
    row.video_job_id = made.id
    db.commit()
    return row


# ----------------------------- waiting media ------------------------------- #

def test_posts_waiting_on_media_do_not_block_everyone_else(db, monkeypatch):
    fake = Fake(Result("published"))
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", fake)
    ann, bob = user(db), user(db, "bob")
    a, b = connection(db, ann, "linkedin"), connection(db, bob, "linkedin")
    made = job(db, ann, "running")
    for _ in range(20):
        with_job(db, ann, [a], made, when=PAST)
    mine = post(db, bob, [b], when=PAST + timedelta(days=1))
    run(engine.process_due(db))
    run(engine.process_due(db))
    assert targets(db, mine)[0].status == "published"


def test_media_that_never_arrives_fails_with_a_plain_message(db):
    ann = user(db)
    a = connection(db, ann, "linkedin")
    stuck = job(db, ann, "running", created_at=datetime.utcnow() - engine.MEDIA_LIMIT - timedelta(minutes=1))
    row = with_job(db, ann, [a], stuck, when=PAST)
    run(engine.process_due(db))
    target = targets(db, row)[0]
    assert (target.status, target.error_code) == ("failed", "media")
    assert "not ready in time" in target.message
    assert db.get(SocialPost, row.id).status == "failed"


# --------------------------- cancel while sending -------------------------- #

class CancelsMidSend(Fake):
    """The customer presses Cancel while the platform is still answering."""

    def __init__(self, db, row, *answers):
        super().__init__(*answers)
        self.db, self.row, self.stopped = db, row, None

    def _cancel(self):
        if self.stopped is None:
            self.stopped = posts.cancel(self.db, self.db.get(SocialPost, self.row.id))

    async def start(self, job):
        self._cancel()
        return await super().start(job)


def two_channels(db):
    ann = user(db)
    a, b = connection(db, ann, "linkedin"), connection(db, ann, "facebook")
    return post(db, ann, [a, b])


def test_a_cancel_is_honoured_when_the_send_in_flight_asks_to_retry(db, monkeypatch):
    row = two_channels(db)
    fake = CancelsMidSend(db, row, Result("retry", code="busy", message="busy"), Result("published"))
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", fake)
    run(engine.run_target(db, targets(db, row)[0].id, "queued"))
    assert fake.stopped == 1
    assert [t.status for t in targets(db, row)] == ["cancelled", "cancelled"]
    assert db.get(SocialPost, row.id).status == "cancelled"


def test_a_cancel_never_hides_a_post_that_did_go_out(db, monkeypatch):
    row = two_channels(db)
    fake = CancelsMidSend(db, row, Result("published", external_id="1"))
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", fake)
    run(engine.run_target(db, targets(db, row)[0].id, "queued"))
    assert [t.status for t in targets(db, row)] == ["published", "cancelled"]
    assert db.get(SocialPost, row.id).status == "published"


@pytest.mark.parametrize("platform", ["instagram", "linkedin"])
def test_a_cancel_stops_a_channel_that_would_publish_at_its_next_check(db, monkeypatch, platform):
    ann = user(db)
    a, b = connection(db, ann, platform), connection(db, ann, "facebook")
    row = post(db, ann, [a, b], image=media(db, ann, "image"))
    fake = Fake(Result("published"))
    fake.poll_publishes = engine.PLATFORMS[platform].poll_publishes
    monkeypatch.setitem(engine.PLATFORMS, platform, fake)
    first = targets(db, row)[0]
    first.status, first.provider_ref = "processing", "ref1"
    db.commit()
    assert posts.cancel(db, db.get(SocialPost, row.id)) == 1
    due_now(db, targets(db, row)[0])
    run(engine.process_due(db))
    assert fake.calls == 0              # for this stand-in a check and a send are one call
    assert [t.status for t in targets(db, row)] == ["cancelled", "cancelled"]
    assert db.get(SocialPost, row.id).status == "cancelled"


def test_tiktok_is_still_watched_after_a_cancel_because_it_has_the_file(db):
    assert tiktok.TikTok.poll_publishes is False


def test_a_cancel_that_stops_nothing_changes_nothing(db, monkeypatch):
    ann = user(db)
    a = connection(db, ann, "linkedin")
    row = post(db, ann, [a])
    fake = CancelsMidSend(db, row, Result("retry", code="busy", message="busy"))
    monkeypatch.setitem(engine.PLATFORMS, "linkedin", fake)
    run(engine.run_target(db, targets(db, row)[0].id, "queued"))
    assert fake.stopped == 0                                  # the customer was told it was not cancelled
    assert targets(db, row)[0].status == "queued"


# ------------------------------- email blasts ------------------------------ #

@pytest.fixture
def mailing(monkeypatch):
    monkeypatch.setattr(token_wallet, "require_tokens", lambda *a, **k: None)
    monkeypatch.setattr("services.blast_billing.debit_sent", lambda *a, **k: None)
    monkeypatch.setattr(User, "perm", lambda self, key: True)
    monkeypatch.setenv("GOOTIER_MCP_INTERNAL_KEY", "test-mcp-key")


@pytest.mark.parametrize("door", ["page", "assistant"])
def test_an_email_being_sent_now_cannot_be_rescheduled_or_cancelled(db, test_engine, monkeypatch, mailing, door):
    ann = user(db)
    ann.jhome_sub = "sub-ann"
    db.commit()
    seen = []
    with browser(test_engine, ann) as client:
        def sending(subject, body, recipients):
            blast = db.query(EmailBlast).one()
            seen.append((blast.status, blast.claimed_at is not None))
            db.rollback()
            when = (datetime.utcnow() + timedelta(hours=1)).isoformat()
            seen.append(client.patch(f"/api/email-blasts/{blast.id}/reschedule", json={"scheduled_at": when}).status_code)
            seen.append(client.delete(f"/api/email-blasts/{blast.id}/cancel").status_code)
            return len(recipients), 0

        monkeypatch.setattr(email_utils, "send_blast_email", sending)
        monkeypatch.setattr("routes.internal_routes.send_blast_email", sending)
        body = {"subject": "S", "body_html": "b", "recipients": ["a@example.com"]}
        if door == "page":
            answer = client.post("/api/email-blasts", json=body)
        else:
            answer = client.post("/internal/mcp/schedule-email-blast", headers={"X-Internal-Key": "test-mcp-key"},
                                 json={**body, "jhome_sub": "sub-ann", "email": ann.email, "email_verified": True})
    assert answer.json()["status"] == "sent"
    assert seen == [("sending", True), 400, 400]


def blast(db, owner, status="pending", when=None, subject="Untimed news"):
    row = EmailBlast(user_id=owner.id, subject=subject, body_html="b", recipient_list="a@example.com",
                     recipient_count=1, status=status, scheduled_at=when, ai_generated=True)
    db.add(row)
    db.commit()
    return row


def test_an_email_with_no_send_time_is_not_shown_as_upcoming(db, test_engine):
    ann = user(db)
    blast(db, ann)
    with browser(test_engine, ann) as client:
        upcoming = client.get("/scheduled").text
        needs_you = client.get("/scheduled?tab=needs-you").text
        history = client.get("/blasts").text
    assert "Untimed news" not in upcoming
    assert "Untimed news" in needs_you and "no send time" in needs_you
    assert "No send time" in history


def test_the_dashboard_counts_posts_going_out_and_only_emails_that_will_send(db, test_engine):
    ann = user(db)
    a = connection(db, ann, "linkedin")
    row = post(db, ann, [a])
    row.status = "publishing"
    db.commit()
    blast(db, ann)
    with browser(test_engine, ann) as client:
        page = client.get("/dashboard").text
    assert "1 social post" in page
    assert "0 email blasts" in page


# ----------------------- TikTok approval of AI media ----------------------- #

@pytest.fixture
def waiting_tiktok(db, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")
    ann = user(db)
    a = connection(db, ann, "tiktok")

    async def token(session, connection_id):
        return "tok"

    async def info(value):
        return {"privacy_level_options": ["SELF_ONLY"], "creator_nickname": "Ann",
                "max_video_post_duration_sec": 600}, "ok"

    monkeypatch.setattr("routes.post_routes.fresh_token", token)
    monkeypatch.setattr(tiktok, "creator_info", info)
    video = media(db, ann, "video")

    def make(status, **kw):
        row = SocialPost(user_id=ann.id, content="x", connection_ids=str(a.id), status="pending")
        row.video_job_id = job(db, ann, status, result_url=f"{APP}/media/{video.public_token}.mp4" if status == "done" else None, **kw).id
        db.add(row)
        db.flush()
        engine.create_targets(db, row, [a], {})
        db.commit()
        return row, targets(db, row)[0]

    return ann, make


def test_tiktok_approval_sees_the_finished_ai_video(db, test_engine, waiting_tiktok):
    ann, make = waiting_tiktok
    row, target = make("done")
    assert target.status == "needs_approval"
    with browser(test_engine, ann) as client:
        page = client.get(f"/posts/{row.id}/tiktok/{target.id}")
    assert page.status_code == 200
    assert "tokvideo.mp4" in page.text
    db.expire_all()
    assert db.get(SocialPost, row.id).video_url.endswith("tokvideo.mp4")


@pytest.mark.parametrize("status,says", [("running", "still being made"), ("failed", "could not be made")])
def test_tiktok_approval_says_why_there_is_no_video_yet(db, test_engine, waiting_tiktok, status, says):
    ann, make = waiting_tiktok
    row, target = make(status)
    with browser(test_engine, ann) as client:
        answer = client.get(f"/posts/{row.id}/tiktok/{target.id}")
    assert answer.status_code == 303
    assert says in answer.headers["set-cookie"].replace("%20", " ")


def test_cancel_and_a_retry_result_landing_together_on_postgres(postgres, monkeypatch):
    with postgres() as db:
        ann = user(db)
        conns = [connection(db, ann, "linkedin"), connection(db, ann, "facebook")]
        for _ in range(40):
            row = post(db, ann, conns)
            first = targets(db, row)[0]
            assert engine.claim(db, first.id, "queued", datetime.utcnow())

            def record(target_id=first.id):
                with postgres() as other:
                    target = other.get(PostTarget, target_id)
                    engine._record(other, target, Result("retry", code="busy", message="busy"), datetime.utcnow())
                    other.commit()
                    engine.rollup(other, other.get(SocialPost, target.post_id))

            def stop(post_id=row.id):
                with postgres() as other:
                    assert posts.cancel(other, other.get(SocialPost, post_id)) >= 1

            two_at_once(record, stop)
            assert [t.status for t in targets(db, row)] == ["cancelled", "cancelled"]
            db.rollback()
