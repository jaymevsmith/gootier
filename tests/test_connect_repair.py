"""The way back from a social platform: it must land signed in, and never on JSON."""
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import auth
from database import get_db
from models import SocialConnection, User
from routes import oauth_routes

RealClient = httpx.AsyncClient


@pytest.fixture
def web(test_engine, db):
    owner = User(username="ann", email="ann@example.com", hashed_password="x", is_active=True, is_verified=True)
    db.add(owner)
    db.commit()

    def override():
        session = sessionmaker(bind=test_engine)()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(oauth_routes.router)
    app.dependency_overrides[get_db] = override
    with TestClient(app, follow_redirects=False) as c:
        c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(owner.id))
        c.owner_id = owner.id
        yield c


@pytest.fixture
def provider(monkeypatch):
    """provider(handler) answers every outbound call the callbacks make."""
    def install(handler):
        monkeypatch.setattr(oauth_routes.httpx, "AsyncClient",
                            lambda **kw: RealClient(transport=httpx.MockTransport(handler)))
    return install


def said(resp):
    return json.loads(unquote(resp.cookies["_tj_flash"]))["msg"]


# ---- state

def test_state_is_bound_to_the_user_and_expires(monkeypatch):
    state = oauth_routes._sign_state("linkedin", 7)
    assert oauth_routes._state_ok(state, "linkedin", 7)
    assert not oauth_routes._state_ok(state, "linkedin", 8)
    assert not oauth_routes._state_ok(state, "youtube", 7)
    assert not oauth_routes._state_ok(state[:-1] + ("0" if state[-1] != "0" else "1"), "linkedin", 7)
    now = time.time()
    monkeypatch.setattr(oauth_routes.time, "time", lambda: now + 901)
    assert not oauth_routes._state_ok(state, "linkedin", 7)


@pytest.mark.parametrize("bad", ["", ":", "::::", "1:x:y:z:é", "a" * 5000])
def test_nonsense_state_is_refused_without_an_error(bad):
    assert not oauth_routes._state_ok(bad, "linkedin", 1)


# ---- every wrong turn is a sentence

PLATFORMS = ["facebook", "linkedin", "youtube", "tiktok"]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_cancelling_returns_to_connections(web, platform):
    r = web.get(f"/oauth/{platform}/callback?error=access_denied")
    assert (r.status_code, r.headers["location"]) == (303, f"/connections?connect={platform}")
    assert "cancelled" in said(r)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_stale_or_forged_link_says_expired(web, platform):
    assert "expired" in said(web.get(f"/oauth/{platform}/callback?code=x&state=1:2:3:4"))


@pytest.mark.parametrize("platform", PLATFORMS)
def test_signed_out_goes_to_sign_in(web, platform):
    web.cookies.clear()
    r = web.get(f"/oauth/{platform}/callback?code=x&state=y")
    assert (r.status_code, r.headers["location"]) == (303, "/login")


@pytest.mark.parametrize("platform", PLATFORMS)
def test_an_unconfigured_platform_is_a_sentence(web, platform):
    assert "not open" in said(web.get(f"/oauth/{platform}/start"))


@pytest.mark.parametrize("platform", PLATFORMS)
def test_provider_failure_never_shows_provider_text(web, provider, platform):
    provider(lambda request: httpx.Response(400, json={"error": "SECRET-DETAIL"}))
    r = web.get(f"/oauth/{platform}/callback", params={"code": "x", "state": oauth_routes._sign_state(platform, web.owner_id)})
    assert r.headers["location"] == f"/connections?connect={platform}"
    assert "SECRET-DETAIL" not in unquote(r.cookies["_tj_flash"])


# ---- YouTube

def _google(items):
    def answer(request):
        if "token" in request.url.path:
            return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": oauth_routes.YT_SCOPES})
        return httpx.Response(200, json={"items": items})
    return answer


def test_youtube_connect_is_saved(web, provider, db):
    provider(_google([{"id": "UC1", "snippet": {"title": "Ann's channel"}}]))
    r = web.get("/oauth/youtube/callback", params={"code": "x", "state": oauth_routes._sign_state("youtube", web.owner_id)})
    assert r.headers["location"] == "/connections"
    conn = db.query(SocialConnection).one()
    assert (conn.page_id, conn.refresh_token) == ("UC1", "rt")
    assert conn.expires_at > datetime.utcnow()


def test_youtube_without_a_channel_explains(web, provider):
    provider(_google([]))
    r = web.get("/oauth/youtube/callback", params={"code": "x", "state": oauth_routes._sign_state("youtube", web.owner_id)})
    assert "no YouTube channel" in said(r)


# ---- anything else that goes wrong

def _signed(web, platform):
    return {"code": "x", "state": oauth_routes._sign_state(platform, web.owner_id)}


