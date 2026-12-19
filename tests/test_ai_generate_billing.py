"""/api/ai/generate is metered: require_tokens before, debit_after_success after."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from auth import get_current_user
from database import get_db
from models import User
from routes import api_routes
from services import token_wallet
from services.ai_generator import DEFAULT_MODEL_RATE_KEY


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
    user = User(username="c1", email="c1@test.com", hashed_password="x", role="admin")
    s.add(user)
    s.commit()
    uid = user.id
    s.close()

    app = FastAPI()
    app.include_router(api_routes.router)

    def _db():
        sess = Session()
        try:
            yield sess
        finally:
            sess.close()

    def _user():
        sess = Session()
        try:
            return sess.query(User).get(uid)
        finally:
            sess.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    return TestClient(app), monkeypatch


def _wire(monkeypatch, balance):
    fake = FakeJTS(balance)
    monkeypatch.setattr(token_wallet, "_client", lambda: fake)
    return fake


BODY = {"plan": "a marketing plan with enough words", "count": 5}


def test_generate_debits_once_and_hides_usage(env):
    c, mp = env
    fake = _wire(mp, 2_000_000)
    mp.setattr("routes.api_routes.generate_campaign", lambda **kw: {
        "items": [{}] * 5, "_usage": {"input_tokens": 1000, "output_tokens": 500}})
    r = c.post("/api/ai/generate", json=BODY)
    assert r.status_code == 200
    assert "_usage" not in r.json()
    assert len(r.json()["items"]) == 5
    (d,) = fake.debit_calls
    assert d["model_key"] == DEFAULT_MODEL_RATE_KEY
    assert d["summary"] == "AI campaign draft, 5 items"
    assert d["input_tokens"] == 1000 and d["output_tokens"] == 500
    assert d["service"] == "Gootier"


def test_generate_with_no_tokens_is_402_and_not_called(env):
    c, mp = env
    fake = _wire(mp, 0)
    called = []
    mp.setattr("routes.api_routes.generate_campaign", lambda **kw: called.append(1) or {})
    r = c.post("/api/ai/generate", json=BODY)
    assert r.status_code == 402
    detail = r.json()["detail"]
    assert detail["error"] == "insufficient_tokens"
    assert detail["return_to"] == "/ai-builder"
    assert called == [] and fake.debit_calls == []


def test_generate_failure_is_502_without_debit_or_raw_text(env):
    c, mp = env
    fake = _wire(mp, 2_000_000)

    def boom(**kw):
        raise RuntimeError("secret internals")
    mp.setattr("routes.api_routes.generate_campaign", boom)
    r = c.post("/api/ai/generate", json=BODY)
    assert r.status_code == 502
    assert "secret internals" not in r.text
    assert fake.debit_calls == []
