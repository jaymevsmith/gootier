"""TikTok. `inbox` sends a draft the customer finishes in TikTok; `direct` posts it
with choices the customer made on Gootier's approval screen."""
from typing import Optional

import httpx

from services.connections import ReconnectNeeded
from services.env_config import get_env
from services.media_library import public_url
from services.provider_faults import classify_codes, log_setup, safe_code
from services.publishing.types import Job, OutcomeUnknown, Result, final_call, http_client, setup_fault

API = "https://open.tiktokapis.com/v2"
GONE = {"access_token_invalid", "auth_removed", "scope_not_authorized", "scope_permission_missed"}
MESSAGES = {
    "spam_risk_too_many_pending_share": "There are already 5 drafts waiting in this TikTok inbox. Post or delete some, then try again.",
    "spam_risk_too_many_posts": "This TikTok account has reached its posting limit for 24 hours.",
    "spam_risk_user_banned_from_posting": "TikTok has stopped this account from posting.",
    "reached_active_user_cap": "TikTok's limit for today was reached. Please schedule this for tomorrow.",
    "duration_check_failed": "This video is too long for this TikTok account.",
    "file_format_check_failed": "TikTok does not accept this file type. Use an MP4 (H.264).",
    "frame_rate_check_failed": "TikTok needs a video between 23 and 60 frames a second.",
    "picture_size_check_failed": "TikTok did not accept this picture's size.",
    "publish_cancelled": "This post was cancelled in TikTok.",
    "video_pull_failed": "TikTok could not fetch the video. Please try again.",
    "photo_pull_failed": "TikTok could not fetch the picture. Please try again.",
    "spam_risk": "TikTok held this post back as possible spam. Try again later.",
    "spam_risk_text": "TikTok held this post back because of its text. Change the words and try again.",
}


def mode(db=None) -> str:
    return "direct" if get_env("TIKTOK_POST_MODE", "inbox", db=db) == "direct" else "inbox"


def needs_approval(options: dict, db=None) -> bool:
    return mode(db) == "direct" and not options.get("privacy_level")


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}


def _code(resp: httpx.Response) -> str:
    """TikTok can refuse with HTTP 200, so the body decides."""
    try:
        error = resp.json().get("error") or {}
        code = error if isinstance(error, str) else error.get("code") or "ok"
    except (ValueError, AttributeError):
        return "unreadable"
    return safe_code(code) or "unreadable"


def refusal(code: str) -> Result:
    if code in GONE:
        raise ReconnectNeeded("expired")
    kind, reason = classify_codes([code], "tiktok")
    if kind == "setup":
        return setup_fault("tiktok", reason)
    if code in ("rate_limit_exceeded", "internal_error", "internal"):
        return Result("retry", code="busy", message="TikTok is busy. Gootier will try again shortly.")
    if code == "privacy_level_option_mismatch":
        return Result("needs_approval", code=code, message="TikTok changed who can see posts from this account. Please choose again.")
    return Result("failed", code=code, message=MESSAGES.get(code, "TikTok did not accept this post. Check the file, then try again."))


async def creator_info(token: str) -> tuple[Optional[dict], Optional[str]]:
    """(info, None) or (None, error code). Asked when the approval screen opens and
    again right before posting."""
    async with http_client() as client:
        resp = await client.post(f"{API}/post/publish/creator_info/query/", headers=_headers(token))
    code = _code(resp)
    if code == "ok" and resp.status_code == 200:
        return resp.json()["data"], None
    # Nothing has been sent yet, so a broken answer is safe to try again.
    return None, "internal_error" if code in ("ok", "unreadable") or resp.status_code >= 500 else code


def approval_problems(options: dict, info: dict, video) -> list[str]:
    """What must be right before Approve is accepted. The browser checks it too; this one counts."""
    problems = []
    if options.get("privacy_level") not in (info.get("privacy_level_options") or []):
        problems.append("Choose who can see this post.")
    if options.get("disclose"):
        if not (options.get("your_brand") or options.get("branded_content")):
            problems.append("You need to indicate if your content promotes yourself, a third party, or both.")
        if options.get("branded_content") and options.get("privacy_level") == "SELF_ONLY":
            problems.append("Branded content visibility cannot be set to private.")
    limit = info.get("max_video_post_duration_sec")
    if video and limit and (video.duration_seconds or 0) > limit:
        problems.append(f"This TikTok account can post videos up to {limit // 60} minutes long.")
    return problems