@pytest.mark.parametrize("platform", PLATFORMS)
def test_an_unexpected_answer_is_still_a_sentence(web, provider, platform):
    provider(lambda request: httpx.Response(200, json=["not", "an", "object"]))
    r = web.get(f"/oauth/{platform}/callback", params=_signed(web, platform))
    assert r.status_code == 303
    assert "did not answer properly" in said(r)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_failures_are_logged_without_codes_tokens_or_bodies(web, provider, caplog, monkeypatch, platform):
    monkeypatch.setenv("META_APP_SECRET", "APP-SECRET")
    provider(lambda request: httpx.Response(400, json={"error": "invalid_grant",
                                                       "error_description": "BODY-DETAIL"}))
    params = {**_signed(web, platform), "code": "ONE-TIME-CODE"}
    with caplog.at_level(logging.INFO, logger="gootier"):
        web.get(f"/oauth/{platform}/callback", params=params)
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("gootier"))
    assert "400" in logged and "invalid_grant" in logged
    for secret in ("APP-SECRET", "ONE-TIME-CODE", "BODY-DETAIL"):
        assert secret not in logged


def test_request_urls_are_not_logged_by_the_http_library():
    """Meta takes the app secret and tokens in the query string."""
    import main  # noqa: F401
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


def test_linkedin_without_a_profile_saves_nothing(web, provider, db):
    def answer(request):
        if "accessToken" in request.url.path:
            return httpx.Response(200, json={"access_token": "at", "scope": "openid,profile,w_member_social"})
        return httpx.Response(401, json={})
    provider(answer)
    r = web.get("/oauth/linkedin/callback", params=_signed(web, "linkedin"))
    assert "did not answer properly" in said(r)
    assert db.query(SocialConnection).count() == 0


# ---- Sign in with Google

GOOGLE_COOKIE = "g_signin_state"


@pytest.fixture
def google(web, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_CLIENT_ID", "cid")
    web.cookies.clear()
    return web


def _start(client):
    r = client.get("/oauth/google/start")
    return parse_qs(urlsplit(r.headers["location"]).query)["state"][0]


def _google_identity(request):
    if request.url.path.endswith("/token"):
        return httpx.Response(200, json={"access_token": "at"})
    return httpx.Response(200, json={"sub": "g-1", "email": "ann@example.com", "email_verified": True})


def test_google_sign_in_works_in_the_browser_that_started_it(google, provider):
    provider(_google_identity)
    r = google.get("/oauth/google/callback", params={"code": "x", "state": _start(google)})
    assert (r.status_code, r.headers["location"]) == (303, "/dashboard")
    assert auth.COOKIE_NAME in r.cookies


def test_google_sign_in_link_from_another_browser_is_refused(google, provider):
    """Otherwise someone can sign a visitor into the sender's own account."""
    provider(_google_identity)
    state = _start(google)
    google.cookies.delete(GOOGLE_COOKIE)
    r = google.get("/oauth/google/callback", params={"code": "x", "state": state})
    assert r.status_code == 400 and "expired" in r.text
    assert auth.COOKIE_NAME not in r.cookies


def test_a_connect_state_does_not_sign_anyone_in(google, provider):
    provider(_google_identity)
    state = oauth_routes._sign_state("youtube", 0)
    google.cookies.set(GOOGLE_COOKIE, state)
    r = google.get("/oauth/google/callback", params={"code": "x", "state": state})
    assert r.status_code == 400 and auth.COOKIE_NAME not in r.cookies


@pytest.mark.parametrize("answer", [
    lambda request: httpx.Response(400, json={"error": "SECRET-DETAIL"}),
    lambda request: httpx.Response(200, text="<html>SECRET-DETAIL"),
    lambda request: httpx.Response(200, json=["SECRET-DETAIL"]),
])
def test_google_failures_render_the_sign_in_page(google, provider, answer):
    provider(answer)
    r = google.get("/oauth/google/callback", params={"code": "x", "state": _start(google)})
    assert r.status_code == 400 and "text/html" in r.headers["content-type"]
    assert "Sign-in with Google did not finish" in r.text
    assert "SECRET-DETAIL" not in r.text


def test_google_network_failure_renders_the_sign_in_page(google, provider):
    def answer(request):
        raise httpx.ConnectError("SECRET-DETAIL", request=request)
    provider(answer)
    r = google.get("/oauth/google/callback", params={"code": "x", "state": _start(google)})
    assert r.status_code == 400 and "SECRET-DETAIL" not in r.text


def test_google_error_text_is_not_echoed(google):
    r = google.get("/oauth/google/callback?error=PROVIDER-TEXT")
    assert r.status_code == 400 and "PROVIDER-TEXT" not in r.text
    assert "cancelled" in google.get("/oauth/google/callback?error=access_denied").text


def test_google_not_configured_is_a_page(web, monkeypatch):
    for key in ("GOOGLE_AUTH_CLIENT_ID", "YOUTUBE_CLIENT_ID"):
        monkeypatch.delenv(key, raising=False)
    r = web.get("/oauth/google/start")
    assert "text/html" in r.headers["content-type"] and "not available" in r.text


def test_an_error_message_stays_on_screen_until_dismissed():
    script = Path("static/js/tj-notify.js").read_text()
    assert "data.kind === 'error' ? { duration: 0 }" in script
