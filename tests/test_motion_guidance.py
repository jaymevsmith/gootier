"""The motion guidance given to the campaign writer, the video planner and the
video model. The shared texts are copies of the app-demos masters."""
import hashlib

import pytest

from services import ai_generator, media
from services import motion_guidance as mg

LEAD = "Unless the description above says otherwise: "


def test_copies_match_the_masters():
    assert mg.VERSION >= 1
    assert mg.LINE_SHA256 == (
        "054b453906863ee92b53edbcae882e012d13e759cc0cf59cd550e46cc0e93f32")
    assert mg.PLANNER_SHA256 == (
        "9c63155c4c90a343bdd9c11b780eec71727ae95804e1386b60892528f2da3f45")
    assert hashlib.sha256(mg.MOTION_LINE.encode()).hexdigest() == mg.LINE_SHA256
    assert hashlib.sha256(mg.PLANNER_TEXT.encode()).hexdigest() == mg.PLANNER_SHA256


def test_words_come_first_and_unchanged():
    assert mg.video_prompt("pan left") == f"pan left\n\n{LEAD}{mg.MOTION_LINE}"


def test_a_prompt_that_already_has_the_line_is_not_given_it_twice():
    prompt = f"A hand opens the box. {mg.MOTION_LINE}"
    assert mg.video_prompt(prompt) == prompt
    model = media.resolve_model("video", "kling-2.1-pro")
    payload = media.build_video_payload(model, prompt, "https://x/a.png")
    assert payload["prompt"] == prompt


def test_added_only_when_it_fits():
    room = mg.VIDEO_PROMPT_ROOM - len(mg.video_prompt("a")) + 1
    assert mg.video_prompt("x" * room).endswith(mg.MOTION_LINE)
    assert mg.video_prompt("x" * (room + 1)) == "x" * (room + 1)
    assert mg.video_prompt("x" * 4000) == "x" * 4000


@pytest.mark.parametrize("key", sorted(media.MEDIA_MODEL_CATALOG["video"]))
def test_every_video_model_gets_the_line(key):
    model = media.resolve_model("video", key)
    payload = media.build_video_payload(model, "pan left", "https://x/a.png")
    assert payload["prompt"] == mg.video_prompt("pan left")


def test_image_prompts_are_untouched():
    model = media.resolve_model("image", "flux-pro-ultra")
    assert media.build_image_payload(model, "a mug", [])["prompt"] == "a mug"


class _Client:
    """Records what would have been sent; calls nothing."""

    def __init__(self, text):
        self.sent = None
        outer = self

        class Messages:
            def create(self, **kwargs):
                outer.sent = kwargs
                block = type("B", (), {"type": "text", "text": text})
                usage = type("U", (), {"input_tokens": 1, "output_tokens": 1})
                return type("R", (), {"content": [block], "usage": usage})

        self.messages = Messages()


def test_video_planner_gets_the_planner_text(monkeypatch):
    client = _Client("{}")
    monkeypatch.setattr(ai_generator, "_client", lambda: client)
    ai_generator.plan_video_compose("a brief", [{"clip_index": 0}])
    system = client.sent["system"][0]["text"]
    assert system.startswith("You are a short-form video editor")
    assert system.endswith(mg.PLANNER_TEXT)
    assert "those win" in system
    assert client.sent["max_tokens"] == 2048


def test_campaign_gets_it_for_video_prompts_only(monkeypatch):
    client = _Client('{"items": []}')
    monkeypatch.setattr(ai_generator, "_client", lambda: client)
    ai_generator.generate_campaign(plan="a plan", count=1)
    system = client.sent["system"][0]["text"]
    assert system.endswith(mg.CAMPAIGN_CLIP_TEXT)
    assert mg.MOTION_LINE in system
    assert mg.PLANNER_TEXT not in system
    assert "one short clip" in system
    assert "no words, logos or numbers" in system
    assert "does not make more items need a video" in system
    assert "those win" in system
    assert "only to video_prompt values" in system
    assert "Emails cannot run motion" in system
    assert "finished result as a still picture" in system
    assert client.sent["system"][1]["cache_control"] == {"type": "ephemeral"}
    assert client.sent["max_tokens"] == 4096
