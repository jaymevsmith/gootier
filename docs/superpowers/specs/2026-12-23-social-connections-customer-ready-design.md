# Social connections, customer-ready: design

Date: 2026-12-23. Status: **approved by the user on 2026-12-24**, with D1 to D9 as recommended. The build is in progress on `fix/social-connect-repair`.
Plan: `docs/superpowers/plans/2026-12-23-social-connections-customer-ready-plan.md`.
Submission pack: `docs/oauth-approvals.md`.

## Goal

A customer signs in to Gootier (or asks their own AI assistant through the MCP server), connects their
social accounts, gives Gootier an image or video, and posts now or on a schedule to Facebook, Instagram,
LinkedIn, YouTube and TikTok. They see what happened to every post, and what to do when something fails.

**Scope assumption.** "Ad publishing" means publishing ad videos and images as **ordinary posts**. Paid
campaigns with budgets, audiences and bidding use different APIs, permissions and reviews on every platform
and are a **separate later project**.

Also out of scope: LinkedIn Company Pages, Instagram without a Facebook Page, engagement analytics for
Facebook and Instagram, carousels, comment management, and X (removed on purpose).

## What is true today

Checked 2026-12-23 against `origin/main` `aa7434e`, the running production container (read-only, no secret
printed), public endpoints, and official platform docs. **Gootier has never published anything.** Production
holds one post, marked `published`, whose result set is empty: it was sent to zero channels.

### Blockers nobody had listed

| # | Finding | Evidence |
|---|---|---|
| N1 | **Every connect and Google sign-in breaks at the callback.** Customers use `gootier.biztek.io`. The session cookie is host-only. All five callbacks return to `gootier.jhomeautomation.com`, where that cookie does not exist, so the customer gets a raw 401. Google sign-in sets its cookie on the old host, then lands signed out on the new one. In place since the 2026-10-11 redirect; the last successful connection was 2026-09-26. | `auth.py` `set_session_cookie` sets no domain; `main.py` exempts `/oauth/`; live callbacks answer `401 {"detail":"Not authenticated"}` |
| N2 | **Scheduled posts can go out twice.** Production runs 2 gunicorn workers, each with its own scheduler, and due posts are read without being claimed. | `/proc/1/cmdline` shows `-w 2`; `services/scheduler.py` `_process_due_posts` |
| N3 | **Customers cannot add media.** Every upload goes to the media provider's CDN with a key it rejects. A stale database row overrides the working key in Railway's variables. There is no video upload at all; Compose asks for a URL. | Provider answers 401 to the database key and accepts the variable's key |
| N4 | **Failures are invisible.** No page reads `publish_results`. The Queue lists only pending posts. | grep of templates and static JS |
| N5 | **An empty channel list "publishes".** `POST /api/social/posts` lacks the guard the MCP route has. This made the one false `published` post. | `routes/api_routes.py` `create_post` |
| N6 | **Dragging a post on the calendar always fails.** The browser sends a time with a zone; the code compares it with one without, a TypeError and a 500. | Reproduced with the same Pydantic model |
| N7 | **Disconnect keeps the tokens.** It only clears `is_active`, while the privacy page says the token is deleted. | `routes/api_routes.py` `disconnect` |
| N8 | **There is no public homepage.** `/` redirects to `/login`. Google and TikTok both require a real public site. | Live: 303 to `/login` |
| N9 | `ENV` is not set in production, so session and CSRF cookies lack the `Secure` flag. | Live `Set-Cookie` header |
| N10 | `APP_URL` still resolves to the old host: a database row from 2026-05-31 overrides the variable changed in October. | Container check |

N3, N9 and N10 are settings the owner can fix in minutes. N1 is a few lines of code.

### The supplied leads

