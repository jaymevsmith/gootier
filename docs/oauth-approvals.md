# Social platform approvals: submission pack

Rewritten 2026-12-23 from each platform's current documentation. It replaces the earlier version, which had
wrong hosts, wrong LinkedIn rules and wrong TikTok behaviour.

**How to read the claims.** Facts marked † come from secondary sources or could not be confirmed in official
docs. Check them on the page itself when you submit. Nothing here was read from a developer console: what we
do not know about your consoles is listed under [Console unknowns](#console-unknowns).

**Do not submit before** PR 1 to PR 4 of
[the plan](superpowers/plans/2026-12-23-social-connections-customer-ready-plan.md) are live and the platform
works end to end with your own account. Reviewers use the live app.

| Platform | What it needs | Can customers use it before approval? | Published time |
|---|---|---|---|
| LinkedIn (personal profile) | Two self-serve products. **No review.** | Yes, at once | None |
| Facebook and Instagram | Business Verification, then App Review | No: only people with a role on the app | Verification up to 14 business days†; review usually within a week |
| YouTube | Google app verification | Limited: warning screen, 100 users ever, may be blocked outright† | Google's pages disagree: up to 10 days, or several months |
| TikTok, inbox | App review | No: sandbox testers only | "Several days to two weeks" |
| TikTok, Direct Post | App review, **then** an audit | Private posts only, 5 users a day | No time published |

## Only the owner can do these

An assistant can prepare every text and file below. These steps need you:

1. Sign in to each console, and keep two-step sign-in on for those accounts.
2. Give the **registered legal name**, address, phone and documents for Meta Business Verification. The name in
   Gootier's Terms and Privacy page must match. This is decision D8 and it blocks Meta and Google.
3. Accept each platform's developer terms.
4. Prove the domain: add the DNS records Google and TikTok give you for `biztek.io` (managed in Route 53).
5. Create or approve reviewer test accounts, and type their passwords into the review forms yourself.
6. Connect your own real accounts, grant the permissions on camera, and post.
7. Press Submit, and answer reviewer messages.
8. Set new secrets directly in Railway or `/admin/env`. Never paste them in a chat or a file.

## Shared facts to copy

| Field | Value |
|---|---|
| App name | Gootier |
| Website | `https://gootier.biztek.io/` |
| Privacy policy | `https://gootier.biztek.io/privacy` |
| Terms of service | `https://gootier.biztek.io/terms` |
| Data deletion instructions | `https://gootier.biztek.io/data-deletion` |
| Support email | `support@biztek.io` (send it a test message first; we have not confirmed it is received) |
| Category | Business tools / social media management |
| Short description | Gootier lets a business write, schedule and publish its own posts to the social accounts it connects. |

**Longer description.** Gootier is a scheduling and publishing tool for small businesses. Any business can
create an account, connect the social accounts it manages, upload a picture or video, write the text, and
publish now or at a chosen time. The customer decides what is posted, where and when. Gootier then shows
whether each post went out, with a link to it. Customers can disconnect an account or delete their Gootier
account at any time.

### Callback addresses

Register the **new** address beside the old one. Remove nothing until 30 days after the switch.

| Platform | New | Old, keep for now |
|---|---|---|
| Facebook and Instagram | `https://gootier.biztek.io/oauth/facebook/callback` | `https://gootier.jhomeautomation.com/oauth/facebook/callback` |
| LinkedIn | `https://gootier.biztek.io/oauth/linkedin/callback` | `https://gootier.jhomeautomation.com/oauth/linkedin/callback` |
| YouTube | `https://gootier.biztek.io/oauth/youtube/callback` | `https://gootier.jhomeautomation.com/oauth/youtube/callback` |
| Google sign-in (same Google client) | `https://gootier.biztek.io/oauth/google/callback` | `https://gootier.jhomeautomation.com/oauth/google/callback` |
| TikTok | `https://gootier.biztek.io/oauth/tiktok/callback` | `https://gootier.jhomeautomation.com/oauth/tiktok/callback` |

The value in `/admin/env` (`*_OAUTH_REDIRECT`) must match the registered address character for character.

## Recording rules for every review video

- Record the **live app at `https://gootier.biztek.io`**, with a real account. Never a mock-up, a generated
  clip, or a cut that hides a step. A reviewer who cannot repeat what they saw will refuse it.
- 1080p or better, app and platform in English, address bar visible, pointer visible, no sound needed. Add
  short captions that name the permission being used.
- Start signed out. Show the sign-in, the consent screen with **every** permission visible, and the real post
  on the platform at the end.
- Hide your notifications and bookmarks. Do not show passwords, `/admin/env`, or another customer's data.
- These are separate from the customer how-to videos, which are trimmed and narrated.

---

## 1. LinkedIn: no review needed

**In the console.** Developer app linked to your company's LinkedIn Page. Under Products, add
**Share on LinkedIn** and **Sign In with LinkedIn using OpenID Connect**. Both are granted without a review.
Add the callback address under Auth.

**Permissions:** `openid`, `profile`, `email`, `w_member_social`.

Posts go to the person's **own profile**. Company Pages need a separate app and vetting, and are not part of
this work. A connection lasts 60 days and must then be renewed by the customer.

**Check:** connect, post text, post a picture, schedule one, disconnect.

---

## 2. Meta: Facebook Pages and Instagram

One app covers both. Instagram accounts must be Business or Creator accounts linked to a Facebook Page.

### Before App Review

1. **Business Verification** in Meta Business settings, with the registered legal name. Start now: it needs no
   code and takes the longest.
2. App settings: icon 1024 x 1024, category, website, privacy policy, terms, app domain `gootier.biztek.io`.
3. Data deletion callback: `https://gootier.biztek.io/oauth/facebook/data-deletion`.
   Deauthorize callback: `https://gootier.biztek.io/oauth/facebook/deauthorize`.
4. Add the callback address under Facebook Login. If the app uses Facebook Login for Business, create a
   configuration with **User access token** and the permissions below, and set its id as `META_LOGIN_CONFIG_ID`.
5. **Use every permission successfully at least once** within 30 days before submitting. Meta's counter can take
   about two days to notice.
6. Publish the app (switch out of Development). A published app without approved permissions still works only
   for people with a role on it. "App not active" is the usual message when it is not published†.

The old **Access Verification** step for tech providers no longer exists: Meta retired it on 2026-10-09.

### Permissions and text to paste

Ask for Advanced Access to each. `public_profile` needs Advanced Access too.

| Permission | How Gootier uses it (paste this) |
|---|---|
| `pages_show_list` | After the customer signs in, Gootier lists the Facebook Pages they manage so they can connect the ones they want to post to. Without it the customer cannot choose a Page. We store the Page's name and ID only. |
| `pages_read_engagement` | Gootier reads basic information about the Page the customer connected, including the Instagram account linked to it, so the customer sees which accounts are connected. It is also required for publishing to the Page. |
| `pages_manage_posts` | Gootier publishes the text, link, picture or video the customer wrote to the Page they selected, right away or at the time they scheduled. Nothing is published that the customer did not create and confirm. |
| `business_management` | Many businesses keep their Page inside a business portfolio. Without this permission Meta leaves those Pages out of the list and the customer is told they have no Page. Gootier only reads which Pages the customer can use. It does not change the portfolio. |
| `instagram_basic` | Gootier reads the ID and username of the Instagram professional account linked to the customer's Page, so the customer can recognise it and choose it as a place to post. |
| `instagram_content_publish` | Gootier publishes the picture or video and caption the customer wrote to their Instagram professional account, right away or at the time they scheduled. |

**Do not ask for** insights, comments, messaging, ads or `publish_video`. Gootier has no feature that uses
them, and an unused permission is a common reason to be refused.

**Test one thing first.** Meta's documents disagree on whether Instagram publishing also needs `ads_read` or
`ads_management` when the person's Page role comes through a business portfolio. Connect such an account before
submitting. If Instagram publishing fails with a permission error, stop and bring that result back.

### Reviewer steps (paste)

```
1. Open https://gootier.biztek.io and choose Sign in. Use the test account given in this form.
2. In the menu, choose Connections. On the Facebook card choose Connect Facebook.
3. Sign in to Facebook, choose the test Page and the Instagram account linked to it, keep every permission on, and finish.
4. You return to Connections. Both accounts say Connected.
   (pages_show_list, business_management, pages_read_engagement, instagram_basic)
5. Choose Compose. Tick the Facebook Page and the Instagram account. Upload a picture, write a caption, and publish.
6. Choose Posts, then Published. Each line has a See the post link that opens the live post.
   (pages_manage_posts, instagram_content_publish)
7. To remove access, choose Connections, then Disconnect.
```

### Videos: one per permission

| File | Shots |
|---|---|
| `meta-pages_show_list` | Sign in to Gootier. Connections. Connect Facebook. Consent screen. Page picker listing the Pages. Back in Gootier with the Page's name. |
| `meta-business_management` | The same, using a Page that lives **inside a business portfolio**. Caption: "This Page is in a business portfolio." |
| `meta-pages_read_engagement` | Connect, then show the Page and its linked Instagram account appearing together. |
| `meta-pages_manage_posts` | Connect. Compose a post with a picture for the Page. Publish. Open the live post on Facebook. |
| `meta-instagram_basic` | Connect. Show the Instagram username on the Connections page beside the same username on Instagram. |
| `meta-instagram_content_publish` | Connect. Compose a picture and caption for Instagram. Publish. Open the live post on Instagram. |

**Common refusals:** the video does not show the consent screen; the privacy page does not mention the
permission; the reviewer's test account has no Page; a permission with no visible use.

**After approval:** an annual Data Use Checkup. Missing it removes access.

---

## 3. YouTube: Google app verification

Google sign-in and YouTube share **one Google project**, so this verification covers both.

### Before submitting

1. In Google Search Console, verify `biztek.io` with an account that is an owner or editor of the project. A
   Google verification record already exists on the domain; find out which account owns it.
2. Branding: app name Gootier, logo, home page, privacy policy, terms, authorised domain `biztek.io`. While the
   old address is registered, `jhomeautomation.com` has to be authorised and verified too.
3. Audience: External, **In production**. In Testing, only 100 named people can connect and each connection
   dies after 7 days.
4. Data Access: add exactly the two scopes below, and note whether Google labels them *sensitive* or
   *restricted*. We expect sensitive, which needs no paid security assessment. **If it says restricted, stop
   and tell us.**

| Scope | How Gootier uses it (paste this) |
|---|---|
| `https://www.googleapis.com/auth/youtube.upload` | Gootier uploads the video the customer chose to their own YouTube channel, with the title, description, visibility and audience setting the customer entered, right away or at the time they scheduled. No narrower scope allows an upload. |
| `https://www.googleapis.com/auth/youtube.readonly` | After the customer connects, Gootier reads the name and ID of their own channel so they can see which channel is connected before posting to it. It does not read other data. The upload scope does not allow this read. |

### Demo video (unlisted on YouTube, in English)

1. The Gootier home page, scrolled to the Privacy and Terms links.
2. Sign in, Connections, Connect YouTube.
3. Google's consent screen in English. Pause so the **app name**, both permissions, and the **client ID in the
   address bar** can be read.
4. Back in Gootier: the channel's name. Caption: "youtube.readonly shows which channel is connected."
5. Compose: upload a video, enter a title, choose who can see it, answer the made-for-kids question, publish.
6. Posts, See the post. The video on the channel. Caption: "youtube.upload."
7. Disconnect.

### Later: more uploads

All customers together share **100 uploads a day**. When uploads pass about 50 a day, ask for more with the
[YouTube API audit form](https://support.google.com/youtube/contact/yt_api_form). It needs the same privacy
statements plus screenshots of each place Gootier shows YouTube data.

---

## 4. TikTok

### Two ways to post

| | Inbox (launch) | Direct Post (later) |
|---|---|---|
| Scope | `video.upload` | `video.publish` |
| Customer | Gets a TikTok notification, adds the caption, posts | Approves in Gootier, then it posts by itself |
| Needs | App review | App review **and** the audit |

Ask for both scopes in one review. Launch on inbox, apply for the audit, and set `TIKTOK_POST_MODE` to `direct`
only after it passes.

### Before app review

1. App details: name Gootier, icon, category, description, website `https://gootier.biztek.io/`, terms, privacy.
   The website must be a full public page, not a sign-in page. The app name must not mention a social network.
2. Products: **Login Kit** and **Content Posting API**, with Direct Post turned on.
3. Verify the domain under URL properties with the DNS record. TikTok fetches files only from a verified domain,
   and refuses redirects. Gootier serves customer files from its own address for this reason.
4. Make a **sandbox**, add your own TikTok account as a tester, and run the whole flow. Reviewers expect to see it.

| Scope | How Gootier uses it (paste this) |
|---|---|
| `user.info.basic` | Shows the customer the name of the TikTok account they connected, so they know where a post will go. |
| `video.upload` | Sends the video or picture the customer chose to their TikTok inbox as a draft at the time they scheduled. The customer finishes and posts it inside TikTok. |
| `video.publish` | Posts the video or picture the customer approved. Before that, Gootier shows the account name, a preview, and TikTok's own privacy options with nothing selected, and asks about comments, Duet, Stitch and commercial content. Nothing is posted without that approval. |

**Say who it is for.** TikTok refuses tools built to manage "the account(s) you or your team manages". Gootier is
a public product that any business can sign up for. Say so in the first sentence, and let the website show it.

### Demo video (1 to 5 files, 50 MB each, showing the same domain as the website)

1. Home page at `gootier.biztek.io`, with Privacy and Terms visible.
2. Sign in, Connections, Connect TikTok, TikTok's permission screen with all three scopes. Back, connected.
3. Compose: upload a video, choose TikTok, publish. On a phone, the TikTok notification, the draft, the post.
   (`video.upload`)
4. With Direct Post on in the sandbox: Approve for TikTok. Show the account name, the preview, the privacy list
   with nothing chosen, the unticked comment, Duet and Stitch boxes, the commercial content choice, and the music
   confirmation. Approve, then show the post. (`video.publish`) Before the audit it is visible only to you.

### The Direct Post audit, after app review

Form: <https://developers.tiktok.com/application/content-posting-api>. It asks for expected usage and for proof
that the approval screen follows TikTok's sharing rules. Send the step 4 video and screenshots of each state.

**Say this openly (paste):** Customers can prepare a post in Gootier or by asking their own AI assistant. An
assistant can never choose TikTok's privacy level or confirm a post. The customer opens Gootier's approval page,
sees the account and the preview, chooses who can see the post, and approves it. Gootier checks the account's
current options again before posting and asks for a new approval if the chosen option is no longer offered.

TikTok's documents do not mention scheduling or assistants, so this is our reading of the rules. If the audit
team objects, Gootier stays on inbox and nothing breaks.

---

## Console unknowns

Nobody has opened the consoles for this work. Whoever signs in should write down:

| Console | Find out |
|---|---|
| Meta | Is the app Live or in Development? Which app type and use cases? Facebook Login or Facebook Login for Business? Is a business connected and verified? Which permissions have Advanced Access? Any warnings? Which callback addresses are registered? |
| Google | Testing or In production? Verification status? Are the YouTube scopes labelled sensitive or restricted? Is YouTube Data API v3 on, and what is the daily upload quota? Which account owns the domain's verification? |
| LinkedIn | Are both products added? Which Page is the app linked to? Which callback addresses are registered? |
| TikTok | App status? Which products and scopes? Is there a sandbox? Is any domain verified? Which callback addresses are registered? |

Known already: Google accepts both old-host addresses and refuses both new ones (tested 2026-12-23).

## Order of work

1. Today: start Meta Business Verification, and settle the legal name.
2. After PR 1: LinkedIn callback added, switched and tested.
3. After PR 2: Search Console, TikTok domain record, app details in all consoles.
4. After PR 4: test each platform with your own account, record, submit Meta, Google and TikTok the same week.
5. As each approval arrives: add the platform to `OPEN_PLATFORMS` in `/admin/env`. Customers see it at once.
6. After TikTok's app review: the Direct Post audit.

## Sources

- Meta: [App Review](https://developers.facebook.com/docs/app-review),
  [Pages API](https://developers.facebook.com/docs/pages-api),
  [Instagram publishing](https://developers.facebook.com/docs/instagram-platform/content-publishing),
  [data deletion callback](https://developers.facebook.com/docs/development/create-an-app/app-dashboard/data-deletion-callback),
  [Access Verification retired](https://developers.facebook.com/blog/post/2026/10/09/retiring-access-verification-for-tech-provider-apps/)
- Google: [YouTube API policies](https://developers.google.com/youtube/terms/developer-policies),
  [app verification](https://support.google.com/cloud/answer/13463073)
- LinkedIn: [Share on LinkedIn](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin)
- TikTok: [Content Posting API](https://developers.tiktok.com/doc/content-posting-api-get-started),
  [sharing guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines),
  [app review](https://developers.tiktok.com/doc/app-review-guidelines)
