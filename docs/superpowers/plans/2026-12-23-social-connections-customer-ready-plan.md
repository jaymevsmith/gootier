# Social Connections, Customer-Ready: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A customer connects Facebook, Instagram, LinkedIn, YouTube and TikTok by signing in, then posts now or on a schedule from Gootier or through an AI assistant, and sees what happened to every post.

**Architecture:** Small repairs first, so LinkedIn works at once. Then Gootier keeps customer media on its own domain, tracks the health of each connection, and sends each post through one row per channel (`post_targets`) that a worker claims before it sends. Each platform is a module with `validate`, `start` and `poll`. The two MCP servers call the same functions as the web pages.

**Tech Stack:** FastAPI, SQLAlchemy, Jinja, Postgres, httpx, ffmpeg, boto3 (new), pytest. The MCP repos use the `mcp` 2.x server and SQLModel.

---

**Status: approved by the user on 2026-12-24 ("Approve as recommended"): [the spec](../specs/2026-12-23-social-connections-customer-ready-design.md) and decisions D1 to D9 as
recommended. D8 is Biztek.io; its exact legal name is still open. The approval covers the plan. Each merge still needs its own yes.**

**Counts:** `main` gained tests after the patches were written (PRs 22 and 23), so full-suite totals below are about 6 higher now. All patches together on
the build branch at `304ac72` gave 424 passed, 1 skipped.

## How this plan carries its code

The code was prototyped and tested in a throwaway copy, never in the app. Each task has two patch files in
[`2026-12-23-social-connections/`](2026-12-23-social-connections/): `NN-name.tests.patch` and `NN-name.code.patch`.
They are the full text of the change, so nothing has to be retyped. For each task:

1. Read both patches before applying them. You own the code once it is in.
2. Apply the tests, run them, and see them fail for the stated reason.
3. Apply the code, run them, and see them pass.
4. Commit.

Set this once per shell, from the repo root:

```bash
export P=docs/superpowers/plans/2026-12-23-social-connections
```

If `git apply` refuses because `main` has moved, use `git apply --3way` and read every conflict. Baseline:
`origin/main` at `aa7434e`, 281 tests passing. The patches were cut against it.

**What the prototype proved, and what it did not.** Proven: the automated tests, with platforms faked from their
documentation, and the two-worker race on real Postgres. **Not proven:** any call to a real platform, S3, how
the pages look, and the pages in a browser. The live checks below cover those.

## Rules for the whole build

- Work in a worktree off `origin/main`, one branch and one PR per phase. Never use the main checkout: it is far
  behind and holds other people's edits. Merging to `main` deploys, so **each merge needs the user's yes**.
- No GitHub Actions. Run the suite here and write the command and result in the PR body.
- Customer-facing words never name an AI vendor or model: say "AI". No company name inside a product or feature
  name. Do not call Gootier a "service". Body text 16px or larger, mobile nav at 1024px, sticky nav, "Powered by
  Biztek.io" at the bottom.
- Never print a secret. Settings are changed by the owner in `/admin/env` or Railway.
- Full suite, in four parallel shards (use this before every PR):

```bash
D=$(mktemp -d); for i in 0 1 2 3; do ( PYTHONPATH=. python3 -m pytest -q -p no:cacheprovider -W ignore $(ls tests/test_*.py | awk -v i=$i 'NR%4==i') > "$D/$i.log" 2>&1; echo "shard $i exit $?" >> "$D/$i.log" ) & done; wait; tail -qn 2 "$D"/*.log
```

### Traps already paid for

- **Local ports.** Other work on this Mac uses fixed ports. Let the system pick a free one for a test database.
- **Two workers.** Production runs two processes and each has a scheduler. Anything periodic must claim its work
  in the database first. SQLite cannot show the race; use Postgres.
- **Test sessions.** `get_env()` without `db`, and saving an encrypted token, both open a second session. On
  shared in-memory SQLite, closing it rolled back the first one's unsaved rows. Task 6 moves tests to a file
  database for this reason. In app code, pass `db` whenever you hold one.
- **Import `main` before patching httpx.** Importing it under a patched `httpx.AsyncClient` breaks other libraries.
  `tests/web_helpers.py` does this at the top.
