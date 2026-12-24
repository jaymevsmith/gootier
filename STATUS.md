---
phase: testing
milestone: "Social connections, customer-ready: spec, plan and submission pack written, awaiting approval (2026-12-23)"
progress: 75
tags: [fastapi, sqlalchemy, stripe, fal-ai, anthropic]
connects_to:
  - to: Jhome-Token-Service
    via: "Token wallet/debit API; wallets now grouped into the shared Jhome balance via customer_ref when jhome_sub is set"
  - to: jhome-backoffice
    via: "SSO handoff (POST /internal/handoff + GET /sso/consume), person-shaped (resolved by email, not domain)"
  - to: Gootier-MCP-Server
    via: "/connect-ai handoff (POST /internal/handoff with GOOTIER_HANDOFF_KEY)"
---

Social-media scheduling/publishing SaaS (FB/IG/LinkedIn/YouTube/TikTok). Jhome Token Service migration (design + plan in `docs/superpowers/specs/` and `docs/superpowers/plans/`) fully implemented via subagent-driven-development: all 5 job-type billing paths (image/video/compose/music/AI-plan) migrated to debit-after-success against JTS, wallet creation at signup, billing/dashboard/studio/assets/ai-builder UI updated to show real JTS balances, old local credit-ledger system removed. App registered in JTS as `gootier` (id 6, accent `#5b6ee1`, 2M token trial), 9 fal.ai rates + reused `anthropic-sonnet-5` registered. 177 passing (the 2 long-standing `test_affiliates_integration.py` failures were fixed 2026-09-02 — a test-isolation gap, not a signup bug — followed by three rounds hardening the config-DB read path; see HANDOFF.md). Live-verified end-to-end against the real production JTS deployment 2026-07-18: signup → wallet created (2,000 token trial), real image generation → correct debit (2,000 → 1,940), a forced fal-auth failure → no charge, and a real Stripe checkout session created via the token-purchase proxy (not completed, to avoid spending real money). Config-DB read path hardened and shipped: PR #12 merged as `a4c4f98` and deployed 2026-09-06 (deployment `e9a03240`), verified on the running container.

**2026-12-19 — tokens only, no plans.** Spec `docs/superpowers/specs/2026-12-19-gootier-tokens-only-design.md` (approved) and plan `docs/superpowers/plans/2026-12-19-gootier-tokens-only-plan.md`. Removes tiers, quotas and subscription billing (0 paying subscribers in production); meters the AI campaign builder and email blasts; house 402 flow and token badge; MCP routes metered through the shared Backoffice wallet. Must ship before the MCP Server turns ENABLE_GOOTIER_TOOLS on. Note: the trial is now the fleet-standard 250 (the 2M figure above is the 2026-07 value).

**2026-12-19 — Connect your AI.** `GET /connect-ai` plus a sidebar link and a More tile hand the signed-in user to the Gootier MCP; hidden until `GOOTIER_MCP_URL` and `GOOTIER_HANDOFF_KEY` are both set. PR open, not merged.

**2026-12-23 — Social connections, customer-ready.** Spec, plan and submission pack written; nothing built. Finding: Gootier has never published a post, and every account connection has failed at the callback since the 2026-10-11 host change. Progress lowered from 90 to 75 for that reason. Next: the user approves decisions D1 to D8, the owner fixes five settings, then PR 1.
