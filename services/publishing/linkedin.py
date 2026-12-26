"""LinkedIn personal profiles, through the calls the "Share on LinkedIn" product documents:
/v2/assets for the file and /v2/ugcPosts for the post, with w_member_social only.

The newer versioned /rest API is documented for LinkedIn's marketing products, which our
app does not have, so it is not used.
https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin
"""
import asyncio
import re
from urllib.parse import quote

import httpx

from services.connections import ReconnectNeeded
from services.provider_faults import classify
from services.publishing.types import Job, Result, final_call, http_client, setup_fault
from services.storage import get_storage

API = "https://api.linkedin.com/v2"
UPLOAD = "com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest"
MAX_VIDEO_BYTES = 200 * 1024 * 1024         # above this LinkedIn wants an upload in parts
BROKEN = {"CLIENT_ERROR", "SERVER_ERROR", "INCOMPLETE"}


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "X-Restli-Protocol-Version": "2.0.0"}


def refusal(resp: httpx.Response) -> Result:
    kind, code = classify(resp, "linkedin")
    if kind == "setup":
        return setup_fault("linkedin", code)
    if resp.status_code == 401:
        raise ReconnectNeeded("expired")
    if resp.status_code == 429:
        return Result("failed", code="daily_limit", message="LinkedIn's posting limit was reached. Try again tomorrow.")
    if resp.status_code == 403:
        return Result("failed", code="permission", message="LinkedIn says Gootier may not post here. Reconnect LinkedIn and choose Allow.")
    if resp.status_code >= 500:
        return Result("retry", code="busy", message="LinkedIn is not answering. Gootier will try again shortly.")
    return Result("failed", code="refused", message="LinkedIn did not accept this post. Check the text and media, then try again.")


def _link(urn):
    return f"https://www.linkedin.com/feed/update/{urn}" if urn else None


async def _stream(media):
    """The file in pieces, read off the event loop: the web server shares it."""
    reader = await asyncio.to_thread(get_storage().read, media.storage_key, 0, media.size_bytes - 1)
    try:
        while block := await asyncio.to_thread(next, reader, None):
            yield block
    finally:
        reader.close()


def _text(text: str, link_url, has_media: bool) -> str:
    return f"{text}\n\n{link_url}" if link_url and has_media else text


class LinkedIn:
    label = "LinkedIn"
    poll_publishes = True

    def validate(self, *, text, link_url, image, video, options) -> list[str]:
        problems = []
        if len(_text(text, link_url, bool(image or video))) > 3000:
            problems.append("LinkedIn posts can be up to 3,000 characters.")
        if video and not 3 <= (video.duration_seconds or 0) <= 1800:
            problems.append("LinkedIn videos must be 3 seconds to 30 minutes long.")
        if video and video.size_bytes > MAX_VIDEO_BYTES:
            problems.append("LinkedIn videos can be up to 200 MB here. Export a smaller version.")
        return problems

    async def start(self, job: Job) -> Result:
        media = job.video or job.image
        async with http_client(300.0) as client:
            if not media:
                return await self._post(client, job)
            kind = "video" if job.video else "image"
            asked = {"owner": f"urn:li:person:{job.connection.page_id}",
                     "recipes": [f"urn:li:digitalmediaRecipe:feedshare-{kind}"],
                     "serviceRelationships": [{"relationshipType": "OWNER", "identifier": "urn:li:userGeneratedContent"}]}
            if kind == "image":                 # answers only once the picture is ready
                asked["supportedUploadMechanism"] = ["SYNCHRONOUS_UPLOAD"]
            made = await client.post(f"{API}/assets?action=registerUpload", headers=_headers(job.token),
                                     json={"registerUploadRequest": asked})
            if made.status_code >= 400:
                return refusal(made)
            value = made.json()["value"]
            target, asset = value["uploadMechanism"][UPLOAD], value["asset"]
            headers = {**(target.get("headers") or {}), "Content-Length": str(media.size_bytes),
                       "Content-Type": "application/octet-stream" if kind == "video" else media.mime_type}
            if kind == "image":                 # LinkedIn wants the token for pictures and not for videos
                headers["Authorization"] = f"Bearer {job.token}"
            put = await client.put(target["uploadUrl"], headers=headers, content=_stream(media))
            if put.status_code >= 400:
                return refusal(put)
            if kind == "video":
                return Result("processing", ref=asset, message="LinkedIn is preparing the video.")
            return await self._post(client, job, "IMAGE", asset)

    async def poll(self, job: Job) -> Result:
        async with http_client() as client:
            state = await client.get(f"{API}/assets/{quote(job.ref.rsplit(':', 1)[-1], safe='')}",
                                     headers=_headers(job.token))
            # If the state may not be read (403), the post itself is the test.
            if state.status_code == 200:
                seen = {r.get("status") for r in state.json().get("recipes", [])}
                if seen & BROKEN:
                    return Result("failed", code="media_rejected", message="LinkedIn could not process this video. Try an MP4 (H.264).")
                if seen != {"AVAILABLE"}:
                    return Result("processing", ref=job.ref)
            elif state.status_code != 403:
                refused = refusal(state)
                return Result("processing", ref=job.ref) if refused.state == "retry" else refused
            sent = await self._post(client, job, "VIDEO", job.ref)
            if state.status_code == 403 and sent.code == "refused":
                return Result("processing", ref=job.ref)
            return sent

    async def _post(self, client, job: Job, category: str = "NONE", asset: str = "") -> Result:
        share = {"shareCommentary": {"text": _text(job.text, job.link_url, bool(asset))}, "shareMediaCategory": category}
        if asset:
            share["media"] = [{"status": "READY", "media": asset}]
        elif job.link_url:
            share.update(shareMediaCategory="ARTICLE", media=[{"status": "READY", "originalUrl": job.link_url}])
        body = {"author": f"urn:li:person:{job.connection.page_id}", "lifecycleState": "PUBLISHED",
                "specificContent": {"com.linkedin.ugc.ShareContent": share},
                "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"}}
        resp = await final_call(client.post(f"{API}/ugcPosts", headers=_headers(job.token), json=body))
        if resp.status_code == 422 and "DUPLICATE_POST" in resp.text.upper():
            found = re.search(r"urn:li:(?:share|ugcPost):\d+", resp.text)     # the post it duplicates
            urn = found.group(0) if found else None
            return Result("published", external_id=urn, url=_link(urn), code="already_there",
                          message="LinkedIn already has this exact post, so it was not posted a second time.")
        if resp.status_code >= 400:
            return refusal(resp)
        urn = resp.headers.get("x-restli-id")
        return Result("published", external_id=urn, url=_link(urn))