| Lead | Verdict |
|---|---|
| 1. YouTube redirect points at the sign-in callback | **Confirmed.** That handler expects user id 0 in the state, so it always says "Invalid or forged sign-in state". The right old-host URL is **already registered** at Google, so this is a settings change. |
| 1. `datetime` NameError | **Confirmed.** `datetime` is not in the module or the function. Fixing the redirect alone would expose this next. |
| 1. Google app status | Unknown (console). Testing means 100 named users and connections that die after 7 days. |
| 2. TikTok pulls from a domain that is not ours | **Confirmed; it can never work.** The domain must be ours, and redirects are refused. |
| 2. TikTok app (console) | **New, and it blocks everything else.** Production Gootier uses the key of an empty draft app that was never submitted. A filled-in sandbox exists under another key. |
| 2. No TikTok expiry or refresh | **Confirmed, worse than thought.** Current docs say 2-hour access tokens and 180-day refresh tokens that rotate on every use. |
| 2. Inbox request | **New.** The inbox endpoint accepts only `source_info`. The caption and privacy we send are not part of it, so the customer's caption never arrives. |
| 3. Graph v19.0 expired | **Confirmed.** Expired 2026-05-21. Calls are silently served as v21.0, which retires 2027-01-21. Current is v27.0. |
| 3. Page token lifetime | **Confirmed problem.** Without the long-lived exchange, Page tokens die within hours. With it they carry no expiry date. |
| 3. Business portfolio pages | **Confirmed.** `/me/accounts` leaves them out unless `business_management` is granted. |
| 3. "App not active" | **Explained.** The Meta app is Unpublished, so only people with a role on it can connect. Publishing alone will not fix it: App Review comes first. |
| 3. Tech Provider access verification | **Partly wrong now.** Meta announced on 2026-10-09 that the Access Verification form goes away. The console still requires "Become a Tech Provider", and Business Verification and App Review remain. None is started. |
| 3. Reels publish even if not processed | **Confirmed.** The loop falls through to `media_publish` on timeout or error. |
| 3. Instagram Login | Workable, no Page needed, but one Meta app can use Facebook Login **or** Instagram Login, not both. Deferred. |
| 4. LinkedIn drops images; no expiry | **Confirmed.** Tokens last 60 days. By date, all three connections have expired. |
| 5. Public pages | **Confirmed**, plus N7 and N8. The old submission doc also claims LinkedIn posting needs a partner program; it is self-serve. |
| 6. Raw JSON errors | **Confirmed** on all four callbacks. |
| 7. Old host | **Confirmed**; it is the cause of N1. |
| 8. AI key invalid | **Still invalid** (401 today). AI drafts fail in the app and through MCP. |

### Meta and TikTok consoles

Read on 2026-12-23 by another session, changing nothing. Details are in the submission pack. They affect the design in three ways:

1. **Meta sign-in uses a configuration.** The app has Facebook Login for Business. Meta still accepts a plain permission list with
   user tokens but recommends a configuration. The code supports both: the owner creates one with a **user** access token and
   sets `META_LOGIN_CONFIG_ID`.
2. **TikTok is tested on the live site with the sandbox key**, then switched back after approval. The video must show the
   live domain, no TikTok connection exists to break, and customers cannot see TikTok until it is opened.
3. **The company on every form is Biztek.io**, as the user answered on 2026-12-23. The Meta portfolio still says "Jhome Automation
   Consultant LLC" and must be corrected before verification.

## Approaches considered

1. **Patch in place.** Fix the bugs where they are and submit. Fastest, but per-channel results, retries,
   TikTok approval and processing waits have nowhere to live, and double posting stays likely.
2. **A small publishing core (recommended).** One row per post per channel, claimed before it is sent, with a
   module per platform. Gootier keeps its own media. It fits the existing app and scheduler.
3. **A third-party posting API** that already holds approvals. Fastest to market, but it adds a monthly cost
   per connected profile, puts another company's name on the consent screens, and hands customer tokens to it.

Approach 2, with the small repairs shipped first so LinkedIn works at once.

## Design

### 1. Callback bridge and host cutover

