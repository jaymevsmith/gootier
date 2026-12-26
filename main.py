import asyncio
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

from models import init_db  # noqa: E402  (load env first)
from routes import admin_routes, auth_routes, internal_routes, media_file_routes, media_routes, meta_callback_routes, oauth_routes, post_routes, stripe_routes, web_routes
from routes.api_routes import router as api_router
from services.csrf import CSRFCookieMiddleware
from services.scheduler import scheduler_loop

logging.basicConfig(level=logging.INFO)
# At INFO it logs every request URL, and Meta takes the app secret and access
# tokens in the query string.
logging.getLogger("httpx").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(scheduler_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Gootier", lifespan=lifespan)


OLD_HOST = "gootier.jhomeautomation.com"
NEW_HOST = "https://gootier.biztek.io"


@app.middleware("http")
async def redirect_old_domain(request, call_next):
    """Moves GET/HEAD visitors from the old host to the new one.

    OAuth callbacks registered on the old host come through here too. The
    session cookie is host-only, so a callback handled on the old host is
    always signed out. Those get a 302 that must never be cached: the URL holds
    a one-time code. The token exchange still sends the registered old-host
    redirect_uri, which the platforms only compare as text."""
    host = request.headers.get("host", "").split(":")[0].lower()
    if host == OLD_HOST and request.method in ("GET", "HEAD"):
        target = NEW_HOST + request.url.path
        if request.url.query:
            target += f"?{request.url.query}"
        if request.url.path.startswith("/oauth/"):
            return RedirectResponse(target, status_code=302,
                                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        return RedirectResponse(target, status_code=301)
    return await call_next(request)


origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.add_middleware(CSRFCookieMiddleware)

app.mount("/static", StaticFiles(directory="static"), name="static")

app.include_router(auth_routes.router)
app.include_router(web_routes.router)
app.include_router(oauth_routes.router)
app.include_router(stripe_routes.router)
app.include_router(admin_routes.router)
app.include_router(media_routes.router)
app.include_router(media_file_routes.router)
app.include_router(meta_callback_routes.router)
app.include_router(post_routes.router)
app.include_router(internal_routes.router)
app.add_exception_handler(internal_routes.MissingZoneRefusal, internal_routes.missing_zone_response)
app.include_router(api_router)


@app.get("/health")
async def health():
    return {"status": "ok"}
