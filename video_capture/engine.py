"""GStreamer capture engine.

One live pipeline runs while previewing:

    v4l2src ─► tee ─┬─► preview (appsink → Qt signal per frame)
                    ├─► analysis (5 fps, 180×144 grey → brightness spread + motion, appsink)
                    └─► [recording bin, attached on demand]
    alsasrc ─► level ─► tee ─┬─► monitor (volume → pulsesink)
                             └─► [recording bin]

Recording attaches a bin (VA encoder + audio encoder + matroskamux + filesink) to both tees
without interrupting the preview; stopping sends EOS into that bin only, so the file is
finalised cleanly while preview continues.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass
from fractions import Fraction

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
from gi.repository import GLib, Gst, GstApp  # noqa: E402,F401  (GstApp: appsink methods)
from PySide6.QtCore import QObject, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402

from .devices import Encoder, VideoMode  # noqa: E402

Gst.init(None)

SECOND = Gst.SECOND
ANALYSIS_W, ANALYSIS_H = 180, 144
ANALYSIS_MARGIN = 0.1  # ignore edges: black side bars, head-switching noise at the bottom


def inner_area(gray: bytes, w: int, h: int, stride: int) -> bytes:
    x0, y0 = int(w * ANALYSIS_MARGIN), int(h * ANALYSIS_MARGIN)
    px = bytearray()
    for y in range(y0, h - y0):
        px += gray[y * stride + x0:y * stride + w - x0]
    return bytes(px)


def picture_stats(gray: bytes, w: int, h: int, stride: int) -> tuple[float, int]:
    """Mean luma (0..1) and spread (90th − 10th percentile, 0..255 levels) of the picture's
    inner area. A blue/black screen, even with some OSD text on it, has a spread of a few
    levels; tape content is typically above 40."""
    return _stats(inner_area(gray, w, h, stride))


def _stats(px: bytes) -> tuple[float, int]:
    s = sorted(px)
    n = len(s)
    return sum(s) / n / 255, s[n * 9 // 10] - s[n // 10]


def motion(a: bytes, b: bytes) -> float:
    """Mean absolute brightness change (levels) between two inner areas. A still picture
    (the VCR's idle screen) measures about 0.25 from analogue noise alone."""
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


@dataclass
class SourceConfig:
    video_device: str
    mode: VideoMode
    audio_device: str | None
    display_aspect: Fraction = Fraction(4, 3)  # None-like: Fraction(0) means square pixels

    @property
    def pixel_aspect(self) -> Fraction:
        if not self.display_aspect:
            return Fraction(1, 1)
        return self.display_aspect * self.mode.height / self.mode.width


@dataclass
class RecordConfig:
    path: str
    encoder: Encoder
    qp: int = 22
    audio_codec: str = "aac"  # "aac" | "flac"
    aac_bitrate: int = 192000
    title: str = ""  # written after finalising (matroskamux escapes tag strings)


def set_mkv_title(path: str, title: str) -> None:
    """Set the Matroska segment title in place, if mkvtoolnix is installed."""
    if shutil.which("mkvpropedit"):
        subprocess.run(["mkvpropedit", "-q", path, "--edit", "info", "--set", f"title={title}"],
                       capture_output=True, timeout=30)


class CaptureEngine(QObject):
    frame_ready = Signal(QImage)
    levels = Signal(list, list)  # rms dB per channel, peak dB per channel
    analysis = Signal(float, int, float)  # mean luma (0..1), spread, motion (levels; see picture_stats, motion)
    preview_state = Signal(bool)  # True when pipeline is running
    source_lost = Signal(bool)  # capture device failed; True if it interrupted a recording
    recording_started = Signal(str)
    recording_finished = Signal(str, bool)  # path, interrupted by source loss
    error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pipeline: Gst.Pipeline | None = None
        self.source: SourceConfig | None = None
        self._rec: dict | None = None
        self._teardown_after_finalize = False
        self._monitor_volume = 1.0
        self._monitor_mute = False

        self._bus_timer = QTimer(self, interval=20, timeout=self._poll_bus)
        self._finalize_guard = QTimer(self, singleShot=True, timeout=self._finalize_timeout)

    # ------------------------------------------------------------------ preview

    @property
    def running(self) -> bool:
        return self.pipeline is not None

    @property
    def recording(self) -> bool:
        return self._rec is not None

    @property
    def recording_path(self) -> str | None:
        return self._rec["path"] if self._rec else None

    @property
    def recording_started_at(self) -> float | None:
        return self._rec["t0"] if self._rec else None

    def start_preview(self, source: SourceConfig) -> bool:
        if self.pipeline:
            self.stop()
        m = source.mode
        par = source.pixel_aspect
        fmt = f"format={m.gst_format}," if m.gst_format else ""
        desc = (
            f"v4l2src name=vsrc pixel-aspect-ratio={par.numerator}/{par.denominator} "
            f"! video/x-raw,{fmt}width={m.width},height={m.height},"
            f"framerate={m.fps_num}/{m.fps_den} "
            "! tee name=vt allow-not-linked=true "
            # The sink holds each frame until its display time (pipeline latency ≈ 140 ms,
            # set by audio buffering), so the queue must cover that wait or frames get dropped.
            "vt. ! queue leaky=downstream max-size-buffers=0 max-size-bytes=0 "
            "max-size-time=1000000000 "
            "! videoconvert ! video/x-raw,format=BGRx "
            "! appsink name=preview sync=true max-buffers=1 drop=true emit-signals=true "
            "vt. ! queue leaky=downstream max-size-buffers=3 max-size-bytes=0 max-size-time=0 "
            "! videorate drop-only=true ! video/x-raw,framerate=5/1 "
            f"! videoscale ! video/x-raw,width={ANALYSIS_W},height={ANALYSIS_H} "
            "! videoconvert ! video/x-raw,format=GRAY8 "
            "! appsink name=analysis sync=false async=false max-buffers=2 drop=true "
            "emit-signals=true "
        )
        if source.audio_device:
            desc += (
                "alsasrc name=asrc "
                "! audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 "
                "! level name=level interval=50000000 post-messages=true "
                "! tee name=at allow-not-linked=true "
                "at. ! queue leaky=downstream max-size-time=300000000 max-size-buffers=0 "
                "max-size-bytes=0 ! volume name=monvol ! pulsesink name=monitor sync=true "
            )
        try:
            pipe = Gst.parse_launch(desc)
        except GLib.Error as e:
            self.error.emit(f"Could not build pipeline: {e}")
            return False
        pipe.get_by_name("vsrc").set_property("device", source.video_device)
        if source.audio_device:
            pipe.get_by_name("asrc").set_property("device", source.audio_device)
            mon = pipe.get_by_name("monitor")
            mon.set_property("client-name", "VHS Capture")
            pipe.get_by_name("monvol").set_property("volume", self._monitor_volume)
            pipe.get_by_name("monvol").set_property("mute", self._monitor_mute)
        pipe.set_property("message-forward", True)
        # Monotonic system clock: matches V4L2 timestamps; ALSA/Pulse slave to it.
        pipe.use_clock(Gst.SystemClock.obtain())

        self.pipeline = pipe
        self.source = source
        self._appsink = pipe.get_by_name("preview")
        self._appsink.connect("new-sample", self._on_new_sample)
        pipe.get_by_name("analysis").connect("new-sample", self._on_analysis_sample)
        self._prev_analysis: bytes | None = None
        self._vtee = pipe.get_by_name("vt")
        self._atee = pipe.get_by_name("at")
        self._bus = pipe.get_bus()
        # Remember the newest video timestamp; recording uses it as its zero point.
        self._last_vpts = None
        self._vtee.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._track_vpts)

        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self._poll_bus()  # surface the error message
            self._destroy_pipeline()
            self.error.emit("Could not start capture (device busy or no signal?)")
            return False
        self._bus_timer.start()
        self.preview_state.emit(True)
        return True

    def stop(self) -> None:
        """Stop everything immediately. Use stop_recording() first for a clean file."""
        if self._rec:
            # Best effort: push EOS synchronously and give the muxer a moment.
            self._detach_recording()
            self._wait_finalize(5.0)
        self._destroy_pipeline()
        self.preview_state.emit(False)

    def _destroy_pipeline(self) -> None:
        self._bus_timer.stop()
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
        self.pipeline = None
        self._appsink = self._vtee = self._atee = self._bus = None

    def set_monitor(self, volume: float, mute: bool) -> None:
        self._monitor_volume, self._monitor_mute = volume, mute
        vol = self.pipeline.get_by_name("monvol") if self.pipeline else None
        if vol:
            vol.set_property("volume", volume)
            vol.set_property("mute", mute)

    # ---------------------------------------------------------------- recording

    def start_recording(self, cfg: RecordConfig) -> bool:
        if not self.pipeline or self._rec:
            return False
        fps = self.source.mode.fps_num // max(1, self.source.mode.fps_den)
        enc = cfg.encoder
        if cfg.audio_codec == "flac":
            aenc = "flacenc"  # no flacparse: it mis-timestamps the final short frame
        else:
            aenc = f"avenc_aac bitrate={cfg.aac_bitrate} ! aacparse"
        desc = (
            "queue name=vq max-size-time=3000000000 max-size-buffers=0 max-size-bytes=0 "
            # The Cam Link sends bursts of frames (2–3 ms apart) after signal glitches and
            # sometimes skips a few; videorate makes the file constant frame rate.
            "! videorate skip-to-first=true "
            "! vapostproc ! video/x-raw(memory:VAMemory),format=NV12 "
            f"! {enc.element} name=venc rate-control=cqp qpi={cfg.qp} qpp={cfg.qp} qpb={cfg.qp} "
            f"key-int-max={max(1, 2 * fps)} ! {enc.parser} ! mux. "
            "matroskamux name=mux ! filesink name=fs "
        )
        if self._atee:
            desc += (
                "queue name=aq max-size-time=3000000000 max-size-buffers=0 max-size-bytes=0 "
                f"! audioconvert ! {aenc} ! mux. "
            )
        try:
            rbin = Gst.parse_bin_from_description(desc, False)
        except GLib.Error as e:
            self.error.emit(f"Could not build recording branch: {e}")
            return False
        rbin.get_by_name("fs").set_property("location", cfg.path)

        links = [(self._vtee, "vq")]
        if self._atee:
            links.append((self._atee, "aq"))

        self.pipeline.add(rbin)
        # Zero point = newest video timestamp seen by the tee. Every frame that reaches the
        # recording branch after linking is at or after it, so the first frame (a keyframe)
        # is never negative and dropped. Set before linking so the sticky SEGMENT carries it.
        zero = self._last_vpts
        if zero is None:
            zero = self.pipeline.get_clock().get_time() - self.pipeline.get_base_time()
        pairs = []
        for tee, qname in links:
            ghost = Gst.GhostPad.new(f"{qname}_sink", rbin.get_by_name(qname).get_static_pad("sink"))
            rbin.add_pad(ghost)
            ghost.set_offset(-zero)
            tpad = tee.request_pad_simple("src_%u")
            pairs.append((tee, tpad, ghost))
        self._hold_audio_until_video(pairs)
        if not rbin.sync_state_with_parent():
            self.pipeline.remove(rbin)
            self.error.emit("Recording branch failed to start")
            return False
        for _tee, tpad, ghost in pairs:
            if tpad.link(ghost) != Gst.PadLinkReturn.OK:
                self.error.emit("Could not link recording branch")
        self._rec = {"bin": rbin, "pairs": pairs, "path": cfg.path, "t0": time.monotonic(),
                     "detached": False, "title": cfg.title}
        self.recording_started.emit(cfg.path)
        return True

    def _track_vpts(self, _pad, info) -> Gst.PadProbeReturn:
        buf = info.get_buffer()
        if buf is not None and buf.pts != Gst.CLOCK_TIME_NONE:
            self._last_vpts = buf.pts
        return Gst.PadProbeReturn.OK

    @staticmethod
    def _hold_audio_until_video(pairs) -> None:
        """Drop audio until the first video frame enters the recording, so both start together."""
        started = {"video": False}
        (_vt, vpad, _vg), *audio = pairs

        def on_video(_pad, _info):
            started["video"] = True
            return Gst.PadProbeReturn.REMOVE

        def on_audio(_pad, _info):
            return Gst.PadProbeReturn.REMOVE if started["video"] else Gst.PadProbeReturn.DROP

        vpad.add_probe(Gst.PadProbeType.BUFFER, on_video)
        for _at, apad, _ag in audio:
            apad.add_probe(Gst.PadProbeType.BUFFER, on_audio)

    def stop_recording(self) -> None:
        if not self._rec or self._rec["detached"]:
            return
        self._detach_recording()
        self._finalize_guard.start(10_000)

    def _detach_recording(self) -> None:
        """Unlink the recording bin from the tees at a safe point and push EOS into it."""
        rec = self._rec
        if rec["detached"]:
            return
        rec["detached"] = True

        for _tee, tpad, ghost in rec["pairs"]:
            def probe(pad, _info, ghost=ghost):
                if pad.is_linked():
                    pad.unlink(ghost)
                    ghost.send_event(Gst.Event.new_eos())
                return Gst.PadProbeReturn.REMOVE

            tpad.add_probe(Gst.PadProbeType.IDLE, probe)

    def _finalize_recording(self) -> None:
        rec, self._rec = self._rec, None
        self._finalize_guard.stop()
        if rec is None:
            return
        rbin = rec["bin"]
        rbin.set_state(Gst.State.NULL)
        if self.pipeline:
            self.pipeline.remove(rbin)
        for tee, tpad, _ghost in rec["pairs"]:
            tee.release_request_pad(tpad)
        if rec["title"]:
            set_mkv_title(rec["path"], rec["title"])
        self.recording_finished.emit(rec["path"], self._teardown_after_finalize)
        if self._teardown_after_finalize:
            self._teardown_after_finalize = False
            self.stop()
            self.source_lost.emit(True)

    def _finalize_timeout(self) -> None:
        if self._rec:
            self.error.emit("Recording did not finalise within 10 s; file may lack an index.")
            self._finalize_recording()

    def _wait_finalize(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while self._rec and time.monotonic() < deadline:
            msg = self._bus.timed_pop(50 * Gst.MSECOND) if self._bus else None
            if msg:
                self._handle(msg)
        if self._rec:
            self._finalize_recording()

    # ------------------------------------------------------------------ polling

    def _on_new_sample(self, sink) -> Gst.FlowReturn:
        """Runs in a GStreamer streaming thread; the Qt signal is queued to the GUI thread."""
        sample = sink.try_pull_sample(0)
        if sample is None:
            return Gst.FlowReturn.OK
        caps = sample.get_caps().get_structure(0)
        w, h = caps.get_value("width"), caps.get_value("height")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            img = QImage(info.data, w, h, w * 4, QImage.Format.Format_RGB32).copy()
        finally:
            buf.unmap(info)
        self.frame_ready.emit(img)
        return Gst.FlowReturn.OK

    def _on_analysis_sample(self, sink) -> Gst.FlowReturn:
        sample = sink.try_pull_sample(0)
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            stride = (ANALYSIS_W + 3) & ~3  # GStreamer pads GRAY8 rows to 4 bytes
            px = inner_area(bytes(info.data), ANALYSIS_W, ANALYSIS_H, stride)
        finally:
            buf.unmap(info)
        avg, spread = _stats(px)
        prev, self._prev_analysis = self._prev_analysis, px
        self.analysis.emit(avg, spread, 255.0 if prev is None else motion(prev, px))
        return Gst.FlowReturn.OK

    def _poll_bus(self) -> None:
        while self._bus:
            msg = self._bus.pop()
            if msg is None:
                break
            self._handle(msg)

    def _handle(self, msg: Gst.Message) -> None:
        t = msg.type
        if t == Gst.MessageType.ELEMENT:
            s = msg.get_structure()
            name = s.get_name()
            if name == "level":
                self.levels.emit(list(s.get_value("rms")), list(s.get_value("peak")))
            elif name == "GstBinForwarded":
                inner = s.get_value("message")
                if (inner.type == Gst.MessageType.EOS and self._rec
                        and inner.src.has_as_ancestor(self._rec["bin"])):
                    self._finalize_recording()
        elif t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            src = msg.src.get_name() if msg.src else "?"
            in_rec = self._rec and msg.src and msg.src.has_as_ancestor(self._rec["bin"])
            self.error.emit(f"{src}: {err.message}")
            if in_rec:
                # Encoder / disk problem: drop the recording, keep previewing.
                self._finalize_recording()
            elif self._rec:
                # Source lost (e.g. converter switched mode): save what we have, then stop.
                if not self._teardown_after_finalize:
                    self._teardown_after_finalize = True
                    self.stop_recording()
            elif self.pipeline:
                self._destroy_pipeline()
                self.preview_state.emit(False)
                self.source_lost.emit(False)
        elif t == Gst.MessageType.WARNING:
            err, _dbg = msg.parse_warning()
            src = msg.src.get_name() if msg.src else "?"
            print(f"warning: {src}: {err.message}")

