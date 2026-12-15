"""GNOME Mutter remote-desktop backend (org.gnome.Mutter.RemoteDesktop + ScreenCast).

Preferred on GNOME: it takes absolute pointer positions in the stream's pixel space without
the xdg-desktop-portal bounds check. That check validates against the *logical* monitor
size, so with fractional scaling the portal rejects the right/bottom part of the screen.
GNOME still shows its screen-sharing indicator while a session is active; stopping it
from there closes the session.
"""

from __future__ import annotations

import logging
import threading

from gi.repository import Gio, GLib

from .portal import PortalError, ensure_glib_loop

log = logging.getLogger(__name__)

RD_BUS, RD_PATH, RD_IFACE = ("org.gnome.Mutter.RemoteDesktop", "/org/gnome/Mutter/RemoteDesktop",
                             "org.gnome.Mutter.RemoteDesktop")
SC_BUS, SC_PATH, SC_IFACE = ("org.gnome.Mutter.ScreenCast", "/org/gnome/Mutter/ScreenCast",
                             "org.gnome.Mutter.ScreenCast")
RD_SESSION = RD_IFACE + ".Session"
SC_SESSION = SC_IFACE + ".Session"
SC_STREAM = SC_IFACE + ".Stream"
MUTTER_CURSOR_EMBEDDED = 1


def available() -> bool:
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                            "org.freedesktop.DBus", "NameHasOwner",
                            GLib.Variant("(s)", (RD_BUS,)), None, Gio.DBusCallFlags.NONE,
                            2000, None)
        return bool(res.unpack()[0])
    except GLib.Error:
        return False


class MutterSession:
    def __init__(self, on_closed=None):
        ensure_glib_loop()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.on_closed = on_closed
        self.rd_session: str | None = None
        self.stream_path: str | None = None
        self.node_id: int | None = None
        self.logical_size = None
        self._subs: list[int] = []
        self._closing_by_us = False

    def _call(self, bus_name, path, iface, method, params=None, timeout_ms=10_000):
        return self.bus.call_sync(bus_name, path, iface, method, params, None,
                                  Gio.DBusCallFlags.NONE, timeout_ms, None)

    def _sub(self, sender, iface, signal, path, cb):
        self._subs.append(self.bus.signal_subscribe(
            sender, iface, signal, path, None, Gio.DBusSignalFlags.NONE, cb))

    @property
    def session_handle(self):  # parity with the portal session
        return self.rd_session

    def start(self) -> None:
        try:
            (self.rd_session,) = self._call(RD_BUS, RD_PATH, RD_IFACE, "CreateSession").unpack()
            (session_id,) = self._call(
                RD_BUS, self.rd_session, "org.freedesktop.DBus.Properties", "Get",
                GLib.Variant("(ss)", (RD_SESSION, "SessionId"))).unpack()
            (sc_session,) = self._call(SC_BUS, SC_PATH, SC_IFACE, "CreateSession", GLib.Variant(
                "(a{sv})", ({"remote-desktop-session-id": GLib.Variant("s", session_id)},))
            ).unpack()
            (self.stream_path,) = self._call(
                SC_BUS, sc_session, SC_SESSION, "RecordMonitor", GLib.Variant(
                    "(sa{sv})", ("", {"cursor-mode": GLib.Variant("u", MUTTER_CURSOR_EMBEDDED)}))
            ).unpack()
        except GLib.Error as e:
            raise PortalError(f"could not create a Mutter remote-desktop session: {e.message}")

        added = threading.Event()

        def on_stream_added(_c, _s, _p, _i, _sig, params, *_):
            (self.node_id,) = params.unpack()
            added.set()

        self._sub(SC_BUS, SC_STREAM, "PipeWireStreamAdded", self.stream_path, on_stream_added)
        self._sub(RD_BUS, RD_SESSION, "Closed", self.rd_session, self._on_closed)
        self._call(RD_BUS, self.rd_session, RD_SESSION, "Start")
        if not added.wait(10):
            self.close()
            raise PortalError("Mutter did not provide a screen stream")
        try:
            (params,) = self._call(
                SC_BUS, self.stream_path, "org.freedesktop.DBus.Properties", "Get",
                GLib.Variant("(ss)", (SC_STREAM, "Parameters"))).unpack()
            self.logical_size = tuple(params.get("size", (0, 0)))
        except GLib.Error:
            pass
        log.info("mutter session started: node=%s size=%s", self.node_id, self.logical_size)

    def open_pipewire_fd(self):
        return None  # host process: connect to the default PipeWire daemon

    def _on_closed(self, *_):
        (log.info if self._closing_by_us else log.warning)("mutter session closed (by_us=%s)",
                                                           self._closing_by_us)
        was_active = self.rd_session is not None
        self.rd_session = None
        if was_active and not self._closing_by_us and self.on_closed:
            self.on_closed()

    def close(self) -> None:
        if not self.rd_session:
            return
        self._closing_by_us = True
        path, self.rd_session = self.rd_session, None
        try:
            self._call(RD_BUS, path, RD_SESSION, "Stop", timeout_ms=2000)
        except GLib.Error as e:
            log.debug("session stop: %s", e)
        for sub in self._subs:
            self.bus.signal_unsubscribe(sub)
        self._subs.clear()

    @property
    def active(self) -> bool:
        return self.rd_session is not None

    def _notify(self, method, sig, *args):
        if not self.rd_session:
            raise PortalError("remote desktop session is not active")
        self._call(RD_BUS, self.rd_session, RD_SESSION, method, GLib.Variant(sig, args))

    def pointer_abs(self, x: float, y: float):
        self._notify("NotifyPointerMotionAbsolute", "(sdd)", self.stream_path, float(x), float(y))

    def pointer_button(self, evdev_button: int, pressed: bool):
        self._notify("NotifyPointerButton", "(ib)", evdev_button, pressed)

    def scroll_discrete(self, axis: int, steps: int):
        self._notify("NotifyPointerAxisDiscrete", "(ui)", axis, steps)

    def keysym(self, sym: int, pressed: bool):
        self._notify("NotifyKeyboardKeysym", "(ub)", sym, pressed)
