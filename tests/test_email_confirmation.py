"""Confirming an address must not leave a stranger's password working."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest

import auth
from tests.test_google_takeover import account
from tests.test_unproven_accounts import reclaimed, untouched
from tests.web_helpers import browser


@pytest.fixture
def site(test_engine):
    with browser(test_engine) as client:
        yield client


def csrf(client):
    client.get("/login")
    return next(v for k, v in client.cookies.items() if "csrf" in k.lower())


def confirm(client, path="/verify-email", **data):
    token = csrf(client)
    return client.post(path, data={"token": "verify-me", "csrf_token": token, **data})


def sign_in_as(client, user):
    client.cookies.set(auth.COOKIE_NAME, auth.create_access_token(user.id))


def test_the_person_who_just_signed_up_confirms_with_one_button(site, db):
    user = account(db, verified=False)
    sign_in_as(site, user)
    assert 'name="password"' not in site.get("/verify-email?token=verify-me").text
    assert confirm(site).status_code == 200
    db.expire_all()
    assert user.is_verified and auth.verify_password("Registrant1", user.hashed_password)


@pytest.mark.parametrize("password", ["", "Wrong-pass-1"])
def test_without_that_session_the_link_alone_confirms_nothing(site, db, password):
    user = account(db, verified=False)
    assert 'name="password"' in site.get("/verify-email?token=verify-me").text
    r = confirm(site, password=password)
    assert r.status_code == 400 and auth.COOKIE_NAME not in r.cookies
    assert 'name="password"' in r.text
    untouched(db, user)


def test_being_signed_in_to_a_different_account_does_not_count(site, db):
    from tests.web_helpers import person
    user = account(db, verified=False)
    sign_in_as(site, person(db, "bob"))
    assert confirm(site).status_code == 400
    untouched(db, user)


def test_on_another_device_the_password_confirms(site, db):
    user = account(db, verified=False)
    r = confirm(site, password="Registrant1")
    assert r.status_code == 200 and auth.COOKIE_NAME in r.cookies
    db.expire_all()
    assert user.is_verified


def test_the_address_owner_who_did_not_register_can_take_the_account(site, db):
    user = account(db, verified=False)
    theirs = auth.create_access_token(user.id)
    assert "/verify-email/not-me" in site.get("/verify-email?token=verify-me").text

    r = confirm(site, "/verify-email/not-me")
    assert r.status_code == 303
    target = urlsplit(r.headers["location"])
    assert target.path == "/reset-password"
    db.expire_all()
    assert user.reset_token == parse_qs(target.query)["token"][0]
    assert not auth.verify_password("Registrant1", user.hashed_password)
    assert (user.is_verified, user.session_epoch, user.verify_token) == (True, 1, None)
    site.cookies.clear()
    site.cookies.set(auth.COOKIE_NAME, theirs)
    assert site.get("/api/social/connections").status_code == 401


def test_a_linked_account_offers_no_takeover(site, db):
    user = account(db, verified=False, jhome_sub="sub-owner")
    assert "/verify-email/not-me" not in site.get("/verify-email?token=verify-me").text
    assert confirm(site, "/verify-email/not-me").status_code == 400
    untouched(db, user)


def test_takeover_needs_a_good_link_and_a_live_account(site, db):
    user = account(db, verified=False, is_active=False)
    assert confirm(site, "/verify-email/not-me").status_code == 400
    untouched(db, user)


def test_the_confirm_page_reads_at_full_size(site, db):
    account(db, verified=False)
    page = site.get("/verify-email?token=verify-me").text
    assert not re.search(r'class="[^"]*\bsmall\b', page.split('<div class="auth-form">')[1].split("</section>")[0])
