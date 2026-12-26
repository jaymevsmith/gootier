"""Connecting, renewing, lapsing, disconnecting, and Meta's own removal calls."""
import asyncio
import base64
import hashlib
import hmac
import json
import re
import threading
from datetime import datetime, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from sqlalchemy import event, inspect
from sqlalchemy.exc import OperationalError

import models
from models import DataDeletionRequest, SocialConnection
from routes import oauth_routes
from services import connections
from services.meta_signed_request import parse_signed_request
from tests.web_helpers import APP, answer_with, browser, person

R = httpx.Response
CLIENT = "routes.oauth_routes.httpx.AsyncClient"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("APP_URL", APP)
    monkeypatch.setenv("META_APP_ID", "app")
    monkeypatch.setenv("OPEN_PLATFORMS", "facebook,instagram,linkedin,youtube,tiktok")
    monkeypatch.setenv("META_APP_SECRET", "shh")


def come_back(site, user, platform):
    return site.get(f"/oauth/{platform}/callback", params={"code": "x", "state": oauth_routes._sign_state(platform, user.id)})


def said(resp):
    return json.loads(unquote(resp.cookies["_tj_flash"]))["msg"]


def make(db, owner, platform, **kw):
    row = SocialConnection(user_id=owner.id, platform=platform, account_name="Ann <b>", page_id="1", is_active=True,
                           **{"access_token": "old", **kw})
    db.add(row)
    db.commit()
    return row


# ---- Meta

PAGE = {"id": "P1", "name": "Ann's Bakery", "access_token": "page-token", "tasks": ["CREATE_CONTENT"],
        "instagram_business_account": {"id": "I1", "username": "annsbakery"}}
ALL = ["pages_show_list", "pages_read_engagement", "pages_manage_posts", "business_management", "instagram_basic", "instagram_content_publish"]


def meta(granted=ALL, pages=(PAGE,)):
    calls = []

    def handler(request):
        calls.append(request)
        path, q = request.url.path, dict(request.url.params)
        if path.endswith("/oauth/access_token"):
            return R(200, json={"access_token": "long" if q.get("grant_type") == "fb_exchange_token" else "short"})
        assert q["access_token"] == "long"
        if path.endswith("/me/permissions"):
            return R(200, json={"data": [{"permission": p, "status": "granted"} for p in granted]})
        if path.endswith("/me/accounts"):
            return R(200, json={"data": list(pages)})
        return R(200, json={"id": "U1"})
    handler.calls = calls
    return handler


def test_facebook_and_instagram_connect_with_the_long_lived_token(test_engine, db, monkeypatch):
    ann, handler = person(db), meta()
    answer_with(monkeypatch, CLIENT, handler)
    with browser(test_engine, ann) as site:
        assert said(come_back(site, ann, "facebook")) == "Connected: Ann's Bakery, @annsbakery"
    rows = {c.platform: c for c in db.query(SocialConnection)}
    assert (rows["facebook"].page_id, rows["instagram"].page_id) == ("P1", "I1")
    assert {c.access_token for c in rows.values()} == {"page-token"}
    assert {c.provider_user_id for c in rows.values()} == {"U1"}
    assert all("/v27.0/" in c.url.path for c in handler.calls)


@pytest.mark.parametrize("handler,words", [
    (meta(granted=["pages_show_list"]), "permission was left off"),
    (meta(pages=[]), "No Facebook Page"),
    (meta(pages=[{**PAGE, "tasks": ["ANALYZE"]}]), "No Facebook Page"),
])
def test_facebook_says_what_is_missing(test_engine, db, monkeypatch, handler, words):
    ann = person(db)
    answer_with(monkeypatch, CLIENT, handler)
    with browser(test_engine, ann) as site:
        assert words in said(come_back(site, ann, "facebook"))
    assert db.query(SocialConnection).count() == 0


def test_the_login_configuration_replaces_the_permission_list(test_engine, db, monkeypatch):
    with browser(test_engine, person(db)) as site:
        asked = parse_qs(urlsplit(site.get("/oauth/facebook/start").headers["location"]).query)
        assert "business_management" in asked["scope"][0]
        monkeypatch.setenv("META_LOGIN_CONFIG_ID", "cfg")
        asked = parse_qs(urlsplit(site.get("/oauth/facebook/start").headers["location"]).query)
        assert asked["config_id"] == ["cfg"] and "scope" not in asked