**Bridge, first deploy.** The old host stops exempting `/oauth/`. It forwards the callback to the same path on
`gootier.biztek.io` with a **302** and `Cache-Control: no-store` (never a cached 301: the URL holds a one-time
code). The browser then has its cookie. The token exchange still sends the registered old-host `redirect_uri`,
which the platforms compare only as a string. No console change is needed, and Google sign-in is repaired too.

**Then move to `gootier.biztek.io` before any review.** Reviewers compare the app's domain, website and
recording; Google says to add every domain before verification; TikTok wants the demo on the website's own
domain. Order, one platform at a time:

1. Deploy the bridge and prove a LinkedIn connect on the old URI.
2. The owner **adds** the new callback beside the old one in that platform's console.
3. Flip that platform's `*_OAUTH_REDIRECT` in `/admin/env`. No deploy.
4. Connect a real account. On failure put the old value back: the old URI is still registered and bridged.
5. Submit for review. Remove old URIs no sooner than 30 days after the last flip. Keep the bridge.

**Needs the user's approval.** Google currently refuses both new-host URIs, so step 2 cannot be skipped.

### 2. Connection health

`social_connections` gains `status` (`active`, `needs_reconnect`, `disconnected`), `status_reason`, `scopes`,
`refresh_expires_at` and `provider_user_id`. `services/connections.py` alone creates, refreshes and retires
connections.

| Platform | Token handling |
|---|---|
| Facebook, Instagram | Exchange for a long-lived user token, then read Page tokens. Error 190 or 102 means reconnect. |
| LinkedIn | Store the 60-day expiry. No refresh for self-serve apps: ask to reconnect from 7 days before. |
| YouTube | Refresh with the stored refresh token. `invalid_grant` means reconnect. |
| TikTok | Refresh 10 minutes before expiry **under a row lock**, saving both tokens together because the old one dies at once. |

A daily pass flags connections about to lapse; the customer sees it on Connections and gets one email.
Disconnect revokes at the provider where possible and **erases the tokens**.

**Callback outcomes** are always a redirect to `/connections` with plain words: cancelled, permission missing
(which one, and "Try again"), no Page found (how to make one), no channel found, link expired, platform
unavailable. A signed-out callback goes to sign-in. No JSON or provider text reaches the customer.

### 3. Media on our own domain

New table `media_files` and a private storage bucket, served at `https://gootier.biztek.io/media/<token>.<ext>`
with byte ranges and no redirects. One verified domain then serves TikTok (video and photo), Instagram and
Facebook. Tokens are 32 random bytes; files are reachable by link because the platforms must fetch them.

- **Ways in:** browser upload, a public https link (copied in, with private addresses blocked at every
  redirect), an upload link for AI assistants, and finished AI generations (copied from the provider).
- **Checks on arrival**, not at posting time: type, size, length, codec. Images become JPEG, because
  Instagram takes only JPEG and TikTok takes no PNG. Limits: images 20 MB, video 300 MB.
- **Why not send bytes to TikTok?** File upload avoids domain verification, but photos cannot use it and
  TikTok's sharing guidelines discourage it for media already on a server. Our own domain covers both.

Storage is a new private S3 bucket, `gootier-media-prod`, in the existing AWS account, following Restorge.

### 4. One row per post per channel

New table `post_targets`, unique on (post, connection):

```
queued -> publishing -> published
                     -> delivered               (TikTok inbox: the customer finishes it in TikTok)
                     -> processing -> published | delivered | failed
                     -> failed
needs_approval -> queued          (TikTok Direct Post, after the customer approves)
queued | needs_approval -> cancelled
queued -> publishing -> queued    (only when the platform certainly did not post)
```

- **Claim before sending:** one `UPDATE ... WHERE status='queued'` that must change exactly one row. Two
  workers cannot send the same target.
- **Never guess.** If the final publish call times out, or a worker dies mid-send, the target becomes `failed`
  with `outcome_unknown`: "This may have gone out. Check the account before posting again." It is not retried.
