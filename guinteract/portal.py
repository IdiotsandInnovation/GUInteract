"""XDG desktop portal RemoteDesktop + ScreenCast session (works on GNOME Wayland).

Input injection goes through org.freedesktop.portal.RemoteDesktop; the screen is
read from the PipeWire stream of the combined ScreenCast session. A restore token
is persisted so the "Allow remote interaction?" dialog only appears the first time.
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

log = logging.getLogger(__name__)

BUS_NAME = "org.freedesktop.portal.Desktop"
OBJ_PATH = "/org/freedesktop/portal/desktop"
RD_IFACE = "org.freedesktop.portal.RemoteDesktop"
SC_IFACE = "org.freedesktop.portal.ScreenCast"

DEVICE_KEYBOARD = 1
DEVICE_POINTER = 2
SOURCE_MONITOR = 1
CURSOR_EMBEDDED = 2
PERSIST_UNTIL_REVOKED = 2

STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "guinteract"
TOKEN_FILE = STATE_DIR / "restore_token"

_loop_started = False
_loop_lock = threading.Lock()


def ensure_glib_loop() -> None:
    """Run the default GLib main context in a daemon thread (needed for D-Bus signals)."""
    global _loop_started
    with _loop_lock:
        if not _loop_started:
            loop = GLib.MainLoop()
            threading.Thread(target=loop.run, name="glib-loop", daemon=True).start()
            _loop_started = True


class PortalError(RuntimeError):
    pass


class RemoteDesktopSession:
    def __init__(self, on_closed=None):
        ensure_glib_loop()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.session_handle: str | None = None
        self.node_id: int | None = None
        self.logical_size: tuple[int, int] | None = None
        self.on_closed = on_closed
        self._closed_sub = None
        self._closing_by_us = False

    # ---------------------------------------------------------------- helpers
    def _call(self, iface, method, params, sig=None, timeout_ms=10_000, fd_list=None):
        if fd_list is not None:
            res, out_fds = self.bus.call_with_unix_fd_list_sync(
                BUS_NAME, OBJ_PATH, iface, method, params,
                GLib.VariantType(sig) if sig else None,
                Gio.DBusCallFlags.NONE, timeout_ms, None, None)
            return res, out_fds
        return self.bus.call_sync(
            BUS_NAME, OBJ_PATH, iface, method, params,
            GLib.VariantType(sig) if sig else None,
            Gio.DBusCallFlags.NONE, timeout_ms, None)

    def _request(self, iface, method, build_params, timeout_s=180.0) -> dict:
        """Call a portal method that answers asynchronously via a Request object."""
        token = "guinteract_" + secrets.token_hex(6)
        path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        done = threading.Event()
        box: dict = {}

        def on_response(_conn, _sender, _path, _iface, _signal, params, *_):
            code, results = params.unpack()
            box["code"], box["results"] = code, results
            done.set()

        sub = self.bus.signal_subscribe(
            BUS_NAME, "org.freedesktop.portal.Request", "Response", path, None,
            Gio.DBusSignalFlags.NO_MATCH_RULE, on_response)
        try:
            self._call(iface, method, build_params(token))
            if not done.wait(timeout_s):
                raise PortalError(f"{method}: timed out waiting for the portal")
        finally:
            self.bus.signal_unsubscribe(sub)
        if box["code"] == 1:
            raise PortalError(f"{method}: request was cancelled/denied by the user")
        if box["code"] != 0:
            raise PortalError(f"{method}: portal returned error code {box['code']}")
        return box["results"]

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        stoken = "guinteract_s_" + secrets.token_hex(6)
        res = self._request(RD_IFACE, "CreateSession", lambda t: GLib.Variant(
            "(a{sv})", ({"handle_token": GLib.Variant("s", t),
                         "session_handle_token": GLib.Variant("s", stoken)},)))
        self.session_handle = res["session_handle"]
        self._closed_sub = self.bus.signal_subscribe(
            BUS_NAME, "org.freedesktop.portal.Session", "Closed", self.session_handle,
            None, Gio.DBusSignalFlags.NO_MATCH_RULE, self._on_session_closed)

        def select_devices(t):
            opts = {"handle_token": GLib.Variant("s", t),
                    "types": GLib.Variant("u", DEVICE_KEYBOARD | DEVICE_POINTER),
                    "persist_mode": GLib.Variant("u", PERSIST_UNTIL_REVOKED)}
            if TOKEN_FILE.exists():
                opts["restore_token"] = GLib.Variant("s", TOKEN_FILE.read_text().strip())
            return GLib.Variant("(oa{sv})", (self.session_handle, opts))

        self._request(RD_IFACE, "SelectDevices", select_devices)
        self._request(SC_IFACE, "SelectSources", lambda t: GLib.Variant(
            "(oa{sv})", (self.session_handle, {
                "handle_token": GLib.Variant("s", t),
                "types": GLib.Variant("u", SOURCE_MONITOR),
                "multiple": GLib.Variant("b", False),
                "cursor_mode": GLib.Variant("u", CURSOR_EMBEDDED)})))
        res = self._request(RD_IFACE, "Start", lambda t: GLib.Variant(
            "(osa{sv})", (self.session_handle, "", {"handle_token": GLib.Variant("s", t)})))

        if "restore_token" in res:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(res["restore_token"])
            TOKEN_FILE.chmod(0o600)
        devices = res.get("devices", 0)
        if not (devices & DEVICE_POINTER and devices & DEVICE_KEYBOARD):
            raise PortalError("Portal did not grant both keyboard and pointer access")
        streams = res.get("streams") or []
        if not streams:
            raise PortalError("Portal did not provide a screen stream")
        self.node_id, props = streams[0]
        self.logical_size = tuple(props.get("size", (0, 0)))
        log.info("portal session started: node=%s logical_size=%s", self.node_id, self.logical_size)

    def open_pipewire_fd(self) -> int:
        res, fds = self._call(SC_IFACE, "OpenPipeWireRemote",
                              GLib.Variant("(oa{sv})", (self.session_handle, {})),
                              sig="(h)", fd_list=Gio.UnixFDList.new())
        return fds.get(res.unpack()[0])

    def _on_session_closed(self, *_):
        log.warning("portal session closed (by_us=%s)", self._closing_by_us)
        handle, self.session_handle = self.session_handle, None
        if handle and not self._closing_by_us and self.on_closed:
            self.on_closed()

    def close(self) -> None:
        if not self.session_handle:
            return
        self._closing_by_us = True
        handle, self.session_handle = self.session_handle, None
        try:
            self.bus.call_sync(BUS_NAME, handle, "org.freedesktop.portal.Session", "Close",
                               None, None, Gio.DBusCallFlags.NONE, 2000, None)
        except GLib.Error as e:
            log.debug("session close: %s", e)
        if self._closed_sub is not None:
            self.bus.signal_unsubscribe(self._closed_sub)
            self._closed_sub = None

    @property
    def active(self) -> bool:
        return self.session_handle is not None

    # ---------------------------------------------------------------- input
    def _notify(self, method, sig, *args):
        if not self.session_handle:
            raise PortalError("remote desktop session is not active")
        self._call(RD_IFACE, method, GLib.Variant(sig, (self.session_handle, {}, *args)))

    def pointer_abs(self, x: float, y: float):
        self._notify("NotifyPointerMotionAbsolute", "(oa{sv}udd)", self.node_id, float(x), float(y))

    def pointer_button(self, evdev_button: int, pressed: bool):
        self._notify("NotifyPointerButton", "(oa{sv}iu)", evdev_button, 1 if pressed else 0)

    def scroll_discrete(self, axis: int, steps: int):
        self._notify("NotifyPointerAxisDiscrete", "(oa{sv}ui)", axis, steps)

    def keysym(self, sym: int, pressed: bool):
        self._notify("NotifyKeyboardKeysym", "(oa{sv}iu)", sym, 1 if pressed else 0)
