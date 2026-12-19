# Gootier: tokens only, no plans — design

**Date:** 2026-12-19 · **Status:** approved by the user 2026-12-19
**Repo:** `jaymevsmith/gootier` (facts checked on `origin/main` = `555c094`)
**Kind of app:** Integrated SaaS App (own local users and branding). The Backoffice
console look and group accents do not apply; Gootier keeps its own look.

## 1. What the user asked for

> "This should be set up by the token process of all the other SaaS. Where they get 250.
> And if they approach to the back office, it shares the wallet of the back office
> account. There is no monthly subscription." (2026-12-19)

Decisions taken in this session:

- **Paid subscribers:** there are none (see §2.4). The plans are deleted outright; nothing
  to cancel, refund or convert. (User, 2026-12-19.)
- **What spends tokens:** AI text, images, video and audio by actual usage, **plus email
  blasts per recipient**. Social posts are free. No monthly caps of any kind. (User,
  2026-12-19.)

## 2. What is true today (origin/main)

### 2.1 Two billing systems at once

1. **Plans ("tiers").** `users.tier` (`trial | bronze | silver | gold`), `tier_configs`
   rows (`perms_json`, `quotas_json`, `monthly_price_cents`, `stripe_price_id`,
   `yearly_stripe_price_id`, `monthly_credit_grant`, display fields), seeded by
   `models.py` `_DEFAULT_TIER_PERMS` / `_DEFAULT_TIER_QUOTAS` / `_DEFAULT_TIER_DISPLAY`.
   - **Feature gates by plan:** `auth._load_permissions` merges the tier's `perms_json`
     into `user.permissions`. Trial has `marketing.email_blast = False`, so a free user
     cannot send an email blast at all (`require_perm("marketing.email_blast")`, and
     `/ai/schedule` says "Email blasts require a paid plan — upgrade to schedule them.").
   - **Monthly quotas:** `services/quotas.py` (`posts_per_month`, `blasts_per_month`,
     `ai_generations_per_month`, `blast_recipients`, `social_connections`) enforced in
     `routes/api_routes.py` (social post, email blast, `/ai/generate`, `/ai/schedule`),
     `routes/oauth_routes.py:80` (connected accounts cap) and the four
     `/internal/mcp/*` write routes, which return `403 plan_upgrade_required` and
     `*_quota_exceeded`.
   - **Stripe subscriptions:** `routes/stripe_routes.py` webhook maps price id to tier on
     `checkout.session.completed`, `customer.subscription.updated/deleted`;
     `users.stripe_customer_id`, `users.subscribed_until`. There is **no subscription
     checkout route left** on main; only the webhook still handles them.
   - **Admin:** `/admin/plans` (`templates/admin_plans.html`, `routes/admin_routes.py`
     ~L339-475) edits prices, Stripe ids, quotas; `KNOWN_ENV_KEYS` has
     `STRIPE_PRICE_BRONZE/SILVER/GOLD`.
   - **UI:** sidebar shows "{tier} plan" (`base.html:80`), a "Plans" admin nav link
     (`base.html:63,175`), dashboard "{Tier} plan" pill and a quota usage panel
     (`dashboard.html:136-150`, fed by `quotas.usage_summary` in `web_routes.py`).
   - `monthly_credit_grant` is display/seed data only; nothing grants it any more (the
     local credit ledger was removed in the 2026-07-17 Token Service migration).
2. **Token Service wallet.** `services/token_wallet.py` + `services/jts_client.py`;
   wallet created at signup (`auth_routes.py:197`); `/billing` shows the balance and the
   Token Service's own bundle widget; `POST /api/billing/tokens/checkout`.

### 2.2 What is metered today, and what is not

| Action | Today | Gap |
|---|---|---|
| Image / video / narration / music jobs (`media_routes.py`) | `check_sufficient` before, `debit_after_success` after | debit sends no `service` / `summary` |
| AI video plan (`compose_ai_plan`) | check + debit (`anthropic-sonnet-5`) | same |
| `/ai/schedule` media pre-flight | check | — |
| **AI campaign builder** `/ai/generate` and MCP `draft-campaign` | **no token check, no debit**; only `ai_generations_per_month` quota | `generate_campaign` does not even return usage |
| Email blasts (web + MCP) | plan gate + monthly quota + recipient cap | no token charge |
| Social posts | monthly quota | free from now on (decided) |

### 2.3 House-rule gaps in the token path

