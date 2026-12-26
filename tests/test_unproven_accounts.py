"""An account nobody has proved they own is never handed on as it stands."""
import threading

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

import auth
from models import ActionLog, SocialConnection, SocialPost, User
from routes.internal_routes import resolve_or_create_gootier_user
from services import account_reclaim
from services.account_reclaim import reclaim
from tests.test_google_takeover import account

EMAIL = "ann@example.com"


def resolve(db, sub="sub-owner", **kw):
    user = resolve_or_create_gootier_user(db, jhome_sub=sub, email=EMAIL, email_verified=True,
                                          link_wallet=False, **kw)
    db.commit()
    return user


def untouched(db, user):
    db.expire_all()
    assert auth.verify_password("Registrant1", user.hashed_password)
    assert (user.is_verified, user.session_epoch, user.reset_token) == (False, 0, "reset-me")
    assert db.query(SocialConnection).one().is_active
    assert sorted(p.status for p in db.query(SocialPost)) == ["pending", "published"]


def reclaimed(db, user):
    db.expire_all()
    assert not auth.verify_password("Registrant1", user.hashed_password)
    assert (user.is_verified, user.session_epoch, user.reset_token) == (True, 1, None)
    assert not db.query(SocialConnection).one().is_active
    assert sorted(p.status for p in db.query(SocialPost)) == ["cancelled", "published"]


def test_a_vouched_caller_gets_an_unproven_account_emptied_then_linked(db):
    user = account(db, verified=False, google_sub="g-registrant")
    assert resolve(db).id == user.id
    reclaimed(db, user)
    assert (user.jhome_sub, user.google_sub) == ("sub-owner", None)


def test_the_same_linked_person_keeps_connections_and_posts(db):
    user = account(db, verified=False, jhome_sub="sub-owner")
    resolve(db)
    untouched(db, user)


def test_an_account_linked_to_someone_else_is_refused_and_left_alone(db):
    user = account(db, verified=False, jhome_sub="sub-other")
    with pytest.raises(HTTPException) as exc:
        resolve(db)
    assert exc.value.detail == {"error": "linked_elsewhere"}
    db.rollback()
    untouched(db, user)
    assert user.jhome_sub == "sub-other"


def test_nothing_is_emptied_when_the_sub_already_belongs_to_another_account(db):
    user = account(db, verified=False)
    db.add(User(username="bob", email="bob@example.com", hashed_password="x", jhome_sub="sub-owner"))
    db.commit()
    with pytest.raises(HTTPException) as exc:
        resolve(db)
    assert exc.value.detail == {"error": "linked_elsewhere"}
    db.rollback()
    untouched(db, user)


def test_an_admin_account_is_refused_before_anything_is_emptied(db):
    user = account(db, verified=False, role="admin")
    with pytest.raises(HTTPException) as exc:
        resolve(db)
    assert exc.value.status_code == 403
    db.rollback()
    untouched(db, user)


def test_a_caller_with_no_sign_in_id_is_refused_an_unproven_account(db):
    user = account(db, verified=False)
    with pytest.raises(HTTPException) as exc:
        resolve(db, sub=None)
    assert exc.value.status_code == 409 and exc.value.detail["error"] == "unverified_account"
    db.rollback()
    untouched(db, user)


def test_a_second_claim_on_a_stale_read_does_nothing(db, test_engine):
    user = account(db, verified=False)
    other = sessionmaker(bind=test_engine, autoflush=False)()
    stale = other.get(User, user.id)
    assert stale.is_verified is False

    assert reclaim(db, user, jhome_sub="sub-owner") is True
    db.add(SocialConnection(user_id=user.id, platform="x", account_name="Mine", access_token="t", is_active=True))
    db.commit()

    assert reclaim(other, stale, jhome_sub="sub-owner") is False
    assert (stale.is_verified, stale.session_epoch, stale.jhome_sub) == (True, 1, "sub-owner")
    other.close()
    assert db.query(SocialConnection).filter_by(account_name="Mine").one().is_active
    assert db.query(ActionLog).filter_by(action="ACCOUNT_RECLAIMED").count() == 1


def test_two_calls_at_the_same_moment_empty_the_account_once(db, test_engine):
    user = account(db, verified=False)
    Session = sessionmaker(bind=test_engine, autoflush=False)
    both_have_read = threading.Barrier(2)
    results, errors = [], []

    def call():
        s = Session()
        try:
            row = s.get(User, user.id)
            assert row.is_verified is False
            both_have_read.wait(timeout=10)
            results.append(reclaim(s, row, jhome_sub="sub-owner"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            s.close()

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert (errors, sorted(results)) == ([], [False, True])
    db.expire_all()
    assert user.session_epoch == 1


def test_a_failure_part_way_leaves_the_account_as_it_was(db, monkeypatch):
    user = account(db, verified=False)

    def boom(conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(account_reclaim, "erase", boom)
    with pytest.raises(RuntimeError):
        reclaim(db, user, jhome_sub="sub-owner")
    db.rollback()
    untouched(db, user)
    assert user.jhome_sub is None