- **Processing is asynchronous.** Reels, TikTok and LinkedIn video are checked each minute, up to 30 minutes.
  A container that is not `FINISHED` is never published.
- **"Post now"** queues immediately and answers `publishing`; the page and MCP poll.
- A post whose requested AI media failed is failed, not published without its picture.
- `social_posts.status` and `publish_results` are still written from the targets, so the calendar and
  LinkedIn analytics keep working.

Each platform is a module in `services/publishing/` with `validate`, `start` and `poll`. `validate` runs when
the post is saved, so "Instagram needs an image or video" appears then, not at 9 a.m. on launch day.

| Platform | Publishes | Notable rules |
|---|---|---|
| Facebook Page | text, link, photo, video | Video through `/videos` with `file_url` |
| Instagram | photo, Reel | Read the daily limit from the API, never hard-code it |
| LinkedIn profile | text, link, image, video | `/rest/posts` with a dated version header; escape reserved characters |
| YouTube | video | Customer chooses title, visibility and audience; resumable upload |
| TikTok | video, photo | See below |

YouTube allows **100 uploads a day for all customers together**. When YouTube says the limit is reached, Gootier
keeps the video, tells the customer, and tries again the next day. A compliance audit raises the limit and should
be requested at about 50 a day.

### 5. TikTok

| | Inbox | Direct Post |
|---|---|---|
| Permission | `video.upload` | `video.publish` |
| Customer's last step | Opens TikTok, adds caption, posts | None at posting time |
| Gate | App review | App review **and** an audit |
| Before the audit | Works | Private only, 5 users a day, and the account itself must be private |

**Build both; launch on inbox; switch to Direct Post when the audit passes** (`TIKTOK_POST_MODE`). In inbox
mode the caption cannot be sent, so Gootier shows it with a Copy button.

**Choices for posts scheduled through an AI assistant.** TikTok requires the person to pick the privacy level
themselves, with no default, on a screen showing their account. An assistant must not pick it. So:

1. In Direct Post mode, `gootier_schedule_post` saves the TikTok target as `needs_approval` and returns a link.
   Anything the assistant sends for TikTok's choices is dropped.
2. The customer opens **Approve for TikTok**: preview, account name, editable title, privacy with nothing
   selected, comment/duet/stitch off, commercial-content disclosure, AI-generated label, the music
   confirmation, and an Approve button.
3. Gootier stores the choices with the time. At posting time it asks TikTok again. If the chosen privacy level
   is no longer offered, the target returns to `needs_approval`.
4. Other channels are not held up. If approval comes after the scheduled time, the button reads "Approve and
   post now". After 7 days it fails as `approval_expired`.

Posts made in Compose use the same page, reached from Posts, Needs you. TikTok's docs do not mention scheduling or assistants, so this is our
reading; the audit form should describe it openly.

### 6. Pages

- **Connections:** a card per platform with state (connected, reconnect, expiring), who it is for, what is
  needed first, written steps, and a how-to video when one exists. No "Set credentials in /admin/env" copy.
- **Posts** (replaces Queue at `/scheduled`): tabs **Upcoming, Needs you, Published, Failed**, in the URL, with
  a line per channel, a link to the live post, the reason for a failure, and Retry when it is safe.
- **Compose:** upload a picture or video, or give a link; per-platform options appear for the channels ticked.
- **Opening platforms:** `OPEN_PLATFORMS` in `/admin/env` lists what customers may connect (LinkedIn at first). The
  rest say "Coming soon". Administrators can always connect, for testing and for the review recordings.
- **Homepage** at `/` for signed-out visitors: what Gootier does, the five platforms, Privacy and Terms visible.
- **`/data-deletion`**, plus Meta's signed deletion and deauthorize callbacks with a status page.
- **Privacy and Terms:** remove X; name each permission; add the YouTube API Services statements; correct the
  storage and deletion wording. **Delete my account** on Profile, which the Terms already promise.

House rules apply: 16px body text, 1024px mobile nav, sticky nav, "Powered by Biztek.io", no vendor names.