- `check_sufficient` **fails closed**: it calls `balance_tokens`, which raises on a Token
  Service outage, so an unknown balance becomes a 500. House rule: fail open on unknown,
  block only on a definite shortfall.
- Its 402 body is a string (`"Insufficient tokens: ... Top up at /billing."`), not the
  house shape with `purchase_url` / `return_to`.
- No client-side 402 interceptor on main. (`static/js/token-guard.js` exists only on the
  unmerged commit `6cd5c89` sitting on this design branch; it never shipped.)
- **No token badge** anywhere (no `.tok-badge`, no balance JSON endpoint, no
  `jhome:tokens-changed` event).
- Balance display is computed in Gootier as `raw // 1000` instead of using the Token
  Service's `balance_display`.

### 2.4 Who is on a plan (production, read-only query, 2026-12-19)

18 accounts: 17 `trial`, 1 `gold` (user 1, the platform `admin` from `create_admin.py`).
**0 accounts have a `stripe_customer_id`, 0 have a future `subscribed_until`.** All four
`tier_configs` rows have no Stripe price id (monthly or yearly). Nobody has ever paid for
a plan. 5 accounts are linked to the Backoffice (`jhome_sub` set).

### 2.5 Does the Backoffice wallet really get shared? (Token Service origin/main)

Yes, for everything that matters here, with one caveat:

- Gootier's `ensure_wallet` / `link_wallet_to_customer` send `customer_ref = jhome_sub`.
  The Token Service groups the wallet with the customer only when the app row has
  `shares_customer_balance = True`; its HANDOFF lists **gootier among the apps with
  sharing ON**.
- Balance = the wallet's own `included` pool + the group-wide `purchased` pool
  (`app/customers.py`). **Trial grants and purchases are both written to the
  `purchased` pool** (`LedgerEntry.pool` defaults to `"purchased"`), so a Backoffice
  customer's 250 and every bundle they buy, in the Backoffice or in Gootier, are one pot.
- **One trial per person:** `group_has_trial` stops a second grant, and
  `void_duplicate_trial` claws back a trial a Gootier wallet got while ungrouped once it
  joins the group. So a Backoffice customer who comes into Gootier gets no extra 250;
  they spend the shared pot. This is intended anti-farming behaviour.
- **Caveat (where it does not share):** the `included` pool (per-app monthly included
  entitlements) is never shared across apps. Gootier grants none, so this does not bite
  today. Also:
  - A **Gootier-only user** (signed up directly, no `jhome_sub`) has an ungrouped wallet
    of their own. Correct: they have no Backoffice account to share.
  - The **`/internal/mcp/*` routes pass `link_wallet=False`** (commit `490b7c3`, because
    nothing there billed). A Gootier account first created through the MCP route is
    still grouped (its wallet is created with `customer_ref`), but an **older local
    account first reached through MCP stays ungrouped** until the user goes through the
    Backoffice handoff. Fixed in §4.5.
  - `hold_trial_until_verified` must stay OFF for the `gootier` app row (the Token
    Service HANDOFF says it stays off on every live app until the card-verification page
    ships); if it were on, a new grouped customer's 250 would be held, contradicting "no
    payment method needed". The build checks it (§7).
- Trial size: Token Service HANDOFF lists `gootier 250,000` raw trial tokens (shows as
  250), the fleet standard. Granted by the Token Service at wallet creation, not by
  Gootier.

## 3. Target

1. Signup gets the standard 250 (granted by the Token Service on `POST /wallets`), no
   card, no plan.
2. **Nothing is locked at the door.** Every feature is open to every account. No tiers,
   no permissions by plan, no monthly quotas, no "upgrade" copy anywhere.
3. Tokens meter AI and media by usage, and email blasts per recipient. Social posts free.
4. Checked **before** the work starts; on a **definite** shortfall a 402 with the house
   body and the purchase page; on an **unknown** balance, proceed (fail open).
5. Every debit names the service ("Gootier") and a one-line summary.
6. A customer who came through the Backoffice spends the Backoffice account's wallet
   (already true via grouping; §4.5 closes the MCP gap).
7. The fleet token badge appears on logged-in pages.

## 4. Design

### 4.1 Remove plans

**Delete:**
- `services/quotas.py` and every call to it (`api_routes.py`, `internal_routes.py`,
  `oauth_routes.py`, `web_routes.py` `usage_summary`), and `auth.get_quota`.
