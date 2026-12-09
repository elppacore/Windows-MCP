"""Tests for the standalone ``wincli`` command line interface.

Every command is exercised against a fake Desktop service, so the suite never
touches the real desktop, COM, or the network.
"""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from windows_mcp import cli
from windows_mcp.desktop.views import DesktopState, Display, Size, Status, Window
from windows_mcp.tree.views import (
    BoundingBox,
    Center,
    ScrollElementNode,
    TreeElementNode,
    TreeState,
)


class FakeRect:
    """Minimal stand-in for ``windows_mcp.uia.Rect`` (width/height methods)."""

    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top


class FakeDesktop:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.desktop_state = None
        self.app_status = 0
        self.display_list = [
            SimpleNamespace(
                index=0,
                device_name="DISPLAY1",
                primary=True,
                rect=FakeRect(0, 0, 1920, 1080),
                work_rect=FakeRect(0, 0, 1920, 1040),
                effective_dpi=96,
                scale=1.0,
                orientation="landscape",
            )
        ]

    def get_displays(self) -> list[SimpleNamespace]:
        return self.display_list

    def click(self, loc: list[int], button: str = "left", clicks: int = 1) -> str:
        self.calls.append(("click", list(loc), button, clicks))
        return ""

    def get_coordinates_from_label(self, label: int) -> tuple[int, int]:
        self.calls.append(("label", label))
        return (123, 456)

    def move(self, loc: list[int]) -> None:
        self.calls.append(("move", list(loc)))

    def drag(
        self,
        loc: list[int],
        from_loc: list[int] | None = None,
        duration: float | None = None,
    ) -> dict[str, object]:
        self.calls.append(
            ("drag", list(loc), list(from_loc) if from_loc is not None else None, duration)
        )
        start = list(from_loc) if from_loc is not None else [10, 10]
        return {"start": start, "end": list(loc), "duration": duration}

    def type(
        self,
        loc: tuple[int, int],
        text: str,
        caret_position: str = "idle",
        clear: bool = False,
        press_enter: bool = False,
    ) -> str:
        self.calls.append(("type", list(loc), text, caret_position, clear, press_enter))
        return "Field reads back 'hello'."

    def shortcut(self, keys: str) -> None:
        self.calls.append(("shortcut", keys))

    def scroll(
        self,
        loc: list[int] | None = None,
        type: str = "vertical",
        direction: str = "down",
        wheel_times: int = 1,
    ) -> None:
        self.calls.append(
            ("scroll", list(loc) if loc is not None else None, type, direction, wheel_times)
        )

    def app(
        self,
        mode: str,
        name: str | None = None,
        loc: list[int] | None = None,
        size: list[int] | None = None,
    ) -> str:
        response, _ = self.app_with_status(mode, name, loc, size)
        return response

    def app_with_status(
        self,
        mode: str,
        name: str | None = None,
        loc: list[int] | None = None,
        size: list[int] | None = None,
    ) -> tuple[str, int]:
        self.calls.append(
            (
                "app",
                mode,
                name,
                list(loc) if loc is not None else None,
                list(size) if size is not None else None,
            )
        )
        if self.app_status != 0:
            return f"{mode} {name or 'active'} failed", self.app_status
        return f"{mode} {name or 'active'} ok", 0

    def scrape(self, url: str) -> str:
        self.calls.append(("scrape", url))
        return "# Page content"


@pytest.fixture(autouse=True)
def _reset_desktop_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_desktop", None)


