"""The one place that knows Meta's Graph version, token exchange and error codes."""
from typing import Optional
from urllib.parse import urlsplit

import httpx

VERSION = "v27.0"   # released 2026-11-04; review yearly, a version lives about two years
GRAPH = f"https://graph.facebook.com/{VERSION}"
DIALOG = f"https://www.facebook.com/{VERSION}/dialog/oauth"

SCOPES = ("pages_show_list", "pages_read_engagement", "pages_manage_posts",
          "business_management", "instagram_basic", "instagram_content_publish")
FACEBOOK_NEEDS = {"pages_show_list", "pages_read_engagement", "pages_manage_posts"}


async def long_lived_user_token(client: httpx.AsyncClient, *, app_id: str, app_secret: str,
                                code: str, redirect_uri: str) -> str:
    """Code -> short user token -> 60-day user token. Page tokens read with the
    60-day token have no expiry date; ones read with the short token die in hours."""
    first = await client.get(f"{GRAPH}/oauth/access_token", params={
        "client_id": app_id, "client_secret": app_secret, "redirect_uri": redirect_uri, "code": code})
    first.raise_for_status()
    second = await client.get(f"{GRAPH}/oauth/access_token", params={
        "grant_type": "fb_exchange_token", "client_id": app_id, "client_secret": app_secret,
        "fb_exchange_token": first.json()["access_token"]})
    second.raise_for_status()
    return second.json()["access_token"]


async def granted_scopes(client: httpx.AsyncClient, token: str) -> set[str]:
    resp = await client.get(f"{GRAPH}/me/permissions", params={"access_token": token})
    resp.raise_for_status()
    return {p["permission"] for p in resp.json().get("data", []) if p.get("status") == "granted"}


async def user_id(client: httpx.AsyncClient, token: str) -> str:
    resp = await client.get(f"{GRAPH}/me", params={"fields": "id", "access_token": token})
    resp.raise_for_status()
    return resp.json()["id"]


async def list_pages(client: httpx.AsyncClient, token: str) -> list[dict]:
    """Every Page the person can post to, across result pages."""
    pages, url = [], f"{GRAPH}/me/accounts"
    params: Optional[dict] = {"access_token": token, "limit": 100,
                              "fields": "id,name,access_token,tasks,instagram_business_account{id,username}"}
    for _ in range(20):
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        body = resp.json()
        pages += body.get("data") or []
        url, params = (body.get("paging") or {}).get("next"), None
        if not url or urlsplit(url).hostname != "graph.facebook.com":
            break
    return [p for p in pages if p.get("access_token") and "CREATE_CONTENT" in (p.get("tasks") or [])]


def error_of(resp: httpx.Response) -> tuple[int, int]:
    try:
        err = resp.json().get("error") or {}
        return int(err.get("code") or 0), int(err.get("error_subcode") or 0)
    except (ValueError, AttributeError, TypeError):
        return 0, 0
