"""Standalone command-line interface for Windows-MCP desktop automation.

The ``wincli`` entry point exposes the same ``Desktop`` operations the MCP tools
use, without starting an MCP server. Every command talks to the desktop through
``windows_mcp.desktop.service.Desktop``; the ``Desktop`` instance is created
lazily so ``wincli --help`` stays fast and never touches COM.

Examples::

    wincli snapshot
    wincli snapshot --vision --save-image C:\\temp\\screen.png
    wincli click 640 400
    wincli click --label 7 --button right
    wincli type 640 400 "hello" --clear --press-enter
    wincli app launch notepad
    wincli app resize --size 1280 720
    wincli clipboard get
    wincli displays --json
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any

import click

# ---------------------------------------------------------------------------
# Desktop access
# ---------------------------------------------------------------------------

_desktop: Any | None = None


def _create_desktop() -> Any:
    """Create the real Desktop service. Imported lazily to keep --help cheap."""
    from windows_mcp.desktop.service import Desktop

    return Desktop()


def get_desktop() -> Any:
    """Return the process-wide Desktop instance, creating it on first use."""
    global _desktop
    if _desktop is None:
        _desktop = _create_desktop()
    return _desktop


_LABEL_CACHE_FILENAME = "snapshot_labels.json"


def _label_cache_path() -> Path:
    """Return the cross-process cache file holding Snapshot label coordinates."""
    # platformdirs resolves to the current user's cache directory at runtime; no
    # personal path is ever embedded in the source.
    from platformdirs import user_cache_dir

    return Path(user_cache_dir("windows-mcp", appauthor=False)) / _LABEL_CACHE_FILENAME


def _default_snapshot_image_path() -> Path:
    """Default PNG path for ``snapshot --vision`` without ``--save-image``."""
    from platformdirs import user_cache_dir

    return Path(user_cache_dir("windows-mcp", appauthor=False)) / "snapshot.png"


def _snapshot_label_map(tree_state: Any) -> dict[str, list[int]]:
    """Map Snapshot label numbers to their element centre coordinates.

    Labels follow ``Desktop.get_coordinates_from_label``: interactive nodes are
    numbered first, then scrollable nodes continue the sequence.
    """
    interactive = list(getattr(tree_state, "interactive_nodes", None) or [])
    scrollable = list(getattr(tree_state, "scrollable_nodes", None) or [])

    labels: dict[str, list[int]] = {}
    for index, node in enumerate(interactive):
        center = getattr(node, "center", None)
        if center is not None:
            labels[str(index)] = [int(center.x), int(center.y)]
    offset = len(interactive)
    for index, node in enumerate(scrollable):
        center = getattr(node, "center", None)
        if center is not None:
            labels[str(offset + index)] = [int(center.x), int(center.y)]
    return labels


def _persist_snapshot_labels(desktop_state: Any) -> None:
    """Atomically write the last Snapshot's label coordinates to the cache file."""
    tree_state = getattr(desktop_state, "tree_state", None)
    if tree_state is None:
        return

    labels = _snapshot_label_map(tree_state)
    path = _label_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(labels, stream)
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise click.ClickException(
            f"Could not save element labels for later commands: {exc}"
        ) from exc


def _read_label_cache() -> dict[str, list[int]] | None:
    """Read the persisted Snapshot label coordinates, or ``None`` when absent."""
    path = _label_cache_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise click.ClickException(f"Could not read saved element labels: {exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise click.ClickException(
            "Saved element labels are unreadable. Run `wincli snapshot` again."
        ) from exc
    if not isinstance(data, dict):
        raise click.ClickException(
            "Saved element labels are unreadable. Run `wincli snapshot` again."
        )

    labels: dict[str, list[int]] = {}
    for key, value in data.items():
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            continue
        try:
            labels[str(key)] = [int(value[0]), int(value[1])]
        except TypeError, ValueError:
            continue
    return labels


