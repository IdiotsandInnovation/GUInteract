"""Desktop controller: session lifecycle, coordinate mapping, kill switch, idle timeout."""

from __future__ import annotations

import io
import logging
import math
import os
import shutil
import subprocess
import threading
import time

from PIL import Image

from . import keys
from .capture import FrameGrabber
from .killswitch import EscKillSwitch
from . import mutter
from .portal import PortalError, RemoteDesktopSession

log = logging.getLogger(__name__)

BUTTONS = {"left": 0x110, "right": 0x111, "middle": 0x112, "back": 0x113, "forward": 0x114}

MAX_LONG_EDGE = int(os.environ.get("GUINTERACT_MAX_LONG_EDGE", 1568))
MAX_PIXELS = int(os.environ.get("GUINTERACT_MAX_PIXELS", 1_150_000))
IDLE_TIMEOUT = float(os.environ.get("GUINTERACT_IDLE_TIMEOUT", 120))
ALLOW_NO_KILLSWITCH = os.environ.get("GUINTERACT_ALLOW_NO_KILLSWITCH") == "1"
# "mutter" (GNOME's own API), "portal" (xdg-desktop-portal), or "auto" (mutter if present).
BACKEND = os.environ.get("GUINTERACT_BACKEND", "auto")
# Seconds the pointer takes to glide across the full screen diagonal (shorter moves are
# proportionally quicker, with a floor). 0 = teleport instantly.
GLIDE_SECONDS = float(os.environ.get("GUINTERACT_GLIDE", 0.6))
GLIDE_MIN_SECONDS = 0.12
GLIDE_STEP = 1 / 120  # pointer update interval


class Stopped(RuntimeError):
    pass