def signed(payload, secret="shh"):
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=") + "." + body


def test_signed_requests():
    good = signed({"user_id": "U1", "algorithm": "HMAC-SHA256"})
    assert parse_signed_request(good, "shh")["user_id"] == "U1"
    for bad, secret in ((good, "other"), (good, ""), ("", "shh"), ("a.b.c", "shh"), ("é.é", "shh"), (signed([1]), "shh"),
                        (signed({"user_id": "U1", "algorithm": "none"}), "shh")):
        assert parse_signed_request(bad, secret) is None


def test_meta_deletion_erases_only_that_person_and_reports_it(test_engine, db):
    ann, bob = person(db), person(db, "bob")
    make(db, ann, "facebook", provider_user_id="U1")
    make(db, bob, "facebook", provider_user_id="U2")
    with browser(test_engine) as site:
        assert site.post("/oauth/facebook/data-deletion", data={"signed_request": signed({"user_id": "U1"}, "forged")}).status_code == 400
        r = site.post("/oauth/facebook/data-deletion", data={"signed_request": signed({"user_id": "U1"})}).json()
        assert r["url"] == f"{APP}/data-deletion?code={r['confirmation_code']}"
        assert "Done." in site.get(f"/data-deletion?code={r['confirmation_code']}").text
        assert "could not find" in site.get("/data-deletion?code=nope").text
    db.expire_all()
    gone, kept = db.query(SocialConnection).order_by(SocialConnection.id)
    assert (gone.access_token, gone.page_id, gone.account_name, gone.is_active) == ("", None, "Removed account", False)
    assert (kept.access_token, kept.is_active) == ("old", True)
    assert db.query(DataDeletionRequest).one().connections_deleted == 1


def test_meta_deauthorize_forgets_the_token(test_engine, db):
    make(db, person(db), "instagram", provider_user_id="U1")
    with browser(test_engine) as site:
        assert site.post("/oauth/facebook/deauthorize", data={"signed_request": signed({"user_id": "U1"})}).json() == {"ok": True}
    db.expire_all()
    assert db.query(SocialConnection).one().access_token == ""


# ---- the others

def test_linkedin_records_when_it_ends_and_reconnecting_heals(test_engine, db, monkeypatch):
    ann = person(db)
    make(db, ann, "linkedin", status="needs_reconnect", status_reason="expired")
    answer_with(monkeypatch, CLIENT, lambda q: R(200, json={"access_token": "new", "expires_in": 5184000, "scope": "email,openid,profile,w_member_social"})
                if "accessToken" in q.url.path else R(200, json={"sub": "1", "name": "Ann"}))
    with browser(test_engine, ann) as site:
        assert "Ann" in said(come_back(site, ann, "linkedin"))
    db.expire_all()
    conn = db.query(SocialConnection).one()
    assert (conn.status, conn.status_reason, conn.access_token) == ("active", None, "new")
    assert conn.expires_at > datetime.utcnow() + timedelta(days=59)


@pytest.mark.parametrize("platform,token", [
    ("linkedin", {"access_token": "a", "expires_in": 9, "scope": "openid,profile"}),
    ("youtube", {"access_token": "a", "expires_in": 9, "scope": "https://www.googleapis.com/auth/youtube.upload"}),
    ("tiktok", {"access_token": "a", "refresh_token": "r", "open_id": "o", "expires_in": 9, "scope": "user.info.basic"}),
])
def test_an_unticked_permission_is_explained(test_engine, db, monkeypatch, platform, token):
    ann = person(db)
    answer_with(monkeypatch, CLIENT, lambda q: R(200, json=token))
    with browser(test_engine, ann) as site:
        assert "permission was left off" in said(come_back(site, ann, platform))


def test_tiktok_refusal_inside_http_200_is_not_a_crash(test_engine, db, monkeypatch):
    ann = person(db)
    answer_with(monkeypatch, CLIENT, lambda q: R(200, json={"error": "invalid_grant"}))
    with browser(test_engine, ann) as site:
        assert "did not answer properly" in said(come_back(site, ann, "tiktok"))


def fresh(db, conn, monkeypatch, handler):
    answer_with(monkeypatch, "services.connections._new_client", handler)
    return asyncio.run(connections.fresh_token(db, conn.id))