def _resolve_label(desktop: Any, label: int) -> list[int]:
    """Resolve a Snapshot element label to ``[x, y]`` screen coordinates.

    A CLI process only keeps ``desktop_state`` for its own lifetime, so a label
    from an earlier ``wincli snapshot`` invocation is resolved from the cache
    file the snapshot wrote. In-process callers (and tests) that do have the
    state in memory are served from it first.
    """
    if getattr(desktop, "desktop_state", None) is not None:
        try:
            return list(desktop.get_coordinates_from_label(label))
        except Exception:
            # The in-memory state may predate the cached snapshot; fall through.
            pass

    labels = _read_label_cache()
    if labels is None:
        raise click.ClickException("No saved element labels. Run `wincli snapshot` first.")
    coords = labels.get(str(label))
    if coords is None:
        raise click.ClickException(
            f"No element with label {label} in the last snapshot. Run `wincli snapshot` again."
        )
    return coords


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _echo(text: str, *, err: bool = False) -> None:
    """Write text, replacing characters the console code page cannot encode."""
    try:
        click.echo(text, err=err)
    except UnicodeEncodeError:
        stream = sys.stderr if err else sys.stdout
        encoding = getattr(stream, "encoding", None) or "ascii"
        click.echo(text.encode(encoding, errors="replace").decode(encoding), err=err)


def _echo_json(payload: Any) -> None:
    # ensure_ascii defaults to True, so JSON is safe on any console code page.
    _echo(json.dumps(payload, indent=2))


def _use_json(ctx: click.Context, local_flag: bool) -> bool:
    return bool(local_flag or ((ctx.obj or {}).get("json")))


def json_option(func: Callable) -> Callable:
    """Add a per-command ``--json`` flag (the group also accepts ``--json``)."""

    return click.option(
        "--json",
        "json_output",
        is_flag=True,
        help="Emit machine-readable JSON instead of text.",
    )(func)


def handle_errors(func: Callable) -> Callable:
    """Convert service exceptions into click error messages and a nonzero exit."""

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except click.ClickException:
            raise
        except Exception as exc:  # noqa: BLE001 - CLI boundary
            raise click.ClickException(str(exc)) from exc

    return wrapper


# ---------------------------------------------------------------------------
# Serialization helpers (Snapshot / displays)
# ---------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _rect_to_dict(rect: Any) -> dict[str, int] | None:
    """Convert a UIAutomation ``Rect`` (methods) to a plain dict."""
    if rect is None:
        return None
    return {
        "left": rect.left,
        "top": rect.top,
        "right": rect.right,
        "bottom": rect.bottom,
        "width": rect.width(),
        "height": rect.height(),
    }


def _bbox_to_dict(box: Any) -> dict[str, int] | None:
    """Convert a ``BoundingBox`` (attributes) to a plain dict."""
    if box is None:
        return None
    return {
        "left": box.left,
        "top": box.top,
        "right": box.right,
        "bottom": box.bottom,
        "width": box.width,
        "height": box.height,
    }


def _window_to_dict(window: Any) -> dict[str, Any] | None:
    if window is None:
        return None
    status = getattr(window, "status", None)
    return {
        "name": window.name,
        "is_browser": bool(getattr(window, "is_browser", False)),
        "depth": getattr(window, "depth", None),
        "status": getattr(status, "value", status),
        "bounding_box": _bbox_to_dict(getattr(window, "bounding_box", None)),
        "handle": getattr(window, "handle", None),
        "process_id": getattr(window, "process_id", None),
    }


def _node_to_dict(node: Any, label: int) -> dict[str, Any]:
    center = getattr(node, "center", None)
    return {
        "label": label,
        "name": getattr(node, "name", ""),
        "control_type": getattr(node, "control_type", ""),
        "window_name": getattr(node, "window_name", ""),
        "center": {"x": center.x, "y": center.y} if center is not None else None,
        "bounding_box": _bbox_to_dict(getattr(node, "bounding_box", None)),
        "metadata": _json_safe(getattr(node, "metadata", {})),
    }


def _display_to_dict(display: Any) -> dict[str, Any]:
    """Serialize either a UIAutomation DisplayInfo or a desktop.views.Display."""
    rect = getattr(display, "rect", None)
    if rect is not None:
        bounds = _rect_to_dict(rect)
        work_area = _rect_to_dict(getattr(display, "work_rect", None))
        resolution = f"{rect.width()}x{rect.height()}"
    else:
        box = getattr(display, "bounding_box", None)
        bounds = _bbox_to_dict(box)
        work_area = None
        resolution = f"{box.width}x{box.height}" if box is not None else None

    return {
        "index": getattr(display, "index", None),
        "device": getattr(display, "device_name", None),
        "primary": bool(getattr(display, "primary", False)),
        "bounds": bounds,
        "work_area": work_area,
        "resolution": resolution,
        "orientation": getattr(display, "orientation", None),
        "effective_dpi": getattr(display, "effective_dpi", None),
        "scale": getattr(display, "scale", None),
    }


