"""Token badge, balance endpoint, checkout return_to (plan Task 9, spec 4.4)."""
import pathlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from auth import get_current_user
from database import get_db
from models import User
from routes import stripe_routes
from services import token_wallet


class FakeJTS:
    def __init__(self, display=250, raises=False):
        self.display, self.raises = display, raises

    def wallet_status(self, external_user_id, email="", customer_ref=None):
        if self.raises:
            raise RuntimeError("token service down")
        return {"wallet_id": 7, "balance_tokens": self.display * 1000,
                "balance_display": self.display}


@pytest.fixture
def authed_client(test_engine, monkeypatch):
    Session = sessionmaker(bind=test_engine)
    s = Session()
    user = User(username="c1", email="c1@test.com", hashed_password="x", role="client")
    s.add(user)
    s.commit()
    uid = user.id
    s.close()

    app = FastAPI()
    app.include_router(stripe_routes.router)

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
    with TestClient(app) as c:
        yield c, monkeypatch


def test_balance_state_thresholds():
    from routes.stripe_routes import _balance_state
    assert _balance_state(None) == "unknown"
    assert _balance_state(0) == "zero"
    assert _balance_state(99) == "low"
    assert _balance_state(100) == "normal"


def test_balance_endpoint_shape(authed_client):
    c, mp = authed_client
    mp.setattr(token_wallet, "_client", lambda: FakeJTS(250))
    r = c.get("/api/billing/tokens")
    assert r.status_code == 200
    assert r.json() == {"balance_display": 250, "state": "normal"}


def test_balance_endpoint_low_and_zero(authed_client):
    c, mp = authed_client
    mp.setattr(token_wallet, "_client", lambda: FakeJTS(0))
    assert c.get("/api/billing/tokens").json() == {"balance_display": 0, "state": "zero"}
    mp.setattr(token_wallet, "_client", lambda: FakeJTS(40))
    assert c.get("/api/billing/tokens").json()["state"] == "low"


def test_balance_endpoint_unknown_when_service_down(authed_client):
    c, mp = authed_client
    mp.setattr(token_wallet, "_client", lambda: FakeJTS(raises=True))
    r = c.get("/api/billing/tokens")
    assert r.status_code == 200
    assert r.json() == {"balance_display": None, "state": "unknown"}


def test_badge_markup_only_on_logged_in_shell():
    for t in ("login.html", "signup.html", "forgot_password.html", "reset_password.html",
              "verify_email.html", "auth_base.html", "public_base.html",
              "privacy.html", "terms.html"):
        text = pathlib.Path("templates", t).read_text()
        assert "tok-badge" not in text and "token-badge.js" not in text, t
    base = pathlib.Path("templates/base.html").read_text()
    assert 'id="tok-badge"' in base
    # The badge and its script sit inside the `{% if user %}` block.
    start = base.index('id="tok-badge"')
    assert base.rfind("{% if user %}", 0, start) > base.rfind("{% endif %}", 0, start)
    assert base.rfind("{% if user %}", 0, base.index("token-badge.js")) > \
        base.rfind("{% endif %}", 0, base.index("token-badge.js"))


class _Resp:
    status_code = 200
    text = ""

    def json(self):
        return {"checkout_url": "https://pay.example/x"}


def _capture_checkout(mp):
    sent = {}

    def fake_post(url, **kw):
        sent["url"], sent["json"] = url, kw["json"]
        return _Resp()

    import httpx
    mp.setattr(httpx, "post", fake_post)
    mp.setattr(token_wallet, "_client", lambda: FakeJTS(250))
    mp.setattr(token_wallet, "ensure_wallet", lambda db, user: 7)
    mp.setattr(stripe_routes, "_app_url", lambda: "https://app.test")
    return sent


def test_checkout_carries_return_to(authed_client):
    c, mp = authed_client
    sent = _capture_checkout(mp)
    r = c.post("/api/billing/tokens/checkout", json={"bundle_name": "x", "return_to": "/ai-builder"})
    assert r.status_code == 200
    assert sent["json"]["success_url"] == "https://app.test/billing?credits_added=1&return_to=%2Fai-builder"


def test_checkout_drops_unsafe_return_to(authed_client):
    c, mp = authed_client
    sent = _capture_checkout(mp)
    c.post("/api/billing/tokens/checkout", json={"bundle_name": "x", "return_to": "//evil"})
    assert sent["json"]["success_url"] == "https://app.test/billing?credits_added=1"


def test_billing_page_shows_back_link_only_for_safe_return_to(authed_client):
    c, mp = authed_client
    mp.setattr(token_wallet, "_client", lambda: FakeJTS(250))
    from services import env_config
    mp.setattr(env_config, "get_env", lambda k, d="", **kw: d)
    ok = c.get("/billing?credits_added=1&return_to=/blasts")
    assert ok.status_code == 200
    assert 'href="/blasts"' in ok.text and "Tokens added" in ok.text
    bad = c.get("/billing?credits_added=1&return_to=//evil.com")
    assert "evil.com" not in bad.text
