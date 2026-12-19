"""Gootier is tokens-only: no plans, tiers or quotas gate any feature."""
import json


def test_client_role_has_all_marketing_perms(db):
    from models import _seed_role_configs, RoleConfig
    _seed_role_configs(db)
    perms = db.query(RoleConfig).filter_by(role="client").one().perms_dict()
    for k in ("marketing.view", "marketing.social_connect", "marketing.social_post",
              "marketing.email_blast", "marketing.ai_generate"):
        assert perms[k] is True


def test_seed_overwrites_an_explicit_false_for_client(db):
    from models import _seed_role_configs, RoleConfig
    db.add(RoleConfig(role="client", perms_json=json.dumps({"marketing.email_blast": False})))
    db.commit()
    _seed_role_configs(db)
    assert db.query(RoleConfig).filter_by(role="client").one().perms_dict()["marketing.email_blast"] is True


def test_permissions_ignore_tier(db):
    from auth import _load_permissions
    from models import _seed_role_configs, User
    _seed_role_configs(db)
    u = User(username="t", email="t@x.io", hashed_password="x", role="client", tier="trial")
    db.add(u)
    db.commit()
    _load_permissions(db, u)
    assert u.perm("marketing.email_blast")


def test_quotas_module_is_gone():
    import importlib.util
    assert importlib.util.find_spec("services.quotas") is None