@pytest.fixture(autouse=True)
def _isolate_label_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep tests away from the real per-user label cache file."""
    monkeypatch.setattr(cli, "_label_cache_path", lambda: tmp_path / "snapshot_labels.json")


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def desktop(monkeypatch: pytest.MonkeyPatch) -> FakeDesktop:
    fake = FakeDesktop()
    monkeypatch.setattr(cli, "_create_desktop", lambda: fake)
    return fake


def _box() -> BoundingBox:
    return BoundingBox(left=0, top=0, right=100, bottom=50, width=100, height=50)


def _sample_state() -> DesktopState:
    box = _box()
    node = TreeElementNode(
        bounding_box=box,
        center=Center(50, 25),
        name="OK",
        control_type="Button",
        window_name="App",
        metadata={"has_focused": True, "value": ""},
    )
    scroll = ScrollElementNode(
        name="Page",
        control_type="Pane",
        window_name="App",
        bounding_box=box,
        center=Center(50, 25),
        metadata={"vertical_scrollable": True},
    )
    tree = TreeState(
        interactive_nodes=[node],
        scrollable_nodes=[scroll],
        truncated=True,
        element_limit=500,
        failed_handles=[7],
        failed_windows={7: "Busy"},
    )
    return DesktopState(
        active_desktop={"name": "Desktop 1", "id": "d1"},
        all_desktops=[{"name": "Desktop 1", "id": "d1"}],
        active_window=Window(
            name="App",
            is_browser=False,
            depth=0,
            status=Status.NORMAL,
            bounding_box=box,
            handle=11,
            process_id=22,
        ),
        windows=[],
        cursor_position=(10, 20),
        available_displays=[
            Display(
                index=0,
                device_name="DISPLAY1",
                bounding_box=box,
                primary=True,
            )
        ],
        tree_state=tree,
    )


def _capture_result(use_ui_tree: bool = True) -> dict[str, object]:
    return {
        "desktop_state": _sample_state(),
        "interactive_elements": "interactive",
        "scrollable_elements": "scrollable",
        "semantic_tree": 'window "App"\n└── (50,25) button "OK"',
        "windows": "windows",
        "active_window": "active",
        "active_desktop": "desktop",
        "all_desktops": "desktops",
        "screenshot_bytes": None,
        "use_ui_tree": use_ui_tree,
    }


def _tree_state_with_distinct_nodes() -> TreeState:
    """Two interactive nodes plus one scrollable node, all with distinct centres."""
    box = _box()

    def interactive(name: str, x: int, y: int) -> TreeElementNode:
        return TreeElementNode(
            bounding_box=box,
            center=Center(x, y),
            name=name,
            control_type="Button",
            window_name="App",
            metadata={},
        )

    scroll = ScrollElementNode(
        name="Page",
        control_type="Pane",
        window_name="App",
        bounding_box=box,
        center=Center(500, 600),
        metadata={"vertical_scrollable": True},
    )
    return TreeState(
        interactive_nodes=[interactive("OK", 10, 20), interactive("Cancel", 30, 40)],
        scrollable_nodes=[scroll],
        truncated=False,
        element_limit=500,
        failed_handles=[],
        failed_windows={},
    )


# ---------------------------------------------------------------------------
# Group / help
# ---------------------------------------------------------------------------


def test_help_lists_every_subcommand(runner: CliRunner) -> None:
    result = runner.invoke(cli.main, ["--help"])

    assert result.exit_code == 0
    for name in [
        "snapshot",
        "click",
        "move",
        "type",
        "shortcut",
        "scroll",
        "wait",
        "app",
        "clipboard",
        "displays",
        "scrape",
    ]:
        assert name in result.output


def test_telemetry_is_disabled_for_cli_commands(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANONYMIZED_TELEMETRY", raising=False)

    result = runner.invoke(cli.main, ["displays"])

    assert result.exit_code == 0
    assert os.environ["ANONYMIZED_TELEMETRY"] == "false"


def test_service_errors_become_click_errors(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(desktop, "click", boom)

    result = runner.invoke(cli.main, ["click", "1", "2"])

    assert result.exit_code == 1
    assert "Error: boom" in result.output


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


def test_snapshot_text_uses_shared_renderer(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: _capture_result())

    result = runner.invoke(cli.main, ["snapshot"])

    assert result.exit_code == 0
    assert "Focused Window" in result.output
    assert "UI Tree" in result.output


def test_snapshot_json_shape(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: _capture_result())

    result = runner.invoke(cli.main, ["--json", "snapshot"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["cursor_position"] == [10, 20]
    assert payload["active_window"]["name"] == "App"
    assert payload["displays"][0]["resolution"] == "100x50"
    assert payload["ui_tree"]["interactive"][0]["label"] == 0
    assert payload["ui_tree"]["interactive"][0]["name"] == "OK"
    assert payload["ui_tree"]["scrollable"][0]["label"] == 1
    assert payload["ui_tree"]["truncated"] is True
    assert payload["ui_tree"]["element_limit"] == 500
    assert payload["ui_tree"]["failed_windows"] == {"7": "Busy"}
    assert payload["screenshot"]["captured"] is False


def test_snapshot_flags_are_forwarded(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, object] = {}

    def fake_capture(fake_desktop: object, **kwargs: object) -> dict[str, object]:
        recorded.update(kwargs)
        return _capture_result()

    monkeypatch.setattr(cli, "_capture_snapshot", fake_capture)
    monkeypatch.setattr(cli, "_render_snapshot_text", lambda *args, **kwargs: "rendered")

    result = runner.invoke(
        cli.main,
        [
            "snapshot",
            "--dom",
            "--vision",
            "--no-annotation",
            "--display",
            "0",
            "--display",
            "1",
            "--region",
            "10",
            "20",
            "300",
            "400",
        ],
    )

    assert result.exit_code == 0
    assert result.output.strip() == "rendered"
    assert recorded["use_dom"] is True
    assert recorded["use_vision"] is True
    assert recorded["use_annotation"] is False
    assert recorded["use_ui_tree"] is True
    assert recorded["display"] == [0, 1]
    assert recorded["region"] == [10, 20, 300, 400]
    assert recorded["tool_name"] == "wincli snapshot"


def test_snapshot_no_ui_tree(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, object] = {}

    def fake_capture(fake_desktop: object, **kwargs: object) -> dict[str, object]:
        recorded.update(kwargs)
        return _capture_result()

    def fake_render(
        result: dict[str, object], *, include_ui_details: bool, saved_path: str | None
    ) -> str:
        recorded["include_ui_details"] = include_ui_details
        recorded["saved_path"] = saved_path
        return "rendered"

    monkeypatch.setattr(cli, "_capture_snapshot", fake_capture)
    monkeypatch.setattr(cli, "_render_snapshot_text", fake_render)

    result = runner.invoke(cli.main, ["snapshot", "--no-ui-tree"])

    assert result.exit_code == 0
    assert recorded["use_ui_tree"] is False
    assert recorded["include_ui_details"] is False


def test_snapshot_writes_label_coordinate_cache(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _capture_result()
    capture["desktop_state"].tree_state = _tree_state_with_distinct_nodes()
    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: capture)

    result = runner.invoke(cli.main, ["snapshot"])

    assert result.exit_code == 0
    cache = cli._label_cache_path()
    assert cache.exists()
    # Two interactive nodes are numbered 0 and 1, then the scrollable node
    # continues the sequence at 2. Distinct centres prove the continuation.
    assert json.loads(cache.read_text(encoding="utf-8")) == {
        "0": [10, 20],
        "1": [30, 40],
        "2": [500, 600],
    }


def test_snapshot_without_ui_tree_keeps_existing_label_cache(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = cli._label_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"3": [30, 40]}), encoding="utf-8")
    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: _capture_result())

    result = runner.invoke(cli.main, ["snapshot", "--no-ui-tree"])

    assert result.exit_code == 0
    assert json.loads(cache.read_text(encoding="utf-8")) == {"3": [30, 40]}


def test_snapshot_dom_requires_ui_tree(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["snapshot", "--dom", "--no-ui-tree"])

    assert result.exit_code == 1
    assert "requires the UI tree" in result.output


def test_snapshot_save_image_implies_vision(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, object] = {}
    saved: dict[str, object] = {}
    capture = _capture_result()
    capture["screenshot_bytes"] = b"png"

    def fake_capture(fake_desktop: object, **kwargs: object) -> dict[str, object]:
        recorded.update(kwargs)
        return capture

    def fake_save(data: bytes, path: str) -> str:
        saved.update(data=data, path=path)
        return "C:/temp/shot.png"

    def fake_render(
        result: dict[str, object], *, include_ui_details: bool, saved_path: str | None
    ) -> str:
        recorded["saved_path"] = saved_path
        return "rendered"

    monkeypatch.setattr(cli, "_capture_snapshot", fake_capture)
    monkeypatch.setattr(cli, "_save_screenshot", fake_save)
    monkeypatch.setattr(cli, "_render_snapshot_text", fake_render)

    result = runner.invoke(cli.main, ["snapshot", "--save-image", "C:/temp/shot.png"])

    assert result.exit_code == 0
    assert recorded["use_vision"] is True
    assert saved["data"] == b"png"
    assert Path(saved["path"]) == Path("C:/temp/shot.png").resolve()
    assert recorded["saved_path"] == "C:/temp/shot.png"


def test_snapshot_json_includes_saved_image(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _capture_result()
    capture["screenshot_bytes"] = b"png"
    state = capture["desktop_state"]
    state.screenshot_original_size = Size(width=100, height=50)
    state.screenshot_scale = 1.0

    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: capture)
    monkeypatch.setattr(cli, "_save_screenshot", lambda data, path: "C:/temp/shot.png")

    result = runner.invoke(cli.main, ["snapshot", "--save-image", "C:/temp/shot.png", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["screenshot"]["saved_to"] == "C:/temp/shot.png"
    assert payload["screenshot"]["captured"] is True
    assert payload["screenshot"]["original_size"] == {"width": 100, "height": 50}


def test_snapshot_save_image_requires_a_capture(
    runner: CliRunner, desktop: FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: _capture_result())

    result = runner.invoke(cli.main, ["snapshot", "--save-image", "C:/temp/shot.png"])

    assert result.exit_code == 1
    assert "nothing could be saved" in result.output


def test_snapshot_save_image_relative_path_is_resolved(
    runner: CliRunner,
    desktop: FakeDesktop,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    capture = _capture_result()
    capture["screenshot_bytes"] = b"png"
    recorded: dict[str, str] = {}

    def fake_save(data: bytes, path: str) -> str:
        recorded["path"] = path
        return path

    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: capture)
    monkeypatch.setattr(cli, "_save_screenshot", fake_save)
    monkeypatch.setattr(cli, "_render_snapshot_text", lambda *args, **kwargs: "rendered")

    result = runner.invoke(cli.main, ["snapshot", "--save-image", "shots/shot.png"])

    assert result.exit_code == 0
    assert Path(recorded["path"]).is_absolute()
    assert Path(recorded["path"]) == (tmp_path / "shots" / "shot.png").resolve()


def test_snapshot_vision_without_save_image_uses_default_path(
    runner: CliRunner,
    desktop: FakeDesktop,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    capture = _capture_result()
    capture["screenshot_bytes"] = b"png-bytes"
    default_path = tmp_path / "cache" / "snapshot.png"
    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: capture)
    monkeypatch.setattr(cli, "_default_snapshot_image_path", lambda: default_path)

    result = runner.invoke(cli.main, ["snapshot", "--vision"])

    assert result.exit_code == 0
    assert default_path.exists()
    assert default_path.read_bytes() == b"png-bytes"
    assert str(default_path.resolve()) in result.output


def test_snapshot_vision_json_includes_default_screenshot_path(
    runner: CliRunner,
    desktop: FakeDesktop,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    capture = _capture_result()
    capture["screenshot_bytes"] = b"png-bytes"
    default_path = tmp_path / "cache" / "snapshot.png"
    monkeypatch.setattr(cli, "_capture_snapshot", lambda *args, **kwargs: capture)
    monkeypatch.setattr(cli, "_default_snapshot_image_path", lambda: default_path)

    result = runner.invoke(cli.main, ["snapshot", "--vision", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["screenshot_path"] == str(default_path.resolve())
    assert payload["screenshot"]["saved_to"] == str(default_path.resolve())


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


def test_click_by_coordinates(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["click", "10", "20", "--button", "right", "--clicks", "2"])

    assert result.exit_code == 0
    assert desktop.calls == [("click", [10, 20], "right", 2)]
    assert "Double right clicked at (10,20)." in result.output


def test_click_by_label(runner: CliRunner, desktop: FakeDesktop) -> None:
    desktop.desktop_state = object()

    result = runner.invoke(cli.main, ["click", "--label", "7"])

    assert result.exit_code == 0
    assert desktop.calls == [("label", 7), ("click", [123, 456], "left", 1)]


def test_click_label_resolves_from_persisted_cache_in_fresh_desktop(
    runner: CliRunner, desktop: FakeDesktop
) -> None:
    cache = cli._label_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"7": [321, 654]}), encoding="utf-8")
    # A fresh CLI process has no in-memory Snapshot state.
    desktop.desktop_state = None

    result = runner.invoke(cli.main, ["click", "--label", "7"])

    assert result.exit_code == 0
    assert desktop.calls == [("click", [321, 654], "left", 1)]
    assert "Single left clicked at (321,654)." in result.output


def test_click_label_in_memory_state_wins_over_cache(
    runner: CliRunner, desktop: FakeDesktop
) -> None:
    cache = cli._label_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"7": [321, 654]}), encoding="utf-8")
    desktop.desktop_state = object()

    result = runner.invoke(cli.main, ["click", "--label", "7"])

    assert result.exit_code == 0
    assert desktop.calls == [("label", 7), ("click", [123, 456], "left", 1)]


def test_click_label_missing_from_cache_is_a_clean_error(
    runner: CliRunner, desktop: FakeDesktop
) -> None:
    cache = cli._label_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"0": [1, 2]}), encoding="utf-8")

    result = runner.invoke(cli.main, ["click", "--label", "7"])

    assert result.exit_code == 1
    assert "No element with label 7 in the last snapshot." in result.output
    assert "Run `wincli snapshot` again." in result.output
    assert desktop.calls == []


def test_click_label_corrupt_cache_is_a_clean_error(
    runner: CliRunner, desktop: FakeDesktop
) -> None:
    cache = cli._label_cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("{not valid json", encoding="utf-8")
    desktop.desktop_state = None

    result = runner.invoke(cli.main, ["click", "--label", "0"])

    assert result.exit_code == 1
    assert "Saved element labels are unreadable." in result.output
    assert "Run `wincli snapshot` again." in result.output
    assert desktop.calls == []


def test_click_rejects_label_combined_with_coordinates(
    runner: CliRunner, desktop: FakeDesktop
) -> None:
    result = runner.invoke(cli.main, ["click", "10", "20", "--label", "3"])

    assert result.exit_code == 1
    assert "Provide either --label or X Y, not both." in result.output
    assert desktop.calls == []


def test_click_requires_a_target(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["click"])

    assert result.exit_code == 1
    assert "Provide both X and Y, or --label." in result.output


def test_click_label_requires_a_snapshot(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["click", "--label", "7"])

    assert result.exit_code == 1
    assert "No saved element labels. Run `wincli snapshot` first." in result.output
    assert desktop.calls == []


def test_move(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["move", "5", "6"])

    assert result.exit_code == 0
    assert desktop.calls == [("move", [5, 6])]
    assert "Moved the mouse pointer to (5,6)." in result.output


def test_move_drag(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(
        cli.main,
        ["move", "5", "6", "--drag", "--from-loc", "1", "2", "--duration", "0.5"],
    )

    assert result.exit_code == 0
    assert desktop.calls == [("drag", [5, 6], [1, 2], 0.5)]
    assert "Dragged from (1,2) to (5,6) over 0.500 seconds." in result.output


def test_move_drag_options_require_drag(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["move", "5", "6", "--from-loc", "1", "2"])

    assert result.exit_code == 1
    assert "--from-loc and --duration require --drag." in result.output


def test_type(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(
        cli.main,
        ["type", "1", "2", "hello", "--clear", "--press-enter", "--caret-position", "end"],
    )

    assert result.exit_code == 0
    assert desktop.calls == [("type", [1, 2], "hello", "end", True, True)]
    assert "Typed hello at (1,2)." in result.output


def test_shortcut(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["shortcut", "ctrl+w"])

    assert result.exit_code == 0
    assert desktop.calls == [("shortcut", "ctrl+w")]
    assert "Pressed ctrl+w." in result.output


def test_scroll(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(
        cli.main,
        [
            "scroll",
            "--x",
            "1",
            "--y",
            "2",
            "--type",
            "horizontal",
            "--direction",
            "right",
            "--amount",
            "4",
        ],
    )

    assert result.exit_code == 0
    assert desktop.calls == [("scroll", [1, 2], "horizontal", "right", 4)]


def test_scroll_requires_both_coordinates(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["scroll", "--x", "1"])

    assert result.exit_code == 1
    assert "Provide both --x and --y, or neither." in result.output


def test_scroll_rejects_mismatched_direction(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["scroll", "--type", "vertical", "--direction", "left"])

    assert result.exit_code == 1
    assert '--direction must be "up" or "down"' in result.output


def test_wait(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: slept.append(seconds))

    result = runner.invoke(cli.main, ["wait", "1.5"])

    assert result.exit_code == 0
    assert slept == [1.5]
    assert "Waited for 1.5 seconds." in result.output


# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------


def test_app_launch(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["app", "launch", "Notepad"])

    assert result.exit_code == 0
    assert desktop.calls == [("app", "launch", "Notepad", None, None)]
    assert "launch Notepad ok" in result.output


def test_app_switch(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["app", "switch", "Notepad"])

    assert result.exit_code == 0
    assert desktop.calls == [("app", "switch", "Notepad", None, None)]


def test_app_resize_named_window(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(
        cli.main, ["app", "resize", "Notepad", "--loc", "1", "2", "--size", "800", "600"]
    )

    assert result.exit_code == 0
    assert desktop.calls == [("app", "resize", "Notepad", [1, 2], [800, 600])]


def test_app_resize_active_window(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["app", "resize", "--size", "800", "600"])

    assert result.exit_code == 0
    assert desktop.calls == [("app", "resize", None, None, [800, 600])]


def test_app_launch_failure_exits_nonzero(runner: CliRunner, desktop: FakeDesktop) -> None:
    desktop.app_status = 1

    result = runner.invoke(cli.main, ["app", "launch", "zzz-no-such-app"])

    assert result.exit_code == 1
    assert "launch zzz-no-such-app failed" in result.output


def test_app_launch_failure_json_reports_error(runner: CliRunner, desktop: FakeDesktop) -> None:
    desktop.app_status = 1

    result = runner.invoke(cli.main, ["--json", "app", "launch", "zzz-no-such-app"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"] == "launch zzz-no-such-app failed"


def test_app_resize_failure_exits_nonzero(runner: CliRunner, desktop: FakeDesktop) -> None:
    desktop.app_status = 1

    result = runner.invoke(cli.main, ["app", "resize", "--size", "800", "600"])

    assert result.exit_code == 1
    assert "resize active failed" in result.output


def test_app_resize_failure_json_reports_error(runner: CliRunner, desktop: FakeDesktop) -> None:
    desktop.app_status = 1

    result = runner.invoke(cli.main, ["app", "resize", "Notepad", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"] == "resize Notepad failed"


# ---------------------------------------------------------------------------
# Clipboard
# ---------------------------------------------------------------------------


def test_clipboard_get(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_clipboard_get_text", lambda: "clip text")

    result = runner.invoke(cli.main, ["clipboard", "get"])

    assert result.exit_code == 0
    assert result.output.strip() == "clip text"


def test_clipboard_get_empty(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_clipboard_get_text", lambda: None)

    result = runner.invoke(cli.main, ["clipboard", "get"])

    assert result.exit_code == 0
    assert "Clipboard is empty or contains non-text data." in result.output


def test_clipboard_get_json(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_clipboard_get_text", lambda: "clip text")

    result = runner.invoke(cli.main, ["clipboard", "get", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output) == {"text": "clip text", "available": True}


def test_clipboard_set(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    set_text: list[str] = []
    monkeypatch.setattr(cli, "_clipboard_set_text", set_text.append)

    result = runner.invoke(cli.main, ["clipboard", "set", "hello world"])

    assert result.exit_code == 0
    assert set_text == ["hello world"]
    assert "Clipboard set to: hello world" in result.output


def test_clipboard_set_json(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_clipboard_set_text", lambda text: None)

    result = runner.invoke(cli.main, ["--json", "clipboard", "set", "hello"])

    assert result.exit_code == 0
    assert json.loads(result.output) == {"text": "hello", "set": True}


# ---------------------------------------------------------------------------
# Displays and scrape
# ---------------------------------------------------------------------------


def test_displays_text(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["displays"])

    assert result.exit_code == 0
    assert "[0] DISPLAY1 primary 1920x1080 bounds=(0,0,1920,1080)" in result.output
    assert "dpi=96" in result.output


def test_displays_json(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["displays", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload[0]["index"] == 0
    assert payload[0]["device"] == "DISPLAY1"
    assert payload[0]["resolution"] == "1920x1080"
    assert payload[0]["work_area"]["height"] == 1040
    assert payload[0]["effective_dpi"] == 96


def test_scrape_text(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["scrape", "https://example.test/page"])

    assert result.exit_code == 0
    assert desktop.calls == [("scrape", "https://example.test/page")]
    assert "# Page content" in result.output


def test_scrape_json(runner: CliRunner, desktop: FakeDesktop) -> None:
    result = runner.invoke(cli.main, ["--json", "scrape", "https://example.test/page"])

    assert result.exit_code == 0
    assert json.loads(result.output) == {
        "url": "https://example.test/page",
        "content": "# Page content",
    }
