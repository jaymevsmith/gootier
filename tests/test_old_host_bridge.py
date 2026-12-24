"""Callbacks registered on the old host must finish on the new one, where the session cookie is."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def site():
    import main
    return TestClient(main.app, follow_redirects=False)      # no `with`: do not start the scheduler


def test_old_host_callback_moves_to_the_new_host_uncached(site):
    r = site.get("/oauth/linkedin/callback?code=a%2Fb&state=1:2", headers={"host": "gootier.jhomeautomation.com"})
    assert r.status_code == 302
    assert r.headers["location"] == "https://gootier.biztek.io/oauth/linkedin/callback?code=a%2Fb&state=1:2"
    assert r.headers["cache-control"] == "no-store"


def test_other_old_host_pages_still_move_for_good(site):
    r = site.get("/privacy", headers={"host": "gootier.jhomeautomation.com"})
    assert (r.status_code, r.headers["location"]) == (301, "https://gootier.biztek.io/privacy")


def test_new_host_is_left_alone(site):
    assert site.get("/health", headers={"host": "gootier.biztek.io"}).status_code == 200


def test_head_on_an_old_host_callback_is_bridged_the_same_way(site):
    r = site.head("/oauth/linkedin/callback?code=x", headers={"host": "gootier.jhomeautomation.com"})
    assert (r.status_code, r.headers["cache-control"]) == (302, "no-store")


@pytest.mark.parametrize("path", ["/oauth/facebook/data-deletion", "/oauth/facebook/deauthorize", "/webhooks/x"])
def test_old_host_posts_are_answered_where_they_land(site, path):
    """Platforms and webhooks do not follow redirects, so a POST must never get one."""
    r = site.post(path, data={"signed_request": "x"}, headers={"host": "gootier.jhomeautomation.com"})
    assert r.status_code not in (301, 302, 303, 307, 308)
    assert "location" not in r.headers
