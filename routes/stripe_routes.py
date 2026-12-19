import logging
from urllib.parse import quote
import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from display import install_filters
from models import User
from services.affiliates import affiliates
from services.env_config import get_env

logger = logging.getLogger("gootier.stripe")

router = APIRouter()
templates = install_filters(Jinja2Templates(directory="templates"))


def _stripe_secret() -> str: return get_env("STRIPE_SECRET_KEY", "")
def _stripe_webhook_secret() -> str: return get_env("STRIPE_WEBHOOK_SECRET", "")
def _app_url() -> str: return get_env("APP_URL", "http://localhost:8000").rstrip("/")


def _ensure_stripe_key() -> str:
    key = _stripe_secret()
    if not key:
        raise HTTPException(status_code=503, detail="Stripe is not configured")
    stripe.api_key = key
    return key

# ------------------------------ Pages ------------------------------ #

def _balance_state(display_value):
    """normal | low | zero | unknown. Computed here so the thresholds live in one place."""
    if display_value is None:
        return "unknown"
    if display_value == 0:
        return "zero"
    if display_value < 100:
        return "low"
    return "normal"


@router.get("/billing")
async def billing_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from services.env_config import get_env
    from services.token_wallet import safe_return_to, wallet_status_or_none
    # This page is the one a customer reaches FOR the balance, and the one they
    # are sent to when they run out -- a 500 here on a Token Service blip is the
    # worst possible place for one. None (unknown) renders as an em-dash.
    st = wallet_status_or_none(db, user)
    return templates.TemplateResponse(request, "billing.html", {
        "user": user,
        "token_balance_display": None if st is None else st.get("balance_display"),
        "return_to": safe_return_to(request.query_params.get("return_to")),
        "token_service_url": get_env("TOKEN_SERVICE_URL", "https://jhome-token-service-production.up.railway.app"),
        "token_service_app_slug": "gootier",
    })


@router.get("/api/billing/tokens")
async def billing_tokens_balance(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Balance for the badge: {"balance_display", "state"}. Unknown (Token
    Service unreachable) is a 200 with null, never zero."""
    from services.token_wallet import wallet_status_or_none
    st = wallet_status_or_none(db, user)
    shown = None if st is None else st.get("balance_display")
    return {"balance_display": shown, "state": _balance_state(shown)}


# ------------------------------ Checkout ------------------------------ #

@router.post("/api/billing/tokens/checkout")
async def create_tokens_checkout(
    payload: dict,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    bundle_name = payload.get("bundle_name")
    if not bundle_name:
        raise HTTPException(status_code=400, detail="bundle_name is required")

    from services.token_wallet import ensure_wallet, safe_return_to

    import httpx
    return_to = safe_return_to(payload.get("return_to"))
    base_url = get_env("TOKEN_SERVICE_URL", "https://jhome-token-service-production.up.railway.app")
    try:
        wallet_id = ensure_wallet(db, user)
        success_url = f"{_app_url()}/billing?credits_added=1"
        if return_to:
            success_url += "&return_to=" + quote(return_to, safe="")
        resp = httpx.post(
            f"{base_url}/checkout",
            headers={"X-API-Key": get_env("TOKEN_SERVICE_API_KEY", "")},
            json={
                "wallet_id": wallet_id,
                "bundle_name": bundle_name,
                "success_url": success_url,
                "cancel_url": f"{_app_url()}/billing?credits_cancelled=1",
            },
            timeout=10,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "tokens checkout failed (JTS unreachable or ensure_wallet error): user=%s bundle_name=%s",
            user.id, bundle_name,
        )
        raise HTTPException(status_code=502, detail="Could not start checkout")

    if resp.status_code != 200:
        logger.error(
            "tokens checkout non-200 from JTS: user=%s bundle_name=%s status=%s body=%s",
            user.id, bundle_name, resp.status_code, resp.text[:500],
        )
        raise HTTPException(status_code=502, detail="Could not start checkout")
    return {"checkout_url": resp.json()["checkout_url"]}


# ------------------------------ Webhook ------------------------------ #

@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    webhook_secret = _stripe_webhook_secret()
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Stripe webhook not configured")
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, signature, webhook_secret)
    except (ValueError, stripe.error.SignatureVerificationError) as e:
        raise HTTPException(status_code=400, detail=f"Invalid webhook: {e}")

    # Tokens only: subscription and checkout events are ignored (200). Token
    # purchases are handled by the Token Service's own webhook.
    etype = event["type"]
    obj = event["data"]["object"]

    if etype == "charge.refunded":
        _handle_charge_refunded(db, obj)

    return JSONResponse({"received": True})


def _handle_charge_refunded(db: Session, charge_obj: dict) -> None:
    """Report the refund to Jhome Affiliates.

    Affiliate-hub reporting only; no tier or credit reversal (there are no tiers).
    """
    invoice_id = charge_obj.get("invoice") or charge_obj.get("id") or ""
    if invoice_id:
        affiliates.report_refund(invoice_id)
