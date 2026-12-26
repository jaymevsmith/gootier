"""What app reviewers and signed-out customers see, and leaving Gootier for good."""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

import auth
from database import get_db
from models import ActionLog, MediaJob, SocialConnection, SocialPost, User, log_action


@pytest.fixture
def site(test_engine):
    import main

    def override():
        session = sessionmaker(bind=test_engine)()
        try:
            yield session
        finally:
            session.close()

    main.app.dependency_overrides[get_db] = override
    try:
        yield TestClient(main.app, follow_redirects=False)      # no `with`: do not start the scheduler
    finally:
        main.app.dependency_overrides.clear()


def person(db, name, **kw):
    row = User(username=name, email=f"{name}@example.com", hashed_password=auth.hash_password("Passw0rd!x"),
               is_active=True, is_verified=True, **kw)
    db.add(row)
    db.commit()
    return row


def sign_in(site, user):
    site.cookies.set(auth.COOKIE_NAME, auth.create_access_token(user.id))


def test_homepage_is_public_and_links_the_policies(site):
    r = site.get("/")
    assert r.status_code == 200
    for wanted in ("Facebook", "Instagram", "LinkedIn", "YouTube", "TikTok", 'href="/privacy"', 'href="/terms"', "Biztek.io"):
        assert wanted in r.text


def test_homepage_sends_signed_in_people_to_the_dashboard(site, db):
    sign_in(site, person(db, "ann"))
    assert site.get("/").headers["location"] == "/dashboard"


@pytest.mark.parametrize("path", ["/", "/privacy", "/terms", "/data-deletion"])
def test_public_pages_do_not_name_x_or_an_ai_vendor(site, path):
    text = re.sub(r"<[^>]+>", " ", site.get(path).text)
    assert not re.search(r"Instagram, X|Twitter|Claude|Anthropic", text)


def test_privacy_carries_the_statements_google_requires(site):
    text = site.get("/privacy").text
    for wanted in ("YouTube API Services", "https://www.youtube.com/t/terms", "http://www.google.com/policies/privacy",
                   "https://security.google.com/settings/security/permissions", "Limited Use", "/data-deletion"):
        assert wanted in text


def test_sign_in_returns_to_the_page_they_wanted(site, db):
    person(db, "ann")
    assert site.get("/connections?connect=tiktok").headers["location"] == "/login"
    page = site.get("/login")
    assert "https://backoffice.biztek.io/services/gootier" in page.text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    r = site.post("/login", data={"username": "ann", "password": "Passw0rd!x", "csrf_token": token})
    assert r.headers["location"] == "/connections?connect=tiktok"


@pytest.mark.parametrize("evil", ["https%3A%2F%2Fevil.example", "%2F%2Fevil.example", "%2F%5Cevil.example"])
def test_next_page_never_leaves_the_site(evil):
    from starlette.requests import Request
    from services.next_page import signed_in_redirect
    request = Request({"type": "http", "headers": [(b"cookie", f"gootier_next={evil}".encode())]})
    assert signed_in_redirect(request).headers["location"] == "/dashboard"


def fill(db, owner):
    """Commit row by row: saving a token opens a second session, which rolls back this shared test connection."""
    job = MediaJob(user_id=owner.id, kind="image", model_key="m", model_endpoint="e", prompt="p")
    for row in (job, SocialConnection(user_id=owner.id, platform="linkedin", account_name="A", access_token="t"),
                ActionLog(user_id=owner.id, user_name=owner.username, action="LOGIN", detail="a note")):
        db.add(row)
        db.commit()
    db.add(SocialPost(user_id=owner.id, content="hi", connection_ids="1", image_job_id=job.id))
    db.commit()


def delete(site, confirm):
    token = re.search(r'name="csrf_token" value="([^"]+)"', site.get("/profile").text).group(1)
    return site.post("/profile/delete", data={"confirm": confirm, "csrf_token": token})


def test_deleting_an_account_removes_only_that_customer(site, db):
    ann, bob = person(db, "ann"), person(db, "bob")
    fill(db, ann)
    fill(db, bob)
    sign_in(site, ann)
    assert delete(site, "delete").headers["location"] == "/profile?tab=delete"
    assert db.query(User).count() == 2
    assert delete(site, "DELETE").headers["location"] == "/"
    db.expire_all()
    assert [u.username for u in db.query(User)] == ["bob"]
    for model in (SocialPost, SocialConnection, MediaJob):
        assert [r.user_id for r in db.query(model)] == [bob.id]
    kept = db.query(ActionLog).filter(ActionLog.user_id.is_(None), ActionLog.action == "LOGIN").one()
    assert (kept.detail, kept.user_name) == (None, None)


def test_an_administrator_cannot_be_deleted_here(site, db):
    boss = person(db, "boss", role="admin")
    sign_in(site, boss)
    delete(site, "DELETE")
    assert db.query(User).count() == 1