- **`File()` parameters.** FastAPI reads the whole body before any dependency runs, sign-in included. Uploads read
  the form by hand, after the checks.
- **301 is forever.** The callback bridge must be a 302 with `no-store`: a cached 301 would replay a used code.
- **Postgres on this Mac.** Set `LC_ALL=C`, use `initdb -E UTF8`, and turn unix sockets off, or it will not start.

---

## Phase 0: settings only the owner can change (no code)

Each is a value in `/admin/env`. An empty value there falls back to Railway's variable. The callback addresses are
all set explicitly, so changing `APP_URL` does not move them.

- [ ] **0.1** `FAL_API_KEY`: clear it. The old value stored there is refused; the one in Railway works. Check: make one AI image.
- [ ] **0.2** The AI key: it is refused today. Create a new one with the provider, set it in Railway, and clear the
  `/admin/env` value. Check: the campaign builder makes a draft.
- [ ] **0.3** `APP_URL`: clear it. Railway already holds `https://gootier.biztek.io`. Check: a password-reset email links to the new address.
- [ ] **0.4** `YOUTUBE_OAUTH_REDIRECT`: set `https://gootier.jhomeautomation.com/oauth/youtube/callback`. Google already accepts it.
  Connecting still fails until PR 1 is live.
- [ ] **0.5** Railway variable `ENV=production`, then redeploy. Check:

```bash
curl -sI https://gootier.biztek.io/login | grep -i set-cookie
```

Expected: the cookies say `Secure`.

- [ ] **0.6** Meta: fill in Biztek.io's exact legal name, change the business portfolio from "Jhome Automation Consultant LLC", and only
  then start Business Verification. See [the submission pack](../../oauth-approvals.md).

---

## Phase 1: Repair (PR 1, branch `fix/social-connect-repair`)

### Task 1: Callbacks reach the signed-in browser

The old host answers callbacks itself, where the customer has no cookie. It must pass them to the new host.

**Files:** Modify `main.py`. Test: `tests/test_old_host_bridge.py`.

- [ ] **Step 1: Add the tests and see them fail**

```bash
git apply --index $P/01-bridge.tests.patch && PYTHONPATH=. python3 -m pytest -q tests/test_old_host_bridge.py
```

Expected: `1 failed, 2 passed`. The failing test wants a 302 to the new host.

- [ ] **Step 2: Add the code and see them pass**

```bash
git apply --index $P/01-bridge.code.patch && PYTHONPATH=. python3 -m pytest -q tests/test_old_host_bridge.py
```

Expected: `3 passed`.

- [ ] **Step 3: Commit**

```bash
git commit -m "Pass sign-in callbacks from the old host to the new one"
```

### Task 2: Callbacks that explain themselves

**Files:** Create `services/friendly_connect.py`. Modify `routes/oauth_routes.py`. Test: `tests/test_connect_repair.py`.

What changes: every callback outcome becomes a redirect to `/connections` with a plain sentence. The state is tied
to the user and lasts 15 minutes. The missing `datetime` import is fixed. PKCE is dropped for TikTok's web flow.

- [ ] **Step 1: Tests fail**

```bash
git apply --index $P/02-callbacks.tests.patch && PYTHONPATH=. python3 -m pytest -q tests/test_connect_repair.py
```

Expected: `28 failed`.

- [ ] **Step 2: Code passes**

```bash
git apply --index $P/02-callbacks.code.patch && PYTHONPATH=. python3 -m pytest -q tests/test_connect_repair.py
```

Expected: `28 passed`.

- [ ] **Step 3: Commit**

```bash
git commit -m "Connecting an account ends in a plain sentence, never raw JSON"
```

### Task 3: Times, empty channel lists, disconnect

**Files:** Create `services/times.py`. Modify `routes/api_routes.py`, `routes/internal_routes.py`. Test: `tests/test_post_times.py`.

What changes: times are stored as UTC; an assistant's time without a zone is refused with `missing_timezone`; dragging
a post on the calendar works; a post needs a channel; disconnecting erases the tokens.

- [ ] **Step 1: Tests fail**

```bash
git apply --index $P/03-times.tests.patch && PYTHONPATH=. python3 -m pytest -q tests/test_post_times.py
```

Expected: a collection error, because `services.times` does not exist.

