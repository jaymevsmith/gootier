"""A connect try that failed stays on the platform's card until one succeeds.

The message used to live only in a flash: one reload later the page looked as
if nothing had gone wrong, and the owner thought YouTube was connected.
"""
import re

import httpx
import pytest

from models import ConnectFailure, SocialConnection
from services.account_deletion import delete_account
from services.account_reclaim import reclaim
from services.provider_faults import SETUP_MESSAGE
from tests.test_connection_health import CLIENT, come_back, meta
from tests.web_helpers import answer_with, browser, person

PLATFORMS = ["facebook", "linkedin", "youtube", "tiktok"]


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    for key in ("META_APP_ID", "LINKEDIN_CLIENT_ID", "YOUTUBE_CLIENT_ID", "TIKTOK_CLIENT_KEY"):
        monkeypatch.setenv(key, "id")
    monkeypatch.setenv("OPEN_PLATFORMS", "facebook,instagram,linkedin,youtube,tiktok")


def card(site, key):
    """The HTML of one platform's card, on a page loaded without any flash."""
    site.cookies.delete("_tj_flash")
    html = site.get(f"/connections?connect={key}").text
    return re.search(rf'<section[^>]*id="{key}".*?</section>', html, re.S).group(0)


def notice(site, key):
    found = re.search(r'class="connect-failed".*?</p>', card(site, key), re.S)
    return found.group(0) if found else ""


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_cancelled_try_stays_on_the_card(test_engine, db, platform):
    ann = person(db)
    with browser(test_engine, ann) as site:
        site.get(f"/oauth/{platform}/callback?error=access_denied")
        for _ in range(2):      # and it is still there on the next load
            said = notice(site, platform)
            assert "Your last try did not connect." in said and "cancelled" in said
        for other in PLATFORMS:
            assert bool(notice(site, other)) == (other == platform)


def test_the_meta_flow_shows_on_both_its_cards(test_engine, db, monkeypatch):
    ann = person(db)
    answer_with(monkeypatch, CLIENT, meta(pages=[]))
    with browser(test_engine, ann) as site:
        come_back(site, ann, "facebook")
        assert "No Facebook Page" in notice(site, "facebook")
        assert "No Facebook Page" in notice(site, "instagram")
    answer_with(monkeypatch, CLIENT, meta())
    with browser(test_engine, ann) as site:
        come_back(site, ann, "facebook")
        assert notice(site, "facebook") == notice(site, "instagram") == ""
    assert db.query(ConnectFailure).count() == 0


@pytest.mark.parametrize("answer,words", [
    (httpx.Response(500, text="SECRET-PROVIDER-TEXT"), "did not answer properly"),
    (httpx.Response(401, json={"error": "invalid_client", "error_description": "SECRET-PROVIDER-TEXT"}),
     SETUP_MESSAGE),
])
def test_a_provider_failure_is_kept_in_our_words_only(test_engine, db, monkeypatch, answer, words):
    ann = person(db)
    answer_with(monkeypatch, CLIENT, lambda request: answer)
    with browser(test_engine, ann) as site:
        come_back(site, ann, "youtube")
        assert words in notice(site, "youtube").replace("&#39;", "'")
        assert "SECRET" not in card(site, "youtube")
    assert db.query(SocialConnection).count() == 0


def test_a_later_reason_replaces_the_earlier_one(test_engine, db):
    ann = person(db)
    with browser(test_engine, ann) as site:
        site.get("/oauth/youtube/callback?error=access_denied")
        site.get("/oauth/youtube/callback?code=c&state=nonsense")
        assert "link expired" in notice(site, "youtube")
    assert db.query(ConnectFailure).count() == 1


def test_a_start_that_is_refused_is_kept_too(test_engine, db, monkeypatch):
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "")
    ann = person(db)
    with browser(test_engine, ann) as site:
        site.get("/oauth/youtube/start")
        assert "not open yet" in notice(site, "youtube")


def test_coming_back_signed_out_is_remembered_for_the_person_in_the_state(test_engine, db):
    from routes.oauth_routes import _sign_state
    ann = person(db)
    with browser(test_engine) as site:
        site.get(f"/oauth/youtube/callback?code=c&state={_sign_state('youtube', ann.id)}")
        site.get("/oauth/youtube/callback?code=c&state=youtube:1:1:x:forged")
    with browser(test_engine, ann) as site:
        assert "sign in" in notice(site, "youtube")
    assert db.query(ConnectFailure).count() == 1


def test_nobody_sees_another_persons_notice(test_engine, db):
    ann, bob = person(db), person(db, "bob")
    with browser(test_engine, ann) as site:
        site.get("/oauth/youtube/callback?error=access_denied")
    with browser(test_engine, bob) as site:
        assert notice(site, "youtube") == ""


def test_a_stored_reason_nobody_wrote_is_never_printed(test_engine, db):
    ann = person(db)
    db.add(ConnectFailure(user_id=ann.id, platform="youtube", reason="<b>provider words</b>"))
    db.commit()
    with browser(test_engine, ann) as site:
        said = notice(site, "youtube")
        assert "did not answer properly" in said and "provider words" not in said


def test_takeover_and_account_deletion_clear_it(test_engine, db):
    ann, bob = person(db), person(db, "bob")
    ann.is_verified = False
    for who in (ann, bob):
        db.add(ConnectFailure(user_id=who.id, platform="youtube", reason="cancelled"))
    db.commit()
    assert reclaim(db, ann)
    assert [f.user_id for f in db.query(ConnectFailure)] == [bob.id]
    delete_account(db, bob)
    assert db.query(ConnectFailure).count() == 0
