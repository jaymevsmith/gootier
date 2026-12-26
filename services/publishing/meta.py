"""Facebook Pages and Instagram. Both use a Page token and share error codes."""
import re

import httpx

from services.connections import ReconnectNeeded
from services.media_library import public_url
from services.meta_graph import GRAPH, error_of
from services.provider_faults import classify
from services.publishing.types import Job, Result, final_call, http_client, setup_fault


def refusal(resp: httpx.Response, label: str) -> Result:
    code, _sub = error_of(resp)
    if code in (190, 102):
        raise ReconnectNeeded("expired")
    kind, reason = classify(resp, label.lower())
    if kind == "setup":
        return setup_fault(label.lower(), reason)
    if code in (4, 17, 32, 341, 613) or resp.status_code == 429:
        return Result("retry", code="busy", message=f"{label} is limiting requests. Gootier will try again shortly.")
    if code == 10 or 200 <= code <= 299:
        return Result("failed", code="permission",
                      message=f"{label} says Gootier may not post here. Reconnect the account and leave every permission on.")
    if code == 368:
        return Result("failed", code="blocked", message=f"{label} has temporarily blocked posting from this account.")
    if code == 506:
        return Result("failed", code="duplicate", message=f"{label} refused this as a duplicate of a recent post.")
    return Result("failed", code="refused", message=f"{label} did not accept this post. Check the text and media, then try again.")


class Facebook:
    label = "Facebook"
    poll_publishes = False

    def validate(self, *, text, link_url, image, video, options) -> list[str]:
        return []

    async def start(self, job: Job) -> Result:
        page, auth = job.connection.page_id, {"access_token": job.token}
        if job.video:
            path, data = "videos", {"file_url": public_url(job.video), "description": job.text}
        elif job.image:
            path, data = "photos", {"url": public_url(job.image), "caption": job.text}
        else:
            path, data = "feed", {"message": job.text, **({"link": job.link_url} if job.link_url else {})}
        if job.link_url and path != "feed":
            key = "description" if job.video else "caption"
            data[key] = f"{job.text}\n\n{job.link_url}"
        async with http_client(120.0) as client:
            resp = await final_call(client.post(f"{GRAPH}/{page}/{path}", data={**data, **auth}))
        if resp.status_code >= 400:
            return refusal(resp, self.label)
        body = resp.json()
        post_id = body.get("post_id") or body.get("id")
        return Result("published", external_id=post_id, url=f"https://www.facebook.com/{post_id}")

    async def poll(self, job: Job) -> Result:
        raise NotImplementedError("Facebook posts never wait")


class Instagram:
    label = "Instagram"
    poll_publishes = True

    def validate(self, *, text, link_url, image, video, options) -> list[str]:
        problems, caption = [], self._caption(text, link_url)
        if not image and not video:
            problems.append("Instagram needs a picture or a video.")
        if len(caption) > 2200:
            problems.append("Instagram captions can be up to 2,200 characters, including the link.")
        if len(re.findall(r"#\w+", caption)) > 30:
            problems.append("Instagram captions can have up to 30 hashtags.")
        if len(re.findall(r"(?<!\w)@\w+", caption)) > 20:
            problems.append("Instagram captions can mention up to 20 accounts.")
        if image and not video and image.size_bytes > 8 * 1024 * 1024:
            problems.append("Instagram pictures can be up to 8 MB.")
        if image and not video and image.width and image.height:
            if not 0.8 <= image.width / image.height <= 1.91:
                problems.append("Instagram pictures must be between 4:5 (portrait) and 1.91:1 (wide). Crop this one first.")
        if video and not 3 <= (video.duration_seconds or 0) <= 900:
            problems.append("Instagram videos must be 3 seconds to 15 minutes long.")
        return problems

    @staticmethod
    def _caption(text, link_url) -> str:
        return f"{text}\n\n{link_url}" if link_url else text

    async def start(self, job: Job) -> Result:
        ig, auth = job.connection.page_id, {"access_token": job.token}
        caption = self._caption(job.text, job.link_url)
        data = ({"media_type": "REELS", "video_url": public_url(job.video)} if job.video
                else {"image_url": public_url(job.image)})
        async with http_client() as client:
            limit = await client.get(f"{GRAPH}/{ig}/content_publishing_limit",
                                     params={**auth, "fields": "config,quota_usage"})
            if limit.status_code == 200:
                row = (limit.json().get("data") or [{}])[0]
                total = (row.get("config") or {}).get("quota_total")
                if total and row.get("quota_usage", 0) >= total:
                    return Result("failed", code="daily_limit",
                                  message="This Instagram account has reached its posting limit for 24 hours. Schedule this for tomorrow.")
            made = await client.post(f"{GRAPH}/{ig}/media", data={**data, "caption": caption, **auth})
        if made.status_code >= 500:
            return Result("retry", code="busy", message="Instagram is not answering. Gootier will try again shortly.")
        if made.status_code >= 400:
            return refusal(made, self.label)
        return Result("processing", ref=made.json()["id"], message="Instagram is preparing the media.")

    async def poll(self, job: Job) -> Result:
        auth = {"access_token": job.token}
        async with http_client() as client:
            state = await client.get(f"{GRAPH}/{job.ref}", params={**auth, "fields": "status_code"})
            if state.status_code >= 500:
                return Result("processing", ref=job.ref)
            if state.status_code >= 400:
                refused = refusal(state, self.label)        # "try later" must not mean a second upload
                return Result("processing", ref=job.ref) if refused.state == "retry" else refused
            code = state.json().get("status_code")
            if code == "IN_PROGRESS":
                return Result("processing", ref=job.ref)
            if code == "PUBLISHED":     # already live
                return Result("published", external_id=job.ref)
            if code != "FINISHED":      # ERROR, EXPIRED, or anything new: never publish it
                return Result("failed", code="media_rejected",
                              message="Instagram could not process this file. Try an MP4 (H.264) or a JPEG, then post again.")
            sent = await final_call(client.post(f"{GRAPH}/{job.connection.page_id}/media_publish",
                                                data={"creation_id": job.ref, **auth}))
            if sent.status_code >= 400:
                return refusal(sent, self.label)
            media_id = sent.json()["id"]
            url = None
            try:
                link = await client.get(f"{GRAPH}/{media_id}", params={**auth, "fields": "permalink"})
                url = link.json().get("permalink") if link.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                pass                    # it is live; a missing link must not look like a failure
        return Result("published", external_id=media_id, url=url)