class TikTok:
    label = "TikTok"
    poll_publishes = False

    def validate(self, *, text, link_url, image, video, options) -> list[str]:
        problems = []
        if not image and not video:
            problems.append("TikTok needs a video or a picture.")
        limit = 2200 if video else 4000             # TikTok counts UTF-16 units
        if len(text.encode("utf-16-le")) // 2 > limit:
            problems.append(f"TikTok captions can be up to {limit:,} characters.")
        return problems

    async def start(self, job: Job) -> Result:
        direct, opts = mode() == "direct", job.options
        if direct:
            if needs_approval(opts):
                return Result("needs_approval", code="approval", message="Approve this post for TikTok.")
            info, code = await creator_info(job.token)
            if code:
                return refusal(code)
            if approval_problems(opts, info, job.video):
                return refusal("privacy_level_option_mismatch")
        if job.video:
            path = "video/init/" if direct else "inbox/video/init/"
            body = {"source_info": {"source": "PULL_FROM_URL", "video_url": public_url(job.video)}}
            if direct:
                body["post_info"] = {**self._choices(opts), "title": opts.get("title") or job.text,
                                     "disable_duet": not opts.get("allow_duet"),
                                     "disable_stitch": not opts.get("allow_stitch"),
                                     "is_aigc": bool(opts.get("ai_generated"))}
        else:
            path = "content/init/"
            info_block = {"title": (opts.get("title") or "")[:90], "description": job.text}
            if direct:
                info_block.update(self._choices(opts))
            body = {"media_type": "PHOTO", "post_mode": "DIRECT_POST" if direct else "MEDIA_UPLOAD", "post_info": info_block,
                    "source_info": {"source": "PULL_FROM_URL", "photo_cover_index": 0, "photo_images": [public_url(job.image)]}}
            if direct:
                body["is_aigc"] = bool(opts.get("ai_generated"))
        async with http_client() as client:
            resp = await final_call(client.post(f"{API}/post/publish/{path}", headers=_headers(job.token), json=body))
        code = _code(resp)
        if code == "unreadable" and resp.status_code < 300:
            raise OutcomeUnknown            # accepted, perhaps: never send it again
        if code != "ok":
            return refusal(code)
        return Result("processing", ref=resp.json()["data"]["publish_id"], message="TikTok is processing the file.")

    @staticmethod
    def _choices(opts: dict) -> dict:
        return {"privacy_level": opts["privacy_level"], "disable_comment": not opts.get("allow_comment"),
                "brand_organic_toggle": bool(opts.get("disclose") and opts.get("your_brand")),
                "brand_content_toggle": bool(opts.get("disclose") and opts.get("branded_content"))}

    async def poll(self, job: Job) -> Result:
        async with http_client() as client:
            resp = await client.post(f"{API}/post/publish/status/fetch/", headers=_headers(job.token), json={"publish_id": job.ref})
        code = _code(resp)
        if code != "ok":
            # TikTok has the file and publishes it by itself: a failed check says nothing about that.
            if code in GONE:
                raise ReconnectNeeded("expired")
            kind, reason = classify_codes([code], "tiktok")
            if kind == "setup":
                log_setup("tiktok", reason)
            return Result("processing", ref=job.ref)
        data = resp.json()["data"]
        if data["status"] == "SEND_TO_USER_INBOX":
            return Result("delivered", ref=job.ref, message="Sent to your TikTok inbox. Open TikTok to add the caption and post it.")
        if data["status"] == "PUBLISH_COMPLETE":
            ids = data.get("publicaly_available_post_id") or []     # TikTok's own spelling
            return Result("published", external_id=str(ids[0]) if ids else job.ref)
        if data["status"] == "FAILED":
            try:
                return refusal(data.get("fail_reason") or "unknown")
            except ReconnectNeeded as exc:
                exc.final = True
                raise
        return Result("processing", ref=job.ref)
