"""Physical-ESC kill switch.

Reads every keyboard under /dev/input passively (no grab, so apps still get the key)
and calls `on_escape` when a *physical* ESC press is seen. Keys injected through the
remote-desktop portal never appear on these kernel devices, so the agent pressing
Escape itself cannot trip the switch.

Needs read access to /dev/input/event* (i.e. membership in the `input` group).
"""

from __future__ import annotations

import logging
import selectors
import threading
import time

import glob
import os

import evdev
from evdev import ecodes

log = logging.getLogger(__name__)


class EscKillSwitch:
    def __init__(self, on_escape):
        self.on_escape = on_escape
        self.armed = threading.Event()
        self._devices: dict[str, evdev.InputDevice] = {}
        self._sel = selectors.DefaultSelector()
        self._denied: set[str] = set()
        self._lock = threading.Lock()
        self._rescan()
        threading.Thread(target=self._run, name="esc-killswitch", daemon=True).start()

    @property
    def available(self) -> bool:
        with self._lock:
            return bool(self._devices)

    def describe(self) -> str:
        with self._lock:
            names = sorted({d.name for d in self._devices.values()})
        if names:
            return "watching: " + ", ".join(names)
        if self._denied:
            return ("cannot read keyboards (permission denied on /dev/input/event*); "
                    "add your user to the 'input' group and log out/in")
        return "no keyboards found"

    def _rescan(self):
        with self._lock:
            self._denied = {p for p in glob.glob("/dev/input/event*")
                            if not os.access(p, os.R_OK)}
            for path in evdev.list_devices():
                if path in self._devices:
                    continue
                try:
                    dev = evdev.InputDevice(path)
                except PermissionError:
                    self._denied.add(path)
                    continue
                except OSError:
                    continue
                keys = dev.capabilities().get(ecodes.EV_KEY, [])
                if ecodes.KEY_ESC in keys:
                    self._devices[path] = dev
                    self._sel.register(dev, selectors.EVENT_READ)
                    log.info("ESC watch on %s (%s)", path, dev.name)
                else:
                    dev.close()

    def _drop(self, dev):
        with self._lock:
            self._devices.pop(dev.path, None)
            try:
                self._sel.unregister(dev)
            except (KeyError, ValueError):
                pass
            try:
                dev.close()
            except OSError:
                pass

    def _run(self):
        last_scan = time.monotonic()
        while True:
            if time.monotonic() - last_scan > 3:  # pick up hot-plugged keyboards
                self._rescan()
                last_scan = time.monotonic()
            if not self._sel.get_map():
                time.sleep(1)
                continue
            for key, _ in self._sel.select(timeout=1):
                dev = key.fileobj
                try:
                    events = list(dev.read())
                except OSError:  # unplugged
                    self._drop(dev)
                    continue
                for ev in events:
                    if (ev.type == ecodes.EV_KEY and ev.code == ecodes.KEY_ESC
                            and ev.value == 1 and self.armed.is_set()):
                        log.warning("physical ESC pressed on %s", dev.name)
                        try:
                            self.on_escape()
                        except Exception:  # never let the watcher die
                            log.exception("on_escape failed")
