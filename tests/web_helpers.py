"""A signed-in browser on the whole app, without starting the scheduler."""
from contextlib import contextmanager

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import auth
import main     # at the top: importing it under a patched httpx breaks other libraries
from database import get_db
from models import User

RealClient = httpx.AsyncClient
APP = "https://gootier.biztek.io"


def person(db, name="ann", **kw):
    row = User(username=name, email=f"{name}@example.com", hashed_password="x", is_active=True, is_verified=True, **kw)
    db.add(row)
    db.commit()
    return row


@contextmanager
def browser(test_engine, user=None):
    def override():
        session = sessionmaker(bind=test_engine)()
        try:
            yield session
        finally:
            session.close()

    main.app.dependency_overrides[get_db] = override
    client = TestClient(main.app, follow_redirects=False)
    if user is not None:
        client.cookies.set(auth.COOKIE_NAME, auth.create_access_token(user.id))
    try:
        yield client
    finally:
        main.app.dependency_overrides.clear()


def answer_with(monkeypatch, target, handler):
    """Make `target` (a dotted name of an httpx client factory) talk to `handler`."""
    monkeypatch.setattr(target, lambda *a, **kw: RealClient(transport=httpx.MockTransport(handler)))
