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


def test_tier_config_model_is_gone():
    import models
    assert not hasattr(models, "TierConfig")


def test_admin_plans_route_is_gone():
    from routes import admin_routes
    paths = {r.path for r in admin_routes.router.routes}
    assert not any(p.startswith("/admin/plans") or p.startswith("/api/admin/plans")
                   or p.startswith("/api/admin/tiers") for p in paths)


def test_subscription_handlers_are_gone():
    from routes import stripe_routes
    assert not hasattr(stripe_routes, "_handle_subscription_updated")
    assert not hasattr(stripe_routes, "_price_id_to_tier_key")


def _webhook_client(monkeypatch, event):
    import stripe
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import stripe_routes
    monkeypatch.setattr(stripe_routes, "_stripe_webhook_secret", lambda: "whsec_test")
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **k: event)
    app = FastAPI()
    app.include_router(stripe_routes.router)
    return TestClient(app)


def test_subscription_webhook_events_are_ignored(monkeypatch, db):
    from models import User
    u = User(username="s", email="s@x.io", hashed_password="x", role="client",
             tier="trial", stripe_customer_id="cus_1")
    db.add(u)
    db.commit()
    event = {"type": "customer.subscription.updated",
             "data": {"object": {"customer": "cus_1", "current_period_end": 2000000000,
                                 "items": {"data": [{"price": {"id": "price_x"}}]}}}}
    resp = _webhook_client(monkeypatch, event).post(
        "/webhooks/stripe", content=b"{}", headers={"stripe-signature": "sig"})
    assert resp.status_code == 200 and resp.json() == {"received": True}
    db.refresh(u)
    assert u.tier == "trial" and u.subscribed_until is None


def test_charge_refunded_still_reports_to_affiliates(monkeypatch):
    from routes import stripe_routes
    called = []
    monkeypatch.setattr(stripe_routes.affiliates, "report_refund", lambda i: called.append(i))
    event = {"type": "charge.refunded", "data": {"object": {"invoice": "in_123", "id": "ch_1"}}}
    resp = _webhook_client(monkeypatch, event).post(
        "/webhooks/stripe", content=b"{}", headers={"stripe-signature": "sig"})
    assert resp.status_code == 200
    assert called == ["in_123"]
