"""SEC-0243: Google sign-in takes over a password account nobody proved they own."""
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import auth
from models import (EmailBlast, HandoffToken, MediaUploadLink, SocialConnection, SocialPost, User)
from tests.web_helpers import answer_with, browser

LATER = datetime.utcnow() + timedelta(days=3)


def _google(request):
    if request.url.path.endswith("/token"):
        return httpx.Response(200, json={"access_token": "at"})
    return httpx.Response(200, json={"sub": "g-owner", "email": "ann@example.com", "email_verified": True})


@pytest.fixture
def site(test_engine, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_CLIENT_ID", "cid")
    answer_with(monkeypatch, "routes.oauth_routes.httpx.AsyncClient", _google)
    with browser(test_engine) as client:
        yield client


def sign_in_with_google(client):
    client.cookies.clear()
    state = parse_qs(urlsplit(client.get("/oauth/google/start").headers["location"]).query)["state"][0]
    return client.get("/oauth/google/callback", params={"code": "x", "state": state})


def account(db, *, verified, **kw):
    """An account plus everything someone holding its password could have left on it."""
    user = User(username="ann", email="ann@example.com", hashed_password=auth.hash_password("Registrant1"),
                is_active=kw.pop("is_active", True), is_verified=verified, reset_token="reset-me",
                reset_token_expires_at=LATER, verify_token="verify-me", verify_token_expires_at=LATER,
                calendar_token="calendar-me", **kw)
    db.add(user)
    db.commit()
    db.add_all([
        SocialConnection(user_id=user.id, platform="linkedin", account_name="Theirs", access_token="tok",
                         refresh_token="ref", is_active=True),
        SocialPost(user_id=user.id, content="x", connection_ids="1", status="pending", scheduled_at=LATER),
        SocialPost(user_id=user.id, content="old", connection_ids="1", status="published"),
        EmailBlast(user_id=user.id, subject="s", body_html="b", recipient_list="a@b.co", status="pending",
                   scheduled_at=LATER),
        MediaUploadLink(user_id=user.id, token_hash="u", expires_at=LATER),
        HandoffToken(user_id=user.id, token_hash="h", expires_at=LATER),
    ])
    db.commit()
    return user


def signed_in(client, token, *, bearer=False):
    client.cookies.clear()
    if bearer:
        return client.get("/api/social/connections", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    client.cookies.set(auth.COOKIE_NAME, token)
    api = client.get("/api/social/connections").status_code == 200
    page = client.get("/dashboard").status_code == 200
    assert api == page
    return api


def test_an_unproven_account_is_taken_from_whoever_registered_it(site, db):
    user = account(db, verified=False)
    theirs = auth.create_access_token(user.id)
    assert signed_in(site, theirs)

    r = sign_in_with_google(site)
    assert (r.status_code, r.headers["location"]) == (303, "/dashboard")
    mine = r.cookies[auth.COOKIE_NAME]
    db.expire_all()

    assert (user.is_verified, user.google_sub) == (True, "g-owner")
    assert not auth.verify_password("Registrant1", user.hashed_password)
    assert signed_in(site, mine) and signed_in(site, mine, bearer=True)
    assert not signed_in(site, theirs) and not signed_in(site, theirs, bearer=True)
    assert (user.reset_token, user.verify_token, user.calendar_token) == (None, None, None)
    conn = db.query(SocialConnection).one()
    assert (conn.is_active, conn.access_token, conn.refresh_token, conn.status) == (False, "", None, "disconnected")
    assert sorted(p.status for p in db.query(SocialPost)) == ["cancelled", "published"]
    assert db.query(EmailBlast).one().status == "cancelled"
    assert db.query(MediaUploadLink).one().used_at and db.query(HandoffToken).one().used_at
    assert "password" in r.cookies["_tj_flash"]


def test_the_owner_stays_signed_in_on_later_google_sign_ins(site, db):
    user = account(db, verified=False)
    first = sign_in_with_google(site).cookies[auth.COOKIE_NAME]
    second = sign_in_with_google(site).cookies[auth.COOKIE_NAME]
    assert signed_in(site, first) and signed_in(site, second)


def test_a_verified_account_links_exactly_as_before(site, db):
    user = account(db, verified=True)
    before = (user.hashed_password, user.reset_token, user.verify_token, user.calendar_token)
    existing = auth.create_access_token(user.id)

    r = sign_in_with_google(site)
    assert r.status_code == 303
    db.expire_all()

    assert user.google_sub == "g-owner"
    assert (user.hashed_password, user.reset_token, user.verify_token, user.calendar_token) == before
    assert signed_in(site, existing)
    assert db.query(SocialConnection).one().is_active
    assert sorted(p.status for p in db.query(SocialPost)) == ["pending", "published"]
    assert db.query(EmailBlast).one().status == "pending"
    assert db.query(MediaUploadLink).one().used_at is None and db.query(HandoffToken).one().used_at is None
    assert "password" not in r.cookies["_tj_flash"]


def test_a_disabled_account_is_left_as_it_was(site, db):
    user = account(db, verified=False, is_active=False)
    before = user.hashed_password
    r = sign_in_with_google(site)
    assert r.status_code == 400 and "disabled" in r.text
    db.expire_all()
    assert (user.hashed_password, user.is_verified, user.google_sub) == (before, False, None)
    assert db.query(SocialConnection).one().is_active


def test_a_session_from_before_this_release_still_works(site, db):
    user = account(db, verified=True)
    old = auth.jwt.encode({"sub": str(user.id), "exp": datetime.utcnow() + timedelta(minutes=30)},
                          auth.SECRET_KEY, algorithm=auth.ALGORITHM)
    assert signed_in(site, old)


def test_every_way_of_signing_in_carries_the_new_session_number(site, db):
    """Password, hand-off and email link must not mint sessions that are refused."""
    from services.handoff import hash_token
    user = account(db, verified=False)
    sign_in_with_google(site)
    db.expire_all()
    user.hashed_password = auth.hash_password("Owner-pass-1")
    user.verify_token, user.verify_token_expires_at = "v2", LATER
    db.add(HandoffToken(user_id=user.id, token_hash=hash_token("h2"), expires_at=LATER))
    db.commit()

    def csrf():
        site.cookies.clear()
        site.get("/login")
        return next(v for k, v in site.cookies.items() if "csrf" in k.lower())

    token = csrf()
    r = site.post("/login", data={"username": "ann", "password": "Owner-pass-1", "csrf_token": token})
    assert signed_in(site, r.cookies[auth.COOKIE_NAME])
    site.cookies.clear()
    assert signed_in(site, site.get("/sso/consume?token=h2").cookies[auth.COOKIE_NAME])
    token = csrf()
    r = site.post("/verify-email", data={"token": "v2", "csrf_token": token, "password": "Owner-pass-1"})
    assert signed_in(site, r.cookies[auth.COOKIE_NAME])
