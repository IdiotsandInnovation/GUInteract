"""Grab frames from the portal's PipeWire screen-cast stream with GStreamer."""

from __future__ import annotations

import logging
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402
from PIL import Image  # noqa: E402

log = logging.getLogger(__name__)
Gst.init(None)

# Raw formats pipewiresrc may hand us in system memory, mapped to PIL raw modes.
# (Decoded as RGBA, then the padding/alpha byte is dropped.)
_PIL_RAW = {"BGRx": "BGRA", "BGRA": "BGRA", "RGBx": "RGBA", "RGBA": "RGBA",
            "xRGB": "ARGB", "ARGB": "ARGB", "xBGR": "ABGR", "ABGR": "ABGR"}


class FrameGrabber:
    def __init__(self, pw_fd: int | None, node_id: int):
        caps = "video/x-raw,format={ %s }" % ", ".join(_PIL_RAW)
        self.pipeline = Gst.parse_launch(
            f"pipewiresrc {'' if pw_fd is None else f'fd={pw_fd} '}path={node_id} "
            "always-copy=true keepalive-time=1000 "
            f"! {caps} ! appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false")
        self._sample = None
        self._stamp = 0.0
        self._cond = threading.Condition()
        sink = self.pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_sample)
        self.pipeline.set_state(Gst.State.PLAYING)

    def _on_sample(self, sink):
        sample = sink.emit("pull-sample")
        with self._cond:
            self._sample, self._stamp = sample, time.monotonic()
            self._cond.notify_all()
        return Gst.FlowReturn.OK

    def _check_bus(self):
        bus = self.pipeline.get_bus()
        while (msg := bus.pop_filtered(Gst.MessageType.ERROR)) is not None:
            err, dbg = msg.parse_error()
            raise RuntimeError(f"screen capture error: {err.message} ({dbg})")

    def grab(self, newer_than: float = 0.0, timeout: float = 5.0) -> Image.Image:
        """Return the latest frame. Waits briefly for a frame newer than `newer_than`
        (monotonic time) but falls back to the last one if the screen is static."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._sample is None or self._stamp < newer_than:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(min(remaining, 0.25))
                self._check_bus()
            sample = self._sample
        if sample is None:
            self._check_bus()
            raise RuntimeError("no frame received from the screen-cast stream")
        s = sample.get_caps().get_structure(0)
        w, h, fmt = s.get_value("width"), s.get_value("height"), s.get_value("format")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            raise RuntimeError("could not map frame buffer")
        try:
            stride = len(info.data) // h
            img = Image.frombuffer("RGBA", (w, h), bytes(info.data), "raw",
                                   _PIL_RAW[fmt], stride, 1).convert("RGB")
        finally:
            buf.unmap(info)
        return img

    def stop(self):
        self.pipeline.set_state(Gst.State.NULL)
