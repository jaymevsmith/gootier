# Gootier tokens only — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Gootier bills only through the Token Service: no plans, tiers, quotas or subscriptions; every feature open; AI, media and email blasts metered; house 402 flow, token badge, and MCP-route metering for the MCP Server's Gootier tools.

**Spec:** `docs/superpowers/specs/2026-12-19-gootier-tokens-only-design.md` (approved 2026-12-19). Read it first; section numbers below (§4.2 etc.) point into it.

**Architecture:** One spend gate (`require_tokens`) and one debit (`debit_after_success`, now with `service`/`summary`) in `services/token_wallet.py`, used by every billable route, web and `/internal/mcp/*`. Plans are deleted from code (columns left in the DB, unused). Front end gets the fleet token badge, a balance JSON endpoint and a 402 interceptor.

**Tech stack:** FastAPI, SQLAlchemy, Jinja2, httpx, pytest. Tests: `PYTHONPATH=. pytest tests/ -q`.

**House rules for every task (include in every subagent brief):**
- User-facing copy says "AI", never a vendor or model name. Never put the company name inside a product name.
- Token counts shown compactly through `display.format_tokens` / the `|tokens` filter (`250`, `2K`, `20M`), never thousands separators.
- Gootier is an Integrated SaaS App, not a Backoffice Service: keep Gootier's own look; do NOT apply the Backoffice console look or group accents.
- Never touch Stripe (dashboard or API). Never `railway up`; merging to `main` is the deploy.
- Secrets: never print `.env` values; set new env values on Railway / `/admin/env`, not in files.

---

## Task 0: Branch

The design branch `claude/tokens-only-billing-design-247369` carries 5 old unmerged commits (`6cd5c89` auth-kit restyle + `token-guard.js`, and 4 STATUS.md commits) that are NOT part of this work. Do not build on it.

- [ ] **Step 1:** From the Gootier repo, create the build branch from `origin/main`:

```bash
git fetch origin
git worktree add ../gootier-tokens-only -b feat/tokens-only origin/main
cd ../gootier-tokens-only
git cherry-pick <spec commit> <plan commit>   # the two docs commits from the design branch (git log claude/tokens-only-billing-design-247369 -- docs/superpowers)
```

- [ ] **Step 2:** Baseline: `PYTHONPATH=. pytest tests/ -q` — record the pass count (expected ~199 passed).

---

## Task 1: Token Service client returns the balance with the wallet

`POST /wallets` already returns `{"wallet_id","balance_tokens","balance_display"}` and links the customer group. Use it as the one call for "link + read balance".

**Files:** Modify `services/jts_client.py`; Test `tests/test_jts_client.py`