- Tier perms: `_load_permissions` no longer reads `tier_configs`; permissions come from
  **roles only**. The `client` role (every signup) gets the four `marketing.*` keys set
  True in `_seed_role_configs` defaults, so a client keeps posting, blasting and using AI.
  Seeding must **set** these four for `client` on existing rows (the current seeding only
  `setdefault`s, which would leave an explicit `False` in place). Keep `require_perm` for
  role-based staff checks (`admin.view` etc.).
- `TierConfig` model, its seeds (`_DEFAULT_TIER_*`), `_upgrade_tier_configs`,
  `User.tier_level()`, `/admin/plans` route + `admin_plans.html` + both nav links,
  `STRIPE_PRICE_*` from `KNOWN_ENV_KEYS`, the dashboard plan pill and quota panel, the
  sidebar "{tier} plan" line, `create_admin.py`'s `tier="gold"`.
- Stripe webhook: remove subscription handling (`checkout.session.completed` tier logic,
  `customer.subscription.updated/deleted`, `_price_id_to_tier_key`). Token purchases do
  not come through this webhook (they go through the Token Service's own checkout).
  **Keep** `charge.refunded` → affiliates reporting, and keep the endpoint answering 200
  for anything else. If nothing else is left using the Stripe SDK, the endpoint stays
  only for the refund report.
- `tests/test_billing_period.py` (yearly price mapping) goes with the code.

**Database:** leave the columns (`users.tier`, `users.subscribed_until`,
`users.stripe_customer_id`) and the `tier_configs` table in place, unused, for this
change. Dropping them is a later cleanup once the new code has run in production; the
app's migrations are additive `_safe_add_column` only, and a drop is not worth the risk in
the same deploy. The ORM stops referencing them (keep `users.tier` mapped only if dropping
it from the model breaks an insert; `default="trial"` and `NOT NULL` mean new rows still
need a value, so keep the column mapped with its default and simply never read it).

**Copy:** "Upgrade your plan" and "paid plan" strings disappear with the code. Billing
page lede becomes "Gootier runs on tokens. Every feature is open; AI, media and email
blasts use tokens from your balance." (no vendor names, compact numbers).

**Yearly plans:** never configured in production (no yearly price ids); removed with the
rest. The 2026-06-28 yearly-subscriptions spec/plan stay in `docs/` as history.

### 4.2 The spend gate: `require_tokens` (replaces `check_sufficient`)

One helper in `services/token_wallet.py`:

```python
def require_tokens(db, user, estimated_tokens, *, return_to: str | None,
                   purchase_url: str | None = None) -> None:
    """Pre-flight. Raises 402 only on a DEFINITE shortfall. Unknown balance -> proceed."""
```

- Reads the balance through `balance_or_none` (one `POST /wallets` call: it both
  ensures/links the wallet and returns `balance_tokens` + `balance_display`, so there is
  no separate GET). `None` → log a warning and return (fail open).
- Shortfall → `HTTPException(402, detail={...})` with the house body:

```json
{ "error": "insufficient_tokens",
  "purchase_url": "/billing",
  "balance_display": 120,
  "required_display": 500,
  "return_to": "/ai-builder",
  "message": "This needs about 500 tokens; you have 120." }
```

  `balance_display` comes from the Token Service; `required_display` uses the same
  conversion the Token Service applies (`to_display`, i.e. `round(raw/1000)`), kept in
  one function in Gootier. `message` uses compact numbers (`|tokens` formatting, e.g.
  `2K`), never thousands separators.
- `purchase_url` default: Gootier's own `/billing`. For a grouped customer that page buys
  into the same shared pot, so the house rule ("that app's own purchase page") and
  wallet sharing agree for web users.
- Replace every `check_sufficient` call with `require_tokens`, passing the page the user
  was on as `return_to` (the route's own page path, not the API path).
- `debit_after_success` stays "never raises", and gains required `service="Gootier"` and
  `summary=` arguments passed straight to the Token Service debit (`DebitRequest.service`
  / `.summary` exist on Token Service main).

**Purchase return:** `/billing?return_to=/path` — the Token Service checkout's
`success_url` carries it back, and `/billing` shows "Tokens added. [Back to where you
were]" linking to `return_to`. `return_to` must be a same-site relative path (starts with
`/`, not `//`); anything else is dropped.

### 4.3 What each action costs