def _format_displays(displays: list[Any]) -> str:
    lines: list[str] = []
    for display in displays:
        info = _display_to_dict(display)
        bounds = info["bounds"] or {}
        primary = " primary" if info["primary"] else ""
        lines.append(
            f"[{info['index']}] {info['device']}{primary} {info['resolution']} "
            f"bounds=({bounds.get('left')},{bounds.get('top')},"
            f"{bounds.get('right')},{bounds.get('bottom')})"
        )
        extras = []
        if info["effective_dpi"] is not None:
            extras.append(f"dpi={info['effective_dpi']}")
        if info["scale"] is not None:
            extras.append(f"scale={info['scale']}")
        if info["orientation"] is not None:
            extras.append(f"orientation={info['orientation']}")
        if extras:
            lines.append("    " + " ".join(extras))
    return "\n".join(lines) if lines else "No displays detected."


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------


def _capture_snapshot(desktop: Any, **kwargs: Any) -> dict[str, Any]:
    """Run the shared Snapshot capture path (the same one the MCP tool uses)."""
    from windows_mcp.tools._snapshot_helpers import capture_desktop_state

    return capture_desktop_state(desktop, **kwargs)


def _render_snapshot_text(
    capture_result: dict[str, Any],
    *,
    include_ui_details: bool,
    saved_path: str | None,
) -> str:
    from windows_mcp.tools._snapshot_helpers import build_snapshot_response

    response = build_snapshot_response(
        capture_result,
        include_ui_details=include_ui_details,
        saved_path=saved_path,
        ui_detail_note=(
            None if include_ui_details else "UI Tree: Skipped because --no-ui-tree was used."
        ),
    )
    return response[0] if response else ""


def _save_screenshot(screenshot_bytes: bytes, save_path: str) -> str:
    from windows_mcp.desktop.screenshot_file import save_screenshot

    return save_screenshot(screenshot_bytes, save_path)


def _build_snapshot_payload(
    capture_result: dict[str, Any], *, saved_path: str | None
) -> dict[str, Any]:
    state = capture_result["desktop_state"]
    tree_state = state.tree_state

    payload: dict[str, Any] = {
        "cursor_position": list(state.cursor_position) if state.cursor_position else None,
        "active_desktop": _json_safe(state.active_desktop),
        "all_desktops": _json_safe(state.all_desktops),
        "active_window": _window_to_dict(state.active_window),
        "windows": [_window_to_dict(window) for window in state.windows],
        "displays": [_display_to_dict(display) for display in (state.available_displays or [])],
        "screenshot_path": saved_path,
        "screenshot": {
            "captured": state.screenshot_original_size is not None,
            "saved_to": saved_path,
            "original_size": (
                {
                    "width": state.screenshot_original_size.width,
                    "height": state.screenshot_original_size.height,
                }
                if state.screenshot_original_size is not None
                else None
            ),
            "scale": state.screenshot_scale,
            "region": _bbox_to_dict(state.screenshot_region),
            "displays": list(state.screenshot_displays or []),
            "backend": state.screenshot_backend,
        },
        "ui_tree": None,
    }

    if capture_result.get("use_ui_tree") and tree_state is not None:
        interactive = [
            _node_to_dict(node, label) for label, node in enumerate(tree_state.interactive_nodes)
        ]
        offset = len(interactive)
        scrollable = [
            _node_to_dict(node, offset + label)
            for label, node in enumerate(tree_state.scrollable_nodes)
        ]
        payload["ui_tree"] = {
            "interactive": interactive,
            "scrollable": scrollable,
            "truncated": bool(tree_state.truncated),
            "element_limit": tree_state.element_limit,
            "failed_handles": list(tree_state.failed_handles),
            "failed_windows": _json_safe(tree_state.failed_windows),
        }

    return payload


