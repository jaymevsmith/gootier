"""Remembers the page someone wanted while they sign in, whichever way they do it."""
import os
from urllib.parse import quote, unquote

from fastapi import Request
from fastapi.responses import RedirectResponse

from services.token_wallet import safe_return_to

COOKIE = "gootier_next"


def remember(response: RedirectResponse, path: str) -> None:
    response.set_cookie(COOKIE, quote(path, safe=""), max_age=1800, httponly=True, samesite="lax", path="/",
                        secure=os.getenv("ENV", "").lower() in {"prod", "production"})


def sign_in_first(request: Request) -> RedirectResponse:
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    response = RedirectResponse(url="/login", status_code=303)
    remember(response, path)
    return response


def signed_in_redirect(request: Request) -> RedirectResponse:
    """Back to the page they wanted, else the dashboard. Only same-site paths survive."""
    wanted = safe_return_to(unquote(request.cookies.get(COOKIE, "")))
    response = RedirectResponse(url=wanted or "/dashboard", status_code=303)
    response.delete_cookie(COOKIE, path="/")
    return response
