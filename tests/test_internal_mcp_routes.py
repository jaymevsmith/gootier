from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import pytest

from database import Base, get_db
from models import User
from routes import internal_routes


@pytest.fixture
def client():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine)

    def override_get_db():
        session = TestingSession()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(internal_routes.router)
    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app) as c:
        yield c, TestingSession
    engine.dispose()


def _configure(monkeypatch, **extra):
    env = {"GOOTIER_MCP_INTERNAL_KEY": "test-mcp-key", **extra}
    monkeypatch.setattr("routes.internal_routes.get_env",
                        lambda key, default="", **kw: env.get(key, default))


def test_ensure_account_without_the_key_is_refused(client):
    c, _ = client
    resp = c.post("/internal/mcp/ensure-account",
                  json={"email": "a@example.com", "jhome_sub": "s", "email_verified": True})
    assert resp.status_code == 401


def test_ensure_account_creates_and_returns_the_user(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)

    resp = c.post(
        "/internal/mcp/ensure-account",
        json={"email": "new@example.com", "jhome_sub": "sub-1", "email_verified": True},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "tier" not in body
    assert resp.headers["cache-control"] == "no-store"

    s = TestingSession()
    user = s.query(User).filter(User.id == body["user_id"]).first()
    assert user.email == "new@example.com"
    s.close()


def test_ensure_account_reuses_an_existing_user_by_email(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    s.add(User(username="jane", email="jane@example.com", hashed_password="x",
               role="client", tier="silver"))
    s.commit()
    s.close()

    resp = c.post(
        "/internal/mcp/ensure-account",
        json={"email": "jane@example.com", "jhome_sub": "sub-2", "email_verified": True},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200
    assert "tier" not in resp.json() and "user_id" in resp.json()


from models import SocialConnection


def test_social_connections_lists_only_this_users_active_connections(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="trial", jhome_sub="sub-sc")
    other = User(username="bob", email="bob@example.com", hashed_password="x",
                role="client", tier="trial")
    s.add_all([owner, other])
    s.commit()
    s.add_all([
        SocialConnection(user_id=owner.id, platform="facebook", account_name="Jane's Page",
                         access_token="t", is_active=True),
        SocialConnection(user_id=owner.id, platform="linkedin", account_name="Jane LI",
                         access_token="t", is_active=False),
        SocialConnection(user_id=other.id, platform="facebook", account_name="Bob's Page",
                         access_token="t", is_active=True),
    ])
    s.commit()
    s.close()

    resp = c.post(
        "/internal/mcp/social-connections",
        json={"email": "jane@example.com", "jhome_sub": "sub-sc", "email_verified": True},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200
    conns = resp.json()["connections"]
    assert len(conns) == 1
    assert conns[0]["platform"] == "facebook"
    assert conns[0]["display_name"] == "Jane's Page"


from unittest.mock import AsyncMock, patch

from models import SocialPost


def _seed_bronze_tier(s):
    """Historical name: seeds the role perms (every feature is open to clients)."""
    from models import _seed_role_configs
    _seed_role_configs(s)


def test_schedule_post_rejects_a_connection_the_user_does_not_own(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="bronze", jhome_sub="sub-sp1")
    s.add(owner)
    s.commit()
    other_conn = SocialConnection(user_id=999, platform="facebook", account_name="Not yours",
                                  access_token="t", is_active=True)
    s.add(other_conn)
    s.commit()
    conn_id = other_conn.id
    s.close()

    resp = c.post(
        "/internal/mcp/schedule-post",
        json={"email": "jane@example.com", "jhome_sub": "sub-sp1", "email_verified": True,
             "content": "hello", "connection_ids": [conn_id]},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["error"] == "invalid_connections"


@patch("routes.internal_routes.publish_to_connections", new_callable=AsyncMock)
def test_schedule_post_publishes_immediately_when_unscheduled(mock_publish, client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="bronze", jhome_sub="sub-sp2")
    s.add(owner)
    s.commit()
    conn = SocialConnection(user_id=owner.id, platform="facebook", account_name="Jane's Page",
                            access_token="t", is_active=True)
    s.add(conn)
    s.commit()
    conn_id = conn.id
    s.close()

    mock_publish.return_value = {conn_id: {"success": True}}

    resp = c.post(
        "/internal/mcp/schedule-post",
        json={"email": "jane@example.com", "jhome_sub": "sub-sp2", "email_verified": True,
             "content": "hello world", "connection_ids": [conn_id]},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "published"

    s = TestingSession()
    post = s.query(SocialPost).filter(SocialPost.id == resp.json()["id"]).first()
    assert post.status == "published"
    s.close()


def test_schedule_post_works_for_a_trial_tier_client(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="trial", jhome_sub="sub-sp3")
    s.add(owner)
    s.commit()
    conn = SocialConnection(user_id=owner.id, platform="facebook", account_name="Jane's Page",
                            access_token="t", is_active=True)
    s.add(conn)
    s.commit()
    conn_id = conn.id
    s.close()

    resp = c.post(
        "/internal/mcp/schedule-post",
        json={"email": "jane@example.com", "jhome_sub": "sub-sp3", "email_verified": True,
             "content": "hello", "connection_ids": [conn_id]},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200


def test_schedule_post_rejects_an_empty_connection_list(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="bronze", jhome_sub="sub-sp4")
    s.add(owner)
    s.commit()
    s.close()

    resp = c.post(
        "/internal/mcp/schedule-post",
        json={"email": "jane@example.com", "jhome_sub": "sub-sp4", "email_verified": True,
             "content": "hello", "connection_ids": []},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["error"] == "invalid_connections"


from models import EmailBlast


@patch("routes.internal_routes.send_blast_email")
def test_schedule_email_blast_sends_immediately_when_unscheduled(mock_send, client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="bronze", jhome_sub="sub-eb1")
    s.add(owner)
    s.commit()
    s.close()

    mock_send.return_value = (2, 0)

    resp = c.post(
        "/internal/mcp/schedule-email-blast",
        json={"email": "jane@example.com", "jhome_sub": "sub-eb1", "email_verified": True,
             "subject": "Hi", "body_html": "<p>hi</p>",
             "recipients": ["a@x.com", "b@x.com"]},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "sent"

    s = TestingSession()
    blast = s.query(EmailBlast).filter(EmailBlast.id == resp.json()["id"]).first()
    assert blast.sent_count == 2
    s.close()


def test_schedule_email_blast_enforces_the_recipient_cap(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    monkeypatch.setattr("services.blast_billing.get_env",
                        lambda k, d="", db=None: "1" if k == "MAX_BLAST_RECIPIENTS" else d)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="bronze", jhome_sub="sub-eb2")
    s.add(owner)
    s.commit()
    s.close()

    resp = c.post(
        "/internal/mcp/schedule-email-blast",
        json={"email": "jane@example.com", "jhome_sub": "sub-eb2", "email_verified": True,
             "subject": "Hi", "body_html": "<p>hi</p>",
             "recipients": ["a@x.com", "b@x.com"]},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["error"] == "too_many_recipients"


@patch("routes.internal_routes.send_blast_email")
def test_schedule_email_blast_works_for_a_trial_tier_client(mock_send, client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="trial", jhome_sub="sub-eb3")
    s.add(owner)
    s.commit()
    s.close()
    mock_send.return_value = (1, 0)

    resp = c.post(
        "/internal/mcp/schedule-email-blast",
        json={"email": "jane@example.com", "jhome_sub": "sub-eb3", "email_verified": True,
             "subject": "Hi", "body_html": "<p>hi</p>", "recipients": ["a@x.com"]},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200


@patch("routes.internal_routes.generate_campaign")
def test_draft_campaign_returns_the_generated_items(mock_generate, client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="bronze", jhome_sub="sub-dc1")
    s.add(owner)
    s.commit()
    s.close()

    mock_generate.return_value = {"items": [{"kind": "social_post", "content": "Buy now"}]}

    resp = c.post(
        "/internal/mcp/draft-campaign",
        json={"email": "jane@example.com", "jhome_sub": "sub-dc1", "email_verified": True,
             "plan": "A brand new coffee shop opening downtown next month.",
             "schedule": "weekly", "count": 3, "channels": ["social_post"]},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"items": [{"kind": "social_post", "content": "Buy now"}]}


def test_schedule_email_blast_rejects_an_empty_recipient_list(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    s = TestingSession()
    _seed_bronze_tier(s)
    owner = User(username="jane", email="jane@example.com", hashed_password="x",
                role="client", tier="bronze", jhome_sub="sub-eb4")
    s.add(owner)
    s.commit()
    s.close()

    resp = c.post(
        "/internal/mcp/schedule-email-blast",
        json={"email": "jane@example.com", "jhome_sub": "sub-eb4", "email_verified": True,
             "subject": "Hi", "body_html": "<p>hi</p>", "recipients": []},
        headers={"X-Internal-Key": "test-mcp-key"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["error"] == "invalid_recipients"


# ---- draft-campaign metering ----

def _draft_body():
    return {"email": "jane@example.com", "jhome_sub": "sub-dc", "email_verified": True,
            "plan": "a marketing plan with enough words", "count": 5}


def _jane(TestingSession):
    s = TestingSession()
    _seed_bronze_tier(s)
    s.add(User(username="jane", email="jane@example.com", hashed_password="x",
               role="client", tier="bronze", jhome_sub="sub-dc"))
    s.commit()
    s.close()


class _FakeWalletClient:
    def __init__(self, balance):
        self.balance = balance
        self.debit_calls = []

    def wallet_status(self, external_user_id, email="", customer_ref=None):
        return {"wallet_id": 5, "balance_tokens": self.balance,
                "balance_display": round(self.balance / 1000)}

    def ensure_wallet(self, external_user_id, email="", customer_ref=None):
        return 5

    def debit(self, wallet_id, model_key, request_id, **kw):
        self.debit_calls.append({"model_key": model_key, **kw})
        return {}


def test_draft_campaign_debits_once_with_summary(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    _jane(TestingSession)
    fake = _FakeWalletClient(2_000_000)
    monkeypatch.setattr("services.token_wallet._client", lambda: fake)
    monkeypatch.setattr("routes.internal_routes.generate_campaign", lambda **kw: {
        "items": [{}] * 5, "_usage": {"input_tokens": 10, "output_tokens": 20}})

    resp = c.post("/internal/mcp/draft-campaign", json=_draft_body(),
                  headers={"X-Internal-Key": "test-mcp-key"})
    assert resp.status_code == 200
    assert "_usage" not in resp.json()
    (d,) = fake.debit_calls
    assert d["summary"] == "AI campaign draft, 5 items"
    assert d["input_tokens"] == 10 and d["output_tokens"] == 20


def test_draft_campaign_with_no_tokens_is_402(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    _jane(TestingSession)
    fake = _FakeWalletClient(0)
    monkeypatch.setattr("services.token_wallet._client", lambda: fake)
    called = []
    monkeypatch.setattr("routes.internal_routes.generate_campaign",
                        lambda **kw: called.append(1) or {})

    resp = c.post("/internal/mcp/draft-campaign", json=_draft_body(),
                  headers={"X-Internal-Key": "test-mcp-key"})
    assert resp.status_code == 402
    assert resp.json()["detail"]["error"] == "insufficient_tokens"
    assert called == [] and fake.debit_calls == []


def test_schedule_email_blast_debits_units_sent(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    _jane(TestingSession)
    fake = _FakeWalletClient(10_000_000)
    monkeypatch.setattr("services.token_wallet._client", lambda: fake)
    monkeypatch.setattr("routes.internal_routes.send_blast_email", lambda s, b, r: (2, 0))

    resp = c.post("/internal/mcp/schedule-email-blast",
                  json={"email": "jane@example.com", "jhome_sub": "sub-dc", "email_verified": True,
                        "subject": "Hi", "body_html": "<p>hi</p>",
                        "recipients": ["a@x.com", "b@x.com"]},
                  headers={"X-Internal-Key": "test-mcp-key"})
    assert resp.status_code == 200
    (d,) = fake.debit_calls
    assert d["units"] == 2 and d["summary"] == "Email blast, 2 recipients"


def test_schedule_email_blast_with_no_tokens_is_402(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    _jane(TestingSession)
    fake = _FakeWalletClient(0)
    monkeypatch.setattr("services.token_wallet._client", lambda: fake)
    resp = c.post("/internal/mcp/schedule-email-blast",
                  json={"email": "jane@example.com", "jhome_sub": "sub-dc", "email_verified": True,
                        "subject": "Hi", "body_html": "<p>hi</p>", "recipients": ["a@x.com"]},
                  headers={"X-Internal-Key": "test-mcp-key"})
    assert resp.status_code == 402
    assert resp.json()["detail"]["error"] == "insufficient_tokens"


def test_second_internal_key_is_accepted(client, monkeypatch):
    c, _ = client
    _configure(monkeypatch, MCP_SERVER_INTERNAL_KEY="server-key")
    r = c.post("/internal/mcp/ensure-account", headers={"X-Internal-Key": "server-key"},
               json={"email": "k@example.com", "jhome_sub": "s-k", "email_verified": True})
    assert r.status_code == 200


def test_empty_keys_never_match(client, monkeypatch):
    c, _ = client
    _configure(monkeypatch, GOOTIER_MCP_INTERNAL_KEY="", MCP_SERVER_INTERNAL_KEY="")
    r = c.post("/internal/mcp/ensure-account", headers={"X-Internal-Key": ""},
               json={"email": "k@example.com", "email_verified": True})
    assert r.status_code == 401


class _RecordingWallet(_FakeWalletClient):
    def __init__(self, balance):
        super().__init__(balance)
        self.status_calls = []

    def wallet_status(self, external_user_id, email="", customer_ref=None):
        self.status_calls.append(customer_ref)
        return super().wallet_status(external_user_id, email, customer_ref)


def test_billed_routes_link_wallet_free_routes_do_not(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch)
    fake = _RecordingWallet(10_000_000)
    monkeypatch.setattr("services.token_wallet._client", lambda: fake)
    monkeypatch.setattr("routes.internal_routes.generate_campaign",
                        lambda **kw: {"items": [], "_usage": {}})
    monkeypatch.setattr("routes.internal_routes.send_blast_email", lambda s, b, r: (1, 0))
    h = {"X-Internal-Key": "test-mcp-key"}
    ident = {"email": "w@example.com", "jhome_sub": "sub-w", "email_verified": True}

    c.post("/internal/mcp/ensure-account", json=ident, headers=h)
    c.post("/internal/mcp/social-connections", json=ident, headers=h)
    c.post("/internal/mcp/schedule-post",
           json={**ident, "content": "x", "connection_ids": []}, headers=h)
    assert fake.status_calls == []

    r = c.post("/internal/mcp/draft-campaign",
               json={**ident, "plan": "a marketing plan with enough words"}, headers=h)
    assert r.status_code == 200
    r = c.post("/internal/mcp/schedule-email-blast",
               json={**ident, "subject": "Hi", "body_html": "<p>x</p>",
                     "recipients": ["a@x.com"]}, headers=h)
    assert r.status_code == 200
    assert fake.status_calls == ["sub-w", "sub-w"]


def test_402_for_linked_caller_points_at_backoffice(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch, BACKOFFICE_BILLING_URL="https://backoffice.example/billing")
    _jane(TestingSession)
    monkeypatch.setattr("services.token_wallet._client", lambda: _FakeWalletClient(0))
    r = c.post("/internal/mcp/draft-campaign", json=_draft_body(),
               headers={"X-Internal-Key": "test-mcp-key"})
    assert r.status_code == 402
    d = r.json()["detail"]
    assert d["error"] == "insufficient_tokens"
    assert d["purchase_url"] == "https://backoffice.example/billing"
    assert d["balance_display"] == 0 and d["required_display"] == 40
    assert "return_to" not in d and d["message"]


def test_402_for_unlinked_caller_points_at_gootier(client, monkeypatch):
    c, TestingSession = client
    _configure(monkeypatch, APP_URL="https://gootier.example/",
               BACKOFFICE_BILLING_URL="https://backoffice.example/billing")
    s = TestingSession()
    s.add(User(username="jane", email="jane@example.com", hashed_password="x", role="client", is_verified=True))
    s.commit()
    s.close()
    monkeypatch.setattr("services.token_wallet._client", lambda: _FakeWalletClient(0))
    body = _draft_body()
    body.pop("jhome_sub")
    r = c.post("/internal/mcp/draft-campaign", json=body,
               headers={"X-Internal-Key": "test-mcp-key"})
    assert r.status_code == 402
    assert r.json()["detail"]["purchase_url"] == "https://gootier.example/billing"
