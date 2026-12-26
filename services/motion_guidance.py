"""Motion guidance for the campaign writer, the video planner and video prompts.

MOTION_LINE and PLANNER_TEXT are copies of `motion-line.txt` and
`motion-planner.md` in the app-demos skill (MCP Server repo). Do not reword them
here: change the master, copy it, and update VERSION and the hashes. A test
fails when a copy differs.
"""

VERSION = 1
LINE_SHA256 = "054b453906863ee92b53edbcae882e012d13e759cc0cf59cd550e46cc0e93f32"
PLANNER_SHA256 = "9c63155c4c90a343bdd9c11b780eec71727ae95804e1386b60892528f2da3f45"

MOTION_LINE = (
    "One clear action with a purpose. One smooth camera move that starts gently and slows to a stop. "
    "End settled on the finished result, held steady.")

PLANNER_TEXT = """\
Tell it as a short story that ends on what the customer wanted.

- Decide the ending first: the finished result in the customer's hands (the visit booked, the room rebuilt, the order at the door). Work backward from it to the first action.
- Use 3 to 5 beats. Each beat shows one action and what it changes. If a beat changes nothing, cut it.
- Show someone doing it: a button pressed, a line typed, a tool set down. The next thing grows out of that action.
- Every movement has a reason. Move closer when something must be read or noticed, move back when the result arrives. One main movement at a time.
- Start gently, slow down before stopping, and let things land. Nothing drifts, spins or bounces for decoration.
- Give each beat one short line of plain words, shown together with its picture.
- Hold the ending still long enough to read, about three seconds.
- Do not use the same ending twice on one page or in one set. A green tick or a rising graph is not an ending.
- Show only what the details given say is true. No invented results, numbers, prices, reviews or promises. If the details are too thin for a true story, leave the motion out.
- Use it where seeing it work helps. One strong moment is better than movement everywhere.
"""

LEAD = "Unless the description above says otherwise: "
# The longest video prompt the addition may make. The smallest limit among the
# offered video models; a longer description is sent exactly as it is.
VIDEO_PROMPT_ROOM = 2500

_WINS = ("Where it disagrees with the schema, the rules or the request, those "
         "win. The output format does not change.")

FOR_VIDEO_PLAN = (
    "\n\nHow the finished video should move and end. " + _WINS + "\n\n" + PLANNER_TEXT)

# A campaign video_prompt becomes one clip of a few seconds, so the planner
# text (several beats, captions, a long hold) does not fit there.
CAMPAIGN_CLIP_TEXT = (
    "Each video_prompt is one short clip of about 5 seconds. Write one action, "
    "by a person or a hand, that leads to the finished result the customer "
    "wants. " + MOTION_LINE + " Draw no words, logos or numbers in the picture. "
    "Invent nothing beyond the brief.")

FOR_CAMPAIGN = (
    "\n\nEmails cannot run motion. When an email shows a product or service in "
    "use, show the finished result as a still picture.\n\n"
    "The guidance below applies only to video_prompt values, not to posts, "
    "emails or image prompts. It does not make more items need a video. "
    + _WINS + "\n\n" + CAMPAIGN_CLIP_TEXT)


def video_prompt(prompt: str) -> str:
    """The text to send to the video model: the customer's words first and
    unchanged, then the motion line. Left out, silently, when it does not fit
    or the prompt already carries it."""
    if MOTION_LINE in prompt:
        return prompt
    combined = f"{prompt}\n\n{LEAD}{MOTION_LINE}"
    # UTF-16 units, the stricter of the usual ways of counting.
    if len(combined.encode("utf-16-le")) // 2 > VIDEO_PROMPT_ROOM:
        return prompt
    return combined