# ---------------------------------------------------------------------------
# Clipboard helpers
# ---------------------------------------------------------------------------


def _open_clipboard(module: Any, *, attempts: int = 5, base_delay: float = 0.05) -> None:
    """Open the clipboard, retrying while another process holds it."""
    error_type = getattr(module, "error", OSError)
    for attempt in range(attempts):
        try:
            module.OpenClipboard()
            return
        except error_type as exc:
            if attempt == attempts - 1:
                code = getattr(exc, "winerror", None) or (exc.args[0] if exc.args else None)
                raise click.ClickException(
                    f"Clipboard is unavailable (error {code}): another application is "
                    "holding it open. Retry later."
                ) from exc
            time.sleep(base_delay * (2**attempt))


def _clipboard_get_text() -> str | None:
    import win32clipboard

    _open_clipboard(win32clipboard)
    try:
        if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
            return win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
        return None
    finally:
        win32clipboard.CloseClipboard()


def _clipboard_set_text(text: str) -> None:
    import win32clipboard

    _open_clipboard(win32clipboard)
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------


@click.group(no_args_is_help=True)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    help="Emit machine-readable JSON instead of text.",
)
@click.pass_context
def main(ctx: click.Context, json_output: bool) -> None:
    """Windows desktop and UI automation from the command line.

    These commands talk to the live desktop directly; they do not start an MCP
    server. Any command that reads element labels expects a prior `snapshot`.
    """
    # The CLI never creates a PostHog client; this also keeps lazily imported
    # modules from starting telemetry or waiting on a network flush at exit.
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
    ctx.ensure_object(dict)
    ctx.obj["json"] = json_output


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@main.command("snapshot")
@click.option("--dom", is_flag=True, help="Extract browser DOM content instead of browser UI.")
@click.option("--vision", is_flag=True, help="Include a screenshot in the capture.")
@click.option(
    "--no-ui-tree",
    is_flag=True,
    help="Skip UI tree extraction (faster, but no element labels).",
)
@click.option(
    "--no-annotation",
    is_flag=True,
    help="Capture a clean screenshot without element bounding boxes.",
)
@click.option(
    "--display",
    "display",
    multiple=True,
    type=int,
    help="Zero-based display index to capture (repeatable).",
)
@click.option(
    "--region",
    nargs=4,
    type=int,
    metavar="LEFT TOP RIGHT BOTTOM",
    help="Capture only this virtual-desktop rectangle.",
)
@click.option(
    "--save-image",
    type=click.Path(dir_okay=True, file_okay=True),
    metavar="PATH",
    help="Write the captured screenshot as a PNG (implies --vision).",
)
@json_option
@click.pass_context
@handle_errors
def snapshot_cmd(
    ctx: click.Context,
    dom: bool,
    vision: bool,
    no_ui_tree: bool,
    no_annotation: bool,
    display: tuple[int, ...],
    region: tuple[int, int, int, int] | None,
    save_image: str | None,
    json_output: bool,
) -> None:
    """Capture the desktop, windows, and interactive UI elements."""
    if dom and no_ui_tree:
        raise click.ClickException(
            "--dom requires the UI tree; do not combine it with --no-ui-tree."
        )

    use_ui_tree = not no_ui_tree
    use_vision = vision or bool(save_image)
    result = _capture_snapshot(
        get_desktop(),
        use_vision=use_vision,
        use_dom=dom,
        use_annotation=not no_annotation,
        use_ui_tree=use_ui_tree,
        width_reference_line=None,
        height_reference_line=None,
        display=list(display) or None,
        region=list(region) if region is not None else None,
        tool_name="wincli snapshot",
    )

    # Persist labels so a later `wincli click --label` process can resolve them.
    # Without the UI tree no labels were captured, so keep the previous cache.
    if use_ui_tree:
        _persist_snapshot_labels(result.get("desktop_state"))

    saved_path = None
    if use_vision:
        screenshot_bytes = result.get("screenshot_bytes")
        if screenshot_bytes:
            if save_image:
                # Resolve relative paths before handing them to save_screenshot,
                # which only accepts absolute paths.
                save_target = str(Path(save_image).expanduser().resolve())
            else:
                default_path = _default_snapshot_image_path()
                default_path.parent.mkdir(parents=True, exist_ok=True)
                save_target = str(default_path)
            saved_path = _save_screenshot(screenshot_bytes, save_target)
        elif save_image:
            raise click.ClickException("No screenshot was captured, so nothing could be saved.")

    if _use_json(ctx, json_output):
        _echo_json(_build_snapshot_payload(result, saved_path=saved_path))
        return

    _echo(
        _render_snapshot_text(
            result,
            include_ui_details=use_ui_tree,
            saved_path=saved_path,
        )
    )


