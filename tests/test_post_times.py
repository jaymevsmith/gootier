from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import auth
from database import get_db
from models import RoleConfig, SocialConnection, SocialPost, User
from routes import api_routes, internal_routes
from services.times import MissingZone, to_utc_naive

FUTURE = datetime(2030, 1, 1, 9, tzinfo=timezone(timedelta(hours=-5)))


@pytest.fixture
def api(test_engine, db, monkeypatch):
    # main reads any .env above the checkout into os.environ, which leaks into later tests.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    import main
    owner = User(username="ann", email="ann@example.com", hashed_password="x", is_active=True, is_verified=True)
    db.add(owner)
    db.add(RoleConfig(role="client", perms_json='{"marketing.social_post": true}'))
    db.commit()
    db.add(SocialConnection(user_id=owner.id, platform="linkedin", account_name="Ann", access_token="t",
                            refresh_token="r", page_id="1", is_active=True))
    db.commit()

    def override():
        session = sessionmaker(bind=test_engine)()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(api_routes.router)
    app.include_router(internal_routes.router)
    app.exception_handlers.update(main.app.exception_handlers)
    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(owner.id))
        yield c


def test_times_are_converted_to_utc():
    assert to_utc_naive(FUTURE) == datetime(2030, 1, 1, 14)
    assert to_utc_naive(None) is None
    with pytest.raises(MissingZone):
        to_utc_naive(datetime(2030, 1, 1), require_zone=True)


def test_a_post_needs_a_channel(api, db):
    r = api.post("/api/social/posts", json={"content": "hi", "connection_ids": []})
    assert (r.status_code, r.json()["detail"]) == (400, "Choose at least one channel.")
    assert db.query(SocialPost).count() == 0


def test_a_post_can_be_dragged_on_the_calendar(api, db):
    made = api.post("/api/social/posts", json={"content": "hi", "connection_ids": [1], "scheduled_at": FUTURE.isoformat()})
    r = api.patch(f"/api/social/posts/{made.json()['id']}/reschedule", json={"scheduled_at": "2030-02-01T14:00:00.000Z"})
    assert r.status_code == 200
    assert db.query(SocialPost).one().scheduled_at == datetime(2030, 2, 1, 14)
    past = api.patch(f"/api/social/posts/{made.json()['id']}/reschedule", json={"scheduled_at": "2020-01-01T00:00:00Z"})
    assert past.status_code == 400


def test_disconnect_forgets_the_tokens(api, db):
    assert api.delete("/api/social/connections/1").status_code == 200
    conn = db.query(SocialConnection).one()
    assert (conn.is_active, conn.access_token, conn.refresh_token) == (False, "", None)


def test_an_assistant_must_send_a_zone(api, monkeypatch, db):
    monkeypatch.setenv("GOOTIER_MCP_INTERNAL_KEY", "k")
    body = {"email": "ann@example.com", "email_verified": True, "content": "hi", "connection_ids": [1]}
    r = api.post("/internal/mcp/schedule-post", headers={"X-Internal-Key": "k"}, json={**body, "scheduled_at": "2030-01-01T09:00:00"})
    assert (r.status_code, r.json()["detail"]["error"]) == (422, "missing_timezone")
    ok = api.post("/internal/mcp/schedule-post", headers={"X-Internal-Key": "k"}, json={**body, "scheduled_at": FUTURE.isoformat()})
    assert ok.status_code == 200
    assert db.query(SocialPost).one().scheduled_at == datetime(2030, 1, 1, 14)
    # The Gootier MCP in use today reads the reason at the top level only.
    assert (r.json()["error"], r.json()["message"]) == ("missing_timezone", r.json()["detail"]["message"])