| Action | Estimate before | Debit after success | Summary |
|---|---|---|---|
| Campaign builder (`/ai/generate`, MCP `draft-campaign`) | fixed conservative estimate for the model (same idea as `compose_ai_plan`'s 40K) | actual input/output usage on the AI rate key | `AI campaign draft, 5 items` |
| AI video plan | unchanged | unchanged | `AI video plan` |
| Image / video / narration / music | unchanged | unchanged | `AI image`, `AI video, 8s`, `AI narration, 1.2K chars`, `AI music, 30s` |
| Email blast (web, MCP, `/ai/schedule`) | recipients × rate | after the send, for recipients actually sent | `Email blast, 250 recipients` |
| Social post | — | — | free |

- `generate_campaign` must return usage the way `plan_video_compose` does (`_usage`),
  and the debit's `model_key` must be the rate key for the model actually called
  (`ai_generator.DEFAULT_MODEL` is `claude-sonnet-4-5` while `compose_ai_plan` debits
  `anthropic-sonnet-5`; the build confirms both against the Token Service rate card and
  makes them match the model used).
- **Email rate:** a new unit rate registered in the Token Service:
  `provider="gootier", model_key="gootier-email-recipient", category="email",
  kind="unit", unit="recipient", price_per_unit_usd=0.001` ($1 per 1,000 recipients).
  The price is a proposal for the user to confirm; it is a Token Service row, changeable
  later without a Gootier deploy. Registered with a script in the Token Service repo like
  `scripts/register_gootier_rates.py` (a Token Service change, its own small PR).
- **Scheduled blasts:** the check runs when the blast is created (so the user hears
  about a shortfall while they are on the page). The debit runs in the scheduler after
  the send, for the recipients actually sent. Work running on its own for the owner
  charges the owner; if the balance is short at send time, the blast still sends and the
  debit fails open (logged), same as media jobs today. Not blocking a scheduled send the
  user already committed to is the less surprising failure.
- **Anti-abuse, not a plan:** one hard ceiling on recipients per blast (admin-editable
  env `MAX_BLAST_RECIPIENTS`, default 25,000, the old Gold cap) and the existing
  connected-accounts behaviour without a cap. This is a safety limit equal for everyone,
  shown as "A single blast can go to at most 25K recipients", never "upgrade".

### 4.4 Front end

- **Token badge**, exactly the fleet spec (`~/.claude/CLAUDE.md`, Site Agent pill):
  `<a href="/billing" id="tok-badge" class="tok-badge" data-state="normal">⚡ … Tokens</a>`,
  colours from Gootier's own `--accent` via `color-mix` (12% fill, 35% border), amber
  `low` / red `zero` shared states, 900ms count-up through `formatTokens`, pulse, refresh
  on `jhome:tokens-changed`, no polling, fail open, rendered **server-side inside the
  logged-in shell only** (`base.html` with `user`; never `auth_base.html` /
  `public_base.html`). Text colour: `--accent` unless it lands under ~7:1 on its own
  ground, then the lighter tint (measure it in both themes, light and aurora).
- **Balance endpoint:** `GET /api/billing/tokens` →
  `{"balance_display": 250, "state": "normal"}`; state computed server-side
  (`normal | low | zero | unknown`, `_balance_state`). `unknown` when the Token Service
  cannot answer.
- **402 interceptor:** ship a `token-guard.js` (reconcile with the unmerged one on this
  branch) loaded in `base.html`: on a 402 whose body has `error: "insufficient_tokens"`
  from a user-initiated billable action, show the one-line message, then go to
  `purchase_url?return_to=<return_to>`. Exempt `/api/billing/tokens` and any request made
  while already on `/billing`.
- Any page that spends tokens dispatches `jhome:tokens-changed` after success.
- `/billing` and the badge use `balance_display` from the Token Service and the `|tokens`
  compact filter (already in `display.py`).
- Front-end work runs through the `myweb-design` skill; Gootier keeps its own brand.

### 4.5 `/internal/mcp/*` (for the MCP Server's Gootier tools)

Satisfies `gootier-mcp-design-requirements-for-gootier-billing.md`:

- **Wallet grouping:** the billed MCP routes (`draft-campaign`, `schedule-email-blast`)
  call `link_wallet_to_customer` as their balance read (it is the same one `POST
  /wallets` call that `require_tokens` makes, so no extra round trip), which groups an
  older ungrouped account under the caller's `jhome_sub`. The free routes
  (`ensure-account`, `social-connections`, `schedule-post`) keep `link_wallet=False`.
  `test_mcp_routes_never_link_the_wallet` is replaced by a test that the billed routes
  do link and the free ones do not.
- **Check before, debit after, fail open on unknown**, through the same `require_tokens`
  / `debit_after_success`.
- **402 body:** `{"error":"insufficient_tokens","purchase_url","balance_display",
  "required_display"}` (plus `message`; `return_to` omitted, there is no Gootier page to
  return to). For a Backoffice-linked caller (`jhome_sub` set) `purchase_url` is the
  **Backoffice billing page**, from a new admin-editable env key `BACKOFFICE_BILLING_URL`
  (the Backoffice serves `GET /billing`; the build confirms the live host). Without a
  `jhome_sub`, Gootier's absolute `APP_URL + /billing`.
- **Summaries:** `AI campaign draft, 5 items`; `Email blast, 250 recipients`.
- **No more plan errors:** `plan_upgrade_required` and every `*_quota_exceeded` code
  disappear. `recipient_cap_exceeded` stays only for the anti-abuse ceiling (§4.3),
  renamed `too_many_recipients`. `ensure-account` stops returning `tier`; it returns
  `{"user_id": ...}` (the MCP Server must not read `tier`; tell that session).
- **Second internal key (Piece 1):** `require_mcp_internal_key` accepts either
  `GOOTIER_MCP_INTERNAL_KEY` or a new `MCP_SERVER_INTERNAL_KEY` (constant-time compare on
  each; empty keys never match). Registered in `KNOWN_ENV_KEYS` as a secret, auth group.
  This is independent and can ship first.
- **Piece 2** (`GET /connect-ai`, sidebar/More link, `GOOTIER_MCP_URL`,
  `GOOTIER_HANDOFF_KEY`) is **not** in this spec; it belongs to the sister design.
- **Order:** this ships before the MCP Server turns `ENABLE_GOOTIER_TOOLS` on.

### 4.6 Who pays

The person using the feature. In Gootier every request acts as the signed-in Gootier
user, whose wallet is theirs (grouped with their own Backoffice account when linked).
Gootier has no shared-access/collaborator mode today, so there is no "acting for
another owner" case to route. The scheduler's sends charge the blast's owner.

## 5. Out of scope

- Dropping the dead DB columns/table (later cleanup).
- MCP Piece 2 (`/connect-ai`).
- Platform-admin console / audit for Gootier (separate universal rule; own project).
- Tracking-consent banner, other house-rule retrofits not touched by this work.
- Any Stripe dashboard action. Nothing in Stripe needs changing (no subscriptions or
  prices exist); if old Products/Prices exist in the Stripe dashboard, archiving them is
  the owner's call.

## 6. Tests the build must add

- Signup: wallet created with no tier logic; no `tier_configs` read anywhere
  (`grep -rn "TierConfig\|quotas\|tier" routes services auth.py` clean except the inert
  column).
- A brand-new `client` can send an email blast and use the campaign builder (was 403).
- `require_tokens`: shortfall → 402 house body; Token Service down → proceeds; exact
  `required_display` / `balance_display` values; `return_to` sanitising.
- Campaign builder and blasts: debit called after success with `service="Gootier"` and the
  summary; not called on failure; blast debit uses recipients actually sent.
- MCP: billed routes link the wallet and return the house 402 with the Backoffice
  `purchase_url` for a linked caller; no `plan_upgrade_required` anywhere; second key
  accepted, empty key rejected.
- Badge: absent on login/signup/forgot/reset/verify pages and the balance endpoint is
  never requested there; state thresholds server-side.
- Stripe webhook: subscription events are ignored with 200; `charge.refunded` still
  reports to affiliates.

## 7. Rollout and checks

1. Token Service PR: register `gootier-email-recipient` (and confirm the AI rate keys).
   Read the `gootier` app row: `trial_tokens = 250000`, `shares_customer_balance = True`,
   `hold_trial_until_verified = False`.
2. Gootier PR (this design). Merge = deploy (Railway git-linked).
3. Verify on the running container, not `/health`: `services/quotas.py` gone, `GET
   /api/billing/tokens` answers, a test account's campaign draft shows a "Gootier — AI
   campaign draft" line in its wallet activity.
4. Tell the MCP Server session it may turn `ENABLE_GOOTIER_TOOLS` on, and that
   `ensure-account` no longer returns `tier`.
