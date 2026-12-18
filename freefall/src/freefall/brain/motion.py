"""Outskill fix (18 Dec 2026): motion frames, a short clip instead of one still.

The planner used to get one still frame per turn, so it could not tell which
way a ball rolls, whether a progress bar moves or which key a game just took.
When the screen moved in the last second or so, a turn now also sends one or
two earlier frames from the ring (half size, oldest first, each labelled with
its age), and the newest full-size frame stays the one every X Y refers to.
A still screen keeps exactly one frame, so static tasks cost nothing extra.

Only providers measured to follow motion this way get them (Claude, see
`takes_several_images`); every other one keeps one frame.
"""

from __future__ import annotations

from dataclasses import replace
from io import BytesIO
from typing import Any, Sequence

from PIL import Image, ImageChops

from ..capture.gate import THUMB, downscale, encode_jpeg
from ..types import Frame

# Earlier frames are picked near newest.t - k * MOTION_GAP_S (k = 1, 2), never
# older than MOTION_WINDOW_S: far enough apart at the clients' 4 fps to show a
# direction, recent enough to be the same scene.
MOTION_GAP_S = 0.4
MOTION_WINDOW_S = 1.5
# The oldest pick must differ from the newest frame in at least this many cells
# of the 96x60 gray change thumbnail (by CELL_DIFF levels or more): a blinking
# caret or a ticking clock digit changes one or two cells and adds no frames.
MOTION_MIN_CELLS = 3
CELL_DIFF = 24
# Earlier frames are only for seeing motion: half size, lower quality.
EARLIER_MAX_EDGE = 640
EARLIER_QUALITY = 60
MAX_MOTION_FRAMES = 4


def takes_several_images(provider: Any) -> bool:
    """True for providers whose models were measured following motion with
    several images (17 Dec 2026, tools/vision_results.md): Anthropic, and
    OpenRouter's Claude routes. Claude Haiku 5.5 went from 2/20 to 18/20 on
    moving scenes. Gemini 3.5 Flash-Lite did not improve, so Gemini keeps one
    frame; NVIDIA, OpenAI, local servers and the computer-use and realtime
    adapters were not measured (some of their models refuse a second image or
    read only the first) and keep one frame too. A provider opts in with a
    `multi_image` attribute."""
    return bool(getattr(provider, "multi_image", False))


def _thumb(frame: Frame) -> Image.Image:
    img = Image.open(BytesIO(frame.jpeg))
    img.draft("L", (THUMB[0] * 2, THUMB[1] * 2))  # JPEG DCT scaling: decode at about 1/8 size
    return img.convert("L").resize(THUMB, Image.Resampling.BILINEAR)


def changed_cells(a: Frame, b: Frame) -> int:
    """How many cells of the gray change thumbnail differ by CELL_DIFF or more."""
    if a.jpeg == b.jpeg:
        return 0
    hist = ImageChops.difference(_thumb(a), _thumb(b)).histogram()
    return sum(hist[CELL_DIFF:])


def pick_earlier(frames: Sequence[Frame], newest: Frame, n: int) -> list[Frame]:
    """Up to n - 1 frames from `frames` (the ring) captured before `newest`,
    oldest first, for a turn of n frames in all. Empty when the screen did not
    move: no earlier frame within MOTION_WINDOW_S, or the oldest pick differs
    from `newest` by fewer than MOTION_MIN_CELLS cells. Frames of another size
    or display (a resized window, another screen) are never picked."""
    n = min(n, MAX_MOTION_FRAMES)
    if n <= 1:
        return []
    disp = newest.display.display_id if newest.display is not None else None
    cands = [
        f
        for f in frames
        if f.seq != newest.seq
        and f.t < newest.t
        and newest.t - f.t <= MOTION_WINDOW_S
        and (f.width, f.height) == (newest.width, newest.height)
        and (f.display.display_id if f.display is not None else None) == disp
    ]
    picks: list[Frame] = []
    for k in range(1, n):
        target = newest.t - k * MOTION_GAP_S
        left = [f for f in cands if f not in picks]
        if not left:
            break
        picks.append(min(left, key=lambda f: (abs(f.t - target), -f.t)))
    picks.sort(key=lambda f: f.t)
    # A frame with the same pixels as the next one (a heartbeat repeat) adds nothing.
    chain = picks + [newest]
    picks = [f for f, nxt in zip(chain, chain[1:]) if f.jpeg != nxt.jpeg]
    if not picks or changed_cells(picks[0], newest) < MOTION_MIN_CELLS:
        return []
    return picks


def shrink(frame: Frame, max_edge: int = EARLIER_MAX_EDGE, quality: int = EARLIER_QUALITY) -> Frame:
    """A smaller copy of an earlier frame, only for seeing motion."""
    img = Image.open(BytesIO(frame.jpeg))
    if max(img.size) > max_edge:
        img.draft("RGB", (max_edge, max_edge))
        img = downscale(img.convert("RGB"), max_edge)
    return Frame(
        jpeg=encode_jpeg(img, quality),
        width=img.width,
        height=img.height,
        t=frame.t,
        seq=frame.seq,
        display=frame.display,
        changed=frame.changed,
        label="earlier",
    )


def clip_images(earlier: Sequence[Frame], frame: Frame) -> list[Frame]:
    """The images of a turn: the earlier frames, then the current one, each with a caption the
    provider sends right before it. Without earlier frames: [frame] as it is, no caption."""
    if not earlier:
        return [frame]
    n = len(earlier) + 1
    out = [
        replace(e, caption=f"Image {i}: {frame.t - e.t:.1f} s before image {n}, {_scale(e, frame)}")
        for i, e in enumerate(earlier, 1)
    ]
    out.append(replace(frame, caption=f"Image {n}: the current screen; every X Y is for this image"))
    return out


def _scale(e: Frame, frame: Frame) -> str:
    k = frame.width / max(1, e.width)
    return "same size" if abs(k - 1) < 0.01 else f"{k:.3g}x smaller"


def motion_note(earlier: Sequence[Frame], frame: Frame) -> str:
    """The context line that numbers the clip's images and their ages. It says the scale of the
    smaller images and asks for no worked positions: measured with Haiku 5.5, without that the reply
    spent about 300 tokens (0.5 s) converting the half-size coordinates before the first command."""
    n = len(earlier) + 1
    ages = " and ".join(f"image {i} {frame.t - e.t:.1f} s" for i, e in enumerate(earlier, 1))
    first = "Image 1 is" if len(earlier) == 1 else f"Images 1-{len(earlier)} are"
    return (
        f"Motion: the screen is moving. {first} the same screen a moment earlier, oldest first "
        f"({ages} before image {n}), {_scale(earlier[0], frame)}, only to show what moves, which way "
        f"and how fast. Image {n} is the current screenshot: write every X Y for image {n}. "
        "Judge the motion by eye and act; do not write out positions or arithmetic."
    )