def test_deletion_needs_the_form_token(site, db):
    sign_in(site, person(db, "ann"))
    assert site.post("/profile/delete", data={"confirm": "DELETE"}).status_code == 403


@pytest.mark.parametrize("evil", ["%2F%09%2Fevil.example", "%2F%0A%2Fevil.example", "javascript%3Aalert(1)",
                                  "evil.example", ""])
def test_next_page_refuses_anything_but_a_local_path(evil):
    from starlette.requests import Request
    from services.next_page import signed_in_redirect
    request = Request({"type": "http", "headers": [(b"cookie", f"gootier_next={evil}".encode())]})
    assert signed_in_redirect(request).headers["location"] == "/dashboard"


def test_the_wanted_page_survives_google_sign_in(site, db, monkeypatch):
    import httpx
    from urllib.parse import parse_qs, urlsplit
    from routes import oauth_routes

    def answer(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "at"})
        return httpx.Response(200, json={"sub": "g-1", "email": "ann@example.com", "email_verified": True})

    person(db, "ann")
    monkeypatch.setenv("GOOGLE_AUTH_CLIENT_ID", "cid")
    real = httpx.AsyncClient
    monkeypatch.setattr(oauth_routes.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(answer)))
    site.get("/connections?connect=tiktok")
    start = site.get("/oauth/google/start").headers["location"]
    state = parse_qs(urlsplit(start).query)["state"][0]
    r = site.get("/oauth/google/callback", params={"code": "x", "state": state})
    assert r.headers["location"] == "/connections?connect=tiktok"
    assert "gootier_next" not in site.cookies


def test_the_wanted_page_survives_signing_up(site, monkeypatch):
    from services import token_wallet
    monkeypatch.setattr(token_wallet, "ensure_wallet", lambda *a: 1)
    site.get("/connections?connect=tiktok")
    token = re.search(r'name="csrf_token" value="([^"]+)"', site.get("/signup").text).group(1)
    r = site.post("/signup", data={"username": "newone", "email": "new@example.com",
                                   "password": "Passw0rd!x", "csrf_token": token})
    assert r.headers["location"] == "/connections?connect=tiktok"


def test_starting_a_connect_signed_out_comes_back_to_it(site):
    r = site.get("/oauth/tiktok/start")
    assert r.headers["location"] == "/login"
    assert r.cookies["gootier_next"] == "%2Fconnections%3Fconnect%3Dtiktok"


@pytest.mark.parametrize("env,secure", [("production", True), ("", False)])
def test_the_next_page_cookie_is_secure_in_production(site, monkeypatch, env, secure):
    monkeypatch.setenv("ENV", env)
    header = site.get("/connections").headers["set-cookie"]
    assert ("secure" in header.lower()) is secure


def test_deletion_clears_every_table_with_foreign_keys_enforced(site, db, test_engine, monkeypatch):
    from datetime import datetime
    from services import token_wallet
    from database import Base
    from models import (CampaignContext, ConnectFailure, EmailBlast, EnvConfig, HandoffToken, MediaAsset, MediaFile,
                        MediaUploadLink)

    # The shared wallet is not Gootier's to delete.
    monkeypatch.setattr(token_wallet, "_client", lambda: pytest.fail("deletion called the Token Service"))
    with test_engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    ann, bob = person(db, "ann"), person(db, "bob")
    for owner in (ann, bob):
        fill(db, owner)
        for row in (MediaAsset(user_id=owner.id, name="n", file_url="u"),
                    EmailBlast(user_id=owner.id, subject="s", body_html="b", recipient_list="a@b.co"),
                    CampaignContext(user_id=owner.id, name="n", plan_text="p"),
                    ConnectFailure(user_id=owner.id, platform="youtube", reason="cancelled"),
                    HandoffToken(user_id=owner.id, token_hash=owner.username, expires_at=datetime(2030, 1, 1)),
                    EnvConfig(key=f"K_{owner.username}", updated_by_id=owner.id, updated_by_name=owner.username)):
            db.add(row)
            db.commit()
        media = MediaFile(user_id=owner.id, public_token=owner.username, storage_key="k", kind="image",
                          mime_type="image/jpeg", ext="jpg", size_bytes=1, source="upload")
        db.add(media)
        db.commit()
        db.add(MediaUploadLink(user_id=owner.id, token_hash=owner.username, expires_at=datetime(2030, 1, 1),
                               media_file_id=media.id))
        db.commit()
    gone = ann.id
    log_action(db, bob, "ADMIN_UPDATE", "User", str(gone), detail="@ann: role=client")
    sign_in(site, ann)
    session_cookie = site.cookies[auth.COOKIE_NAME]
    assert delete(site, "DELETE").headers["location"] == "/"
    db.expire_all()
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if any(fk.column.table.name == "users" for fk in column.foreign_keys):
                assert db.execute(table.select().where(column == gone)).first() is None, table.name
                if table.name != "action_logs":
                    assert db.execute(table.select().where(column == bob.id)).first() is not None, table.name
    assert db.query(EnvConfig).filter_by(key="K_ann").one().updated_by_name is None
    assert db.query(ActionLog).filter_by(action="ADMIN_UPDATE").one().detail is None
    # The old session is worth nothing.
    site.cookies.set(auth.COOKIE_NAME, session_cookie)
    assert site.get("/profile").headers["location"] == "/login"