def test_tiktok_renewal_saves_both_new_tokens(db, monkeypatch):
    conn = make(db, person(db), "tiktok", refresh_token="r1", expires_at=datetime.utcnow() + timedelta(minutes=5))
    got = fresh(db, conn, monkeypatch, lambda q: R(200, json={"access_token": "a2", "refresh_token": "r2", "expires_in": 7200, "refresh_expires_in": 15552000}))
    db.expire_all()
    assert (got, conn.access_token, conn.refresh_token) == ("a2", "a2", "r2")


def test_a_refused_renewal_asks_for_a_reconnect(db, monkeypatch):
    conn = make(db, person(db), "youtube", refresh_token="r1", expires_at=datetime.utcnow())
    with pytest.raises(connections.ReconnectNeeded):
        fresh(db, conn, monkeypatch, lambda q: R(400, json={"error": "invalid_grant"}))
    assert conn.status == "needs_reconnect"


def test_a_provider_outage_keeps_the_connection(db, monkeypatch):
    conn = make(db, person(db), "youtube", refresh_token="r1", expires_at=datetime.utcnow())
    with pytest.raises(httpx.HTTPStatusError):
        fresh(db, conn, monkeypatch, lambda q: R(503, json={}))
    assert conn.status == "active"


@pytest.mark.parametrize("answer", [R(429, json={"error": "rate_limit_exceeded"}), R(401, json={"error": "invalid_client"}),
                                    R(400, text="<html>"), R(200, text="<html>")])
def test_our_own_fault_or_a_busy_provider_keeps_the_connection(db, monkeypatch, answer):
    conn = make(db, person(db), "youtube", refresh_token="r1", expires_at=datetime.utcnow())
    with pytest.raises(connections.RenewalFailed):
        fresh(db, conn, monkeypatch, lambda q: answer)
    assert (conn.status, conn.access_token) == ("active", "old")


def test_renewal_holds_its_lock_away_from_the_event_loop(db, monkeypatch):
    """A second request for the same row waits on the database without yielding. If the
    holder shared its event loop, neither could ever move again."""
    conn = make(db, person(db), "youtube", refresh_token="r1", expires_at=datetime.utcnow())
    where = []

    def handler(request):
        where.append(threading.current_thread() is threading.main_thread())
        return R(200, json={"access_token": "a2", "expires_in": 3600})
    assert fresh(db, conn, monkeypatch, handler) == "a2"
    assert where == [False] and conn.access_token == "a2"


def test_the_upgrade_flags_only_live_linkedin_rows_and_indexes_the_new_column(db, test_engine):
    ann = person(db)
    live = make(db, ann, "linkedin")
    gone = make(db, ann, "linkedin")
    gone.is_active = False
    db.commit()
    with test_engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_social_connections_provider_user_id")
        models._upgrade_social_connections(conn)
    db.expire_all()
    assert (live.status, gone.status) == ("needs_reconnect", "active")
    assert "ix_social_connections_provider_user_id" in {i["name"] for i in inspect(test_engine).get_indexes("social_connections")}


def test_disconnect_cancels_at_the_provider_and_forgets_even_if_that_fails(test_engine, db, monkeypatch):
    ann, sent = person(db), []
    make(db, ann, "tiktok", refresh_token="r")
    make(db, ann, "youtube", refresh_token="r")

    def handler(request):
        sent.append(request.url.path)
        if "tiktok" in request.url.host:
            return R(200, json={})
        raise httpx.ConnectError("down")
    answer_with(monkeypatch, "services.connections._new_client", handler)
    with browser(test_engine, ann) as site:
        assert [site.delete(f"/api/social/connections/{i}").status_code for i in (1, 2)] == [200, 200]
    assert sent == ["/v2/oauth/revoke/", "/revoke"]
    db.expire_all()
    assert {(c.access_token, c.refresh_token, c.status) for c in db.query(SocialConnection)} == {("", None, "disconnected")}


def test_customers_are_told_once_before_a_connection_ends(db, monkeypatch):
    ann, mail = person(db), []
    monkeypatch.setattr(connections, "send_blast_email", lambda subject, html, to: mail.append((subject, html, to)))
    now = datetime.utcnow()
    soon = make(db, ann, "linkedin", expires_at=now + timedelta(days=5))
    over = make(db, ann, "tiktok", refresh_expires_at=now - timedelta(days=1), expires_at=now)
    fine = make(db, ann, "youtube", expires_at=now)             # renews itself
    assert (connections.expiry_pass(db), connections.expiry_pass(db)) == (2, 0)
    assert [c.status for c in (soon, over, fine)] == ["active", "needs_reconnect", "active"]
    assert mail[0][0] == "Reconnect LinkedIn to keep posting"
    assert "Ann &lt;b&gt;" in mail[0][1] and mail[0][2] == ["ann@example.com"]


