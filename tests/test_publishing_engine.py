import json
import os
import threading
from datetime import datetime, timedelta

import httpx
import pytest

from models import PostTarget, SocialConnection, SocialPost
from services.publishing import engine
from services.publishing.types import OutcomeUnknown, Result
from tests.publishing_helpers import connection, due_now, media, post, run, targets, user


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_URL", "https://gootier.biztek.io")
    monkeypatch.setenv("MEDIA_LOCAL_DIR", str(tmp_path))


class Fake:
    label = "LinkedIn"

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def validate(self, **kw):
        return []

    async def start(self, job):
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    poll = start


def use(monkeypatch, fake, platform="linkedin"):
    monkeypatch.setitem(engine.PLATFORMS, platform, fake)
    return fake


def test_only_one_claim_wins(db):
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")])
    target = targets(db, row)[0]
    now = datetime.utcnow()
    assert engine.claim(db, target.id, "queued", now) is True
    assert engine.claim(db, target.id, "queued", now) is False


def test_a_future_post_is_not_sent(db, monkeypatch):
    fake = use(monkeypatch, Fake(Result("published")))
    owner = user(db)
    post(db, owner, [connection(db, owner, "linkedin")], when=datetime.utcnow() + timedelta(hours=1))
    run(engine.process_due(db))
    assert fake.calls == 0


def test_success_is_recorded_per_channel_and_rolled_up(db, monkeypatch):
    use(monkeypatch, Fake(Result("published", external_id="urn:1", url="https://l/1")))
    use(monkeypatch, Fake(Result("failed", code="refused", message="No.")), "facebook")
    owner = user(db)
    li, fb = connection(db, owner, "linkedin"), connection(db, owner, "facebook")
    row = post(db, owner, [li, fb])
    run(engine.process_due(db))
    assert [t.status for t in targets(db, row)] == ["published", "failed"]
    row = db.get(SocialPost, row.id)
    assert row.status == "partial"
    results = json.loads(row.publish_results)
    assert results[str(li.id)]["url"] == "https://l/1"
    assert results[str(fb.id)]["error"] == "No."


def test_an_unanswered_publish_is_never_sent_again(db, monkeypatch):
    fake = use(monkeypatch, Fake(OutcomeUnknown(), Result("published")))
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")])
    run(engine.process_due(db))
    run(engine.process_due(db))
    target = targets(db, row)[0]
    assert (target.status, target.error_code, fake.calls) == ("failed", "outcome_unknown", 1)


def test_a_safe_failure_retries_with_backoff_then_gives_up(db, monkeypatch):
    fake = use(monkeypatch, Fake(*[httpx.ConnectError("down")] * 3))
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")])
    for expected in ("queued", "queued", "failed"):
        due_now(db, targets(db, row)[0])
        run(engine.process_due(db))
        assert targets(db, row)[0].status == expected
    assert fake.calls == 3


def test_a_dead_worker_leaves_an_honest_failure(db):
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")])
    target = targets(db, row)[0]
    target.status, target.claimed_at = "publishing", datetime.utcnow() - timedelta(minutes=16)
    db.commit()
    engine.sweep(db)
    assert targets(db, row)[0].error_code == "outcome_unknown"
    assert db.get(SocialPost, row.id).status == "failed"


def test_an_expired_linkedin_token_asks_for_a_reconnect(db, monkeypatch):
    fake = use(monkeypatch, Fake(Result("published")))
    owner = user(db)
    conn = connection(db, owner, "linkedin", expires_at=datetime.utcnow() - timedelta(days=1))
    row = post(db, owner, [conn])
    run(engine.process_due(db))
    assert fake.calls == 0
    assert targets(db, row)[0].error_code == "reconnect"
    assert db.get(SocialConnection, conn.id).status == "needs_reconnect"


def test_failed_ai_media_stops_the_post(db, monkeypatch):
    from models import MediaJob
    fake = use(monkeypatch, Fake(Result("published")))
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin")])
    job = MediaJob(user_id=owner.id, kind="image", model_key="m", model_endpoint="e", prompt="p", status="failed")
    db.add(job)
    db.flush()
    row.image_job_id = job.id
    db.commit()
    run(engine.process_due(db))
    assert (targets(db, row)[0].error_code, fake.calls) == ("media", 0)


def test_tiktok_waits_for_approval_without_holding_up_the_others(db, monkeypatch):
    monkeypatch.setenv("TIKTOK_POST_MODE", "direct")
    use(monkeypatch, Fake(Result("published")))
    owner = user(db)
    row = post(db, owner, [connection(db, owner, "linkedin"), connection(db, owner, "tiktok")])
    run(engine.process_due(db))
    assert [t.status for t in targets(db, row)] == ["published", "needs_approval"]
    late = targets(db, row)[1]
    late.next_attempt_at = datetime.utcnow() - timedelta(days=8)
    db.commit()
    engine.sweep(db)
    assert targets(db, row)[1].error_code == "approval_expired"
    assert db.get(SocialPost, row.id).status == "partial"


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL")
def test_two_workers_send_once_on_postgres():
    """SQLite serialises writers, so only Postgres can show this race."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database import Base
    pg = create_engine(os.environ["TEST_POSTGRES_URL"])
    Base.metadata.drop_all(pg)
    Base.metadata.create_all(pg)
    Session = sessionmaker(bind=pg)
    with Session() as s:
        owner = user(s)
        conn = connection(s, owner, "linkedin")
        ids = [targets(s, post(s, owner, [conn]))[0].id for _ in range(25)]
    wins, gate, now = [], threading.Barrier(4), datetime.utcnow() + timedelta(seconds=5)

    def worker():
        with Session() as s:
            for target_id in ids:
                gate.wait()
                if engine.claim(s, target_id, "queued", now):
                    wins.append(target_id)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    pg.dispose()
    assert sorted(wins) == sorted(ids)