def test_deleting_after_the_session_ran_out_goes_to_sign_in(site):
    site.cookies.set("csrf_token", "t")
    r = site.post("/profile/delete", data={"confirm": "DELETE", "csrf_token": "t"})
    assert (r.status_code, r.headers["location"]) == (303, "/login")


def test_deletion_clears_the_old_credit_ledger_left_in_production(site, db, test_engine):
    """6bc329a removed the model but never dropped the table or its foreign keys."""
    with test_engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql(
            "CREATE TABLE credit_ledger (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), "
            "delta INTEGER NOT NULL, media_job_id INTEGER REFERENCES media_jobs(id))")
        conn.commit()
    ann, bob = person(db, "ann"), person(db, "bob")
    fill(db, ann)
    fill(db, bob)
    jobs = {job.user_id: job.id for job in db.query(MediaJob)}
    insert = text("INSERT INTO credit_ledger (user_id, delta, media_job_id) VALUES (:u, 1, :j)")
    # Ann's own rows, one with no job, one of another account's pointing at her job, and one that must stay.
    for user_id, job_id in ((ann.id, jobs[ann.id]), (ann.id, None), (bob.id, jobs[ann.id]), (bob.id, jobs[bob.id])):
        db.execute(insert, {"u": user_id, "j": job_id})
        db.commit()
    bob_id, bob_job = bob.id, jobs[bob.id]
    sign_in(site, ann)
    assert delete(site, "DELETE").headers["location"] == "/"
    db.expire_all()
    assert [u.username for u in db.query(User)] == ["bob"]
    assert db.execute(text("SELECT user_id, media_job_id FROM credit_ledger")).all() == [(bob_id, bob_job)]


def test_the_homepage_promises_only_what_works_at_launch(site):
    text = site.get("/").text
    assert text.count("Coming soon.</strong>") == 4            # everything but LinkedIn
    for unbuilt in ("Upload it", "link to the live post", "visibility and audience", "everywhere you are"):
        assert unbuilt not in text


def test_legal_pages_drop_what_is_not_built_and_say_what_stays_with_the_media_provider(site, db):
    privacy = site.get("/privacy").text
    assert "push notification" not in privacy and "18 months" not in privacy
    sign_in(site, person(db, "ann"))
    for path in ("/privacy", "/data-deletion", "/profile"):
        assert "may remain on that provider's servers" in " ".join(site.get(path).text.split()), path


def test_billing_wording_is_tokens_only(site):
    terms = " ".join(site.get("/terms").text.split())
    for wanted in ("Tokens and refunds", "one-time payment through Stripe", "do not renew automatically",
                   "If an AI job fails, you are not charged for it",
                   "charged only for the recipients it was sent to",
                   "non-refundable except where required by law or where we explicitly grant a refund"):
        assert wanted in terms
    for path in ("/terms", "/privacy"):
        page = site.get(path).text.lower()
        assert not re.search(r"subscri|credit", page), path
        assert "December 24, 2026".lower() in page, path
    signup = site.get("/signup").text
    assert "Free to start. No card needed." in signup
    assert "14 days" not in signup and "Cancel anytime" not in signup


def test_a_video_plan_that_cannot_be_used_is_not_charged(site, db, monkeypatch):
    from services import ai_generator, token_wallet
    ann = person(db, "ann")
    clip = MediaJob(user_id=ann.id, kind="video", model_key="m", model_endpoint="e", prompt="p",
                    status="done", result_url="https://example.com/a.mp4")
    db.add(clip)
    db.commit()
    charged = []
    monkeypatch.setattr(token_wallet, "require_tokens", lambda *a, **k: None)
    monkeypatch.setattr(token_wallet, "debit_after_success", lambda *a, **k: charged.append(k))
    monkeypatch.setattr(ai_generator, "plan_video_compose", lambda **k: {
        "text_overlays": [{"clip_index": "first", "text": "hi"}],
        "_usage": {"input_tokens": 1, "output_tokens": 1}})
    sign_in(site, ann)
    with pytest.raises(ValueError):
        site.post("/api/media/jobs/compose/ai-plan", json={"source_job_ids": [clip.id], "brief": "a brief"})
    assert charged == []


def test_signup_makes_no_speed_promise(site):
    assert "five minutes" not in site.get("/signup").text


def test_privacy_names_affiliate_reporting_and_token_balance(site):
    page = " ".join(site.get("/privacy").text.split())
    assert "Token balance system" in page
    assert "Affiliate program" in page
    assert "referral code" in page
