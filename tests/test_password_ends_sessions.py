"""A new password ends every other session, and not the one that set it."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

import auth
from models import User
from tests.web_helpers import browser, person

NEW = "Fresh-pass-2"


@pytest.fixture
def site(test_engine):
    with browser(test_engine) as client:
        yield client


@pytest.fixture
def ann(db):
    user = person(db)
    user.hashed_password = auth.hash_password("Old-pass-1")
    user.reset_token, user.reset_token_expires_at = "reset-me", datetime.utcnow() + timedelta(hours=1)
    db.commit()
    return user


def works(client, token):
    client.cookies.clear()
    client.cookies.set(auth.COOKIE_NAME, token)
    return client.get("/api/social/connections").status_code == 200


def reset(client, session=None):
    client.cookies.clear()
    client.get("/login")
    csrf = next(v for k, v in client.cookies.items() if "csrf" in k.lower())
    if session:
        client.cookies.set(auth.COOKIE_NAME, session)
    return client.post("/reset-password", data={"token": "reset-me", "password": NEW, "csrf_token": csrf})


def test_changing_the_password_ends_other_sessions_only(site, db, ann):
    other = auth.create_access_token(ann.id)
    mine = auth.create_access_token(ann.id)
    site.cookies.set(auth.COOKIE_NAME, mine)
    r = site.post("/api/profile/password", json={"current_password": "Old-pass-1", "new_password": NEW})
    assert r.status_code == 200
    fresh = r.cookies[auth.COOKIE_NAME]
    assert works(site, fresh)
    assert not works(site, other) and not works(site, mine)
    db.expire_all()
    assert (ann.session_epoch, ann.reset_token) == (1, None)


def test_a_reset_ends_every_old_session_and_signs_nobody_in(site, db, ann):
    old = auth.create_access_token(ann.id)
    r = reset(site)
    assert r.status_code == 200 and auth.COOKIE_NAME not in r.cookies
    assert not works(site, old)


def test_resetting_while_signed_in_keeps_that_browser_signed_in(site, db, ann):
    mine = auth.create_access_token(ann.id)
    r = reset(site, session=mine)
    assert works(site, r.cookies[auth.COOKIE_NAME])
    assert not works(site, mine)


def test_a_reset_from_someone_elses_browser_keeps_their_session(site, db, ann):
    bob = person(db, "bob")
    theirs = auth.create_access_token(bob.id)
    r = reset(site, session=theirs)
    assert auth.COOKIE_NAME not in r.cookies and works(site, theirs)


def test_the_session_number_is_counted_in_the_database(db, ann, test_engine):
    """Two changes working from the same stale row both count."""
    other = sessionmaker(bind=test_engine, autoflush=False)()
    stale = other.get(User, ann.id)
    assert stale.session_epoch == 0
    assert auth.set_password(db, db.get(User, ann.id), NEW) == 1
    db.commit()
    assert auth.set_password(other, stale, NEW) == 2
    other.commit()
    other.close()