- [ ] **Step 2: Code passes**

```bash
git apply --index $P/03-times.code.patch && PYTHONPATH=. python3 -m pytest -q tests/test_post_times.py
```

Expected: `5 passed`.

- [ ] **Step 3: Commit, then run the full suite.** Expected: 317 passed.

```bash
git commit -m "Store times in UTC, require a channel, erase tokens on disconnect"
```

- [ ] **Step 4: PR 1.** Show the user; merge on their yes.

**Live check after the deploy.** The bridge exists only in the new build:

```bash
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' 'https://gootier.jhomeautomation.com/oauth/linkedin/callback?code=x&state=y'
```

Expected: `302 https://gootier.biztek.io/oauth/linkedin/callback?code=x&state=y`. Then the owner signs in with Google,
connects LinkedIn and YouTube, and posts one line of text to LinkedIn. **This is the first real post Gootier has ever
made; do not start Phase 4 until it has appeared on LinkedIn.**

**Rollback:** revert the merge. No data changed.

---

## Phase 2: Public pages (PR 2, branch `feat/public-pages`)

### Task 4: Homepage, legal pages, deletion, and coming back after sign-in

**Files:** Create `services/next_page.py`, `services/account_deletion.py`, `templates/home.html`,
`templates/data_deletion.html`. Modify `routes/web_routes.py`, `routes/auth_routes.py`, `routes/oauth_routes.py`,
`templates/{login,privacy,terms,profile,public_base}.html`, `static/css/design-system.css`, `static/sw.js`.
Test: `tests/test_public_pages.py`.

- [ ] **Step 1: Tests fail**

```bash
git apply --index $P/04-public.tests.patch && PYTHONPATH=. python3 -m pytest -q tests/test_public_pages.py
```

Expected: `11 failed, 3 passed`.

- [ ] **Step 2: Code passes**

```bash
git apply --index $P/04-public.code.patch && PYTHONPATH=. python3 -m pytest -q tests/test_public_pages.py
```

Expected: `14 passed`.

- [ ] **Step 3: Set the operator and date.** `_OPERATOR` in `routes/web_routes.py` is already `Biztek.io` (D8). If the owner has given the exact
  legal name, use that, letter for letter. If not, keep `Biztek.io`, carry on, and list it as open in the PR. Put today's date in
  `_LEGAL_LAST_UPDATED`.
- [ ] **Step 4: Commit**

```bash
git commit -m "Public homepage, accurate legal pages, and delete my account"
```

### Task 5: Design pass on the public pages

- [ ] **Step 1:** Invoke the `myweb-design` skill. The patch's markup and copy are correct and plain; the look is
  not finished. Keep every sentence about permissions, storage and deletion exactly as written: reviewers read them.
- [ ] **Step 2:** Run the app and look at `/`, `/privacy`, `/terms`, `/data-deletion`, `/login` and `/profile` at 1440, 1024
  and 390 wide. Scroll to the bottom of `/privacy`: the bar must stay visible. Text 16px or larger. Footer present.
- [ ] **Step 3:** Run the full suite. Expected: 331 passed. Commit, PR 2, merge on the user's yes.

**Live check:** `/` answers 200 signed out; `/data-deletion` answers 200; delete a throwaway account end to end.
**Rollback:** revert. Deleted accounts stay deleted.

**Now the owner can** verify `biztek.io` with Google and TikTok, and complete the app details in all consoles.

---

## Phase 3: Media and connection health (PR 3, branch `feat/media-and-connections`)

