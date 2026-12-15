"""Windows UI Automation (UIA) adapter tests.

Pure normalization, privacy, coordinate mapping, Protocol v1 schema compliance
and ElementStore/Resolver integration run offline on any platform; live COM/UIA
smoke checks run on Windows only.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import jsonschema
import pytest

from freefall.act import ax
from freefall.act.ax_win import (
    RawUIAElement,
    WindowsUIAAdapter,
    build_ax_elements,
    build_ax_result,
    flatten_elements,
    match_snapshot_element,
    reads_value,
    role_for_control_type,
    screen_rect_to_frame,
)
from freefall.commands import element_role
from freefall.config import Config
from freefall.elements import ElementStore, parse_table
from freefall.live.resolve import match_ax
from freefall.server import Session

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")

PROTOCOL_PATH = Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json"


def _validate_protocol(kind: str, data: dict) -> None:
    schema = json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))
    env = {"type": kind, "id": "evt_test_1", "session": "s_test", "ts": 0.25, "data": data}
    jsonschema.validate(env, schema)


def _sample_tree(pid: int = 4242) -> list[RawUIAElement]:
    return [
        RawUIAElement(
            control_type=50032,
            name="TestWindow",
            process_id=pid,
            rect=(100, 50, 1100, 650),
            children=[
                RawUIAElement(
                    control_type=50004,
                    name="Search",
                    automation_id="search-box",
                    value="hello",
                    process_id=pid,
                    rect=(150, 100, 550, 140),
                ),
                RawUIAElement(
                    control_type=50004,
                    name="Password",
                    automation_id="pw-box",
                    value="super-secret-value",
                    is_password=True,
                    process_id=pid,
                    rect=(150, 160, 550, 200),
                    children=[
                        RawUIAElement(
                            control_type=50020,
                            name="Secret Child",
                            process_id=pid,
                            rect=(160, 170, 300, 190),
                        )
                    ],
                ),
                RawUIAElement(
                    control_type=50000,
                    name="Save",
                    automation_id="save-btn",
                    help_text="Save changes",
                    process_id=pid,
                    rect=(600, 100, 720, 140),
                ),
                RawUIAElement(
                    control_type=50000,
                    name="DisabledBtn",
                    is_enabled=False,
                    process_id=pid,
                    rect=(600, 160, 720, 200),
                ),
                RawUIAElement(
                    control_type=50000,
                    name="ForeignAppBtn",
                    process_id=9999,
                    rect=(750, 100, 850, 140),
                ),
                RawUIAElement(
                    control_type=50000,
                    name="OffscreenBtn",
                    is_offscreen=True,
                    process_id=pid,
                    rect=(750, 220, 850, 260),
                ),
                RawUIAElement(
                    control_type=50020,
                    name="Status ready",
                    process_id=pid,
                    rect=(150, 240, 400, 270),
                ),
            ],
        )
    ]


def test_role_mapping_and_value_privacy_rules():
    assert role_for_control_type(50000) == "AXButton"
    assert role_for_control_type(50004) == "AXTextField"
    assert role_for_control_type(50003) == "AXComboBox"
    assert role_for_control_type(50030) == "AXTextArea"
    assert role_for_control_type(99999) == "AXGroup"
    assert element_role({"role": role_for_control_type(50000)}) == "button"

    assert reads_value(50004, is_password=False, under_password=False) is True
    assert reads_value(50004, is_password=True, under_password=False) is False
    assert reads_value(50004, is_password=False, under_password=True) is False
    assert reads_value(50000, is_password=False, under_password=False) is False


def test_screen_rect_to_frame_handles_negative_origin_and_scale():
    # Secondary monitor at (-1920, 0), 1920x1080 captured into 1280x720 frame
    x, y, w, h = screen_rect_to_frame((-960, 270, -768, 378), (-1920, 0, 1920, 1080), (1280, 720))
    assert (x, y, w, h) == (640, 180, 128, 72)


def test_flatten_redacts_passwords_foreign_pids_and_orders_actionable_first():
    els, truncated = flatten_elements(
        _sample_tree(pid=4242),
        region=(0, 0, 1920, 1080),
        frame_size=(1920, 1080),
        target_pid=4242,
        include_n=True,
    )
    assert truncated is False
    titles = [e.get("title") for e in els]
    assert "Password" not in titles
    assert "Secret Child" not in titles
    assert "ForeignAppBtn" not in titles
    assert "OffscreenBtn" not in titles
    assert all("super-secret-value" not in json.dumps(e) for e in els)

    # Actionable enabled elements first, disabled actionable next, passive text last.
    assert titles == ["Search", "Save", "DisabledBtn", "Status ready"]
    assert els[0]["role"] == "AXTextField" and els[0]["value"] == "hello" and els[0]["n"] == 1
    assert els[1]["role"] == "AXButton" and els[1]["label"] == "Save changes" and "enabled" not in els[1]
    assert els[2]["enabled"] is False


def test_flatten_caps_at_max_elements_and_marks_truncated():
    children = [
        RawUIAElement(control_type=50000, name=f"Btn{i}", process_id=1, rect=(10, 10 + i * 2, 60, 12 + i * 2))
        for i in range(10)
    ]
    els, truncated = flatten_elements(
        children,
        region=(0, 0, 200, 200),
        frame_size=(200, 200),
        max_elements=4,
        include_n=True,
    )
    assert truncated is True
    assert len(els) == 4
    assert [e["n"] for e in els] == [1, 2, 3, 4]


def test_protocol_v1_ax_result_elements_and_resolver():
    roots = _sample_tree(pid=4242)
    res = build_ax_result(
        "ax_1",
        roots,
        app="Notepad",
        region=(0, 0, 1920, 1080),
        frame_size=(1280, 720),
        target_pid=4242,
        windows=[(100, 50, 1100, 650)],
    )
    _validate_protocol("ax.result", res)
    assert res["windows"] == [[67, 33, 667, 400]]
    matched = match_ax("the save button", res["elements"])
    assert matched is not None and matched[0]["title"] == "Save"
    matched_field = match_ax("search field", res["elements"])
    assert matched_field is not None and matched_field[0]["role"] == "AXTextField"

    tbl_payload = build_ax_elements(
        "t1",
        17,
        roots,
        region=(0, 0, 1920, 1080),
        frame_size=(1280, 720),
        target_pid=4242,
    )
    _validate_protocol("ax.elements", tbl_payload)
    parsed = parse_table(tbl_payload)
    assert len(parsed) == 4

    unchanged = build_ax_elements(
        "t2",
        18,
        roots,
        region=(0, 0, 1920, 1080),
        frame_size=(1280, 720),
        target_pid=4242,
        previous_elements=tbl_payload["elements"],
        previous_table="t1",
    )
    _validate_protocol("ax.elements", unchanged)
    assert unchanged == {"table": "t1", "frame_seq": 18, "frame": [1280, 720], "unchanged": True}


def test_adapter_tracks_unchanged_and_session_receives_elements(monkeypatch):
    roots = _sample_tree(pid=4242)
    adapter = WindowsUIAAdapter()
    monkeypatch.setattr(
        adapter,
        "snapshot",
        lambda **_kw: (roots, [(100, 50, 1100, 650)], "FixtureApp", 4242),
    )
    first = adapter.elements_payload(1, (1280, 720), target_pid=4242, region=(0, 0, 1920, 1080))
    second = adapter.elements_payload(2, (1280, 720), target_pid=4242, region=(0, 0, 1920, 1080))
    assert first["table"] == "t1" and "elements" in first
    assert second == {"table": "t1", "frame_seq": 2, "frame": [1280, 720], "unchanged": True}

    async def run():
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:search"))
        s.local = False
        s.target_app = "FixtureApp"
        await s.receive(json.dumps({"type": "ax.elements", "id": "e1", "ts": 0.1, "data": first}))
        assert s.elements.latest is not None and s.elements.latest.table == "t1"
        await s.receive(json.dumps({"type": "ax.elements", "id": "e2", "ts": 0.2, "data": second}))
        assert s.elements.latest.frame_seq == 2
        await s.close()

    asyncio.run(run())


def test_match_snapshot_element_detects_stale_and_refuses_password():
    roots = _sample_tree(pid=4242)
    tbl = build_ax_elements("t1", 1, roots, region=(0, 0, 1920, 1080), frame_size=(1920, 1080), target_pid=4242)
    save_el = next(e for e in tbl["elements"] if e.get("title") == "Save")
    found = match_snapshot_element(roots, save_el, region=(0, 0, 1920, 1080), frame_size=(1920, 1080), target_pid=4242)
    assert found is not None and found.name == "Save"

    moved = dict(save_el, x=save_el["x"] + 25)
    assert (
        match_snapshot_element(roots, moved, region=(0, 0, 1920, 1080), frame_size=(1920, 1080), target_pid=4242)
        is None
    )
    pw_fake = {"role": "AXTextField", "title": "Password", "id": "pw-box", "x": 150, "y": 160, "w": 400, "h": 40}
    assert (
        match_snapshot_element(roots, pw_fake, region=(0, 0, 1920, 1080), frame_size=(1920, 1080), target_pid=4242)
        is None
    )


@windows_only
def test_live_windows_uia_chain_and_query_smoke():
    assert ax.is_trusted() is True
    chain = ax.element_chain(100, 100, depth=3)
    assert isinstance(chain, list)
    adapter = WindowsUIAAdapter()
    res = adapter.query("ax_smoke")
    _validate_protocol("ax.result", res)
