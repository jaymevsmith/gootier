"""YouTube uploads: resumable, with choices the customer made themselves."""
import asyncio

import httpx

from services.connections import ReconnectNeeded
from services.provider_faults import classify
from services.publishing.types import Job, OutcomeUnknown, Result, http_client, setup_fault
from services.storage import get_storage

UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
CHUNK = 8 * 1024 * 1024         # a multiple of 256 KB, as the protocol requires
PRIVACY = ("public", "unlisted", "private")
_pause = asyncio.sleep          # between resume attempts


def refusal(resp: httpx.Response) -> Result:
    try:
        reason = resp.json()["error"]["errors"][0]["reason"]
    except (ValueError, KeyError, IndexError, TypeError):
        reason = ""
    kind, code = classify(resp, "youtube")
    if kind == "setup":
        return setup_fault("youtube", code)
    if kind == "scope":
        return Result("failed", code="permission",
                      message="A YouTube permission was left off. Reconnect YouTube and tick every box.")
    if reason == "youtubeSignupRequired":
        return Result("failed", code="no_channel",
                      message="This Google account has no YouTube channel. Create one in YouTube, then post again.")
    if resp.status_code == 401:
        raise ReconnectNeeded("expired")
    if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded") or resp.status_code == 429:
        return Result("retry", code="daily_limit", message="YouTube's daily upload limit was reached. Gootier will try again tomorrow.")
    if reason == "uploadLimitExceeded":
        return Result("failed", code="daily_limit", message="This channel has reached YouTube's own upload limit. Try again tomorrow.")
    if resp.status_code == 403:
        return Result("failed", code="permission", message="YouTube says Gootier may not upload here. Reconnect YouTube.")
    if resp.status_code >= 500:
        return Result("retry", code="busy", message="YouTube is not answering. Gootier will try again shortly.")
    return Result("failed", code="refused", message="YouTube did not accept this video. Check the title, description and file.")


class YouTube:
    label = "YouTube"
    poll_publishes = False

    def validate(self, *, text, link_url, image, video, options) -> list[str]:
        problems, title = [], (options.get("title") or "").strip()
        if not video:
            problems.append("YouTube needs a video.")
        if not title:
            problems.append("YouTube needs a title.")
        elif len(title) > 100 or "<" in title or ">" in title:
            problems.append("YouTube titles can be up to 100 characters, without < or >.")
        if options.get("privacy") not in PRIVACY:
            problems.append("Choose who can see the YouTube video: public, unlisted or private.")
        if not isinstance(options.get("made_for_kids"), bool):
            problems.append("Say whether the YouTube video is made for kids.")
        if len(self._description(text, link_url).encode()) > 5000 or "<" in text or ">" in text:
            problems.append("YouTube descriptions can be up to 5,000 bytes, without < or >.")
        return problems

    @staticmethod
    def _description(text, link_url) -> str:
        return f"{text}\n\n{link_url}" if link_url else text

    async def start(self, job: Job) -> Result:
        size, opts = job.video.size_bytes, job.options
        status = {"privacyStatus": opts["privacy"], "selfDeclaredMadeForKids": opts["made_for_kids"]}
        if opts.get("ai_generated"):
            status["containsSyntheticMedia"] = True
        meta = {"snippet": {"title": opts["title"].strip(), "categoryId": "22",
                            "description": self._description(job.text, job.link_url)}, "status": status}
        async with http_client(180.0) as client:
            begun = await client.post(UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"}, json=meta,
                                      headers={"Authorization": f"Bearer {job.token}", "X-Upload-Content-Type": "video/mp4",
                                               "X-Upload-Content-Length": str(size)})
            if begun.status_code >= 400:
                return refusal(begun)
            session, sent, stalls = begun.headers["location"], 0, 0
            while True:
                end = min(sent + CHUNK, size) - 1
                block = await asyncio.to_thread(
                    lambda a=sent, b=end: b"".join(get_storage().read(job.video.storage_key, a, b)))
                try:
                    resp = await client.put(session, content=block, headers={"Content-Range": f"bytes {sent}-{end}/{size}"})
                    if resp.status_code >= 500:
                        raise httpx.ReadError("server error")
                except httpx.TransportError:
                    stalls += 1
                    if stalls > 5:
                        return self._gave_up(end, size)
                    await _pause(min(2 ** stalls, 30))
                    try:                # ask the session how much arrived, then carry on from there
                        resp = await client.put(session, headers={"Content-Range": f"bytes */{size}"})
                    except httpx.TransportError:
                        continue
                    if resp.status_code >= 500:
                        continue
                if resp.status_code == 308:
                    got = resp.headers.get("range")
                    sent = int(got.rsplit("-", 1)[1]) + 1 if got else 0
                    continue
                if resp.status_code == 404:         # the upload session is gone
                    return self._gave_up(end, size)
                if resp.status_code >= 400:
                    return refusal(resp)
                video_id = resp.json()["id"]
                return Result("published", external_id=video_id, url=f"https://youtu.be/{video_id}")

    @staticmethod
    def _gave_up(end: int, size: int) -> Result:
        """Until the last part has been sent there is no video, so starting over is safe."""
        if end == size - 1:
            raise OutcomeUnknown
        return Result("retry", code="busy", message="YouTube is not answering. Gootier will try again shortly.")

    async def poll(self, job: Job) -> Result:
        raise NotImplementedError("YouTube uploads finish in one go")