**Before merging, with D2 approved, the owner or an authorised session sets up storage:** a private S3 bucket
`gootier-media-prod` in `us-east-1`, all public access blocked, default encryption on. One IAM user limited to
`s3:GetObject`, `s3:PutObject` and `s3:DeleteObject` on `arn:aws:s3:::gootier-media-prod/*`. Its key goes straight
into Railway as `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. Set `MEDIA_BUCKET=gootier-media-prod` and
`MEDIA_BUCKET_REGION=us-east-1`. Without the bucket, production refuses uploads instead of writing to a disk that
is erased on every deploy.

### Task 6: Storage, media checks and token renewal

**Files:** Create `services/{storage,media_library,meta_graph,meta_signed_request,connections}.py`. Modify `models.py`,
`requirements.txt`. Test: `tests/web_helpers.py`, `tests/test_media_files.py`, `tests/test_connection_health.py`,
`tests/test_startup.py`, `tests/conftest.py`.

New tables: `media_files`, `media_upload_links`, `data_deletion_requests`. New columns on `social_connections`. The
migration marks old LinkedIn rows `needs_reconnect`; it deletes nothing. The upgrade was run on a Postgres with the old
schema and data. That run showed an old bug: on a deploy that adds a table, two workers can both try to create it and one
crashes. `_create_tables` in `models.py` now looks again instead.

- [ ] **Step 1: Tests fail**

```bash
git apply --index $P/06-core.tests.patch && PYTHONPATH=. python3 -m pytest -q tests/test_media_files.py
```

Expected: a collection error, because the new models do not exist.

- [ ] **Step 2: Add the services, and run the tests that need no page**

```bash
git apply --index $P/06-core.code.patch && pip install -r requirements.txt
PYTHONPATH=. python3 -m pytest -q tests/test_media_files.py tests/test_connection_health.py tests/test_startup.py -k 'public_link or private_address or plain_https or storage or signed_requests or renewal or outage or told_once or production_refuses or loses_the_race or real_failure'
```

Expected: `20 passed`.

- [ ] **Step 3: Commit**

```bash
git commit -m "Media library on our own domain, and connections that know when they end"
```

### Task 7: Uploads, Meta's callbacks and the new connect flows

**Files:** Create `routes/media_file_routes.py`, `routes/meta_callback_routes.py`, `templates/upload_link.html`. Modify `main.py`,
`routes/{oauth,api,web}_routes.py`, `services/scheduler.py`, `services/account_deletion.py`, `templates/data_deletion.html`.

- [ ] **Step 1: The page tests fail first**

```bash
PYTHONPATH=. python3 -m pytest -q tests/test_media_files.py::test_a_video_is_kept_as_it_is_and_served_in_ranges
```

Expected: 1 failed. The upload answers 404, since `/api/media/files` does not exist.

- [ ] **Step 2: Code passes**

```bash
git apply --index $P/07-core-routes.code.patch
PYTHONPATH=. python3 -m pytest -q tests/test_media_files.py tests/test_connection_health.py tests/test_connect_repair.py
```

Expected: `69 passed`.

- [ ] **Step 3: Commit, full suite** (expected: 375 passed), PR 3, merge on the user's yes.

```bash
git commit -m "Uploads, Meta deletion callbacks, and connect flows that check permissions"
```

**Live check:** upload a photo and an MP4; open each `/media/` link in a signed-out browser and with
`curl -sI -H 'Range: bytes=0-9'` (expect 206 and no redirect). Reconnect LinkedIn. Meta's console has a **Test** button for
the deletion callback: use it once the app details are in.
**Rollback:** revert. New tables and columns are ignored by the old code. Keep the bucket.

---

## Phase 4: Publishing (PR 4, branch `feat/publishing-core`)

### Task 8: The publishing engine and five platforms

**Files:** Create `services/publishing/{__init__,types,engine,meta,linkedin,youtube,tiktok}.py`. Modify `models.py`. Test:
`tests/publishing_helpers.py`, `tests/test_publishing_engine.py`, `tests/test_publishing_platforms.py`.

- [ ] **Step 1: Tests fail**

```bash
git apply --index $P/08-publishing.tests.patch && PYTHONPATH=. python3 -m pytest -q tests/test_publishing_engine.py tests/test_publishing_platforms.py
```

Expected: collection errors, because `services.publishing` does not exist.

- [ ] **Step 2: Code passes**

```bash
git apply --index $P/08-publishing.code.patch && PYTHONPATH=. python3 -m pytest -q tests/test_publishing_engine.py tests/test_publishing_platforms.py
```

Expected: `26 passed, 1 skipped`. The skipped test is the race.

- [ ] **Step 3: Run the race on Postgres.** This is the test that shows customers cannot be double-posted.

```bash
(
export LC_ALL=C PATH="$PATH:/opt/homebrew/bin"; T=$(mktemp -d)
N=$(python3 -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1])")
initdb -E UTF8 --locale=C -D "$T/d" -U t >/dev/null
pg_ctl -D "$T/d" -o "-p $N -c listen_addresses=127.0.0.1 -c unix_socket_directories=''" -l "$T/log" -w start >/dev/null </dev/null
createdb -h 127.0.0.1 -p $N -U t t
TEST_POSTGRES_URL=postgresql+psycopg://t@127.0.0.1:$N/t PYTHONPATH=. python3 -m pytest -q tests/test_publishing_engine.py -k postgres
pg_ctl -D "$T/d" -m fast stop >/dev/null
)
```

Expected: `1 passed`.

- [ ] **Step 4: Re-read the platform documents against the code.** The field names came through a summarising reader. Open
  each page and compare: LinkedIn `/rest/posts`, images and videos; Meta `/media`, `/media_publish`,
  `content_publishing_limit`; TikTok inbox, direct post, creator info and status; YouTube resumable upload. Fix the
  code and its test together. Write in the PR body what you checked.
- [ ] **Step 5: Commit**

```bash
git commit -m "Publishing core: claim each channel before sending, one module per platform"
```

### Task 9: One way to make a post, and pages that show the result

**Files:** Create `services/posts.py`, `services/platform_cards.py`, `routes/post_routes.py`, `templates/tiktok_approve.html`. Modify
`main.py`, `routes/{api,internal,oauth,web}_routes.py`, `services/scheduler.py`,
`templates/{base,compose,connections,dashboard,scheduled}.html`, `static/css/design-system.css`, `static/sw.js`. Delete
`services/social_publish.py`. Test: `tests/test_posts.py`, `tests/test_internal_mcp_routes.py`, `tests/test_connection_health.py`.

What changes: Compose, the campaign builder and MCP all create posts through `services/posts.py`. Posts scheduled before this
deploy are adopted at start-up. `/scheduled` becomes **Posts**, with tabs. New routes for assistants: `connect-link`,
`upload-link`, `media`, `post`, `posts`, `cancel-post`. `OPEN_PLATFORMS` decides which platforms customers can connect.

- [ ] **Step 1: Tests fail**

```bash
git apply --index $P/09-posts.tests.patch && PYTHONPATH=. python3 -m pytest -q tests/test_posts.py
```

Expected: a collection error, because `routes.post_routes` does not exist.

- [ ] **Step 2: Code passes**

```bash
git apply --index $P/09-posts.code.patch && PYTHONPATH=. python3 -m pytest -q tests/test_posts.py tests/test_internal_mcp_routes.py tests/test_connection_health.py
```

Expected: `56 passed`.

- [ ] **Step 3: Commit, then the full suite.** Expected: 418 passed, 1 skipped.

```bash
git commit -m "Posts with a result per channel, TikTok approval, and assistant routes"
```

### Task 10: Design pass on Connections, Posts, Compose and Approve for TikTok

- [ ] **Step 1:** Invoke `myweb-design`. These pages have never been seen in a browser. Expect to fix spacing and layout.
- [ ] **Step 2:** On **Approve for TikTok**, do not change these, because TikTok checks them: the account name; the privacy list with
  nothing chosen; Comment, Duet and Stitch unticked; the two commercial-content labels; the music confirmation above the
  button; no Gootier watermark on the preview.
- [ ] **Step 3:** With the app running and made-up connections in a local database, check at 1440, 1024 and 390 wide: all four Posts
  tabs, a failed channel with and without Try again, every state of a Connections card, Compose with YouTube ticked, an
  upload that is refused, and each choice on the TikTok page. Check with the keyboard only, too.
- [ ] **Step 4:** Commit. PR 4, merge on the user's yes.

**Before testing Meta:** the owner creates the Facebook Login for Business configuration (user access token) and sets
`META_LOGIN_CONFIG_ID`. The Meta app is unpublished, so the test account needs a role on it.

**Before testing TikTok (D9):** production's key belongs to an empty draft and cannot work. The owner puts the **sandbox** key and secret
in `/admin/env`, adds `https://gootier.biztek.io/oauth/tiktok/callback` to the sandbox, verifies the domain there, and sets
`TIKTOK_OAUTH_REDIRECT` to the same address. Leave `tiktok` out of `OPEN_PLATFORMS`.

