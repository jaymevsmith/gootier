"""Connect your AI: GET /connect-ai and the links that lead to it."""
from urllib.parse import unquote

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from auth import get_current_user_optional
from database import get_db
from models import User
from routes import web_routes

MCP = "https://mcp.test"


@pytest.fixture
def env(monkeypatch):
    values = {"GOOTIER_MCP_URL": MCP, "GOOTIER_HANDOFF_KEY": "k"}
    getter = lambda key, default="", **kw: values.get(key, default)  # noqa: E731
    monkeypatch.setattr("services.env_config.get_env", getter)
    return values


@pytest.fixture
def make_client(test_engine):
    Session = sessionmaker(bind=test_engine)
    s = Session()
    user = User(username="c1", email="c1@test.com", hashed_password="x", role="client",
                is_verified=True, jhome_sub="sub-1")
    s.add(user)
    s.commit()
    uid = user.id
    s.close()

    def build(signed_in=True):
        app = FastAPI()
        app.include_router(web_routes.router)

        def _db():
            sess = Session()
            try:
                yield sess
            finally:
                sess.close()

        def _user():
            if not signed_in:
                return None
            sess = Session()
            try:
                return sess.query(User).get(uid)
            finally:
                sess.close()

        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_current_user_optional] = _user
        return TestClient(app), uid

    return build


def _flash(resp):
    return unquote(resp.headers.get("set-cookie", ""))


def test_signed_out_goes_to_login(make_client, env):
    c, _ = make_client(signed_in=False)
    r = c.get("/connect-ai", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")


@pytest.mark.parametrize("missing", ["GOOTIER_MCP_URL", "GOOTIER_HANDOFF_KEY"])
def test_unconfigured_flashes_and_does_not_call(make_client, env, monkeypatch, missing):
    env[missing] = ""
    called = []

    async def fake(*a):
        called.append(a)
    monkeypatch.setattr(web_routes, "_post_handoff", fake)
    c, _ = make_client()
    r = c.get("/connect-ai", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/profile")
    assert "isn't available right now" in _flash(r)
    assert not called


def test_success_redirects_to_consume_url(make_client, env, monkeypatch):
    seen = {}

    async def fake(url, key, body):
        seen.update(url=url, key=key, body=body)
        return 200, {"consume_url": f"{MCP}/enter?t=x"}
    monkeypatch.setattr(web_routes, "_post_handoff", fake)
    c, uid = make_client()
    r = c.get("/connect-ai", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, f"{MCP}/enter?t=x")
    assert seen["url"] == f"{MCP}/internal/handoff" and seen["key"] == "k"
    assert seen["body"] == {"email": "c1@test.com", "name": "c1", "jhome_sub": "sub-1",
                            "email_verified": True, "gootier_user_id": uid}


@pytest.mark.parametrize("bad", ["https://evil.test/enter?t=x", f"{MCP}.evil.test/enter?t=x",
                                 f"{MCP}/other?t=x"])
def test_consume_url_on_another_host_is_refused(make_client, env, monkeypatch, bad):
    async def fake(*a):
        return 200, {"consume_url": bad}
    monkeypatch.setattr(web_routes, "_post_handoff", fake)
    c, _ = make_client()
    r = c.get("/connect-ai", follow_redirects=False)
    assert r.headers["location"] == "/profile"
    assert "isn't available right now" in _flash(r)


def test_refusal_message_is_flashed(make_client, env, monkeypatch):
    async def fake(*a):
        return 403, {"detail": {"error": "linked_elsewhere",
                                "message": "That account is connected to a different sign-in."}}
    monkeypatch.setattr(web_routes, "_post_handoff", fake)
    c, _ = make_client()
    r = c.get("/connect-ai", follow_redirects=False)
    assert r.headers["location"] == "/profile"
    assert "connected to a different sign-in" in _flash(r)


def test_outage_flashes_unavailable(make_client, env, monkeypatch):
    async def fake(*a):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(web_routes, "_post_handoff", fake)
    c, _ = make_client()
    r = c.get("/connect-ai", follow_redirects=False)
    assert r.headers["location"] == "/profile"
    assert "isn't available right now" in _flash(r)


def test_links_show_when_configured(make_client, env):
    c, _ = make_client()
    html = c.get("/profile").text
    assert html.count('href="/connect-ai"') == 2
    assert "g-more-tile--wide" in html


@pytest.mark.parametrize("missing", ["GOOTIER_MCP_URL", "GOOTIER_HANDOFF_KEY"])
def test_links_hidden_when_unconfigured(make_client, env, missing):
    env[missing] = ""
    c, _ = make_client()
    assert "/connect-ai" not in c.get("/profile").text


@pytest.mark.parametrize("url", ["http://mcp.test", "ftp://mcp.test", "mcp.test"])
def test_non_https_url_is_treated_as_unconfigured(make_client, env, url):
    env["GOOTIER_MCP_URL"] = url
    c, _ = make_client()
    assert "/connect-ai" not in c.get("/profile").text
    r = c.get("/connect-ai", follow_redirects=False)
    assert "isn't available right now" in _flash(r)


def test_trailing_slash_and_long_message(make_client, env, monkeypatch):
    env["GOOTIER_MCP_URL"] = MCP + "/"

    async def fake(url, key, body):
        assert url == f"{MCP}/internal/handoff"
        return 200, {"consume_url": f"{MCP}/enter?t=x"}
    monkeypatch.setattr(web_routes, "_post_handoff", fake)
    c, _ = make_client()
    assert c.get("/connect-ai", follow_redirects=False).headers["location"] == f"{MCP}/enter?t=x"

    async def long(*a):
        return 403, {"detail": {"message": "x" * 5000}}
    monkeypatch.setattr(web_routes, "_post_handoff", long)
    r = c.get("/connect-ai", follow_redirects=False)
    assert len(_flash(r)) < 600


@pytest.mark.parametrize("payload", [{}, {"consume_url": 5}, {"detail": {"message": 7}}])
def test_odd_bodies_fall_back_to_generic(make_client, env, monkeypatch, payload):
    async def fake(*a):
        return 200, payload
    monkeypatch.setattr(web_routes, "_post_handoff", fake)
    c, _ = make_client()
    assert "isn't available right now" in _flash(c.get("/connect-ai", follow_redirects=False))
