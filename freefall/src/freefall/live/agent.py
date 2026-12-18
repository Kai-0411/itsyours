"""The always-on live session: one realtime model hears the user and watches
the screen; its function calls become Freefall line commands.

    mic PCM ──────────────┐
    screen frames (≤fps) ─┼─> LiveBackend (Gemini Live / OpenAI Realtime / Qwen)
                          │         │ tool calls          │ transcripts, audio
                          │         v                     v
                          │   act / find / check / say / task   -> client bubble, speaker
                          │     │      │      │            └─ delegate -> planner loop
                          │     │      │      └─ Decider (Decisions API)
                          │     │      └─ Resolver: AX tree -> grounding model
                          │     └─ Session.live_act -> safety gate -> computer.commands
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from PIL import Image, ImageChops

from .. import draw
from ..audio.utterance import is_stop
from ..commands import MUTATING, POINTER, VERB_ALIASES, Command, Rejected, parse_line
from ..decide.base import Question
from ..types import Frame, ToolSpec
from .base import PER_MINUTE, LiveBackend, LiveEvent, Usage
from .resolve import Found, Resolver

# Outskill fix: the prompt's last two sentences. A Live voice said "I just
# pressed left for you" when no tool call had run, and the half-duplex model
# repeated its own click (REPEAT_GUARD_S): it is told what a skipped repeat
# means, so it does not send the same action a third time.
LIVE_PROMPT = f"""You are Freefall, a voice and screen assistant on the user's {"Windows PC" if sys.platform == "win32" else "Mac"}. You hear the user live and see their screen as a video (about one frame per second; the newest frame is the current screen).

Act with tools as soon as the request is clear, even mid-sentence; harmless steps need no permission. Call the tool first and speak after, never the other way round. Keep spoken replies to a few words and never read out coordinates.
Keep working until the user's request is done: after each act, Freefall sends you the new screen with the request; then take the next step, or say in a few words that it is done or what you need. The user's latest words win: when they correct or change the request, drop the old plan and follow them.

Tools:
- act(lines): run Freefall command lines in order, one per item:
    click @"target"    double @"target"    move @"target"    scroll @"target" 0 5
    type "text"        press enter         press {"ctrl" if sys.platform == "win32" else "cmd"}+a       wait 300
  @"target" is a short description of a visible element ("search field", "Search button", "second result"); Freefall locates it. A ref from find (@t1) also works. Never write pixel coordinates.
  To fill a field: click @"the field", then type "text", then press enter if it should submit.
- find(target): check whether an element exists and where; returns a ref like t1.
- check(question): yes/no question about the current screen, answered by a fast verifier. Use it to confirm an outcome instead of guessing.
- say(text): show a short message on screen (for things the user must read).
- draw(lines): draw on the user's screen to show where, never acting, one line per item:
    circle @"target" 30    step 1 @"target" "Type here"    label @"target" "This one"    arrow 40 40 @"target"
    answer "a written answer with details"    clear
  @"target" becomes the target's centre. Drawings fade after a few seconds; Esc clears them.
- task(op, text): op "delegate" hands long or multi-app jobs to the planner (it works while you keep talking; you get a note when it ends), "steer" passes the user's correction or addition to that running job, "add" notes a task for later, "status" lists tasks, "stop" stops the delegated job.