**Live check, one platform at a time, with the owner's accounts.** Tick each only after seeing the post on the platform:

| | Connect | Text | Photo | Video | Scheduled | Refused permission reads well | Disconnect |
|---|---|---|---|---|---|---|---|
| LinkedIn | [ ] | [ ] | [ ] | [ ] | [ ] | [ ] | [ ] |
| Facebook | [ ] | [ ] | [ ] | [ ] | [ ] | [ ] | [ ] |
| Instagram | [ ] | n/a | [ ] | [ ] | [ ] | [ ] | [ ] |
| YouTube | [ ] | n/a | n/a | [ ] | [ ] | [ ] | [ ] |
| TikTok inbox | [ ] | n/a | [ ] | [ ] | [ ] | [ ] | [ ] |

Also test Instagram on an account whose Page is reached through a business portfolio (see the submission pack).

**Then open LinkedIn to customers.** It is the default in `OPEN_PLATFORMS`; administrators can always connect the rest.

**Rollback:** first set `OPEN_PLATFORMS` to `none`, then revert. Posts already sent stay sent. Posts still waiting have rows in both
shapes, so the old scheduler would pick them up: **cancel or finish waiting posts before reverting**, or it may send again.

---

## Phase 5: Callback move and submissions (owner, with D1 approved)

