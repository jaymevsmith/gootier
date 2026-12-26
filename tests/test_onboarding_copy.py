"""Gootier is tokens-only: the drip must never mention plans, prices or trials."""
import re
from types import SimpleNamespace

from services import onboarding

BANNED = re.compile(r"\b(plans|trial|bronze|silver|gold|paused|pick a plan)\b|\$\d", re.I)


def _user():
    return SimpleNamespace(nickname="Sam", username="sam", email="s@x.com")


def test_drip_steps_have_no_plan_or_trial_copy():
    keys = [s["key"] for s in onboarding.STEPS]
    assert "trial_ends_soon" not in keys and "trial_ended" not in keys
    for step in onboarding.STEPS:
        text, html = step["build"](_user())
        for blob in (step["subject"], text, html):
            assert not BANNED.search(blob), (step["key"], blob)


def test_welcome_email_has_no_trial_copy(monkeypatch):
    sent = {}
    monkeypatch.setattr(onboarding, "_send_one",
                        lambda to, subj, text, html: sent.update(t=text, h=html, s=subj) or True)
    onboarding.send_welcome_email(_user())
    for blob in sent.values():
        assert not BANNED.search(blob), blob


def test_welcome_email_lists_only_linkedin_as_connectable(monkeypatch):
    from types import SimpleNamespace

    from services import onboarding

    sent = {}
    monkeypatch.setattr(onboarding, "_send_one", lambda to, subject, text, html: sent.update(html=html) or True)
    monkeypatch.setattr(onboarding, "_app_url", lambda: "https://gootier.example.test")
    onboarding.send_welcome_email(SimpleNamespace(email="a@example.test", nickname="A", username="a"))

    assert "Connect your LinkedIn account" in sent["html"]
    assert "Facebook, Instagram, YouTube and TikTok are coming soon" in sent["html"]
    assert " X," not in sent["html"]