# ---------------------------------------------------------------------------
# Pointer and keyboard input
# ---------------------------------------------------------------------------


@main.command("click")
@click.argument("x", type=int, required=False)
@click.argument("y", type=int, required=False)
@click.option("--label", type=int, help="Element label from the last snapshot.")
@click.option(
    "--button",
    type=click.Choice(["left", "right", "middle"], case_sensitive=False),
    default="left",
    show_default=True,
    help="Mouse button to click.",
)
@click.option(
    "--clicks",
    type=click.IntRange(min=0),
    default=1,
    show_default=True,
    help="Number of clicks: 0 hovers only.",
)
@json_option
@click.pass_context
@handle_errors
def click_cmd(
    ctx: click.Context,
    x: int | None,
    y: int | None,
    label: int | None,
    button: str,
    clicks: int,
    json_output: bool,
) -> None:
    """Click at X Y, or at an element --label from the last snapshot."""
    desktop = get_desktop()
    if label is not None and (x is not None or y is not None):
        raise click.ClickException("Provide either --label or X Y, not both.")
    if label is not None:
        loc = _resolve_label(desktop, label)
    elif x is not None and y is not None:
        loc = [x, y]
    else:
        raise click.ClickException("Provide both X and Y, or --label.")

    warning = desktop.click(loc=loc, button=button, clicks=clicks)
    x, y = loc[0], loc[1]
    names = {0: "Hover", 1: "Single", 2: "Double", 3: "Triple"}
    answer = f"{names.get(clicks, f'{clicks}x')} {button} clicked at ({x},{y})."
    if warning:
        answer = f"{answer} {warning}"

    if _use_json(ctx, json_output):
        _echo_json(
            {
                "x": x,
                "y": y,
                "button": button,
                "clicks": clicks,
                "warning": warning or None,
            }
        )
        return
    _echo(answer)


@main.command("move")
@click.argument("x", type=int)
@click.argument("y", type=int)
@click.option("--drag", is_flag=True, help="Drag from the current pointer position.")
@click.option(
    "--from-loc",
    nargs=2,
    type=int,
    metavar="X Y",
    help="Explicit drag start (requires --drag).",
)
@click.option(
    "--duration",
    type=float,
    help="Drag duration in seconds, 0-10 (requires --drag).",
)
@json_option
@click.pass_context
@handle_errors
def move_cmd(
    ctx: click.Context,
    x: int,
    y: int,
    drag: bool,
    from_loc: tuple[int, int] | None,
    duration: float | None,
    json_output: bool,
) -> None:
    """Move the pointer to X Y, optionally dragging there."""
    if not drag and (from_loc is not None or duration is not None):
        raise click.ClickException("--from-loc and --duration require --drag.")

    desktop = get_desktop()
    if drag:
        result = desktop.drag(
            [x, y],
            from_loc=list(from_loc) if from_loc is not None else None,
            duration=duration,
        )
        start_x, start_y = result["start"]
        effective = result["duration"]
        if effective is None:
            message = f"Dragged from ({start_x},{start_y}) to ({x},{y})."
        else:
            message = (
                f"Dragged from ({start_x},{start_y}) to ({x},{y}) over {effective:.3f} seconds."
            )
    else:
        desktop.move([x, y])
        result = None
        message = f"Moved the mouse pointer to ({x},{y})."

    if _use_json(ctx, json_output):
        _echo_json(
            {
                "x": x,
                "y": y,
                "drag": drag,
                "from_loc": list(from_loc) if from_loc is not None else None,
                "duration": duration,
                "result": _json_safe(result),
            }
        )
        return
    _echo(message)


