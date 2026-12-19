"""Email blast metering: one unit per recipient actually sent."""
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from auth import get_current_user
from database import get_db
from models import EmailBlast, User
from routes import api_routes
from services import blast_billing, token_wallet


def _user(db) -> User:
    u = User(username="b1", email="b1@test.com", hashed_password="x", role="admin")
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_estimate_scales_with_recipients():
    assert blast_billing.estimate_tokens_for(1000) == blast_billing.estimate_tokens_for(1) * 1000


def test_cap_default_and_override(db, monkeypatch):
    assert blast_billing.max_recipients(db) == 25_000
    monkeypatch.setattr("services.blast_billing.get_env",
                        lambda k, d="", db=None: "100" if k == "MAX_BLAST_RECIPIENTS" else d)
    assert blast_billing.max_recipients(db) == 100


def test_check_cap_raises_plain_safety_message(db):
    with pytest.raises(HTTPException) as exc:
        blast_billing.check_cap(db, 25_001)
    assert exc.value.status_code == 400
    assert exc.value.detail == {"error": "too_many_recipients",
                                "message": "A single blast can go to at most 25K recipients."}


def test_debit_sent_uses_sent_count_and_summary(db, monkeypatch):
    calls = []
    monkeypatch.setattr("services.blast_billing.debit_after_success",
                        lambda *a, **k: calls.append((a, k)))
    blast_billing.debit_sent(db, _user(db), blast_id=7, sent=240)
    (args, kw), = calls
    assert args[2] == "gootier-email-recipient" and args[3] == "gootier-blast-7"
    assert kw["units"] == 240 and kw["summary"] == "Email blast, 240 recipients"


def test_debit_sent_skips_zero(db, monkeypatch):
    calls = []
    monkeypatch.setattr("services.blast_billing.debit_after_success",
                        lambda *a, **k: calls.append(1))
    blast_billing.debit_sent(db, _user(db), blast_id=7, sent=0)
    assert calls == []


# ---------------------------- routes + scheduler ---------------------------- #

class FakeJTS:
    def __init__(self, balance):
        self.balance = balance
        self.debit_calls = []

    def wallet_status(self, external_user_id, email="", customer_ref=None):
        return {"wallet_id": 7, "balance_tokens": self.balance,
                "balance_display": round(self.balance / 1000)}

    def ensure_wallet(self, external_user_id, email="", customer_ref=None):
        return 7

    def debit(self, wallet_id, model_key, request_id, **kw):
        self.debit_calls.append({"model_key": model_key, "request_id": request_id, **kw})
        return {}


@pytest.fixture
def env(test_engine, monkeypatch):
    Session = sessionmaker(bind=test_engine)
    s = Session()
    u = _user(s)
    uid = u.id
    s.close()

    app = FastAPI()
    app.include_router(api_routes.router)

    def _db():
        sess = Session()
        try:
            yield sess
        finally:
            sess.close()

    def _cur():
        sess = Session()
        try:
            return sess.get(User, uid)
        finally:
            sess.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _cur
    return TestClient(app), monkeypatch, Session, uid


def _wire(mp, balance):
    fake = FakeJTS(balance)
    mp.setattr(token_wallet, "_client", lambda: fake)
    return fake


def _blast(recipients, **extra):
    return {"subject": "Hi", "body_html": "<p>x</p>", "recipients": recipients, **extra}


def test_immediate_blast_debits_sent_count_once(env):
    c, mp, _, _ = env
    fake = _wire(mp, 10_000_000)
    mp.setattr("services.email_utils.send_blast_email", lambda s, b, r: (3, 0))
    r = c.post("/api/email-blasts", json=_blast(["a@x.com", "b@x.com", "c@x.com"]))
    assert r.status_code == 200
    (d,) = fake.debit_calls
    assert d["units"] == 3 and d["model_key"] == "gootier-email-recipient"
    assert d["summary"] == "Email blast, 3 recipients"


def test_scheduled_blast_debits_nothing_at_creation(env):
    c, mp, _, _ = env
    fake = _wire(mp, 10_000_000)
    when = (datetime.utcnow() + timedelta(days=1)).isoformat()
    r = c.post("/api/email-blasts", json=_blast(["a@x.com"], scheduled_at=when))
    assert r.status_code == 200
    assert fake.debit_calls == []


def test_blast_over_cap_is_400(env):
    c, mp, _, _ = env
    _wire(mp, 10**12)
    r = c.post("/api/email-blasts", json=_blast([f"u{i}@x.com" for i in range(25_001)]))
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "too_many_recipients"


def test_blast_with_no_tokens_is_402(env):
    c, mp, Session, _ = env
    fake = _wire(mp, 0)
    r = c.post("/api/email-blasts", json=_blast(["a@x.com"]))
    assert r.status_code == 402
    detail = r.json()["detail"]
    assert detail["error"] == "insufficient_tokens" and detail["return_to"] == "/blasts"
    assert fake.debit_calls == []
    s = Session()
    assert s.query(EmailBlast).count() == 0
    s.close()


def test_scheduler_tick_debits_units_sent(env):
    c, mp, Session, uid = env
    fake = _wire(mp, 10_000_000)
    s = Session()
    s.add(EmailBlast(user_id=uid, subject="S", body_html="b",
                     recipient_list="a@x.com\nb@x.com\nc@x.com", recipient_count=3,
                     scheduled_at=datetime.utcnow() - timedelta(minutes=1), status="pending"))
    s.commit()
    s.close()
    from services import scheduler
    mp.setattr(scheduler, "send_blast_email", lambda s_, b, r: (2, 1))
    scheduler._process_due_blasts()
    (d,) = fake.debit_calls
    assert d["units"] == 2
    assert d["summary"] == "Email blast, 2 recipients"