### 7. The MCP path

Two servers call the same Gootier routes: the MCP Server (`gootier_*` tools, Backoffice customers) and the
Gootier MCP (Gootier's own customers). Today a customer can list channels, draft and schedule. They cannot
start a connect, supply a file, or learn why a post failed; drafts fail on the invalid AI key.

| Need | Change |
|---|---|
| Connect | New `gootier_connect_channel(platform)` returns a link to the right card. A customer created through MCP has no Gootier password, so sign-in offers "Continue from the Backoffice" and remembers the page they wanted. |
| Media | New `gootier_upload_link` (30 minutes, one file) and `gootier_list_media`. `image_url` and `video_url` accept any public https link, including a Cloud Storage download link, and are copied at once. |
| Schedule | A time without a zone is refused with a sentence. Per-channel problems come back at once. YouTube choices are parameters; TikTok returns the approval link. |
| Results | New `gootier_get_post`, `gootier_list_posts` and `gootier_cancel_post`, with a sentence per channel. |

Existing fields keep their names and meaning, so either side can deploy first. One exception, on purpose: "post now"
answers `publishing` instead of waiting for the result, and both servers read that correctly today.

**Found while testing:** Gootier puts its reasons under `detail`, but the Gootier MCP reads only the top level. Its
customers get "Could not complete that right now" instead of the real reason, even when they are out of tokens.
PR 5 fixes it.

### 8. Videos

**Review screencasts** are evidence. They are real recordings of the live app, with a real account, a real
consent screen and the real post appearing. Never generated, mocked, sped up or edited to hide a step. Scripts
are in `docs/oauth-approvals.md`.

**Customer how-to videos** teach. Also recorded from the live app, but trimmed, captioned and narrated.
1080p, 60 to 90 seconds, captions file, poster image, no autoplay, played from our own domain.

| Video | Shots | Narration |
|---|---|---|
| Facebook and Instagram | 1 Connections, press Connect. 2 Meta's window: choose the Page and the Instagram account. 3 Back in Gootier, both connected. 4 Post a photo to both. 5 Both live posts. | "Connect Facebook and Instagram together. Choose Connect, then sign in to Facebook. Pick the Page and the Instagram account you want to post to. Instagram must be a professional account linked to a Facebook Page. You're back in Gootier, and both are ready. Write your post, add a photo, choose both, and post." |
| LinkedIn | 1 Connect. 2 LinkedIn's Allow screen. 3 Schedule a post with an image. 4 Posts, Upcoming, then live. | "Connect LinkedIn, and choose Allow. Gootier posts to your personal profile. LinkedIn asks you to reconnect every sixty days, and we'll remind you. Write your post, pick a day and time, and Gootier does the rest." |
| YouTube | 1 Connect, choose the Google account and channel. 2 Upload a video. 3 Title, visibility, made-for-kids. 4 The video on the channel. | "Connect YouTube and pick your channel. Upload your video, then give it a title. Choose who can see it, and tell YouTube whether it's made for kids. Post it now, or schedule it." |
| TikTok | 1 Connect. 2 Upload and schedule. 3 The phone notification. 4 Paste the caption, post. | "Connect TikTok and upload your video. At the time you choose, Gootier sends it to your TikTok inbox. Open TikTok, tap the notification, paste your caption, and post." (Re-record when Direct Post opens.) |
| From your AI assistant | 1 Ask for channels. 2 Open the upload link, drop a file. 3 Ask it to schedule. 4 Approve for TikTok. 5 Ask what happened. | "Ask your assistant which channels are connected. Ask for an upload link and drop in your video. Say what to post and when. TikTok needs your approval, so open the link and choose who can see it. Later, just ask how it went." |

Meta and TikTok videos can be recorded before approval using an account with a role on the app. Each card shows
written steps until its video exists, so no launch waits on a video.

## Safety and data

- Existing data is preserved. Migrations only add tables and columns, in the app's `init_db` style. The one
  existing post is left alone. The three LinkedIn connections become `needs_reconnect` (they have no expiry
  recorded and are older than 60 days).
- Tokens stay encrypted and never reach logs, results, pages or MCP. Provider error bodies are logged after
  redaction and never shown.
- The OAuth state gains a 15-minute lifetime. PKCE is dropped for TikTok web: its docs require it only for
  mobile and desktop, with a different encoding from ours. Confirm in the sandbox.

## Testing

Tests first, local only, no GitHub Actions. Platform calls are faked with `httpx.MockTransport` against
documented responses. Live checks per platform before calling it done: connect, post now, schedule, a refused
permission, a forced expiry, disconnect. Two schedulers racing one post must send exactly once, tested on
Postgres, since SQLite cannot show it.

## Order

1. **Today, owner settings** (no code): media key, AI key, `APP_URL`, YouTube redirect, `ENV`.
2. **PR 1 Repair:** bridge, friendly callbacks, the crash, empty-channel guard, calendar. LinkedIn text posts work.
3. **PR 2 Public pages:** homepage, privacy, terms, deletion instructions, delete my account. Meta Business Verification starts now, in
   parallel, because it takes the longest and needs no code.
4. **PR 3 Media and connections:** storage, uploads, token renewal, Meta's deletion callbacks.
5. **PR 4 Publishing:** one row per post per channel, the five platforms, and the pages.
6. **Submissions:** register new callbacks, record screencasts, submit all three.
7. **PR 5 MCP** in the two MCP repos. **Videos** as each platform works.

LinkedIn can open to customers after PR 4 with **no review**. The others open as approvals arrive. Published
estimates: Meta App Review about a week after verification (up to 14 business days, a secondary source);
Google 10 days to several months; TikTok review several days to two weeks, with no published audit time.

## Decisions for the user

| # | Decision | Recommendation |
|---|---|---|
| D1 | Move the callbacks to `gootier.biztek.io` before review? | **Yes**, in the order in section 1. |
| D2 | Create the S3 bucket `gootier-media-prod` (small monthly AWS cost)? | **Yes.** Nothing visual can be posted reliably without it. |
| D3 | TikTok: inbox now and Direct Post after the audit, or wait? | **Inbox now**, one review asking for both permissions. |
| D4 | Ask Meta for `business_management`? | **Yes.** Many real businesses keep their Page in a portfolio and would see "no Pages found". |
| D5 | Offer Instagram without a Facebook Page? | **Not now.** It needs a second Meta app and review. |
| D6 | LinkedIn Company Pages? | **Later**, as its own project: separate app and vetting. |
| D7 | Open platforms one at a time? | **Yes**, LinkedIn first. Unapproved ones say "Coming soon". |
| D8 | Which company runs Gootier? | **Answered 2026-12-23: Biztek.io.** Still open: **[OWNER TO FILL IN: exact name as printed on the registration, with any suffix such as LLC]**. It blocks Business Verification, not the build. |
| D9 | Use the TikTok sandbox key on the live site while testing and recording? | **Yes.** A staging copy costs more and shows the wrong domain in the review video. |

## Prototype

The code in the plan was written and tested in a throwaway copy; the app itself is untouched. At the last stage 418
tests pass, up from 281, and four workers racing for 25 posts on Postgres sent each one once. Platforms were
faked from their documentation, so **no call to a real platform, no real storage and no page in a browser has been
tested**. The plan lists the live checks that cover those.

## Not verified

Google and LinkedIn console state; in Meta, the "Required actions" item, permission access levels, roles and callback
addresses; in TikTok, whether the sandbox allows Direct Post, its callback addresses, and whether Individual ownership matters; whether `support@biztek.io` receives mail; which account owns the Google verification record on
`biztek.io`; and whether Page access held through a business also needs `ads_read` for Instagram (Meta's docs
disagree; test it before submitting). Doc extracts came through a summarising reader, so the build must
re-check exact field names against the linked pages.