### Task 11: Move each callback to the new address

Do one platform completely before the next. LinkedIn first, then YouTube and Google sign-in, then Meta.
TikTok already uses the new address, set before its live check.

- [ ] **Step 1:** The owner adds the new address beside the old one in the console. The list is in the submission pack.
- [ ] **Step 2:** Set that platform's value in `/admin/env`: `LINKEDIN_OAUTH_REDIRECT`, `YOUTUBE_OAUTH_REDIRECT`, `GOOGLE_AUTH_REDIRECT`,
  or `META_OAUTH_REDIRECT`.
- [ ] **Step 3:** Connect a real account. If it fails, put the old value back: it still works through the bridge.
- [ ] **Step 4:** Record the review videos and submit, following [the submission pack](../../oauth-approvals.md).
- [ ] **Step 5: TikTok, once approved.** Disconnect the sandbox connection and cancel its waiting posts. The owner then puts the production key and
  secret in `/admin/env`. Connect again and post once.
- [ ] **Step 6: Meta, once approved.** The owner publishes the app.
- [ ] **Step 7:** When a platform is approved and has passed its step above, add it to `OPEN_PLATFORMS` and connect with an account that has **no role** on the app.

Remove old addresses no sooner than 30 days after the last move. Keep the bridge.

---

## Phase 6: AI assistants (PR 5a and 5b, two other repos)

Start after PR 4 is live. Each repo has its own worktree, branch, suite and deploy rules: read its `HANDOFF.md` first.
Old and new versions work together in either order.

### Task 12: The MCP Server (`Biztek-MCP-Server`, cut against `cc06198`)

**Files:** Modify `app/billing/gootier_client.py`, `app/mcp_app/{server,tool_access,tools_gootier}.py`. Test:
`tests/test_tools_gootier.py`, `tests/test_gootier_wiring.py`, `tests/test_backoffice_registration.py`.

Adds `gootier_connect_channel`, `gootier_upload_link`, `gootier_list_media`, `gootier_get_post`, `gootier_list_posts` and
`gootier_cancel_post`, and YouTube choices on `gootier_schedule_post`. The upload and media tools return links, so they
are on the repo's `EGRESS_TOOLS` list, which keeps them out of shared accounts for good.

- [ ] **Step 1:** Set `P` to the full path of the patch folder in the Gootier repo. Tests fail, then pass:

```bash
git apply --index $P/12-mcp-server.tests.patch && .venv/bin/python -m pytest -q tests/test_tools_gootier.py tests/test_gootier_wiring.py
git apply --index $P/12-mcp-server.code.patch && .venv/bin/python -m pytest -q tests/test_tools_gootier.py tests/test_gootier_wiring.py tests/test_no_egress_with_account.py tests/test_tool_access.py
```

Expected: failures, then `85 passed`.

- [ ] **Step 2:** Run that repo's full suite in shards. Only the related test files were run on the prototype.
- [ ] **Step 3:** Commit `Gootier tools: connect, upload, follow and cancel posts`. PR, merge on the user's yes.