def _notify_user(summary: str, body: str = "") -> None:
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "GUInteract", "-u", "critical", summary, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Controller:
    def __init__(self):
        self.lock = threading.RLock()
        self.stopped_reason: str | None = None
        self.session: RemoteDesktopSession | None = None
        self.grabber: FrameGrabber | None = None
        self.logical = (0, 0)       # stream pixel size = pointer coordinate space
        self.shot = (0, 0)          # size of the screenshots we hand to the model
        self.cursor = (0.0, 0.0)    # last pointer position, logical coords
        self.held_keys: list[int] = []
        self.held_buttons: set[int] = set()
        self.last_activity = time.monotonic()
        self.killswitch = EscKillSwitch(self._on_escape)
        threading.Thread(target=self._idle_watch, name="idle-watch", daemon=True).start()

    # ------------------------------------------------------------ stop / kill
    def _on_escape(self):
        self.stop("the user pressed Ctrl+Esc")

    def _on_portal_closed(self):
        self.stop("the user ended screen sharing / remote control from the desktop")

    def stop(self, reason: str) -> None:
        """Terminate the interaction. Safe to call from any thread. Permanent until restart."""
        if self.stopped_reason is None:
            self.stopped_reason = reason
            log.warning("STOPPED: %s", reason)
            _notify_user("Claude's desktop control stopped",
                         f"Stopped because {reason}. Reconnect the MCP server to re-enable.")
        self.killswitch.armed.clear()
        self._teardown(release=True)

    def _teardown(self, release: bool) -> None:
        session, grabber = self.session, self.grabber
        self.session = self.grabber = None
        if session and release and session.active:
            for sym in reversed(self.held_keys):
                try:
                    session.keysym(sym, False)
                except Exception:
                    pass
            for btn in list(self.held_buttons):
                try:
                    session.pointer_button(btn, False)
                except Exception:
                    pass
        self.held_keys.clear()
        self.held_buttons.clear()
        if grabber:
            grabber.stop()
        if session:
            session.close()

    def check(self) -> None:
        if self.stopped_reason:
            raise Stopped(
                f"GUI interaction was TERMINATED because {self.stopped_reason}. "
                "Do not attempt further desktop actions; stop and ask the user how to "
                "proceed. (The user can re-enable it by reconnecting the 'guinteract' MCP "
                "server, e.g. via /mcp.)")

    def _idle_watch(self):
        while True:
            time.sleep(5)
            with self.lock:
                if (self.session and not self.held_keys and not self.held_buttons
                        and time.monotonic() - self.last_activity > IDLE_TIMEOUT):
                    log.info("idle for %ss, releasing the portal session", IDLE_TIMEOUT)
                    self.killswitch.armed.clear()
                    self._teardown(release=False)

    # ------------------------------------------------------------ session
    def ensure_session(self) -> RemoteDesktopSession:
        self.check()
        if not self.killswitch.available and not ALLOW_NO_KILLSWITCH:
            raise RuntimeError(
                "Refusing to control the desktop: the Ctrl+Esc kill switch is unavailable ("
                + self.killswitch.describe() + "). Ask the user to run "
                "`sudo usermod -aG input $USER` and log out and back in.")
        if self.session is None or not self.session.active:
            self._teardown(release=False)
            use_mutter = BACKEND == "mutter" or (BACKEND == "auto" and mutter.available())
            cls = mutter.MutterSession if use_mutter else RemoteDesktopSession
            session = cls(on_closed=self._on_portal_closed)
            session.start()  # may show a one-time permission dialog
            self.check()
            self.session = session
            self.grabber = FrameGrabber(session.open_pipewire_fd(), session.node_id)
            # Absolute pointer positions are interpreted in the stream's pixel space
            # (which differs from the logical size under fractional scaling).
            lw, lh = self.grabber.grab().size
            self.logical = (lw, lh)
            scale = min(1.0, MAX_LONG_EDGE / max(lw, lh), math.sqrt(MAX_PIXELS / (lw * lh)))
            self.shot = (round(lw * scale), round(lh * scale))
            self.cursor = (lw / 2, lh / 2)
        self.killswitch.armed.set()
        self.last_activity = time.monotonic()
        return self.session

    def _s(self) -> RemoteDesktopSession:
        """Session for an in-progress action; converts a kill mid-action into Stopped."""
        self.check()
        s = self.session
        if s is None or not s.active:
            self.check()
            raise PortalError("remote desktop session ended unexpectedly")
        self.last_activity = time.monotonic()
        return s

    def _guard(self, fn):
        try:
            return fn()
        except Stopped:
            raise
        except Exception:
            self.check()  # if Ctrl+Esc caused the failure, report that instead
            raise

    # ------------------------------------------------------------ coordinates
    def to_logical(self, x: float, y: float) -> tuple[float, float]:
        sw, sh = self.shot
        lw, lh = self.logical
        if not (0 <= x <= sw and 0 <= y <= sh):
            raise ValueError(f"({x}, {y}) is outside the screenshot area {sw}x{sh}")
        return (min(x * lw / sw, lw - 1), min(y * lh / sh, lh - 1))

    def to_shot(self, lx: float, ly: float) -> tuple[int, int]:
        return (round(lx * self.shot[0] / self.logical[0]),
                round(ly * self.shot[1] / self.logical[1]))

    # ------------------------------------------------------------ screen
    def _frame(self, since: float = 0.0) -> Image.Image:
        return self.grabber.grab(newer_than=since, timeout=0.6 if since else 5.0)

    def screenshot(self, since: float = 0.0) -> bytes:
        with self.lock:
            self.ensure_session()
            frame = self._guard(lambda: self._frame(since))
            img = frame.resize(self.shot, Image.LANCZOS) if frame.size != self.shot else frame
            return _png(img)

    def zoom(self, x: int, y: int, w: int, h: int) -> tuple[bytes, tuple[int, int]]:
        with self.lock:
            self.ensure_session()
            frame = self._guard(self._frame)
            fx, fy = frame.width / self.shot[0], frame.height / self.shot[1]
            box = (max(0, round(x * fx)), max(0, round(y * fy)),
                   min(frame.width, round((x + w) * fx)), min(frame.height, round((y + h) * fy)))
            if box[2] <= box[0] or box[3] <= box[1]:
                raise ValueError("zoom region is empty / off-screen")
            crop = frame.crop(box)
            scale = min(1.0, MAX_LONG_EDGE / max(crop.size),
                        math.sqrt(MAX_PIXELS / (crop.width * crop.height)))
            if scale < 1.0:
                crop = crop.resize((round(crop.width * scale), round(crop.height * scale)),
                                   Image.LANCZOS)
            return _png(crop), crop.size

    # ------------------------------------------------------------ pointer
    def move(self, x: float, y: float) -> None:
        with self.lock:
            self.ensure_session()
            lx, ly = self.to_logical(x, y)
            self._guard(lambda: self._glide(lx, ly))

    def _glide(self, lx: float, ly: float, min_seconds: float = GLIDE_MIN_SECONDS,
               force: bool = False) -> None:
        """Move the pointer visibly from its last position to (lx, ly) with ease-in-out,
        so the user can follow where it is about to click. Checks the kill switch on
        every step."""
        sx, sy = self.cursor
        dist = math.hypot(lx - sx, ly - sy)
        diag = math.hypot(*self.logical) or 1.0
        if dist < 2 or (GLIDE_SECONDS <= 0 and not force):
            duration = 0.0
        else:
            duration = max(min_seconds, max(GLIDE_SECONDS, 0) * math.sqrt(dist / diag))
        steps = max(1, int(duration / GLIDE_STEP))
        start = time.monotonic()
        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * t * (t * (t * 6 - 15) + 10)  # smootherstep easing
            self._s().pointer_abs(sx + (lx - sx) * e, sy + (ly - sy) * e)
            self.cursor = (sx + (lx - sx) * e, sy + (ly - sy) * e)
            if i < steps:  # pace against the clock so slow D-Bus calls don't stretch it
                delay = start + duration * (i / steps) - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
        self.cursor = (lx, ly)

    def click(self, x, y, button="left", count=1, modifiers: list[str] | None = None):
        btn = BUTTONS[button]
        mods = [keys.key_to_keysym(m) for m in (modifiers or [])]
        with self.lock:
            self.ensure_session()
            lx, ly = self.to_logical(x, y) if x is not None else self.cursor

            def do():
                self._glide(lx, ly)
                time.sleep(0.05)
                self._press_keys(mods)
                try:
                    for _ in range(count):
                        self._s().pointer_button(btn, True)
                        self.held_buttons.add(btn)
                        time.sleep(0.02)
                        self._s().pointer_button(btn, False)
                        self.held_buttons.discard(btn)
                        time.sleep(0.06)
                finally:
                    self._release_keys()
            self._guard(do)

    def drag(self, x1, y1, x2, y2, button="left"):
        btn = BUTTONS[button]
        with self.lock:
            self.ensure_session()
            a, b = self.to_logical(x1, y1), self.to_logical(x2, y2)

            def do():
                self._glide(*a)
                time.sleep(0.05)
                self._s().pointer_button(btn, True)
                self.held_buttons.add(btn)
                try:
                    time.sleep(0.08)
                    # Never instantaneous: apps need intermediate motion to register a drag.
                    self._glide(*b, min_seconds=0.3, force=True)
                    time.sleep(0.08)
                finally:
                    if self.session and self.session.active:
                        self.session.pointer_button(btn, False)
                    self.held_buttons.discard(btn)
            self._guard(do)

    def scroll(self, x, y, direction: str, amount: int):
        axis, sign = {"up": (0, -1), "down": (0, 1), "left": (1, -1), "right": (1, 1)}[direction]
        with self.lock:
            self.ensure_session()
            if x is not None:
                lx, ly = self.to_logical(x, y)
                self._guard(lambda: self._glide(lx, ly))
                time.sleep(0.03)
            for _ in range(amount):
                self._guard(lambda: self._s().scroll_discrete(axis, sign))
                time.sleep(0.03)

    # ------------------------------------------------------------ keyboard
    def _press_keys(self, syms: list[int]):
        for sym in syms:
            self._s().keysym(sym, True)
            self.held_keys.append(sym)
            time.sleep(0.015)

    def _release_keys(self):
        while self.held_keys:
            sym = self.held_keys.pop()
            if self.session and self.session.active:
                self.session.keysym(sym, False)
            time.sleep(0.015)

    def key(self, combo: str, repeat: int = 1):
        syms = keys.parse_combo(combo)
        with self.lock:
            self.ensure_session()

            def do():
                for _ in range(repeat):
                    try:
                        self._press_keys(syms)
                        time.sleep(0.03)
                    finally:
                        self._release_keys()
                    time.sleep(0.04)
            self._guard(do)

    def type_text(self, text: str, delay: float = 0.012):
        bad = sorted({c for c in text if not (" " <= c <= "~" or c in "\n\t")})
        if bad:
            # The compositor silently drops keysyms that are not on the active layout.
            raise ValueError(f"type_text only supports ASCII; use paste_text for {bad!r}")
        syms = [keys.char_to_keysym(c) for c in text]
        with self.lock:
            self.ensure_session()

            def do():
                for sym in syms:
                    self._s().keysym(sym, True)
                    self._s().keysym(sym, False)
                    time.sleep(delay)
            self._guard(do)

    def paste_text(self, text: str, paste_combo: str = "ctrl+v"):
        if not shutil.which("wl-copy"):
            raise RuntimeError("wl-copy (wl-clipboard) is not installed")
        with self.lock:
            self.ensure_session()
            # wl-copy forks a daemon that serves the clipboard; keep it off our stdio
            # (stdout is the MCP channel).
            subprocess.run(["wl-copy", "--", text], check=True, timeout=5,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, start_new_session=True)
            time.sleep(0.1)
        self.key(paste_combo)

    # ------------------------------------------------------------ status
    def status(self) -> str:
        lines = [
            f"stopped: {self.stopped_reason or 'no'}",
            f"portal session active: {bool(self.session and self.session.active)}",
            f"Ctrl+Esc kill switch: {'available' if self.killswitch.available else 'UNAVAILABLE'}"
            f" ({self.killswitch.describe()}); armed: {self.killswitch.armed.is_set()}",
        ]
        if self.shot != (0, 0):
            cx, cy = self.to_shot(*self.cursor)
            lines.append(f"screenshot size: {self.shot[0]}x{self.shot[1]} "
                         f"(screen stream {self.logical[0]}x{self.logical[1]} px)")
            lines.append(f"cursor (screenshot coords): {cx},{cy}")
        return "\n".join(lines)


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False, compress_level=6)
    return buf.getvalue()
