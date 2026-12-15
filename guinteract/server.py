"""MCP server exposing desktop control tools to Claude Code."""

from __future__ import annotations

import functools
import logging
import os
import sys
import time
from typing import Literal

try:  # mcp >= 2
    from mcp.server.mcpserver import Image
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP, Image
    from mcp.server.fastmcp.exceptions import ToolError

from .controller import Controller

logging.basicConfig(level=os.environ.get("GUINTERACT_LOG", "INFO"), stream=sys.stderr,
                    format="guinteract %(levelname)s %(name)s: %(message)s")

mcp = FastMCP(
    "guinteract",
    instructions=(
        "Control the user's GNOME desktop: take screenshots, move/click the mouse, scroll, "
        "drag, type and press keys. All x/y coordinates are pixels in the screenshot image "
        "returned by `screenshot` (not physical screen pixels). Always take a screenshot "
        "first and after actions to verify the result. The user can press Ctrl+Esc on their "
        "physical keyboard at any time to terminate the interaction; if a tool reports the "
        "interaction was TERMINATED, stop immediately and do not retry."),
)
ctl = Controller()


def tool(fn):
    """Register a tool whose exception messages reach the model (the SDK hides them
    otherwise, and the model must see e.g. the Ctrl+Esc termination notice)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"{type(e).__name__}: {e}") from e
    return mcp.tool()(wrapper)

Button = Literal["left", "right", "middle", "back", "forward"]


def _after(msg: str, screenshot: bool, t0: float, settle: float = 0.35):
    if not screenshot:
        return msg
    time.sleep(settle)
    return [msg, Image(data=ctl.screenshot(since=t0 + 0.02), format="png")]


@tool
def screenshot() -> list:
    """Capture the whole screen. Coordinates used by every other tool refer to this image."""
    t0 = time.monotonic()
    png = ctl.screenshot()
    cx, cy = ctl.to_shot(*ctl.cursor)
    return [f"Screenshot {ctl.shot[0]}x{ctl.shot[1]} (cursor at {cx},{cy}; "
            f"{time.monotonic() - t0:.2f}s)", Image(data=png, format="png")]


@tool
def zoom(x: int, y: int, width: int, height: int) -> list:
    """Return a higher-resolution view of a region (given in screenshot coordinates) for
    reading small text. Coordinates for actions are still screenshot coordinates."""
    png, size = ctl.zoom(x, y, width, height)
    return [f"Region ({x},{y}) {width}x{height} of the screenshot, shown at {size[0]}x{size[1]}",
            Image(data=png, format="png")]


@tool
def click(x: int | None = None, y: int | None = None, button: Button = "left",
          count: int = 1, modifiers: list[str] | None = None,
          screenshot: bool = False) -> str | list:
    """Click at (x, y) in screenshot coordinates (omit both to click at the current cursor).
    count=2 for double click. modifiers e.g. ["ctrl"] or ["shift"]. Set screenshot=true to
    get a screenshot of the result."""
    if (x is None) != (y is None):
        raise ValueError("give both x and y, or neither")
    t0 = time.monotonic()
    ctl.click(x, y, button, max(1, min(count, 3)), modifiers)
    where = f"({x},{y})" if x is not None else "the cursor position"
    return _after(f"{button} click x{count} at {where}", screenshot, t0)


@tool
def move_mouse(x: int, y: int, screenshot: bool = False) -> str | list:
    """Move the pointer to (x, y) in screenshot coordinates (e.g. to hover)."""
    t0 = time.monotonic()
    ctl.move(x, y)
    return _after(f"moved to ({x},{y})", screenshot, t0)


@tool
def drag(start_x: int, start_y: int, end_x: int, end_y: int, button: Button = "left",
         screenshot: bool = False) -> str | list:
    """Press at the start point, move smoothly to the end point, release."""
    t0 = time.monotonic()
    ctl.drag(start_x, start_y, end_x, end_y, button)
    return _after(f"dragged ({start_x},{start_y}) -> ({end_x},{end_y})", screenshot, t0)


@tool
def scroll(direction: Literal["up", "down", "left", "right"], amount: int = 3,
           x: int | None = None, y: int | None = None, screenshot: bool = False) -> str | list:
    """Scroll by `amount` wheel notches, optionally after moving the pointer to (x, y)."""
    if (x is None) != (y is None):
        raise ValueError("give both x and y, or neither")
    t0 = time.monotonic()
    ctl.scroll(x, y, direction, max(1, min(amount, 50)))
    return _after(f"scrolled {direction} {amount}", screenshot, t0)


@tool
def type_text(text: str, screenshot: bool = False) -> str | list:
    """Type ASCII text into the focused window, key by key ('\\n' presses Enter).
    For non-ASCII text (accents, emoji, CJK...) use paste_text instead."""
    t0 = time.monotonic()
    ctl.type_text(text)
    return _after(f"typed {len(text)} characters", screenshot, t0)


@tool
def paste_text(text: str, paste_combo: str = "ctrl+v", screenshot: bool = False) -> str | list:
    """Put text on the clipboard and paste it (fast; good for long or non-ASCII text).
    Use paste_combo="ctrl+shift+v" in terminals. Overwrites the user's clipboard."""
    t0 = time.monotonic()
    ctl.paste_text(text, paste_combo)
    return _after(f"pasted {len(text)} characters with {paste_combo}", screenshot, t0)


@tool
def key(combo: str, repeat: int = 1, screenshot: bool = False) -> str | list:
    """Press a key or chord, e.g. "Return", "Escape", "ctrl+c", "ctrl+shift+t", "alt+Tab",
    "super", "F5", "Down". Names follow X keysyms (case-insensitive) plus common aliases."""
    t0 = time.monotonic()
    ctl.key(combo, max(1, min(repeat, 100)))
    return _after(f"pressed {combo}" + (f" x{repeat}" if repeat > 1 else ""), screenshot, t0)


@tool
def wait(seconds: float = 1.0, screenshot: bool = True) -> str | list:
    """Wait for the UI to settle (max 30 s), then optionally screenshot."""
    ctl.check()
    end = time.monotonic() + max(0.0, min(seconds, 30.0))
    while time.monotonic() < end:
        ctl.check()
        time.sleep(0.1)
    if not screenshot:
        return f"waited {seconds}s"
    return [f"waited {seconds}s", Image(data=ctl.screenshot(), format="png")]


@tool
def status() -> str:
    """Report whether desktop control is active, stopped, and if the Ctrl+Esc kill switch works."""
    return ctl.status()


def main():
    mcp.run()


if __name__ == "__main__":
    main()