@pytest.mark.parametrize("answer", [
    R(400, json={"error": "invalid_request"}), R(400, json={"error": "temporarily_unavailable"}),
    R(200, json={"error": "server_error"}), R(400, json={}), R(400, json={"error": {"code": "x"}}),
])
def test_only_a_refused_token_asks_for_a_reconnect(db, monkeypatch, answer):
    """A blank client id on our side must not disconnect every customer."""
    conn = make(db, person(db), "tiktok", refresh_token="r1", expires_at=datetime.utcnow())
    with pytest.raises(connections.RenewalFailed):
        fresh(db, conn, monkeypatch, lambda q: answer)
    assert (conn.status, conn.refresh_token) == ("active", "r1")


def test_tiktok_refusing_the_token_inside_http_200_asks_for_a_reconnect(db, monkeypatch):
    conn = make(db, person(db), "tiktok", refresh_token="r1", expires_at=datetime.utcnow())
    with pytest.raises(connections.ReconnectNeeded):
        fresh(db, conn, monkeypatch, lambda q: R(200, json={"error": "invalid_grant"}))
    assert conn.status == "needs_reconnect"


def test_renewal_needs_only_one_database_connection(db, test_engine, monkeypatch):
    """A second one, opened while the row is locked, can wait on a full pool and lose the new token."""
    conn = make(db, person(db), "tiktok", refresh_token="r1", expires_at=datetime.utcnow())
    out, most = [], []

    def taken(*_):
        out.append(1)
        most.append(len(out))
    given = lambda *_: out and out.pop()
    conn_id = conn.id
    db.commit()
    event.listen(test_engine, "checkout", taken)
    event.listen(test_engine, "checkin", given)
    try:
        answer_with(monkeypatch, "services.connections._new_client",
                    lambda q: R(200, json={"access_token": "a2", "refresh_token": "r2", "expires_in": 7200}))
        assert asyncio.run(connections.fresh_token(db, conn_id)) == "a2"
    finally:
        event.remove(test_engine, "checkout", taken)
        event.remove(test_engine, "checkin", given)
    assert max(most) == 1


def test_a_new_refresh_token_that_cannot_be_saved_is_logged_without_tokens(db, monkeypatch, caplog):
    conn = make(db, person(db), "tiktok", refresh_token="r1", expires_at=datetime.utcnow())

    class Broken(connections.Session):
        def commit(self):
            raise OperationalError("UPDATE", {}, Exception("disk gone"))
    monkeypatch.setattr(connections, "Session", Broken)
    with pytest.raises(OperationalError):
        fresh(db, conn, monkeypatch, lambda q: R(200, json={"access_token": "SECRET-A", "refresh_token": "SECRET-R", "expires_in": 7200}))
    assert f"connection {conn.id}: the new refresh token could not be saved" in caplog.text
    assert "SECRET" not in caplog.text


def test_a_connection_that_needs_signing_in_again_says_so(test_engine, db):
    user = person(db)
    db.add(SocialConnection(user_id=user.id, platform="linkedin", account_name="Ann", access_token="x",
                            is_active=True, status="needs_reconnect", status_reason="expired"))
    db.add(SocialConnection(user_id=user.id, platform="youtube", account_name="Chan", access_token="x",
                            is_active=True, status="active"))
    db.commit()
    with browser(test_engine, user) as site:
        page = site.get("/connections").text
    assert page.count("Reconnect needed") == 1
    assert "Your sign-in for this account has ended." in page
    assert "Sign in with LinkedIn" in page.split("Reconnect needed")[1]
    assert not re.search(r">\s*expired\s*<", page)


@pytest.mark.parametrize("code", ["token_zz9_revoked", None])
def test_an_unknown_reason_is_never_shown_as_it_is_stored(test_engine, db, code):
    user = person(db)
    make(db, user, "tiktok", status="needs_reconnect", status_reason=code)
    with browser(test_engine, user) as site:
        page = site.get("/connections").text
    assert "This account needs signing in again." in page
    assert "token_zz9_revoked" not in page