### Task 13: The Gootier MCP (`Gootier-MCP-Server`, cut against `5b73e75`)

**Files:** Modify `app/billing/gootier_client.py`, `app/mcp_app/{server,tools_gootier}.py`. Test: `tests/test_tools_gootier.py`,
`tests/test_mcp_server.py`.

The same six tools. It also fixes a bug found here: Gootier puts its reasons under `detail`, but this client read only the top
level, so customers got "Could not complete that right now" in place of the real reason, including when they were out of tokens.

- [ ] **Step 1:** Tests fail, then pass:

```bash
git apply --index $P/13-gootier-mcp.tests.patch && .venv/bin/python -m pytest -q tests/test_tools_gootier.py tests/test_mcp_server.py
git apply --index $P/13-gootier-mcp.code.patch && .venv/bin/python -m pytest -q
```

Expected: failures, then `102 passed`.

- [ ] **Step 2:** Commit `Connect, upload, follow and cancel posts; show Gootier's own reasons`. PR, merge on the user's yes.

**Live check for both, from a real assistant with a customer account:** ask which channels are connected; get a connect link and
use it; get an upload link and add a video; schedule with a time that has no zone (refused with a reason); schedule properly;
ask what happened; cancel one. For TikTok Direct Post, confirm the assistant gives a link and cannot choose the audience.

---

## Phase 7: Customer how-to videos

Shots and narration are in the spec, section 8. The Connections page shows a video as soon as its files exist and written steps
until then, so nothing waits for these.

### Task 14: Record, edit and add each video

- [ ] **Step 1:** Record the **live app** once that platform works, with the owner's account. Meta and TikTok can be recorded
  before approval by someone with a role on the app. Never mock a screen. Remove personal details from view.
- [ ] **Step 2:** Edit to 60 to 90 seconds at 1080p with narration and captions. Trimming waits is fine here. It is not
  fine in review recordings.
- [ ] **Step 3:** Export, with `NAME` one of `connect-meta`, `connect-linkedin`, `connect-youtube`, `connect-tiktok`:

```bash
ffmpeg -i edited.mov -c:v libx264 -crf 24 -preset slow -pix_fmt yuv420p -c:a aac -b:a 96k -movflags +faststart static/videos/NAME.mp4
ffmpeg -ss 3 -i static/videos/NAME.mp4 -frames:v 1 static/videos/NAME.jpg
```

- [ ] **Step 4:** Write `static/videos/NAME.vtt` from the narration. Watch it once with the sound off.
- [ ] **Step 5:** Keep each file under 15 MB. Check `/connections` shows it, then PR, merge on the user's yes.
- [ ] **Step 6:** The assistant video (`connect-assistant`) belongs to no platform. Add it at the end of
  `templates/connections.html`, just before the content block ends, once its three files exist:

```html
<section class="card-x connect-card" id="assistant"><div class="card-x-body">
  <h2 class="h5">Post from your AI assistant</h2>
  <p>Ask your assistant to connect an account, add a video, and schedule a post for you.</p>
  <video controls preload="none" playsinline poster="/static/videos/connect-assistant.jpg">
    <source src="/static/videos/connect-assistant.mp4" type="video/mp4">
    <track kind="captions" srclang="en" label="English" src="/static/videos/connect-assistant.vtt" default>
  </video>
</div></section>
```

---

## Finishing

- [ ] Append a `HANDOFF.md` section and refresh `STATUS.md` with every PR: commit, deploy id, what was seen live, what was not.
- [ ] After launch, look at failed channels each day for a week. Group them by `error_code` in `post_targets`.
- [ ] Ask Google for a bigger upload limit when YouTube uploads pass about 50 a day.

## Dates to remember

| Date | What |
|---|---|
| 2027-01-01 | Railway stops reading `railway.toml` as config; move those settings first |
| 2027-01-21 | Meta removes Graph v21.0, which today's production calls are silently served by. PR 3 moves to v27.0 |
| 2027-11-16 | LinkedIn stops serving version `202611` (`VERSION` in `services/publishing/linkedin.py`) |
| Yearly | Meta Data Use Checkup |