@main.command("type")
@click.argument("x", type=int)
@click.argument("y", type=int)
@click.argument("text")
@click.option("--clear", is_flag=True, help="Clear the field before typing.")
@click.option("--press-enter", is_flag=True, help="Press Enter after typing.")
@click.option(
    "--caret-position",
    type=click.Choice(["start", "idle", "end"]),
    default="idle",
    show_default=True,
    help="Where in the field to type.",
)
@json_option
@click.pass_context
@handle_errors
def type_cmd(
    ctx: click.Context,
    x: int,
    y: int,
    text: str,
    clear: bool,
    press_enter: bool,
    caret_position: str,
    json_output: bool,
) -> None:
    """Type TEXT at X Y."""
    note = get_desktop().type(
        loc=(x, y),
        text=text,
        caret_position=caret_position,
        clear=clear,
        press_enter=press_enter,
    )
    message = f"Typed {text} at ({x},{y})."
    if note:
        message = f"{message} {note}"

    if _use_json(ctx, json_output):
        _echo_json(
            {
                "x": x,
                "y": y,
                "text": text,
                "clear": clear,
                "press_enter": press_enter,
                "caret_position": caret_position,
                "note": note or None,
            }
        )
        return
    _echo(message)


@main.command("shortcut")
@click.argument("keys")
@json_option
@click.pass_context
@handle_errors
def shortcut_cmd(ctx: click.Context, keys: str, json_output: bool) -> None:
    """Press a key combination such as ctrl+w or alt+tab."""
    get_desktop().shortcut(keys)
    if _use_json(ctx, json_output):
        _echo_json({"keys": keys})
        return
    _echo(f"Pressed {keys}.")


@main.command("scroll")
@click.option("--x", type=int, help="Pointer x position (with --y).")
@click.option("--y", type=int, help="Pointer y position (with --x).")
@click.option(
    "--type",
    "scroll_type",
    type=click.Choice(["vertical", "horizontal"]),
    default="vertical",
    show_default=True,
    help="Scroll axis.",
)
@click.option(
    "--direction",
    type=click.Choice(["up", "down", "left", "right"]),
    default="down",
    show_default=True,
    help="Scroll direction (must match --type).",
)
@click.option(
    "--amount",
    type=click.IntRange(min=1),
    default=3,
    show_default=True,
    help="Number of wheel steps.",
)
@json_option
@click.pass_context
@handle_errors
def scroll_cmd(
    ctx: click.Context,
    x: int | None,
    y: int | None,
    scroll_type: str,
    direction: str,
    amount: int,
    json_output: bool,
) -> None:
    """Scroll at --x --y, or at the current pointer position."""
    if (x is None) != (y is None):
        raise click.ClickException("Provide both --x and --y, or neither.")
    allowed = {"vertical": ("up", "down"), "horizontal": ("left", "right")}
    if direction not in allowed[scroll_type]:
        first, second = allowed[scroll_type]
        raise click.ClickException(
            f'--direction must be "{first}" or "{second}" for --type {scroll_type}.'
        )

    loc = [x, y] if x is not None and y is not None else None
    get_desktop().scroll(loc, scroll_type, direction, amount)
    where = f"({x},{y})" if loc else "the current mouse position"

    if _use_json(ctx, json_output):
        _echo_json(
            {
                "x": x,
                "y": y,
                "type": scroll_type,
                "direction": direction,
                "amount": amount,
            }
        )
        return
    _echo(f"Scrolled {scroll_type} {direction} by {amount} wheel times at {where}.")


@main.command("wait")
@click.argument("seconds", type=click.FloatRange(min=0))
@json_option
@click.pass_context
def wait_cmd(ctx: click.Context, seconds: float, json_output: bool) -> None:
    """Pause for SECONDS."""
    time.sleep(seconds)
    if _use_json(ctx, json_output):
        _echo_json({"seconds": seconds})
        return
    _echo(f"Waited for {seconds:g} seconds.")


# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------


@main.group("app")
def app_group() -> None:
    """Launch, switch, or resize application windows."""


