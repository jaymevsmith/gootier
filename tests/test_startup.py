"""Two workers start at the same moment on a deploy that adds a table."""
import pytest
from sqlalchemy.exc import IntegrityError

import models


def test_the_worker_that_loses_the_race_looks_again(monkeypatch):
    calls = []

    def create_all(bind):
        calls.append(1)
        if len(calls) == 1:
            raise IntegrityError("CREATE TABLE", {}, Exception("duplicate key"))
    monkeypatch.setattr(models.Base.metadata, "create_all", create_all)
    monkeypatch.setattr(models.time, "sleep", lambda s: None)
    models._create_tables()
    assert len(calls) == 2


def test_a_real_failure_still_stops_the_start(monkeypatch):
    def create_all(bind):
        raise IntegrityError("CREATE TABLE", {}, Exception("broken"))
    monkeypatch.setattr(models.Base.metadata, "create_all", create_all)
    monkeypatch.setattr(models.time, "sleep", lambda s: None)
    with pytest.raises(IntegrityError):
        models._create_tables()