If a tool fails, fix it or tell the user in a few words. If the user corrects you, follow the correction. Spelled letters ("J E V") mean that exact word.
Only say you did something (pressed, clicked, opened, typed) after act returned ok for it; before that, say what you will do. An act result that says "not run again" means the action already ran: wait for the next frame instead of sending it again."""

ACT_LINE_LIMIT = 12
OUT_RATE = 24_000  # the agent's voice, PCM16 mono, to the client
# Agent voice counts as still playing this long after its estimated end:
# the client starts playing a little after the audio arrives here.
PLAYBACK_SLACK_S = 1.0
NOT_PLAYING = float("-inf")
BARGED_IN = "stopped: the user started talking over you"
HEARD_STOP = "refused: the user said stop; nothing runs until they ask again"

TOOLS = [
    ToolSpec(
        "act",
        'Run Freefall command lines in order (click @"target", type "text", press KEY, scroll, wait). Use @"description" or a find ref instead of coordinates.',
        {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"One command per item, at most {ACT_LINE_LIMIT} per call.",
                }
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "find",
        "Locate a visible UI element by description. Returns a ref (t1, t2...) for act, or found=false.",
        {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    ),
    ToolSpec(
        "check",
        "Ask a fast verifier a yes/no question about the current screen, e.g. 'Does the result list show Jev?'.",
        {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
    ),
    ToolSpec(
        "say",
        "Show a short message to the user on screen.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ),
    ToolSpec(
        "draw",
        'Draw on the user\'s screen to show where (circle, arrow, step badge, label, answer card, clear). Never acts. Use @"description" for a place.',
        {
            "type": "object",
            "properties": {
                "lines": {"type": "array", "items": {"type": "string"}, "description": "One draw line per item."}
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "task",
        "Task list and delegation. op: delegate (planner runs a long job in the background), steer (pass the user's correction to that running job), add, status, stop.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["delegate", "steer", "add", "status", "stop"]},
                "text": {"type": "string"},
            },
            "required": ["op"],
        },
    ),
]

_VERB = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?([A-Za-z_]+)\b")
REF = re.compile(r'(?:(?<=^)|(?<=[\s(,]))@(?:"([^"]+)"|\'([^\']+)\'|(t\d+)\b)')
# Lines whose @"target" / @tN become coordinates: pointer actions, and
# Guide's `point` (it shows a place, never acts), whose target is only the
# word right after it: `point "instruction"` is text and stays verbatim.
REF_VERBS = POINTER | {"point"}
RAW_TOLERANCE_PX = 16

# Outskill fix: a Live model sometimes names a target without quotes
# (`click @Rahul Verma`: 3 of 20 measured click lines), which REF does not
# match, so the line failed as "not a command" and the model lost about a
# second retrying. quote_bare_targets() quotes such a target when the line
# reads one way only. Candidates are @ signs where a REF could start, outside
# double-quoted text.
_AT_START = re.compile(r"(?:(?<=^)|(?<=[\s(,]))@")
_DQ_TEXT = re.compile(r'"(?:[^"\\]|\\.)*"')
_TRAILING_NUMS = re.compile(r"\s+-?\d+(?:\.\d+)?\s+-?\d+(?:\.\d+)?\s*$")
_CLICK_OPTIONS = {"left", "right", "middle", "x1", "x2", "x3"}


def quote_bare_targets(line: str) -> tuple[str, str | None]:
    """Outskill fix: `click @Rahul Verma` -> `click @"Rahul Verma"`.

    Only lines whose verb takes @targets (REF_VERBS) change. A bare target
    runs to the end of the line, except that it stops before another @
    target (drag), before the two numbers that end a scroll (DX DY) or an
    inspect (W H), and before a point's quoted instruction. Quoted targets
    and refs (@t1) stay as written. When a bare target could be read two
    ways (`click @Save as draft right`: a right click, or a target ending in
    "right"?) or holds a double quote, nothing is guessed: the error asks
    for quotes. Returns (line, error); a line without a bare target comes
    back unchanged."""
    m_verb = _VERB.match(line)
    if not m_verb or "@" not in line:
        return line, None
    verb = VERB_ALIASES.get(m_verb.group(1).lower(), m_verb.group(1).lower())
    if verb not in REF_VERBS:
        return line, None
    quoted = [(m.start(), m.end()) for m in _DQ_TEXT.finditer(line)]
    starts = [m.start() for m in _AT_START.finditer(line) if not any(a < m.start() < b for a, b in quoted)]
    if verb == "point":  # only the word right after `point` is a place; the rest is text
        target_at = len(line) - len(line[m_verb.end() :].lstrip())
        starts = [i for i in starts if i == target_at]
    parts: list[str] = []
    pos = 0
    for k, i in enumerate(starts):
        if REF.match(line, i):
            continue  # @"...", @'...' or @t1: resolved as before
        end = next((j for j in starts[k + 1 :] if j > i), len(line))
        body = line[i + 1 : end]
        if end == len(line) and verb in {"scroll", "inspect"} and (tail := _TRAILING_NUMS.search(body)):
            body = body[: tail.start()]
        if verb == "point" and '"' in body:
            body = body[: body.index('"')]
        body = body.rstrip()
        target = body.strip().rstrip(".,;:").strip()
        fix = f'write the target in quotes, like {m_verb.group(1)} @"name"'
        if not target or '"' in target:
            return line, f"{line!r}: {fix}"
        words = target.split()
        if verb == "click" and len(words) > 1 and words[-1].lower() in _CLICK_OPTIONS:
            return line, f"{line!r}: is {words[-1]!r} part of the target or a click option? {fix}"
        parts += [line[pos:i], '@"', target, '"']
        pos = i + 1 + len(body)
    if not parts:
        return line, None
    return "".join(parts) + line[pos:], None


def target_names(line: str) -> tuple[str, ...]:
    """The @targets a line names ("search field", "t1"), lowercased."""
    return tuple((m.group(1) or m.group(2) or m.group(3) or "").strip().lower() for m in REF.finditer(line))


# Outskill fix: the half-duplex model sent the same click again 0.6-0.75 s
# after its tool result in 7 of 14 measured sessions, before any frame could
# show it what the first click did; in the app that is a double click (or a
# key pressed twice, text typed twice). Rule: a mutating line identical to
# one the previous act call ran (same verb and arguments, same @target name
# or a point within REPEAT_TOLERANCE_PX) is not run again when the new call
# came less than REPEAT_GUARD_S after that call finished and the user has not
# started talking since it came (the backend's own start of speech: every
# Live backend sends it; mic energy is not used, a fan or music would lift
# the guard for good). It answers "not run again" (ok: the action did run).
# Not tied to frames: in the app a frame taken after the click often reaches
# the model about 0.2 s later, before the repeat, yet the repeat is decided
# from the tool result, so "a newer frame went out" would let it through.
# The user talking again lifts the guard at once ("left... left" in 2048),
# and repeats inside one call (["press left", "press left"]) always run.
REPEAT_GUARD_S = 1.5
REPEAT_TOLERANCE_PX = 16
REPEAT_SKIPPED = "not run again: the same action ran {age:.1f} s ago and its result is not on screen for you yet"
_XY_ARGS = {"x", "y", "x1", "y1", "x2", "y2"}


@dataclass
class RanBatch:
    """Outskill fix: the mutating lines of the last act call (each a Command
    with the target names it was written with), for the repeat guard."""

    call_t: float  # when the model sent the call (session clock)
    done_t: float  # when its last line finished
    actions: list[tuple[Command, tuple[str, ...]]]


def same_action(a: tuple[Command, tuple[str, ...]], b: tuple[Command, tuple[str, ...]]) -> bool:
    """Outskill fix: the same action on the same target: verb and non-point
    arguments equal, and the same @target names or points within
    REPEAT_TOLERANCE_PX (one row grounded twice lands a few px apart)."""
    (ca, names_a), (cb, names_b) = a, b
    if ca.verb != cb.verb or ca.args.keys() != cb.args.keys():
        return False
    if any(ca.args[k] != cb.args[k] for k in ca.args if k not in _XY_ARGS):
        return False
    if names_a and names_a == names_b:
        return True
    return all(abs(ca.args[k] - cb.args[k]) <= REPEAT_TOLERANCE_PX for k in ca.args if k in _XY_ARGS)


# Outskill fix: words with which a Live voice says an action already ran
# ("I just pressed left", "the email is opened"). Said while no act line ran
# for the user's request, they get an on-screen correction (UNBACKED_CLAIM).
_CLAIM = re.compile(
    r"\b(?:i(?:'ve|\s+have)?(?:\s+(?:just|already|now))?\s+"
    r"(?:pressed|clicked|opened|typed|scrolled|tapped|hit|selected|closed|sent|submitted|entered|launched"
    r"|switched|moved|played)"
    r"|(?:is|are|was|were|has\s+been|have\s+been)\s+(?:now\s+)?"
    r"(?:pressed|clicked|opened|typed|scrolled|selected|closed|sent|submitted))\b",
    re.I,
)
UNBACKED_CLAIM = "Nothing was done: the assistant said it acted, but no action ran."
CLAIM_GRACE_S = 2.0  # a late tool call (full duplex) may still back the claim
# An act that ran this long before the user's request may be what the reply
# recounts ("what did you just do?" "I clicked the first result"): no correction.
CLAIM_RECENT_S = 20.0

# Outskill fix (18 Dec 2026): "it stops in the middle of the task". Measured
# on gemini-live-1 (tools/live_probe/half_raw_stop.json): the server ends the
# model's turn with the tool call itself (turnComplete arrives with toolCall)
# and a tool response does not reliably start a new turn; a video frame never
# does. So after `act` the model either went quiet (the task stalled until the
# user spoke again) or answered at once from a frame taken before its click
# landed (the repeated clicks). Now an act that ran answers "the next screen
# comes with the request" (ACT_NEXT), and once a frame captured after the
# action has gone out and the model is quiet, LiveAgent sends one note: the
# action ran, the newest frame is the screen now, and the user's request in
# their own words, latest first (CONTINUE_NOTE). The model takes the next step
# or says it is done; a reply without an act ends the chain. Limits per user
# request: CONTINUE_MAX_STEPS notes and CONTINUE_MAX_S, then it says on screen
# that it paused and "keep going" resumes. The user talking, a spoken stop or
# the model acting on its own cancels a pending note.
CONTINUE_MAX_STEPS = 12
CONTINUE_MAX_S = 180.0
CONTINUE_FRAME_WAIT_S = 1.5  # longest wait for a frame captured after the action
CONTINUE_SETTLE_S = 0.1  # that frame is captured at least this long after it
CONTINUE_QUIET_S = 0.4  # the model said nothing and called nothing for this long
CONTINUE_QUIET_MAX_S = 10.0  # a model still talking after this long is not waited for
ACT_FRAME_HOLD_S = 2.0  # longest an act batch holds frames back (_hold_for_act)
MID_ACTION_WAIT_S = 0.4  # longest wait for a frame captured after an action settled
ACT_NEXT = "Freefall sends you the screen after this action, with the user's request, in a moment: take the next step then"
CONTINUE_NOTE = (
    "[Freefall] Your last action ran. {screen} The user's request, in their words: {request!r}{earlier}. "
    "If it is not done, take the next step now with act. If it is done, or you need the user, "
    "say so in a few words and do not act."
)
CHAIN_PAUSED = 'Paused after {n} steps. Say "keep going" to continue.'
# Outskill fix (18 Dec 2026): a reply that only promises the action ("I'll
# open it now", "let me click it") ends the model's turn with nothing run, and
# nothing else would start the next one: the task stopped there. One reminder
# per request or continue note (PROMISE_NOTE) asks it to act or say what it needs.
_PROMISE = re.compile(
    r"\b(?:i'll|i will|i'm going to|i am going to|let me|going to|now i'll|next,? i'll|on it|opening|clicking"
    r"|searching|typing|pressing|scrolling)\b",
    re.I,
)
PROMISE_NOTE = (
    "[Freefall] You said you would do it, but no action ran. Do it now with act, "
    "or tell the user in a few words what you need. The user's request: {request!r}."
)
# Outskill fix (18 Dec 2026): the latest words win. A correction said while an
# act batch runs ("no, the other one", "wait", "actually ... instead") drops
# the lines of the old plan that have not run yet; the model gets this error
# with the lines that did run, and the user's words as its next turn.
# Outskill fix (18 Dec 2026): a call the server cancelled never gets its
# result, so the model did not know which of its lines had already run (and
# could run them again, or say nothing happened): it gets this note instead.
CANCELLED_RAN = (
    "[Freefall] Your cancelled act call had already run these lines: {lines}. "
    "Check the screen for the line it was on; the lines after it did not run."
)
SUPERSEDED = "stopped after {n} of {total} lines: the user said {text!r} while they ran; follow that (the lines in done ran)"
_WORDS = re.compile(r"[^\w\s']+")
_BACKCHANNEL = {
    "ok", "okay", "k", "yes", "yeah", "yep", "yup", "sure", "right", "alright", "uh", "huh", "uh-huh",
    "mm", "mhm", "mhmm", "hm", "hmm", "um", "umm", "uhhuh", "good", "great", "nice", "cool", "perfect",
    "thanks", "thank", "you", "fine", "wow", "oh", "ah", "so", "and",
}  # fmt: skip
_KEEP_GOING = {"keep going", "go on", "continue", "carry on", "go ahead", "keep it up", "keep at it", "proceed"}
_CORRECTION = re.compile(
    r"^(?:no|nope|nah|wait|actually|not|wrong|don't|dont|do not|hold on|hang on|sorry|oops|scratch that"
    r"|change (?:it|that)|the other)\b|\binstead\b|\bnot that\b|\bnot this\b|\bthe other one\b|\bwrong one\b",
    re.I,
)


def utterance_kind(text: str) -> str:
    """Outskill fix (18 Dec 2026): what one finished user utterance is to the
    work in progress: "" (nothing heard: noise), "backchannel" ("okay",
    "mm-hm", "yes great": the work goes on, the request stays), "keep_going"
    ("keep going", "continue": the request goes on past a pause), "correction"
    ("no, the other one", "wait", "... instead": the old plan's remaining
    lines are dropped) or "request" (anything else: the newest request)."""
    said = " ".join(_WORDS.sub(" ", (text or "").lower()).split())
    said = re.sub(r"^(?:hey |ok |okay )?freefall\b\s*", "", said).strip()
    if not said:
        return ""
    if said in _KEEP_GOING or said.removeprefix("please ").removesuffix(" please") in _KEEP_GOING:
        return "keep_going"
    if _CORRECTION.search(said):
        return "correction"
    if all(w in _BACKCHANNEL for w in said.replace("-", " ").split()):
        return "backchannel"
    return "request"


# Outskill fix (18 Dec 2026): with "Speak replies" on, the agent's voice comes
# out of the speakers and back in through the mic (the app's capture has no
# echo cancellation): the server heard it as the user, which interrupted the
# agent (barge-in) and put its own words in the user's transcript. While its
# voice plays (and ECHO_TAIL_S after), quiet mic audio goes to the model as
# silence; a loud voice (ECHO_BARGE_RMS, a person close to the mic) is the
# user talking over it: the voice is cut and the mic flows again.
ECHO_TAIL_S = 0.6
ECHO_BARGE_RMS = 0.08


def rms(pcm: bytes) -> float:
    """Outskill fix (18 Dec 2026): RMS of PCM16LE over full scale (0..1)."""
    import array
    import math

    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if not a:
        return 0.0
    step = a[::2]
    return math.sqrt(sum(x * x for x in step) / len(step)) / 32768


@dataclass
class LiveMetrics:
    started_t: float = 0.0
    frames_sent: int = 0
    frames_skipped: int = 0
    crops_sent: int = 0
    audio_s: float = 0.0
    tool_calls: list[dict] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    decisions: int = 0
    decision_tokens: int = 0
    interrupts: int = 0
    errors: list[str] = field(default_factory=list)
    speech_events: list[tuple[float, bool]] = field(default_factory=list)


def voiced(pcm: bytes, threshold: float = 0.01) -> bool:
    """Cheap energy check on PCM16LE (RMS over full scale)."""
    import array
    import math

    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2][:4800])  # first 100 ms is plenty
    if not a:
        return False
    return math.sqrt(sum(x * x for x in a[::4]) / len(a[::4])) / 32768 > threshold


def diff_box(
    prev: Image.Image | None, cur: Image.Image, threshold: int = 24
) -> tuple[float, tuple[int, int, int, int] | None]:
    """(changed fraction 0..1, bounding box in `cur` pixels) between frames."""
    if prev is None or prev.size != cur.size:
        return 1.0, (0, 0, cur.width, cur.height)
    w = 160
    h = max(1, round(cur.height * w / cur.width))
    a = prev.convert("L").resize((w, h))
    b = cur.convert("L").resize((w, h))
    d = ImageChops.difference(a, b).point(lambda v: 255 if v > threshold else 0)
    box = d.getbbox()
    if box is None:
        return 0.0, None
    sx, sy = cur.width / w, cur.height / h
    full = (int(box[0] * sx), int(box[1] * sy), int(box[2] * sx) + 1, int(box[3] * sy) + 1)
    frac = (box[2] - box[0]) * (box[3] - box[1]) / (w * h)
    return frac, full


QUEUED_AFTER_DENY = "skipped: an earlier action was denied, so this one did not run"

# Outcome words that mean the line did not run. They also appear inside text
# the user asked to type, so only the outcome is inspected, never the command.
_ACT_FAIL = ("denied", "error", "skipped", "busy", "refused")


def _escaped(text: str, i: int) -> bool:
    """Whether the quote at text[i] is escaped: an odd run of backslashes
    before it. quote() writes a name ending in a backslash as two backslashes
    and then the closing quote, which is not escaped."""
    n = 0
    while i - n - 1 >= 0 and text[i - n - 1] == "\\":
        n += 1
    return n % 2 == 1


def _trailing_group(text: str) -> str | None:
    """The text inside the last balanced parenthesis group at the end of
    `text`, or None. Parentheses inside double-quoted text (element names,
    typed text; inner quotes are backslash-escaped) do not count."""
    if not text.endswith(")"):
        return None
    depth, quoted = 0, False
    for i in range(len(text) - 1, -1, -1):
        c = text[i]
        if c == '"' and not _escaped(text, i):
            quoted = not quoted
        elif quoted:
            continue
        elif c == ")":
            depth += 1
        elif c == "(":
            depth -= 1
            if depth == 0:
                return text[i + 1 : -1]
    return None


def act_denied(status: str) -> bool:
    """True when one `act` or `draw` result says the safety gate or the user
    denied that line: a bare `denied: ...` or the brain's trailing
    `(denied: ...)` group."""
    text = (status or "").strip()
    if text.startswith("denied"):
        return True
    return (_trailing_group(text) or "").startswith("denied")


def act_failed(status: str) -> bool:
    """True when one `act` result says that line did not run.

    A result is either a bare outcome (`busy: ...`, `denied: ...`) or a command
    plus the outcome the brain appends (`type "busy" (ok)`,
    `click 1 2 (denied: risk 1.00 (not confirmed))`).
    """
    text = (status or "").strip()
    if not text or text == "no result":
        return True
    # Only the brain's own trailing group counts: a reason can quote an
    # element name such as button "Send (ok)", which must never read as ok.
    outcome = _trailing_group(text)
    if outcome is None or not outcome.startswith((*_ACT_FAIL, "ok", "pointer ")):
        # No outcome group the brain wrote (bare "busy: ...", or a status
        # that cannot be read): fail closed, so it never lets a batch go on.
        return not text.endswith("(ok)")
    if outcome.startswith("ok"):
        return False
    if outcome.startswith("pointer "):
        kind = outcome.split()[1].rstrip(",") if len(outcome.split()) > 1 else ""
        return kind not in {"done", "pressed"}
    return outcome.startswith(_ACT_FAIL)


class LiveAgent:
    # Outskill fix: class defaults, so agents built without __init__ (tests)
    # have them too. Session clock times; -1e9 = never.
    last_activity_t = -1e9  # the backend last said the user started talking
    last_ok_act_t = -1e9  # an act line last ran ok
    last_ran: RanBatch | None = None  # the repeat guard's previous act call
    _utterance_closed = ""  # the user's utterance already handled (_utterance_end), normalised
    _instant: tuple | None = None  # (said at, task id, job, verb, text) of the last Live instant command
    repeats_skipped = 0
    unbacked_claims = 0
    # Outskill fix (18 Dec 2026): the user's request and the work on it
    # (CONTINUE_*, SUPERSEDED, ECHO_*). Session clock times; -1e9 = never.
    request = ""  # the user's latest request, in their words
    request_prev = ""  # the one before it, while the work on it may still go on
    request_t = -1e9
    superseded_t = -1e9  # the user's last correction ended
    superseded_text = ""
    chain_steps = 0  # continue notes sent for this request
    chain_started_t = -1e9
    chain_paused = False
    nudge_t = -1e9  # the last continue note went out
    last_model_t = -1e9  # the model last said or called something
    last_call_t = -1e9  # a tool call last arrived
    last_frame_t = -1e9  # capture time of the newest frame sent to the model
    user_speaking = False
    continues_sent = 0
    superseded_batches = 0
    steered = 0
    echo_gated_s = 0.0
    _continue: asyncio.Task | None = None
    _delegated_id = None  # the planner task this agent delegated
    _steered_for = -1e9  # request_t of the user's words last passed to it
    _promise_for = -1e9  # the request or note a PROMISE_NOTE answered
    _mute_turn = False  # the user talked over the voice: the rest of this turn's audio is dropped
    _act_running = False  # an act batch holds the turn (_hold_for_act)
    _act_started_t = -1e9
    _batch_done: dict = {}  # replaced per agent in __init__: running act task -> lines that ran

    def __init__(
        self,
        session,
        backend: LiveBackend,
        resolver: Resolver,
        decider,
        *,
        crop_below: float = 0.3,
        keepalive_s: float = 60.0,
        idle_gap_s: float = 3.0,
        busy_hold_s: float = 4.0,
        burst_s: float = 2.0,
        speak: bool = False,
    ):
        self.s = session
        self.backend = backend
        self.resolver = resolver
        self.decider = decider
        self.crop_below = crop_below
        self.keepalive_s = keepalive_s
        # Frame pacing (LiveKit-style): the backend's max fps while the user
        # speaks or the agent acts, one frame per `idle_gap_s` otherwise.
        self.idle_gap_s = idle_gap_s
        self.busy_hold_s = busy_hold_s
        # For `burst_s` after an act line ran, changed frames go out at the
        # backend's `burst_fps` (public #71): the next step usually depends
        # on what the action just changed on screen.
        self.burst_s = burst_s
        # Spoken replies are opt-in: the model's voice goes to the client only
        # when it asked for it (live.start speak: true); transcripts always do.
        self.speak = speak
        self.last_voice_t = -1e9
        self.last_tool_t = -1e9
        self.trace: list[dict[str, Any]] = []
        self.metrics = LiveMetrics()
        self.refs: dict[str, Found] = {}
        self.tasks: set[asyncio.Task] = set()
        self._tool_tasks: dict[str, asyncio.Task] = {}
        self._cancelled_calls: set[str] = set()
        # Answers to finished calls by id (the newest 64): a call the
        # server delivers again, after a reconnect, gets its answer again
        # and never runs a second time.
        self._answered: dict[str, dict] = {}
        self.repeated_calls = 0
        self.loops: list[asyncio.Task] = []
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=500)
        self.act_lock = asyncio.Lock()
        # Bumped when an act or draw line is denied. A call queued behind the
        # denied one (waiting on act_lock) sees it change and does not run.
        self.denials = 0
        self.last_act_t: float | None = None
        self.agent_text = ""
        self.user_text = ""
        self.closed = False
        # Full-duplex models (gemini-live-duplex-1) send no `interrupted` and
        # cancel no tool calls: the agent does both when the user talks.
        self.duplex = getattr(backend, "full_duplex", False) is True
        self.playing_until = NOT_PLAYING  # session clock: estimated end of the voice sent
        self._barged: set[str] = set()  # call ids cancelled by a barge-in
        # Set by a spoken "stop" until the user speaks again: the agent's
        # voice is dropped and its tool calls (duplex ones come late) refused.
        self.heard_stop = False
        self._claim_checks: set[asyncio.Task] = set()  # Outskill fix: _check_claim
        self._batch_done = {}  # Outskill fix (18 Dec 2026): CANCELLED_RAN

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        prompt = LIVE_PROMPT
        lang = getattr(self.s.cfg, "stt_language", "")
        if lang == "en":
            prompt += (
                "\n\nLANGUAGE: Always speak, reply, and call say/answer strictly in English "
                "(Latin/ASCII script only; never Devanagari, Urdu, or Arabic script), even if "
                "the user speaks Hindi or another language."
            )
        elif lang == "hinglish":
            prompt += (
                "\n\nLANGUAGE: Always reply and call say/answer in Roman Hinglish "
                "(Latin script only, never Devanagari or Urdu script)."
            )
        elif lang:
            from ..audio.stt import language_name

            prompt += f"\n\nLANGUAGE: Always reply and call say/answer in {language_name(lang)}."
        await self.backend.connect(prompt, TOOLS)
        self.metrics.started_t = self.s.clock.now()
        self.loops = [
            asyncio.create_task(self._events()),
            asyncio.create_task(self._frames()),
            asyncio.create_task(self._audio()),
        ]

    async def close(self) -> None:
        self.closed = True
        self.cancel_tools()
        for t in list(getattr(self, "_claim_checks", ())):  # Outskill fix
            t.cancel()
        self._cancel_continue()  # Outskill fix (18 Dec 2026)
        # A provider disconnect initiates shutdown from the event loop task itself.
        others = [t for t in self.loops if t is not asyncio.current_task()]
        for t in others:
            t.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        await self.backend.close()

    def cancel_tools(self) -> list[asyncio.Task]:
        """Cancel the running tool calls and return them, so a caller can wait
        until they have let go of the session. The calling task is left
        alone: `task stop` is itself a tool and has to finish Session.stop
        and send its reply."""
        caller = asyncio.current_task()
        cancelled = [t for t in list(self.tasks) if t is not caller and not t.done()]
        for t in cancelled:
            t.cancel()
        self._cancel_continue()  # Outskill fix (18 Dec 2026): a stop ends the chain too
        return cancelled

    def _cancel_continue(self) -> None:
        """Outskill fix (18 Dec 2026): drop a pending continue note."""
        task = self._continue
        self._continue = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def feed_audio(self, pcm: bytes) -> None:
        """Client mic PCM16 24 kHz. Never blocks the receive loop."""
        try:
            self.audio_q.put_nowait(pcm)
        except asyncio.QueueFull:
            pass

    # ------------------------------------------------------------------- pumps
    async def _audio(self) -> None:
        while True:
            pcm = await self.audio_q.get()
            if pcm is None:
                return
            self.metrics.audio_s += len(pcm) / 2 / 24000
            pcm = await self._echo_gate(pcm)  # Outskill fix (18 Dec 2026)
            if voiced(pcm):
                self.last_voice_t = self.s.clock.now()
            await self.backend.send_audio(pcm, 24000)

    async def _echo_gate(self, pcm: bytes) -> bytes:
        """Outskill fix (18 Dec 2026): mic audio while the agent's own voice
        plays (ECHO_TAIL_S after its estimated end): quiet audio, most likely
        that voice coming back through the mic, goes out as silence; a loud
        voice (ECHO_BARGE_RMS) cuts the agent's voice and goes out as it is.
        Only with spoken replies on, and not on full duplex, whose model
        listens while it talks."""
        if not self.speak or self.duplex or self.s.clock.now() >= self.playing_until + ECHO_TAIL_S:
            return pcm
        if rms(pcm) >= ECHO_BARGE_RMS:
            await self._cut_voice("loud")
            return pcm
        self.echo_gated_s += len(pcm) / 2 / 24000
        return bytes(len(pcm))

    async def _cut_voice(self, why: str) -> None:
        """Outskill fix (18 Dec 2026): the user talked over the agent's voice
        on a half-duplex backend that no longer interrupts itself
        (live_barge_in false): the client drops the voice that is queued and
        the rest of this turn's audio is not sent. Tool calls keep running."""
        self._mute_turn = True
        self.playing_until = NOT_PLAYING
        self.metrics.interrupts += 1
        self.trace.append({"t": round(self.s.clock.now(), 3), "voice_cut": why})
        await self.s.emit("live.activity", who="agent", active=False, interrupted=True)

    def frame_gap(self) -> float:
        """Seconds between frames right now (see __init__)."""
        now = self.s.clock.now()
        fast = 1.0 / max(0.05, self.backend.max_fps)
        if self.last_act_t is not None and now - self.last_act_t < self.burst_s:
            burst = getattr(self.backend, "burst_fps", self.backend.max_fps)
            return min(fast, 1.0 / max(0.05, burst))
        busy = now - self.last_voice_t < 1.0 or now - self.last_tool_t < self.busy_hold_s or bool(self.tasks)
        return fast if busy else max(fast, self.idle_gap_s)

    def _hold_for_act(self) -> bool:
        """Outskill fix (18 Dec 2026): an act batch is running (for at most
        ACT_FRAME_HOLD_S): no frame goes out until its last line is done."""
        return self._act_running and self.s.clock.now() - self._act_started_t < ACT_FRAME_HOLD_S

    def _mid_action(self, f: Frame) -> bool:
        """Outskill fix (18 Dec 2026): `f` was captured during the last act
        batch or before its result could show (CONTINUE_SETTLE_S after its
        last line), while that batch is recent: skipped, the next one is sent."""
        if self.last_act_t is None or self._act_started_t < 0:
            return False
        if self.s.clock.now() - self.last_act_t >= self.burst_s:
            return False
        return self._act_started_t <= f.t <= self.last_act_t + CONTINUE_SETTLE_S

    def frame_held(self, f: Frame) -> bool:
        """True while the client holds frames, or for a frame from before the
        hold cleared (Session.frame_hold): such a frame is never sent, at any
        rate. Without a session hold check, nothing counts as held."""
        hold = getattr(self.s, "frame_hold", None)
        return hold is not None and hold(f) is not None

    async def _frames(self) -> None:
        """Change-gated frames at <= the backend's fps (paced by activity);
        crops of small changes for backends that bill each image separately."""
        ring = self.s.ring
        last_seq, last_sent, prev = 0, -1e9, None
        while True:
            f = await ring.wait_for(lambda f, after=last_seq: f.seq > after, timeout=5)
            if f is None:
                f = ring.newest()
                idle = getattr(self.backend, "idle_s", 0.0)
                # While the client holds frames the newest one may be stale:
                # never resend it as if it were the screen now.
                held = getattr(self.s, "frames_held", None) is not None or (f is not None and self.frame_held(f))
                if f is not None and prev is not None and idle > self.keepalive_s and not held:
                    await self.backend.send_frame(f)  # keeps the 120 s idle timer away
                continue
            # Wait out the gap, but wake early when the user starts talking.
            # Outskill fix (18 Dec 2026): and while an act batch runs
            # (_hold_for_act): Gemini takes one frame a second, so a frame of
            # the screen mid-action used up the slot the screen after it needed
            # (up to a second more before the model saw what its click did).
            while (wait := self.frame_gap() - (time.monotonic() - last_sent)) > 0 or self._hold_for_act():
                await asyncio.sleep(min(max(wait, 0.02), 0.1))
            f = ring.newest()
            if self._mid_action(f):
                # Outskill fix (18 Dec 2026): a frame from mid-action: wait
                # briefly for the screen after it, else send this one.
                await ring.wait_for(
                    lambda g, seq=f.seq: g.seq > seq and not self._mid_action(g), timeout=MID_ACTION_WAIT_S
                )
                f = ring.newest()
            last_seq = f.seq
            if self.frame_held(f):
                self.metrics.frames_skipped += 1
                continue
            try:
                with Image.open(BytesIO(f.jpeg)) as im:
                    img = im.convert("RGB")
            except Exception:
                continue
            frac, box = diff_box(prev, img)
            if box is None:
                self.metrics.frames_skipped += 1
                continue
            send, note = f, ""
            if self.backend.prefers_crops and prev is not None and frac < self.crop_below:
                send, note = self._crop(f, img, box)
                self.metrics.crops_sent += 1
            if await self.backend.send_frame(send, note):
                self.metrics.frames_sent += 1
                last_sent = time.monotonic()
                prev = img
                self.last_frame_t = max(self.last_frame_t, f.t)  # Outskill fix (18 Dec 2026): _continue_after

    def _crop(self, f: Frame, img: Image.Image, box) -> tuple[Frame, str]:
        x0, y0, x1, y1 = box
        pad = 24
        x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
        x1, y1 = min(img.width, x1 + pad), min(img.height, y1 + pad)
        buf = BytesIO()
        img.crop((x0, y0, x1, y1)).save(buf, "JPEG", quality=75)
        note = f"Screen update: only the region x={x0} y={y0} w={x1 - x0} h={y1 - y0} of the {img.width}x{img.height} screen changed; this image is that region."
        return Frame(
            buf.getvalue(), x1 - x0, y1 - y0, f.t, seq=f.seq, meta=dict(f.meta, crop=[x0, y0, x1 - x0, y1 - y0])
        ), note

    async def _events(self) -> None:
        async for ev in self.backend.events():
            try:
                await self._on_event(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics.errors.append(f"{type(exc).__name__}: {exc}"[:200])
            if ev.kind == "closed":
                if self.s.live is self:
                    await self.s.live_stop(disconnected=True)
                return

    async def _on_event(self, ev: LiveEvent) -> None:
        s = self.s
        if ev.kind in ("tool_call", "transcript_out", "audio_out"):
            # Outskill fix (18 Dec 2026): the model is not quiet; a call it
            # makes by itself replaces a pending continue note.
            self.last_model_t = s.clock.now()
            if ev.kind == "tool_call":
                self.last_call_t = self.last_model_t
                self._cancel_continue()
        if ev.kind == "tool_call":
            if ev.call_id and (ev.call_id in self._tool_tasks or ev.call_id in self._answered):
                # The same call again (a reconnect that resends it): never a
                # second click. A running call answers when it finishes.
                self.repeated_calls += 1
                self.trace.append({"t": round(s.clock.now(), 3), "repeated_call": ev.name})
                if ev.call_id in self._answered:
                    await self._reply(ev, self._answered[ev.call_id])
                return
            if self.heard_stop:
                self.trace.append({"t": round(s.clock.now(), 3), "refused_after_stop": ev.name})
                await self._reply(ev, {"ok": False, "error": HEARD_STOP})
                return
            t = asyncio.create_task(self._tool(ev))
            self.tasks.add(t)
            if ev.call_id:
                self._tool_tasks[ev.call_id] = t

            def _done(task: asyncio.Task, cid: str = ev.call_id) -> None:
                self.tasks.discard(task)
                if cid:
                    self._cancelled_calls.discard(cid)
                    self._barged.discard(cid)
                    # Cancelled before it answered: still never run again.
                    self._answered.setdefault(cid, {"ok": False, "error": "cancelled"})
                    if self._tool_tasks.get(cid) is task:
                        self._tool_tasks.pop(cid, None)

            t.add_done_callback(_done)
        elif ev.kind == "tool_cancel":
            for cid in ev.args.get("ids") or ():
                cid_str = str(cid)
                task = self._tool_tasks.get(cid_str)
                if task is not None and not task.done():
                    self._cancelled_calls.add(cid_str)
                    task.cancel()
        elif ev.kind == "transcript_in":
            self.user_text = (self.user_text + ev.text) if not ev.final else ev.text
            self.trace.append({"t": round(s.clock.now(), 3), "user": self.user_text[-200:]})
            await s.emit("live.transcript", role="user", text=self.user_text[-400:], final=ev.final)
            # Outskill fix: the end of an utterance (here a final transcript:
            # OpenAI sends it after the end of speech, full duplex before it;
            # Gemini's half duplex ends it with `activity` below) is handled
            # on every backend: a stop word stops the work, an instant
            # command runs (_utterance_end).
            if ev.final:
                await self._utterance_end(ev.text)
        elif ev.kind == "transcript_out":
            if self.heard_stop:
                return
            self.agent_text += ev.text
            await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=False)
        elif ev.kind == "audio_out":
            if self.speak and not self.heard_stop and not self._mute_turn:  # Outskill fix (18 Dec 2026): _cut_voice
                now = s.clock.now()
                self.playing_until = max(now, self.playing_until) + len(ev.audio) / 2 / OUT_RATE
                await s.emit_media(3, ev.audio)
        elif ev.kind == "activity":
            self.metrics.speech_events.append((s.clock.now(), ev.active))
            self.trace.append({"t": round(s.clock.now(), 3), "vad": "start" if ev.active else "end"})
            self.user_speaking = ev.active  # Outskill fix (18 Dec 2026)
            if ev.active:
                self.user_text = ""
                # Outskill fix: the user talking again lifts a spoken stop on
                # every backend (it was duplex only), and starts a new request
                # for the repeat guard.
                self.last_activity_t = s.clock.now()
                self.heard_stop = False
                self._utterance_closed = ""
                # Outskill fix (18 Dec 2026): the user's turn leads; a pending
                # continue note waits for what they say.
                self._cancel_continue()
                if self.duplex:
                    await self._barge_in()
                elif self.speak and s.clock.now() < self.playing_until + PLAYBACK_SLACK_S:
                    # Outskill fix (18 Dec 2026): the server no longer cuts
                    # its own voice (NO_INTERRUPTION): cut it here, keep the tools.
                    await self._cut_voice("user")
            else:
                # Outskill fix: half duplex (gemini-live-1) sends the whole
                # transcript just before the end of speech and no final flag:
                # the end of speech closes the utterance.
                await self._utterance_end(self.user_text)
            await s.emit("live.activity", who="user", active=ev.active)
        elif ev.kind == "interrupted":
            # Discard the partial reply before either turn_complete or the next reply arrives.
            self.agent_text = ""
            self._mute_turn = False  # Outskill fix (18 Dec 2026): the server cut that turn itself
            self.playing_until = NOT_PLAYING
            self.metrics.interrupts += 1
            await s.emit("live.activity", who="agent", active=False, interrupted=True)
        elif ev.kind == "turn_complete":
            self._mute_turn = False  # Outskill fix (18 Dec 2026): the next turn's voice plays
            if self.agent_text.strip():
                self.trace.append({"t": round(s.clock.now(), 3), "agent": self.agent_text[-200:]})
                await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=True)
                if _CLAIM.search(self.agent_text):
                    self._check_claim(self.agent_text)
                elif _PROMISE.search(self.agent_text):
                    self._promised(self.agent_text)  # Outskill fix (18 Dec 2026)
            self.agent_text = ""
        elif ev.kind == "usage" and ev.usage:
            self.metrics.usage.add(ev.usage)
        elif ev.kind == "error":
            self.metrics.errors.append(ev.text[:200])

    async def _barge_in(self) -> None:
        """The user started talking on a full-duplex backend, which sends no
        `interrupted` and cancels nothing itself: tool calls still running
        stop before their next line and answer that the user talked over
        them, and while the agent's voice is still playing the client is
        told to drop it (`interrupted`), as the server does on other models."""
        s = self.s
        for cid, task in list(self._tool_tasks.items()):
            if not task.done():
                self._barged.add(cid)
                task.cancel()
        if s.clock.now() < self.playing_until + PLAYBACK_SLACK_S:
            self.playing_until = NOT_PLAYING
            self.agent_text = ""
            self.metrics.interrupts += 1
            self.trace.append({"t": round(s.clock.now(), 3), "barge_in": True})
            await s.emit("live.activity", who="agent", active=False, interrupted=True)

    async def _utterance_end(self, text: str) -> None:
        """Outskill fix: one user utterance ended (once, however many end
        events it has). Only a stop word ("stop", "arrête"...): stop at once,
        the same way as Esc twice (Session.stop), on every backend; it used to
        be full duplex only, so half duplex waited for the model. A whole
        instant command ("press left", "scroll down"): run it now
        (Session.live_instant), and the model's own act for it is answered,
        not run again (_instant_answer)."""
        said = " ".join(text.split()).lower()
        if not said or self._utterance_closed == said:
            return
        self._utterance_closed = said
        if is_stop(text):
            await self._spoken_stop()
            return
        self._heard(text.strip())  # Outskill fix (18 Dec 2026): the latest words win
        run = getattr(self.s, "live_instant", None)
        if run is None or self.heard_stop:
            return
        started = run(text.strip())
        if started:
            task_id, job, verb = started
            self._instant = (self.last_activity_t, task_id, job, verb, text.strip())
            self.trace.append({"t": round(self.s.clock.now(), 3), "instant": text.strip()[:200]})

            def ran(t: asyncio.Task) -> None:  # backs the model's "Left is pressed" (_check_claim)
                if not t.cancelled() and task_id not in getattr(self.s, "stopped", ()):
                    self.last_ok_act_t = self.s.clock.now()

            job.add_done_callback(ran)

    async def _instant_answer(self, lines: list[str]) -> dict | None:
        """Outskill fix: the answer to an `act` call whose actions the user's
        last utterance already ran as an instant command (same kind of line:
        the press or the scroll the user asked for), or None to run it.
        A failed or stopped instant command lets the model's lines run."""
        if self._instant is None:
            return None
        said_t, task_id, job, verb, text = self._instant
        if self.last_activity_t > said_t:  # the user has talked since
            self._instant = None
            return None
        if not job.done():  # any act waits for it rather than finding the turn busy
            await asyncio.wait([job], timeout=5)
        verbs = set()
        for line in lines:
            m = _VERB.match(line)
            v = VERB_ALIASES.get(m.group(1).lower(), m.group(1).lower()) if m else ""
            if v in MUTATING:
                verbs.add(v)
        if verbs != {verb} or not job.done() or task_id in getattr(self.s, "stopped", ()):
            return None
        self.trace.append({"t": round(self.s.clock.now(), 3), "instant_answered": list(lines)[:4]})
        return {
            "ok": True,
            "done": [],
            "note": f"already done: Freefall ran {text!r} as soon as the user said it; check the next frame",
        }

    def _heard(self, text: str) -> bool:
        """Outskill fix (18 Dec 2026): one finished utterance, after the stop
        check. Noise and backchannel ("okay", "mm-hm") change nothing: the
        work goes on. "keep going" restarts the step limits of the request. A
        request or a correction becomes the request the continue notes quote
        (the previous one is kept as "earlier"), cancels a pending note (the
        model answers the user first), and goes, in the user's words, to a
        planner job this agent delegated (Brain.steer). A correction also
        drops the lines of a running act batch that have not run (SUPERSEDED).
        True when the words went to the delegated job."""
        kind = utterance_kind(text)
        if not kind or kind == "backchannel":
            return False
        now = self.s.clock.now()
        self.chain_steps, self.chain_started_t, self.chain_paused = 0, now, False
        if kind == "keep_going":
            return False
        recent = self.request and now - self.request_t < CONTINUE_MAX_S
        self.request_prev = self.request if recent else ""
        self.request, self.request_t = text[:300], now
        self._cancel_continue()
        if kind == "correction":
            self.superseded_t, self.superseded_text = now, text[:200]
        if self._steer_delegate(text):
            self._steered_for = now
            return True
        return False

    def _steer_delegate(self, text: str) -> bool:
        """Outskill fix (18 Dec 2026): pass the user's words to the planner job
        this agent delegated while it runs (the planner's next turn plans with
        them; every line still goes through the safety gate). False when no
        such job runs."""
        s = self.s
        tid, steer_to, job = self._delegated_id, getattr(s, "steer_to", None), getattr(s, "job", None)
        if tid is None or steer_to is None or job is None or job.done() or getattr(s, "current", None) != tid:
            return False
        steer_to.steer(text)
        self.steered += 1
        self.trace.append({"t": round(s.clock.now(), 3), "steered": text[:200]})
        return True

    def _chain_open(self) -> bool:
        """Outskill fix (18 Dec 2026): another continue note may go out for the
        current request (CONTINUE_MAX_STEPS, CONTINUE_MAX_S)."""
        return (
            bool(self.request)
            and self.chain_steps < CONTINUE_MAX_STEPS
            and self.s.clock.now() - self.chain_started_t < CONTINUE_MAX_S
        )

    def _arm_continue(self, t_act: float) -> None:
        """Outskill fix (18 Dec 2026): an act ran for the user's request: send
        the next continue note once its result is on screen (_continue_after)."""
        if self.closed or self.heard_stop:
            return
        self._cancel_continue()
        self._continue = asyncio.create_task(self._continue_after(t_act))

    async def _continue_after(self, t_act: float) -> None:
        """Outskill fix (18 Dec 2026): wait until a frame captured after the
        action at `t_act` went out (at most CONTINUE_FRAME_WAIT_S: the screen
        may not have changed), then until the model has been quiet for
        CONTINUE_QUIET_S with no tool running, then send CONTINUE_NOTE. Gives
        up when the user talks or has talked since, says stop, the request
        changes, or the model calls a tool by itself."""
        s = self.s
        request = self.request
        start = time.monotonic()
        while self.last_frame_t <= t_act + CONTINUE_SETTLE_S and time.monotonic() - start < CONTINUE_FRAME_WAIT_S:
            await asyncio.sleep(0.03)
        fresh = self.last_frame_t > t_act + CONTINUE_SETTLE_S
        quiet_from = time.monotonic()
        while True:
            if (
                self.closed
                or self.heard_stop
                or self.user_speaking
                or self.last_activity_t > t_act
                or self.last_call_t > t_act
                or self.request != request
            ):
                return
            busy = any(not t.done() for t in self.tasks if t is not asyncio.current_task())
            quiet = s.clock.now() - max(self.last_model_t, t_act) >= CONTINUE_QUIET_S
            if (quiet and not busy) or time.monotonic() - quiet_from > CONTINUE_QUIET_MAX_S:
                break
            await asyncio.sleep(0.03)
        if busy:
            return
        earlier = f" (earlier: {self.request_prev!r}; the latest words win)" if self.request_prev else ""
        screen = (
            "The newest frame is the screen now."
            if fresh
            else "No newer frame came, so the screen may not have changed."
        )
        note = CONTINUE_NOTE.format(screen=screen, request=request, earlier=earlier)
        self.chain_steps += 1
        self.continues_sent += 1
        self.nudge_t = s.clock.now()
        self.trace.append({"t": round(self.nudge_t, 3), "continue": self.chain_steps, "fresh": fresh})
        self._continue = None
        try:
            await self.backend.send_text(note)
        except Exception as exc:
            self.metrics.errors.append(f"continue note: {exc}"[:200])

    def _promised(self, text: str) -> None:
        """Outskill fix (18 Dec 2026): the model's turn ended promising an
        action, with no tool call since the user's request or the last
        continue note: remind it once (PROMISE_NOTE), when the user is not
        talking and nothing else came in the meantime."""
        since = max(self.request_t, self.nudge_t)
        if not self.request or self.last_call_t > since or self._promise_for == since or self.heard_stop:
            return
        if self.s.clock.now() - self.request_t > CONTINUE_MAX_S:
            return
        self._promise_for = since
        request = self.request

        async def remind() -> None:
            await asyncio.sleep(CONTINUE_QUIET_S)
            if self.closed or self.heard_stop or self.user_speaking or self.request != request:
                return
            if self.last_call_t > since or self.last_activity_t > since:
                return
            self.trace.append({"t": round(self.s.clock.now(), 3), "promise_note": text[-120:]})
            try:
                await self.backend.send_text(PROMISE_NOTE.format(request=request))
            except Exception as exc:
                self.metrics.errors.append(f"promise note: {exc}"[:200])

        self._cancel_continue()
        self._continue = asyncio.create_task(remind())

    async def _spoken_stop(self) -> None:
        """The user's whole utterance was a stop word ("stop", "arrête"...):
        stop like Esc twice (tools, a delegated job), drop the agent's queued
        voice, and refuse its tool calls until the user speaks again."""
        s = self.s
        if self.heard_stop:
            # Outskill fix: one utterance can end twice (a final transcript
            # and the end of speech): it stops once.
            return
        self.heard_stop = True
        self.playing_until = NOT_PLAYING
        self.agent_text = ""
        self.trace.append({"t": round(s.clock.now(), 3), "spoken_stop": True})
        await s.emit("live.activity", who="agent", active=False, interrupted=True)
        await s.stop()

    def _check_claim(self, text: str) -> None:
        """Outskill fix: the agent's reply says an action ran ("I just pressed
        left"). Once the running tools are done and CLAIM_GRACE_S has passed,
        if no act line ran ok since the user last started talking, nor in the
        CLAIM_RECENT_S before (and they have not talked again), the screen
        says nothing was done, so a voice that claims an action never stands
        alone."""
        since = self.last_activity_t
        running = [t for t in self.tasks if not t.done()]

        async def check() -> None:
            if running:
                await asyncio.wait(running, timeout=30)
            await asyncio.sleep(CLAIM_GRACE_S)
            if self.closed or self.last_ok_act_t > since - CLAIM_RECENT_S or self.last_activity_t > since:
                return
            self.unbacked_claims += 1
            self.trace.append({"t": round(self.s.clock.now(), 3), "unbacked_claim": text[-200:]})
            await self.s.emit("say", text=UNBACKED_CLAIM)

        task = asyncio.create_task(check())
        self._claim_checks.add(task)
        task.add_done_callback(self._claim_checks.discard)

    # ------------------------------------------------------------------- tools
    async def _tool(self, ev: LiveEvent) -> None:
        t0 = self.s.clock.now()
        self.last_tool_t = t0
        handler = {
            "act": self.tool_act,
            "find": self.tool_find,
            "check": self.tool_check,
            "say": self.tool_say,
            "task": self.tool_task,
            "draw": self.tool_draw,
        }.get(ev.name)
        try:
            result = await handler(**ev.args) if handler else {"ok": False, "error": f"unknown tool {ev.name}"}
        except asyncio.CancelledError:
            if ev.call_id in self._cancelled_calls:
                self._cancelled_calls.discard(ev.call_id)
                # Outskill fix (18 Dec 2026): the server cancelled the call, so
                # it never hears its result; lines that had run still did.
                ran = self._batch_done.pop(asyncio.current_task(), None)
                if ev.name == "act" and ran:
                    self._tell(CANCELLED_RAN.format(lines=ran[:ACT_LINE_LIMIT]))
                raise
            barged = ev.call_id in self._barged
            self._barged.discard(ev.call_id)
            result = {"ok": False, "error": BARGED_IN if barged else "stopped by the user"}
            await self._reply(ev, result)
            raise
        except TypeError as exc:
            result = {"ok": False, "error": f"bad arguments: {exc}"[:200]}
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        self._batch_done.pop(asyncio.current_task(), None)  # Outskill fix (18 Dec 2026)
        done = self.s.clock.now()
        self.last_tool_t = done
        self.metrics.tool_calls.append(
            {"t": t0, "done_t": done, "name": ev.name, "args": ev.args, "ok": bool(result.get("ok", True))}
        )
        self.trace.append(
            {"t": round(t0, 3), "ms": round((done - t0) * 1000), "tool": ev.name, "args": ev.args, "result": result}
        )
        await self._reply(ev, result)
        if ev.name == "act" and result.get("next") and self.last_act_t is not None:
            self._arm_continue(self.last_act_t)  # Outskill fix (18 Dec 2026): keep going until done

    async def _reply(self, ev: LiveEvent, result: dict) -> None:
        if ev.call_id:
            self._answered[ev.call_id] = result
            while len(self._answered) > 64:
                self._answered.pop(next(iter(self._answered)))
        try:
            await self.backend.send_tool_result(ev.call_id, ev.name, result)
        except Exception as exc:
            self.metrics.errors.append(f"tool reply: {exc}"[:200])

    def _ref(self, found: Found) -> str:
        key = f"t{len(self.refs) + 1}"
        self.refs[key] = found
        return key

    async def tool_find(self, target: str = "") -> dict:
        f = await self.resolver.find(target, wait_s=0.6)
        if f is None:
            return {"ok": True, "found": False, "target": target}
        await self.s.emit(
            "ink.draw",
            shape="circle",
            params={"x": f.x - 14, "y": f.y - 14, "w": 28, "h": 28},
            color="#4285ff",
            ttl_ms=900,
        )
        return {"ok": True, "found": True, "ref": self._ref(f), "label": f.label, "via": f.via}

    async def _resolve_line(self, line: str) -> tuple[str | None, str | None]:
        """Replace @"target" / @tN with coordinates. Returns (line, error)."""
        # Outskill fix: `click @Rahul Verma` (no quotes) reads as `click @"Rahul Verma"`.
        line, bare = quote_bare_targets(line)
        if bare:
            return None, bare
        m_verb = _VERB.match(line)
        verb = VERB_ALIASES.get(m_verb.group(1).lower(), m_verb.group(1).lower()) if m_verb else ""
        resolved = line
        if verb in REF_VERBS and REF.search(resolved):
            parts: list[str] = []
            pos = 0
            target_at = len(line) - len(line[m_verb.end() :].lstrip())
            for m in REF.finditer(resolved):
                if verb == "point" and m.start() != target_at:
                    continue
                parts.append(resolved[pos : m.start()])
                desc = m.group(1) or m.group(2)
                if desc:
                    f = await self.resolver.find(desc)
                    if f is None:
                        return None, f"could not find {desc!r} on screen"
                    self._ref(f)
                else:
                    f = self.refs.get(m.group(3))
                    if f is None:
                        return None, f"unknown ref {m.group(3)}"
                parts.append(f"{f.x} {f.y}")
                pos = m.end()
            parts.append(resolved[pos:])
            resolved = "".join(parts)
        frame = self.s.ring.newest()
        p = parse_line(resolved, width=frame.width if frame else None, height=frame.height if frame else None)
        if isinstance(p, Rejected):
            return None, f"bad line {line!r}: {p.reason}"
        if p is None:
            return None, f"not a command: {line!r}"
        if p.verb in POINTER:
            pts = (
                [(p.args["x1"], p.args["y1"]), (p.args["x2"], p.args["y2"])]
                if p.verb == "drag"
                else [(p.args["x"], p.args["y"])]
            )
            for x, y in pts:
                near = any(
                    abs(f.x - x) <= RAW_TOLERANCE_PX and abs(f.y - y) <= RAW_TOLERANCE_PX for f in self.refs.values()
                )
                if not near:
                    return None, f'{line!r}: use @"description" or a find ref, not raw coordinates'
        return resolved, None

    async def tool_act(self, lines: list[str] | str = ()) -> dict:
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        # Refuse an oversized batch before taking the turn or sending a line.
        # Running only its first lines and reporting success would make the
        # model retry the whole batch and repeat the part that already ran.
        if len(lines) > ACT_LINE_LIMIT:
            return {"ok": False, "done": [], "error": f"act accepts at most {ACT_LINE_LIMIT} lines. No lines ran."}
        call_t = self.s.clock.now()  # Outskill fix: when the model sent it (repeat guard)
        # Outskill fix: the user's words already ran this as an instant command.
        if (answer := await self._instant_answer(list(lines))) is not None:
            return answer
        batch = tuple(lines)  # the checked batch, unchanged across awaits
        done: list[str] = []
        self._batch_done[asyncio.current_task()] = done  # Outskill fix (18 Dec 2026): CANCELLED_RAN
        denials = self.denials
        async with self.act_lock:
            if self.denials != denials:
                return {"ok": False, "done": done, "error": QUEUED_AFTER_DENY}
            # One turn for the whole batch: a typed request, an instant
            # command or a delegated task cannot start between two lines
            # (while the next target is looked up) and act in the middle.
            with self.s.live_turn() as held:
                if not held:
                    return {
                        "ok": False,
                        "done": done,
                        "error": "busy: another action is running (task stop to cancel it)",
                    }
                # Outskill fix: the repeat guard (REPEAT_GUARD_S). `repeat` is
                # the previous call while this one may still be its echo;
                # `matched` counts its actions this call repeated in order.
                repeat, matched, acted, ran_new = self._repeat_of(call_t), 0, [], False
                ran_any = False  # Outskill fix (18 Dec 2026): a line ran (the continue note follows)
                self._act_running, self._act_started_t = True, self.s.clock.now()  # Outskill fix (18 Dec 2026)
                try:
                    for line in batch:
                        if (stop := self._superseded(call_t, done, batch)) is not None:
                            return stop
                        resolved, err = await self._resolve_line(line.strip())
                        if err:
                            return {"ok": False, "done": done, "error": err}
                        if (stop := self._superseded(call_t, done, batch)) is not None:
                            return stop
                        action = self._action(line.strip(), resolved)
                        if action is not None:
                            echo = repeat.actions[matched] if repeat and matched < len(repeat.actions) else None
                            if echo is not None and same_action(action, echo):
                                matched += 1
                                acted.append(action)
                                self.repeats_skipped += 1
                                age = max(0.0, call_t - repeat.done_t)
                                done.append(f"{line.strip()} ({REPEAT_SKIPPED.format(age=age)})")
                                continue
                            repeat = None  # a new action: the rest of the call runs
                        out = await self.s.live_act([resolved])
                        status = out[-1] if out else "no result"
                        done.append(status)
                        self.last_act_t = self.s.clock.now()
                        if act_failed(status):
                            if act_denied(status):
                                self.denials += 1
                            return {"ok": False, "done": done, "error": status}
                        self.last_ok_act_t = self.last_act_t
                        ran_any = True
                        if action is not None:
                            acted.append(action)
                            ran_new = True
                finally:
                    self._act_running = False
                    if ran_new:  # a call that only repeated keeps the first call's time
                        self.last_ran = RanBatch(call_t, self.s.clock.now(), acted)
        self._batch_done.pop(asyncio.current_task(), None)
        result: dict[str, Any] = {"ok": True, "done": done}
        # Outskill fix (18 Dec 2026): work for the user's request goes on
        # after this action (_tool sends the continue note once its result is
        # on screen), up to the request's limits; then the screen says it paused.
        if ran_any and self.request:
            if self._chain_open():
                result["next"] = ACT_NEXT
            elif not self.chain_paused and self.chain_steps:  # a stale request (no steps) pauses nothing
                self.chain_paused = True
                self.trace.append({"t": round(self.s.clock.now(), 3), "chain_paused": self.chain_steps})
                await self.s.emit("say", text=CHAIN_PAUSED.format(n=self.chain_steps))
        return result

    def _tell(self, text: str) -> None:
        """Outskill fix (18 Dec 2026): send the model a note from a task of its
        own (the caller may be a cancelled tool call)."""

        async def send() -> None:
            try:
                await self.backend.send_text(text)
            except Exception as exc:
                self.metrics.errors.append(f"note: {exc}"[:200])

        task = asyncio.create_task(send())
        checks = getattr(self, "_claim_checks", None)
        if checks is not None:  # close() cancels it with the claim checks
            checks.add(task)
            task.add_done_callback(checks.discard)

    def _superseded(self, call_t: float, done: list[str], batch: tuple[str, ...]) -> dict | None:
        """Outskill fix (18 Dec 2026): the user corrected the request after
        this act call came (SUPERSEDED): the lines not run yet are dropped."""
        if self.superseded_t <= call_t:
            return None
        self.superseded_batches += 1
        self.trace.append({"t": round(self.s.clock.now(), 3), "superseded": len(done), "of": len(batch)})
        text = SUPERSEDED.format(n=len(done), total=len(batch), text=self.superseded_text)
        return {"ok": False, "done": done, "error": text}

    def _action(self, line: str, resolved: str) -> tuple[Command, tuple[str, ...]] | None:
        """Outskill fix: a mutating line as the repeat guard compares it (the
        resolved command, the @target names it was written with), else None."""
        frame = self.s.ring.newest()
        cmd = parse_line(resolved, width=frame.width if frame else None, height=frame.height if frame else None)
        if not isinstance(cmd, Command) or cmd.verb not in MUTATING:
            return None
        return cmd, target_names(quote_bare_targets(line)[0])

    def _repeat_of(self, call_t: float) -> RanBatch | None:
        """Outskill fix: the previous act call when a call sent at `call_t`
        may repeat it: it came less than REPEAT_GUARD_S after that call
        finished, and the user has not started talking since that call came."""
        r = self.last_ran
        if r is None or call_t - r.done_t >= REPEAT_GUARD_S or self.last_activity_t > r.call_t:
            return None
        # Outskill fix (18 Dec 2026): a continue note sent after that call
        # finished showed the model the screen after it (2048: "left" again
        # is a new move), so this call is not its echo.
        if self.nudge_t > r.done_t:
            return None
        return r

    async def tool_draw(self, lines: list[str] | str = ()) -> dict:
        """Draw lines only (draw.py), through the same path as act: the brain's
        draw limits, the client's checks. @"target" becomes its centre."""
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        frame = self.s.ring.newest()
        ready: list[str] = []
        for line in lines[:12]:
            line = line.strip()
            while m := REF.search(line):
                desc = m.group(1) or m.group(2)
                f = await self.resolver.find(desc) if desc else self.refs.get(m.group(3))
                if f is None:
                    return {"ok": False, "error": f"could not find {desc or m.group(3)!r} on screen"}
                if desc:
                    self._ref(f)
                line = line[: m.start()] + f"{f.x} {f.y}" + line[m.end() :]
            p = parse_line(line, width=frame.width if frame else None, height=frame.height if frame else None)
            if not isinstance(p, Command) or p.verb not in draw.ALL_DRAW_VERBS:
                reason = p.reason if isinstance(p, Rejected) else "not a draw line"
                return {"ok": False, "error": f"{line!r}: {reason}"}
            ready.append(p.raw)
        denials = self.denials
        async with self.act_lock:
            if self.denials != denials:
                return {"ok": False, "done": [], "error": QUEUED_AFTER_DENY}
            out = await self.s.live_act(ready)
            if any(act_denied(o) for o in out):
                self.denials += 1
        failed = any(o.startswith("busy") or "denied" in o or "error" in o or "not drawn" in o for o in out)
        return {"ok": not failed, "done": out}

    async def tool_check(self, question: str = "") -> dict:
        if self.last_act_t is not None:
            # look at a frame taken after the last action
            await self.s.ring.wait_for(lambda f: f.t > self.last_act_t + 0.15, timeout=1.2)
        frame = self.s.ring.newest()
        if frame is None:
            return {"ok": False, "error": "no screen frame"}
        q = Question(name="check", kind="predicate", instructions=question or "Is the task done?")
        async with asyncio.timeout(8):
            answers = await self.decider.decide([q], images=[frame])
        self.metrics.decisions += 1
        p = answers[0].probability if answers else None
        if p is None:
            return {"ok": False, "error": "no answer"}
        return {"ok": True, "answer": "yes" if p >= 0.5 else "no", "probability": round(p, 2)}

    async def tool_say(self, text: str = "") -> dict:
        await self.s.emit("say", text=text[:300])
        return {"ok": True}

    async def tool_task(self, op: str = "status", text: str = "") -> dict:
        s = self.s
        if op in ("delegate", "steer") and text.strip() and self._steered_for >= self.request_t > -1e9:
            # Outskill fix (18 Dec 2026): the user's own words already reached
            # the delegated job (_heard): not a second time, in other words.
            if self._delegated_id is not None and getattr(s, "current", None) == self._delegated_id:
                return {"ok": True, "task_id": self._delegated_id, "note": "the running job already has the user's words"}
        if op in ("delegate", "steer") and text.strip() and self._steer_delegate(text.strip()):
            # Outskill fix (18 Dec 2026): a correction (or a second delegate)
            # while the delegated job runs updates that job instead of failing
            # as busy, so the job follows the user's latest words.
            return {"ok": True, "task_id": self._delegated_id, "note": "the running job got it and follows it now"}
        if op == "steer":
            return {"ok": False, "error": "no delegated job is running; use delegate or act"}
        if op == "delegate":
            if not text.strip():
                return {"ok": False, "error": "delegate needs text"}
            try:
                # The live model wrote this text: never a user task for memory.
                t = await s.start(text, user=False)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            self._delegated_id = t["task_id"]  # Outskill fix (18 Dec 2026): _steer_delegate
            watcher = asyncio.create_task(self._watch_delegate(t["task_id"]))
            self.tasks.add(watcher)
            watcher.add_done_callback(self.tasks.discard)
            return {
                "ok": True,
                "task_id": t["task_id"],
                "state": t["state"],
                "note": "the planner is working; you will get a note when it ends",
            }
        if op == "add":
            t = s.tasks.add(text)
            await s.publish_tasks()
            return {"ok": True, "task_id": t.id}
        if op == "stop":
            await s.stop()
            return {"ok": True}
        return {"ok": True, "tasks": [s.describe(t) for t in s.tasks.recent(8)]}

    async def _watch_delegate(self, task_id: int) -> None:
        job = self.s.job
        if job is not None:
            await asyncio.gather(job, return_exceptions=True)
        d = self.s.describe(self.s.tasks.get(task_id))
        note = (d.get("notes") or [""])[-1]
        await self.backend.send_text(f"[Freefall note] Delegated task #{task_id} ended ({d['state']}): {note}"[:500])

    # ----------------------------------------------------------------- report
    def summary(self) -> dict[str, Any]:
        m = self.metrics
        mins = max(1e-6, (self.s.clock.now() - m.started_t) / 60)
        return {
            "provider": self.backend.name,
            "frames_sent": m.frames_sent,
            "frames_per_min": round(m.frames_sent / mins, 1),
            "crops_sent": m.crops_sent,
            "audio_s": round(m.audio_s, 1),
            "tool_calls": len(m.tool_calls),
            "usage": json.loads(json.dumps(m.usage.__dict__)),
            "cost_usd": round(m.usage.cost(self.backend.model) + mins * PER_MINUTE.get(self.backend.model, 0.0), 5),
            "resolver": dict(self.resolver.stats),
            "decisions": m.decisions,
            "interrupts": m.interrupts,
            # Outskill fix (18 Dec 2026): how the work on the user's requests went.
            "continue_notes": self.continues_sent,
            "corrections_applied": self.superseded_batches,
            "steered": self.steered,
            "echo_gated_s": round(self.echo_gated_s, 1),
            "repeats_skipped": self.repeats_skipped,
            "errors": m.errors[-5:],
        }