- [ ] **Step 1: Failing test** (add to `tests/test_jts_client.py`, using the file's existing `httpx.MockTransport` pattern):

```python
def test_wallet_status_returns_id_and_balances():
    def handler(request):
        assert request.url.path == "/wallets"
        return httpx.Response(200, json={"wallet_id": 7, "balance_tokens": 250_000,
                                          "balance_display": 250})
    c = JTSClient(base_url="http://jts", api_key="k", transport=httpx.MockTransport(handler))
    assert c.wallet_status("1", "a@b.c", customer_ref="sub") == {
        "wallet_id": 7, "balance_tokens": 250_000, "balance_display": 250}
```

- [ ] **Step 2:** Run `PYTHONPATH=. pytest tests/test_jts_client.py -q` → FAIL (`wallet_status` missing).
- [ ] **Step 3: Implement** in `JTSClient`:

```python
    def wallet_status(self, external_user_id: str, email: str = "",
                      customer_ref: Optional[str] = None) -> dict:
        """POST /wallets: get-or-create, apply customer_ref grouping, and return
        {"wallet_id", "balance_tokens", "balance_display"} in one round trip."""
        payload = {"external_user_id": external_user_id, "email": email}
        if customer_ref:
            payload["customer_ref"] = customer_ref
        resp = self._client.post(f"{self.base_url}/wallets", headers=self._headers(), json=payload)
        if resp.status_code != 200:
            raise JTSError(f"wallet_status failed: {resp.status_code} {resp.text}")
        body = resp.json()
        return {"wallet_id": int(body["wallet_id"]),
                "balance_tokens": int(body["balance_tokens"]),
                "balance_display": int(body["balance_display"])}

    def ensure_wallet(self, external_user_id: str, email: str = "",
                      customer_ref: Optional[str] = None) -> int:
        return self.wallet_status(external_user_id, email, customer_ref)["wallet_id"]
```

Also add `service` / `summary` to `debit` — it already forwards `**usage` into the JSON body, so no change is needed there; just confirm by test in Task 3.
- [ ] **Step 4:** Tests pass (existing `ensure_wallet` tests must still pass; if a mock returns only `wallet_id`, make `wallet_status` tolerate missing balance keys by using `body.get(...)` and returning `None` for them, and make `ensure_wallet` only read `wallet_id`).
- [ ] **Step 5:** Commit `feat: JTSClient.wallet_status returns balance with the wallet`.

---

## Task 2: `require_tokens` — the house spend gate (§4.2)

**Files:** Modify `services/token_wallet.py`; Test `tests/test_token_wallet.py`

- [ ] **Step 1: Failing tests** (append; extend `FakeJTSClient` with `wallet_status`):

```python
# in FakeJTSClient:
    def wallet_status(self, external_user_id, email="", customer_ref=None):
        self.ensure_wallet_calls.append((external_user_id, customer_ref))
        if self.raise_on_ensure_wallet is not None:
            raise self.raise_on_ensure_wallet
        return {"wallet_id": 999, "balance_tokens": self.balance,
                "balance_display": round(self.balance / 1000)}


def test_require_tokens_passes_when_enough(db, monkeypatch):
    monkeypatch.setattr(token_wallet, "_client", lambda: FakeJTSClient(balance=500_000))
    token_wallet.require_tokens(db, _user(db), 100_000, return_to="/ai-builder")


def test_require_tokens_402_house_body_on_definite_shortfall(db, monkeypatch):
    monkeypatch.setattr(token_wallet, "_client", lambda: FakeJTSClient(balance=120_000))
    with pytest.raises(HTTPException) as exc:
        token_wallet.require_tokens(db, _user(db), 500_000, return_to="/ai-builder")
    assert exc.value.status_code == 402
    d = exc.value.detail
    assert d["error"] == "insufficient_tokens"
    assert d["purchase_url"] == "/billing"
    assert d["balance_display"] == 120 and d["required_display"] == 500
    assert d["return_to"] == "/ai-builder"
    assert d["message"] == "This needs about 500 tokens; you have 120."


def test_require_tokens_fails_open_when_token_service_down(db, monkeypatch):
    monkeypatch.setattr(token_wallet, "_client",
                        lambda: FakeJTSClient(raise_on_ensure_wallet=JTSError("down")))
    token_wallet.require_tokens(db, _user(db), 10**12, return_to="/x")  # no raise


def test_require_tokens_fails_open_on_transport_error(db, monkeypatch):
    monkeypatch.setattr(token_wallet, "_client",
                        lambda: FakeJTSClient(raise_on_ensure_wallet=RuntimeError("dns")))
    token_wallet.require_tokens(db, _user(db), 10**12, return_to="/x")


@pytest.mark.parametrize("bad", ["https://evil.com", "//evil.com", "javascript:x", "", None])
def test_require_tokens_drops_unsafe_return_to(db, monkeypatch, bad):
    monkeypatch.setattr(token_wallet, "_client", lambda: FakeJTSClient(balance=0))
    with pytest.raises(HTTPException) as exc:
        token_wallet.require_tokens(db, _user(db), 1000, return_to=bad)
    assert "return_to" not in exc.value.detail


def test_require_tokens_message_is_compact(db, monkeypatch):
    monkeypatch.setattr(token_wallet, "_client", lambda: FakeJTSClient(balance=1_500_000))
    with pytest.raises(HTTPException) as exc:
        token_wallet.require_tokens(db, _user(db), 20_000_000, return_to="/x")
    assert exc.value.detail["message"] == "This needs about 20K tokens; you have 1.5K."


def test_require_tokens_uses_given_purchase_url(db, monkeypatch):
    monkeypatch.setattr(token_wallet, "_client", lambda: FakeJTSClient(balance=0))
    with pytest.raises(HTTPException) as exc:
        token_wallet.require_tokens(db, _user(db), 1000, return_to=None,
                                    purchase_url="https://backoffice.example/billing")
    assert exc.value.detail["purchase_url"] == "https://backoffice.example/billing"


def test_wallet_status_or_none_links_customer_ref(db, monkeypatch):
    fake = FakeJTSClient()
    monkeypatch.setattr(token_wallet, "_client", lambda: fake)
    u = _user(db); u.jhome_sub = "sub-9"; db.commit()
    token_wallet.wallet_status_or_none(db, u)
    assert fake.ensure_wallet_calls[-1] == (str(u.id), "sub-9")
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3: Implement** in `services/token_wallet.py` (keep `ensure_wallet`, `link_wallet_to_customer`, `balance_tokens`, `balance_tokens_or_none`, `debit_after_success`; **delete `check_sufficient`** after Task 4/5 have replaced all callers — leave it until then):

```python
from display import format_tokens


def to_display(raw_tokens: int) -> int:
    """Same conversion the Token Service's balance_display uses."""
    return round(raw_tokens / 1000)


def safe_return_to(value: Optional[str]) -> Optional[str]:
    """Only a same-site relative path survives ("/x", never "//x" or a scheme)."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return None
    return value


def wallet_status_or_none(db: Session, user: User) -> Optional[dict]:
    """One POST /wallets: ensures the wallet, applies customer_ref grouping
    (shared Backoffice wallet), returns balances. None = unknown (Token
    Service unreachable or erroring) -- never 'zero'."""
    try:
        st = _client().wallet_status(str(user.id), email=user.email,
                                     customer_ref=user.jhome_sub)
    except Exception:
        log.warning("wallet status unavailable: user=%s", user.id, exc_info=True)
        return None
    if user.jts_wallet_id is None:
        user.jts_wallet_id = st["wallet_id"]
        db.commit()
    return st


def require_tokens(db: Session, user: User, estimated_tokens: int, *,
                   return_to: Optional[str], purchase_url: Optional[str] = None) -> None:
    """Pre-flight spend gate (house rule). Raises 402 ONLY on a definite
    shortfall; an unknown balance lets the work proceed (fail open)."""
    st = wallet_status_or_none(db, user)
    if st is None or st.get("balance_tokens") is None:
        return
    if st["balance_tokens"] >= estimated_tokens:
        return
    have = st.get("balance_display")
    if have is None:
        have = to_display(st["balance_tokens"])
    need = to_display(estimated_tokens)
    detail = {
        "error": "insufficient_tokens",
        "purchase_url": purchase_url or "/billing",
        "balance_display": have,
        "required_display": need,
        "message": f"This needs about {format_tokens(need)} tokens; you have {format_tokens(have)}.",
    }
    rt = safe_return_to(return_to)
    if rt:
        detail["return_to"] = rt
    raise HTTPException(status_code=402, detail=detail)
```

- [ ] **Step 4:** Tests pass.
- [ ] **Step 5:** Commit `feat: require_tokens, the fail-open house spend gate`.

---

## Task 3: Every debit names Gootier and says what was done

**Files:** Modify `services/token_wallet.py` (`debit_after_success`), `routes/media_routes.py` (4 debit sites: ~L395, ~L713, ~L813, ~L979, ~L1117); Test `tests/test_token_wallet.py`, `tests/test_media_routes_mark_failed.py` if it asserts debit kwargs.

- [ ] **Step 1: Failing test:**

```python
def test_debit_sends_service_and_summary(db, monkeypatch):
    fake = FakeJTSClient()
    monkeypatch.setattr(token_wallet, "_client", lambda: fake)
    token_wallet.debit_after_success(db, _user(db), "fal-veo-3.1", "gootier-mediajob-1",
                                     summary="AI video, 8s", units=8)
    call = fake.debit_calls[-1]
    assert call["service"] == "Gootier" and call["summary"] == "AI video, 8s"
    assert call["units"] == 8
```

- [ ] **Step 2:** FAIL (`summary` unexpected / missing `service`).
- [ ] **Step 3:** Change the signature to make `summary` required keyword-only and always send `service`:

```python
SERVICE_NAME = "Gootier"

def debit_after_success(db: Session, user: User, model_key: str, request_id: str,
                        *, summary: str, **usage) -> Optional[dict]:
    ...
        return _client().debit(wallet_id, model_key, request_id,
                               service=SERVICE_NAME, summary=summary[:120], **usage)
```

(Body otherwise unchanged; keep every except branch.) Update each existing call site with its summary, built from what was done (no model or vendor names):
- image job: `summary="AI image"`
- video job: `summary=f"AI video, {seconds}s"` (the billed seconds the call already uses)
- narration: `summary=f"AI narration, {format_tokens(chars)} chars"`
- music: `summary=f"AI music, {seconds}s"`
- compose plan: `summary="AI video plan"`
- After each successful debit nothing else changes (front end dispatches the refresh event, Task 9).
- [ ] **Step 4:** `PYTHONPATH=. pytest tests/ -q` — all pass (fix any test fakes whose `debit` signature lacks `**usage` absorption of `service`/`summary`).
- [ ] **Step 5:** Commit `feat: debits carry service and a one-line summary`.

---

## Task 4: Meter the AI campaign builder (web + MCP)

**Files:** Modify `services/ai_generator.py` (`generate_campaign`), `routes/api_routes.py` (`/ai/generate`), `routes/internal_routes.py` (`draft-campaign`), `services/media.py` (estimate constant); Tests `tests/test_ai_generator_plan_video_compose.py` (pattern), new `tests/test_ai_generate_billing.py`, `tests/test_internal_mcp_routes.py`.

- [ ] **Step 1: Check the rate key.** Find the Token Service rate for the model `generate_campaign` calls (`ai_generator.DEFAULT_MODEL`) and the one `compose_ai_plan` debits (`anthropic-sonnet-5`): in the Token Service repo `git grep -n "anthropic-sonnet" origin/main -- scripts app`. Put the matching key in one constant in `services/ai_generator.py`:

```python
# Token Service rate key for DEFAULT_MODEL. Must name the model actually called.
DEFAULT_MODEL_RATE_KEY = "anthropic-sonnet-5"   # confirm against the rate card; change both together
```

and use it in `compose_ai_plan` too (replace the literal). If the rate card has no key for `DEFAULT_MODEL`, change `DEFAULT_MODEL` to the model the rate key names, and note it in HANDOFF.
- [ ] **Step 2: Failing test** that `generate_campaign` returns `_usage` (copy the fake-Anthropic pattern from `tests/test_ai_generator_plan_video_compose.py`):

```python
def test_generate_campaign_returns_usage(monkeypatch):
    # fake client whose messages.create returns content=[text block '{"items": []}'],
    # usage=SimpleNamespace(input_tokens=1200, output_tokens=800)
    out = ai_generator.generate_campaign(plan="a plan with words", count=1)
    assert out["_usage"] == {"input_tokens": 1200, "output_tokens": 800}
```

- [ ] **Step 3:** Implement: in `generate_campaign` capture `usage = {"input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens}` and return `{**parsed, "_usage": usage}` from both parse branches.
- [ ] **Step 4: Failing route tests** (`tests/test_ai_generate_billing.py`): build a FastAPI app with `api_routes.router`, override `get_current_user` with a `client`-role user, monkeypatch `routes.api_routes.generate_campaign` to return `{"items":[{}]*5, "_usage": {...}}`, and monkeypatch `services.token_wallet._client` with a fake. Assert:
  - enough balance → 200, response has no `_usage` key, one debit with `model_key=DEFAULT_MODEL_RATE_KEY`, `summary="AI campaign draft, 5 items"`, input/output tokens forwarded;
  - balance 0 → 402 with `error == "insufficient_tokens"` and `return_to == "/ai-builder"` (use the real page path of `templates/ai_builder.html`'s route; check `web_routes.py`), and `generate_campaign` NOT called;
  - generation raises → 502, no debit.
- [ ] **Step 5: Implement** `/ai/generate`:

```python
CAMPAIGN_ESTIMATE_TOKENS = 40_000   # same conservative pre-flight as compose_ai_plan

@router.post("/ai/generate")
async def ai_generate(payload: CampaignGenerateRequest,
                      user: User = Depends(require_perm("marketing.ai_generate")),
                      db: Session = Depends(get_db)):
    from services.token_wallet import require_tokens, debit_after_success
    from services.ai_generator import DEFAULT_MODEL_RATE_KEY
    require_tokens(db, user, CAMPAIGN_ESTIMATE_TOKENS, return_to="/ai-builder")
    try:
        result = generate_campaign(plan=payload.plan, schedule=payload.schedule,
                                   count=payload.count, channels=payload.channels)
    except Exception:
        log.exception("ai generate failed for user %s", user.id)
        raise HTTPException(status_code=502, detail="AI generation failed, please try again.")
    usage = result.pop("_usage", None) or {}
    n = len(result.get("items", []))
    debit_after_success(db, user, DEFAULT_MODEL_RATE_KEY,
                        f"gootier-aicampaign-{secrets.token_urlsafe(12)}",
                        summary=f"AI campaign draft, {n} items", **usage)
    log_action(db, user, "AI_GENERATE", "Campaign", detail=f"Generated {n} item(s)")
    return result
```

(Also stop relaying raw exception text in the 502, matching the MCP route. Remove `check_and_raise` here; Task 6 removes the import.) Add `"gootier-aicampaign-"` → "Gootier" to the Token Service's `app/activity.py` prefix list in Task 10.
- [ ] **Step 6:** Same in `/internal/mcp/draft-campaign` (Task 8 adds the purchase URL and wallet link; here: `require_tokens(..., return_to=None)` before `generate_campaign`, pop `_usage`, debit with the same summary, return without `_usage`). Add the MCP test: success debits once with the summary; balance 0 → 402 `insufficient_tokens`.
- [ ] **Step 7:** All tests pass. Commit `feat: meter the AI campaign builder`.

---

## Task 5: Meter email blasts per recipient (§4.3)

**Files:** Create `services/blast_billing.py`; Modify `services/media.py` (tables), `routes/api_routes.py` (`/email-blasts`, `/ai/schedule`), `routes/internal_routes.py` (`schedule-email-blast`), `services/scheduler.py`, `models.py` (`KNOWN_ENV_KEYS`); Test new `tests/test_blast_billing.py`.

- [ ] **Step 1:** Add to `services/media.py`: `JTS_RATE_KEY["email-recipient"] = "gootier-email-recipient"` and `JTS_PRICE_PER_UNIT_USD["email-recipient"] = 0.001`.
- [ ] **Step 2: Failing tests** for the helper:

```python
from services import blast_billing

def test_estimate_scales_with_recipients():
    assert blast_billing.estimate_tokens_for(1000) == blast_billing.estimate_tokens_for(1) * 1000

def test_cap_default_and_override(db, monkeypatch):
    assert blast_billing.max_recipients(db) == 25_000
    monkeypatch.setattr("services.blast_billing.get_env",
                        lambda k, d="", db=None: "100" if k == "MAX_BLAST_RECIPIENTS" else d)
    assert blast_billing.max_recipients(db) == 100

def test_check_cap_raises_plain_safety_message(db):
    with pytest.raises(HTTPException) as exc:
        blast_billing.check_cap(db, 25_001)
    assert exc.value.status_code == 400
    assert exc.value.detail == {"error": "too_many_recipients",
                                "message": "A single blast can go to at most 25K recipients."}

def test_debit_sent_uses_sent_count_and_summary(db, monkeypatch):
    calls = []
    monkeypatch.setattr("services.blast_billing.debit_after_success",
                        lambda *a, **k: calls.append((a, k)))
    blast_billing.debit_sent(db, user, blast_id=7, sent=240)
    (args, kw), = calls
    assert args[2] == "gootier-email-recipient" and args[3] == "gootier-blast-7"
    assert kw["units"] == 240 and kw["summary"] == "Email blast, 240 recipients"

def test_debit_sent_skips_zero(db, monkeypatch):
    calls = []
    monkeypatch.setattr("services.blast_billing.debit_after_success",
                        lambda *a, **k: calls.append(1))
    blast_billing.debit_sent(db, user, blast_id=7, sent=0)
    assert calls == []
```

(`user` = a committed `User` built like `_user(db)` in `tests/test_token_wallet.py`.)
- [ ] **Step 3: Implement** `services/blast_billing.py`:

```python
"""Email blast metering: one Token Service unit per recipient actually sent."""
from fastapi import HTTPException
from sqlalchemy.orm import Session

from display import format_tokens
from models import User
from services.env_config import get_env
from services.media import JTS_RATE_KEY, estimate_tokens
from services.token_wallet import debit_after_success

RATE = "email-recipient"
DEFAULT_MAX_RECIPIENTS = 25_000


def estimate_tokens_for(recipients: int) -> int:
    return estimate_tokens(RATE, units=recipients)


def max_recipients(db: Session | None = None) -> int:
    raw = get_env("MAX_BLAST_RECIPIENTS", "", db=db)
    try:
        return int(raw) if raw else DEFAULT_MAX_RECIPIENTS
    except ValueError:
        return DEFAULT_MAX_RECIPIENTS


def check_cap(db: Session, recipients: int) -> None:
    cap = max_recipients(db)
    if recipients > cap:
        raise HTTPException(status_code=400, detail={
            "error": "too_many_recipients",
            "message": f"A single blast can go to at most {format_tokens(cap)} recipients."})


def debit_sent(db: Session, user: User, *, blast_id: int, sent: int) -> None:
    if sent <= 0:
        return
    debit_after_success(db, user, JTS_RATE_KEY[RATE], f"gootier-blast-{blast_id}",
                        summary=f"Email blast, {sent} recipients", units=sent)
```

(`format_tokens` on a recipient count is only used for the compact cap in copy; the summary uses the plain integer because summaries are recipients, not tokens.)
Register `("MAX_BLAST_RECIPIENTS", "billing", False, False, "Safety ceiling on recipients in one email blast. Same for everyone; not a plan limit.")` in `KNOWN_ENV_KEYS`.
- [ ] **Step 4: Wire it** (and remove the quota calls there):
  - `/email-blasts`: `check_cap(db, len(payload.recipients))`, `require_tokens(db, user, estimate_tokens_for(len(payload.recipients)), return_to="/blasts")` before creating the row; after an immediate send, `debit_sent(db, user, blast_id=blast.id, sent=sent)`.
  - `/ai/schedule`: replace the `marketing.email_blast` "paid plan" 403 and the recipient quota with `check_cap` and add `estimate_tokens_for(len(payload.recipients)) * new_blasts` to the existing `total_estimated_tokens` pre-flight, which now calls `require_tokens(..., return_to="/ai-builder")`.
  - MCP `schedule-email-blast`: `check_cap` (its `recipient_cap_exceeded` becomes `too_many_recipients`), `require_tokens(..., return_to=None)` (Task 8 adds the purchase URL), `debit_sent` after an immediate send.
  - `services/scheduler.py` due-blast loop: after `send_blast_email`, `owner = db.query(User).get(blast.user_id)` and, if found, `debit_sent(db, owner, blast_id=blast.id, sent=sent)`. Debit never raises, so a Token Service outage cannot stop the scheduler.
- [ ] **Step 5: Route tests** in `tests/test_blast_billing.py`: immediate blast of 3 recipients debits `units=3` once; scheduled blast debits nothing at creation; scheduler tick sending 2 of 3 debits `units=2`; 25,001 recipients → 400 `too_many_recipients`; balance 0 → 402.
- [ ] **Step 6:** Replace the remaining `check_sufficient` callers (media routes, `/ai/schedule`, `/api/.../compose`) with `require_tokens`, each with its page's `return_to` (`/studio`, `/assets`, `/ai-builder`, `/compose` — read the route that renders the page to get the path). Then delete `check_sufficient` and its tests. `grep -rn check_sufficient routes services` must be empty.
- [ ] **Step 7:** All tests pass. Commit `feat: meter email blasts per recipient; fail-open spend gate everywhere`.

---

## Task 6: Remove quotas and plan permissions — every feature open (§4.1)

**Files:** Delete `services/quotas.py`; Modify `auth.py`, `models.py` (`_seed_role_configs`), `routes/api_routes.py`, `routes/internal_routes.py`, `routes/oauth_routes.py`, `routes/web_routes.py`, `templates/dashboard.html`, `templates/base.html`; Tests.

- [ ] **Step 1: Failing tests** (new `tests/test_no_plans.py`):

```python
def test_client_role_has_all_marketing_perms(db):
    from models import _seed_role_configs, RoleConfig
    _seed_role_configs(db)
    perms = db.query(RoleConfig).filter_by(role="client").one().perms_dict()
    for k in ("marketing.view", "marketing.social_connect", "marketing.social_post",
              "marketing.email_blast", "marketing.ai_generate"):
        assert perms[k] is True

def test_seed_overwrites_an_explicit_false_for_client(db):
    from models import _seed_role_configs, RoleConfig
    import json
    db.add(RoleConfig(role="client", perms_json=json.dumps({"marketing.email_blast": False})))
    db.commit()
    _seed_role_configs(db)
    assert db.query(RoleConfig).filter_by(role="client").one().perms_dict()["marketing.email_blast"] is True

def test_permissions_ignore_tier(db):
    from auth import _load_permissions
    from models import _seed_role_configs, User
    _seed_role_configs(db)
    u = User(username="t", email="t@x.io", hashed_password="x", role="client", tier="trial")
    db.add(u); db.commit()
    _load_permissions(db, u)
    assert u.perm("marketing.email_blast")

def test_quotas_module_is_gone():
    import importlib.util
    assert importlib.util.find_spec("services.quotas") is None
```

- [ ] **Step 2:** FAIL.
- [ ] **Step 3: Implement:**
  - `models._seed_role_configs`: `client` defaults = the five `marketing.*` keys True; for `client` only, **assign** those five keys (not `setdefault`) on existing rows. Other roles keep `setdefault`.
  - `auth._load_permissions`: drop the `TierConfig` lookup; perms come from roles only. Delete `auth.get_quota`.
  - Remove every `check_and_raise` / `check_per_call` / `get_quota` / `current_usage` call and import (`api_routes.py` social post + blasts + ai + schedule, `internal_routes.py` all four, `oauth_routes._check_connection_quota` → delete the function and its call sites in every platform callback), and `usage_summary` from `web_routes.py`.
  - `dashboard.html`: delete the "{Tier} plan" pill and the quota usage panel (~L130-160). Replace the panel with nothing (the badge in Task 9 shows the balance). Keep the rest of the dashboard as is.
  - `base.html:80`: delete the `user-meta-tier` "{tier} plan" line.
  - Delete `services/quotas.py`.
- [ ] **Step 4:** Update tests that asserted quota/plan behaviour: in `tests/test_internal_mcp_routes.py` delete quota/plan-refusal tests and replace them with "a trial-tier client can schedule a post and a blast" (200). `grep -rn "quota\|plan_upgrade_required\|tier=" tests` and fix each.
- [ ] **Step 5:** `PYTHONPATH=. pytest tests/ -q` all pass; `grep -rn "quotas\|get_quota\|plan_upgrade_required\|Upgrade your plan\|paid plan" routes services templates auth.py` → empty.
- [ ] **Step 6:** Commit `feat: every feature open to every account; quotas removed`.

---

## Task 7: Delete plans, tiers and subscription billing (§4.1)

**Files:** Modify `models.py`, `routes/admin_routes.py`, `routes/stripe_routes.py`, `templates/base.html`, `templates/billing.html`, `create_admin.py`, `routes/internal_routes.py` (`_create_user`), `routes/auth_routes.py` (signup); Delete `templates/admin_plans.html`, `tests/test_billing_period.py`.

- [ ] **Step 1: Failing tests** (`tests/test_no_plans.py`, append):

```python
def test_tier_config_model_is_gone():
    import models
    assert not hasattr(models, "TierConfig")

def test_admin_plans_route_is_gone():
    from routes import admin_routes
    paths = {r.path for r in admin_routes.router.routes}
    assert not any(p.startswith("/admin/plans") or p.startswith("/api/admin/plans") for p in paths)

def test_subscription_webhook_events_are_ignored(monkeypatch):
    from routes import stripe_routes
    assert not hasattr(stripe_routes, "_handle_subscription_updated")
    assert not hasattr(stripe_routes, "_price_id_to_tier_key")
```

and a webhook test: post a signed `customer.subscription.updated` (monkeypatch `stripe.Webhook.construct_event` to return the event dict) → 200 `{"received": true}`, no user row changed; `charge.refunded` still calls `affiliates.report_refund` (monkeypatch it and assert called).
- [ ] **Step 2:** FAIL.
- [ ] **Step 3: Implement:**
  - `models.py`: delete `class TierConfig`, `_DEFAULT_TIER_PERMS`, `_DEFAULT_TIER_QUOTAS`, `_DEFAULT_TIER_DISPLAY`, the tier seeding function and its call in startup, `_upgrade_tier_configs` and its call, `User.tier_level`, and the three `STRIPE_PRICE_*` entries in `KNOWN_ENV_KEYS`. **Keep** the `users.tier`, `users.subscribed_until`, `users.stripe_customer_id` columns mapped (`tier` keeps `default="trial"`, `NOT NULL`) and the `tier_configs` table untouched in the DB (no drop). Add a comment on `User.tier`: "Unused since 2026-12-19 (tokens only). Kept so inserts satisfy the existing NOT NULL column; drop in a later cleanup."
  - Remove `tier="trial"` / `tier="gold"` arguments from `auth_routes` signup, `internal_routes._create_user`, `create_admin.py` (the column default fills it).
  - `routes/admin_routes.py`: delete the plans section (~L330-475: `_QUOTA_KEYS`, payload model, GET page, GET/PUT API) and its imports.
  - Delete `templates/admin_plans.html`; remove both "Plans" nav links in `base.html` (~L63 sidebar, ~L175 More tile).
  - `routes/stripe_routes.py`: delete `_BILLING_TIER_KEYS`, `_price_id_to_tier_key`, `_handle_checkout_completed`, `_handle_subscription_updated`, `_handle_subscription_cancelled`, `_resolve_user`; the webhook keeps signature verification and handles only `charge.refunded`; every other type returns 200. Drop the `TierConfig` import.
  - `templates/billing.html` lede: "Gootier runs on tokens. Every feature is open; AI, media and email blasts use tokens from your balance."
  - Delete `tests/test_billing_period.py`.
- [ ] **Step 4:** `grep -rn "TierConfig\|tier_configs\|_DEFAULT_TIER\|STRIPE_PRICE_\|subscribed_until\|tier_level\|admin/plans" --include='*.py' --include='*.html' .` → only the kept column definitions and comment.
- [ ] **Step 5:** All tests pass. Commit `feat: remove plans, tiers and subscription billing`.

---

## Task 8: MCP routes — wallet link, purchase URL, no tier, second key (§4.5)

**Files:** Modify `routes/internal_routes.py`, `models.py` (`KNOWN_ENV_KEYS`); Test `tests/test_internal_mcp_routes.py`.

- [ ] **Step 1: Failing tests:**

```python
def _configure(monkeypatch, **extra):
    env = {"GOOTIER_MCP_INTERNAL_KEY": "test-mcp-key", **extra}
    monkeypatch.setattr("routes.internal_routes.get_env",
                        lambda key, default="", **kw: env.get(key, default))

def test_second_internal_key_is_accepted(client, monkeypatch):
    c, _ = client
    _configure(monkeypatch, MCP_SERVER_INTERNAL_KEY="server-key")
    r = c.post("/internal/mcp/ensure-account", headers={"X-Internal-Key": "server-key"},
               json={"email": "k@example.com", "jhome_sub": "s-k", "email_verified": True})
    assert r.status_code == 200

def test_empty_keys_never_match(client, monkeypatch):
    c, _ = client
    _configure(monkeypatch, GOOTIER_MCP_INTERNAL_KEY="", MCP_SERVER_INTERNAL_KEY="")
    r = c.post("/internal/mcp/ensure-account", headers={"X-Internal-Key": ""},
               json={"email": "k@example.com", "email_verified": True})
    assert r.status_code == 401

def test_ensure_account_no_longer_returns_tier(client, monkeypatch):
    ...  # 200, "tier" not in body, "user_id" in body

def test_billed_routes_link_wallet_free_routes_do_not(client, monkeypatch):
    # monkeypatch services.token_wallet._client with a fake recording wallet_status calls
    # draft-campaign and schedule-email-blast -> wallet_status called with customer_ref=jhome_sub
    # ensure-account, social-connections, schedule-post -> no wallet call at all

def test_402_for_linked_caller_points_at_backoffice(client, monkeypatch):
    _configure(monkeypatch, BACKOFFICE_BILLING_URL="https://backoffice.example/billing")
    # fake balance 0; draft-campaign with jhome_sub -> 402
    # detail == {"error": "insufficient_tokens", "purchase_url": "https://backoffice.example/billing",
    #            "balance_display": 0, "required_display": 40, "message": ...}; no "return_to"

def test_402_for_unlinked_caller_points_at_gootier(client, monkeypatch):
    _configure(monkeypatch, APP_URL="https://gootier.example")
    # no jhome_sub -> purchase_url == "https://gootier.example/billing"
```

Replace `test_mcp_routes_never_link_the_wallet` with the linking test above.
- [ ] **Step 2:** FAIL.
- [ ] **Step 3: Implement:**

```python
def require_mcp_internal_key(x_internal_key: str = Header(default="")) -> None:
    given = x_internal_key.encode("utf-8")
    for name in ("GOOTIER_MCP_INTERNAL_KEY", "MCP_SERVER_INTERNAL_KEY"):
        expected = get_env(name, "")
        if expected and secrets.compare_digest(given, expected.encode("utf-8")):
            return
    raise HTTPException(status_code=401, detail="invalid internal key")


def _mcp_purchase_url(user: User) -> str:
    if user.jhome_sub:
        bo = get_env("BACKOFFICE_BILLING_URL", "")
        if bo:
            return bo
    return get_env("APP_URL", "").rstrip("/") + "/billing"
```

  - `ensure-account` returns `{"user_id": user.id}`.
  - `draft-campaign` / `schedule-email-blast`: `token_wallet.require_tokens(db, user, <estimate>, return_to=None, purchase_url=_mcp_purchase_url(user))`. `require_tokens` already goes through `wallet_status`, which sends `customer_ref=user.jhome_sub`, so it links the shared wallet; no separate `link_wallet_to_customer` call. Free routes keep `link_wallet=False` and make no wallet call.
  - Remove `_raise_quota_error` and the `plan_upgrade_required` / `*_quota_exceeded` branches (Task 6 removed the checks; delete leftovers). Keep the `user.perm(...)` checks only if they can still fail for a non-admin role; with Task 6 they cannot for `client`, so remove them from the MCP routes.
  - `KNOWN_ENV_KEYS`: `("MCP_SERVER_INTERNAL_KEY", "auth", True, False, "Second shared secret, presented by the MCP Server as X-Internal-Key on POST /internal/mcp/*. Empty = not accepted.")` and `("BACKOFFICE_BILLING_URL", "billing", False, False, "Backoffice token purchase page, sent as purchase_url to MCP callers linked to the Backoffice.")`.
- [ ] **Step 4:** All tests pass. Commit `feat: MCP routes meter through the shared wallet; second internal key`.

---

## Task 9: Token badge, balance endpoint, 402 interceptor, purchase return (§4.4)

Invoke the `myweb-design` skill before this task. Gootier keeps its own brand accent.

**Files:** Modify `routes/stripe_routes.py` (billing page + new endpoint + checkout URLs), `templates/base.html`, `templates/billing.html`; Create `static/js/token-badge.js`, `static/js/token-guard.js`, `static/css` rule block (in the stylesheet `base.html` already loads); Test new `tests/test_token_badge.py`.

- [ ] **Step 1: Failing tests:**

```python
def test_balance_state_thresholds():
    from routes.stripe_routes import _balance_state
    assert _balance_state(None) == "unknown"
    assert _balance_state(0) == "zero"
    assert _balance_state(99) == "low"
    assert _balance_state(100) == "normal"

def test_balance_endpoint_shape(authed_client, monkeypatch):
    # fake wallet_status balance_display=250
    r = authed_client.get("/api/billing/tokens")
    assert r.json() == {"balance_display": 250, "state": "normal"}

def test_balance_endpoint_unknown_when_service_down(authed_client, monkeypatch):
    # wallet_status raises -> {"balance_display": None, "state": "unknown"}, status 200

def test_badge_markup_only_on_logged_in_shell():
    import pathlib
    for t in ("login.html", "signup.html", "forgot_password.html", "reset_password.html",
              "verify_email.html", "auth_base.html", "public_base.html"):
        assert "tok-badge" not in pathlib.Path("templates", t).read_text()
    assert 'id="tok-badge"' in pathlib.Path("templates/base.html").read_text()

def test_checkout_carries_return_to(authed_client, monkeypatch):
    # capture the JSON posted to {TOKEN_SERVICE_URL}/checkout;
    # POST /api/billing/tokens/checkout {"bundle_name":"x","return_to":"/ai-builder"}
    # success_url == APP_URL + "/billing?credits_added=1&return_to=%2Fai-builder"
    # an unsafe return_to ("//evil") is dropped from success_url
```

(`authed_client`: FastAPI app with `stripe_routes.router`, `get_current_user` overridden; mirror the `client` fixture in `tests/conftest.py`. Check `public_base.html` / `verify_email.html` really do not extend `base.html`; if one does, the badge block must be guarded by `{% if user %}`.)
- [ ] **Step 2:** FAIL.
- [ ] **Step 3: Implement server side** in `routes/stripe_routes.py`:

```python
def _balance_state(display_value):
    if display_value is None:
        return "unknown"
    if display_value == 0:
        return "zero"
    if display_value < 100:
        return "low"
    return "normal"


@router.get("/api/billing/tokens")
async def billing_tokens_balance(user: User = Depends(get_current_user),
                                 db: Session = Depends(get_db)):
    from services.token_wallet import wallet_status_or_none
    st = wallet_status_or_none(db, user)
    shown = None if st is None else st.get("balance_display")
    return {"balance_display": shown, "state": _balance_state(shown)}
```

  `/billing`: use `wallet_status_or_none` → `balance_display` (drop `raw // 1000`); read `return_to` from the query string through `safe_return_to`, pass it to the template; after `credits_added=1` with a `return_to`, show "Tokens added. <a href=return_to>Back to where you were</a>". Checkout accepts optional `return_to` in the payload and appends `&return_to=<urlencoded safe path>` to `success_url`.
- [ ] **Step 4: Implement front end:**
  - `base.html` (logged-in shell only, inside the existing `{% if user %}` area): `<a href="/billing" id="tok-badge" class="tok-badge" data-state="normal"><span class="tok-badge-icon">⚡</span><span id="tok-badge-num">…</span> Tokens</a>` and `<script src="/static/js/token-badge.js" defer></script><script src="/static/js/token-guard.js" defer></script>`.
  - CSS: copy the `.tok-badge` block verbatim from `~/.claude/CLAUDE.md` ("Site Agent's token badge"), using Gootier's accent variable in the two `color-mix` lines. Measure text contrast on both themes (light and aurora); use the lighter accent tint if under ~7:1 and write the measured ratios in a CSS comment. Position: `top: 4.2rem; right: 1rem` unless Gootier's top bar height needs another value (must sit below the sticky top bar, above the ≤1024px bottom tab bar, and not cover nav).
  - `static/js/token-badge.js`: `formatTokens` (copy verbatim from the house rule), `refreshTokenBadge()` → `GET /api/billing/tokens`, return early if `#tok-badge` absent, swallow errors, on `null` keep the last number; 900ms rAF tween formatting every frame, cancel in-flight rAF, 150ms `tok-badge-pulse`, set `data-state` when the tween lands; `window.addEventListener("jhome:tokens-changed", refreshTokenBadge)`; call once on load. No polling.
  - `static/js/token-guard.js`: reconcile with the unmerged `6cd5c89` version on the design branch (`git show 6cd5c89:static/js/token-guard.js`). Wrap `window.fetch` and `TJ.api` (whatever `tj-notify.js` uses): on a 402 whose JSON `detail.error === "insufficient_tokens"`, skip if the URL path is `/api/billing/tokens` or `location.pathname === "/billing"`; otherwise show `detail.message` with the app's existing toast (`TJ` notify), then after ~1.5s `location.href = detail.purchase_url + "?return_to=" + encodeURIComponent(detail.return_to || location.pathname)`.
  - After every successful billable action in the front end (AI builder generate, schedule, studio/media job submit, compose plan, blast send), `window.dispatchEvent(new Event("jhome:tokens-changed"))`. Media jobs debit later in the background; also dispatch when the page sees a job finish (the existing job-polling code).
- [ ] **Step 5:** Run the app locally (`uvicorn main:app`, SQLite, Token Service calls fail → badge shows `…`/unknown, no red) and check in the browser: badge on dashboard, not on login/signup; no console errors; mobile ≤1024px the badge does not cover the bottom tab bar. Screenshot both themes.
- [ ] **Step 6:** All tests pass. Commit `feat: fleet token badge, balance endpoint, 402 interceptor, purchase return`.

---

## Task 10: Token Service rate + activity label (separate repo, separate PR)

**Repo:** `~/Documents/Claude/Projects/Biztek-Token-Service` — new branch from its `origin/main`.

- [ ] **Step 1:** Add to `scripts/register_gootier_rates.py` `GOOTIER_RATES`:

```python
    dict(provider="gootier", model_key="gootier-email-recipient", category="email",
         display_name="Email blast recipient",
         kind="unit", unit="recipient", price_per_unit_usd=0.001),
```

Check `category="email"` is an allowed category (`app/categories.py`); if not, use the closest existing category and say so in the PR. Run that repo's `tests/repo_rate_card.py`-based tests.
- [ ] **Step 2:** Add `("gootier-aicampaign-", "Gootier")` and `("gootier-blast-", "Gootier")` to the prefix list in `app/activity.py` next to `gootier-mediajob-`; extend `tests/test_activity.py` the same way.
- [ ] **Step 3:** Commit, PR. After merge+deploy, run the registration the way the script's docstring says (it is idempotent, skips existing). Confirm the rate exists.
- [ ] **Step 4:** Read the `gootier` App row (read-only) and confirm `trial_tokens == 250000`, `shares_customer_balance is True`, `hold_trial_until_verified is False`. Report any mismatch to the user; do not change it without their say-so.

This must be live **before** the Gootier PR merges, or every blast debit fails (logged, fail-open, so blasts would be free until it lands).

---

## Task 11: Whole-branch review, docs, PR

- [ ] **Step 1:** Run the `reviewing-whole-branches` skill over `origin/main..feat/tokens-only`. Specifically check: no route still reads `user.tier`; no 403 on opening any feature for a `client`; every billable route calls `require_tokens` before work and `debit_after_success` (or `debit_sent`) after; no `check_sufficient` left; MCP 402 has no `return_to`; badge never fetches on public pages.
- [ ] **Step 2:** `PYTHONPATH=. pytest tests/ -q` — report the count.
- [ ] **Step 3:** Update `README.md` (billing section: tokens only), `HANDOFF.md` (new dated section: what changed, PR numbers, env keys to set — `MCP_SERVER_INTERNAL_KEY`, `BACKOFFICE_BILLING_URL`, optional `MAX_BLAST_RECIPIENTS` — via `/admin/env` or Railway, never pasted in chat; the Token Service PR; traps), `STATUS.md`.
- [ ] **Step 4:** Open the PR against `main`. Do not merge without the user's go-ahead.
- [ ] **Step 5 (after merge = deploy):** verify on the running container, not `/health`:

```bash
railway ssh --project c6ffd880-80b9-4a98-b062-77b3123c83ec --service gootier -- python -c "import importlib.util as u; print(u.find_spec('services.quotas')); from routes import stripe_routes as s; print(hasattr(s,'_balance_state'))"
```

Expected `None` then `True`. Then, with a test account, draft a campaign and confirm a "Gootier — AI campaign draft, N items" line in its wallet activity. Then tell the MCP Server design session (`local_ece2b9da-1542-4f3f-95cc-116c6bd4c861`) that Gootier billing is live, `ensure-account` no longer returns `tier`, and the 402 body shape.

---

## Known follow-ups (not in this plan)

- **Pre-flight estimates are in old token units.** `services/media.estimate_tokens` converts USD at "1 token = $0.000001" (unit version 1); the Token Service switched units on 2026-12-02 (its HANDOFF calls Gootier's estimates "looser, not wrong-direction"). So `require_tokens` under-estimates and some jobs pass the gate then hit "insufficient after success" at debit (logged, the work is free). Fix: estimate through the Token Service's `/pricing/convert`. Separate change.
- Drop `users.tier`, `users.subscribed_until`, `users.stripe_customer_id` and `tier_configs` once this has run in production.
- MCP Piece 2 (`GET /connect-ai`) belongs to the MCP Server design.
- The 5 unmerged commits on `claude/tokens-only-billing-design-247369` (auth-kit restyle) still need their own reconciliation.