def _emit_app_result(
    ctx: click.Context,
    *,
    mode: str,
    name: str | None,
    result: str,
    status: int,
    json_output: bool,
    loc: tuple[int, int] | None = None,
    size: tuple[int, int] | None = None,
) -> None:
    """Report an app action and fail with a nonzero exit when ``status != 0``."""
    if _use_json(ctx, json_output):
        payload: dict[str, Any] = {
            "mode": mode,
            "name": name,
            "ok": status == 0,
            "result": result,
        }
        if mode == "resize":
            payload["loc"] = list(loc) if loc is not None else None
            payload["size"] = list(size) if size is not None else None
        if status != 0:
            payload["error"] = result
            _echo_json(payload)
            # SystemExit is a BaseException, so handle_errors passes it through.
            sys.exit(1)
        _echo_json(payload)
        return

    if status != 0:
        raise click.ClickException(result)
    _echo(result)


@app_group.command("launch")
@click.argument("name")
@json_option
@click.pass_context
@handle_errors
def app_launch_cmd(ctx: click.Context, name: str, json_output: bool) -> None:
    """Open an application by its Start menu name."""
    result, status = get_desktop().app_with_status("launch", name)
    _emit_app_result(
        ctx, mode="launch", name=name, result=result, status=status, json_output=json_output
    )


@app_group.command("switch")
@click.argument("name")
@json_option
@click.pass_context
@handle_errors
def app_switch_cmd(ctx: click.Context, name: str, json_output: bool) -> None:
    """Bring a window into focus."""
    result, status = get_desktop().app_with_status("switch", name)
    _emit_app_result(
        ctx, mode="switch", name=name, result=result, status=status, json_output=json_output
    )


@app_group.command("resize")
@click.argument("name", required=False)
@click.option("--loc", nargs=2, type=int, metavar="X Y", help="New window top-left position.")
@click.option("--size", nargs=2, type=int, metavar="WIDTH HEIGHT", help="New window size.")
@json_option
@click.pass_context
@handle_errors
def app_resize_cmd(
    ctx: click.Context,
    name: str | None,
    loc: tuple[int, int] | None,
    size: tuple[int, int] | None,
    json_output: bool,
) -> None:
    """Resize NAME, or the active window when NAME is omitted."""
    result, status = get_desktop().app_with_status(
        "resize",
        name,
        list(loc) if loc is not None else None,
        list(size) if size is not None else None,
    )
    _emit_app_result(
        ctx,
        mode="resize",
        name=name,
        result=result,
        status=status,
        json_output=json_output,
        loc=loc,
        size=size,
    )


# ---------------------------------------------------------------------------
# Clipboard
# ---------------------------------------------------------------------------


@main.group("clipboard")
def clipboard_group() -> None:
    """Read or replace the Windows clipboard text."""


@clipboard_group.command("get")
@json_option
@click.pass_context
@handle_errors
def clipboard_get_cmd(ctx: click.Context, json_output: bool) -> None:
    """Print the current clipboard text."""
    text = _clipboard_get_text()
    if _use_json(ctx, json_output):
        _echo_json({"text": text, "available": text is not None})
        return
    _echo(text if text is not None else "Clipboard is empty or contains non-text data.")


@clipboard_group.command("set")
@click.argument("text")
@json_option
@click.pass_context
@handle_errors
def clipboard_set_cmd(ctx: click.Context, text: str, json_output: bool) -> None:
    """Replace the clipboard text with TEXT."""
    _clipboard_set_text(text)
    if _use_json(ctx, json_output):
        _echo_json({"text": text, "set": True})
        return
    preview = f"{text[:100]}{'...' if len(text) > 100 else ''}"
    _echo(f"Clipboard set to: {preview}")


# ---------------------------------------------------------------------------
# Read-only helpers
# ---------------------------------------------------------------------------


@main.command("displays")
@json_option
@click.pass_context
@handle_errors
def displays_cmd(ctx: click.Context, json_output: bool) -> None:
    """List active displays, bounds, and DPI metadata."""
    displays = get_desktop().get_displays()
    if _use_json(ctx, json_output):
        _echo_json([_display_to_dict(display) for display in displays])
        return
    _echo(_format_displays(displays))


@main.command("scrape")
@click.argument("url")
@json_option
@click.pass_context
@handle_errors
def scrape_cmd(ctx: click.Context, url: str, json_output: bool) -> None:
    """Fetch a URL and print its readable content."""
    content = get_desktop().scrape(url)
    if _use_json(ctx, json_output):
        _echo_json({"url": url, "content": content})
        return
    _echo(content)


if __name__ == "__main__":  # pragma: no cover - console-script entry point
    main()
