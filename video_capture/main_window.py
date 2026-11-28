"""Main window: device/encoding settings, live preview, record controls, auto-stop."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import time
from concurrent.futures import Future, ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QTime, QTimer
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton, QScrollArea, QSlider, QSpinBox,
    QSizePolicy, QTimeEdit, QToolButton, QVBoxLayout, QWidget,
)

from . import devices
from .detector import DetectorSettings, EndOfTapeDetector
from .engine import CaptureEngine, RecordConfig, SourceConfig
from .joiner import PartJoiner
from .widgets import LevelMeter, VideoWidget

ASPECTS = [("4:3", Fraction(4, 3)), ("16:9", Fraction(16, 9)), ("Square pixels", Fraction(0))]
LOW_DISK_BYTES = 5 * 1024**3
RESUME_GIVE_UP_MS = 5 * 60 * 1000  # stop waiting for the signal to come back after this
AUTOSTART_CONFIRM_S = 1.0  # picture must look like tape content this long before auto-starting
TRIM_KEEP_S = 2.0  # blank seconds left at the end when trimming the auto-stop tail


def fit_to_contents(*widgets: QWidget) -> None:
    """Keep widgets at their natural width instead of stretching to fill the row."""
    for w in widgets:
        if isinstance(w, QComboBox):
            w.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        w.setSizePolicy(QSizePolicy.Policy.Fixed, w.sizePolicy().verticalPolicy())


def form() -> QFormLayout:
    f = QFormLayout()
    # Only fields that want to grow (line edits) expand; fixed-size controls keep their hint.
    f.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    return f


def safe_name(text: str) -> str:
    text = re.sub(r"[^\w\-. ]+", "", text.strip(), flags=re.UNICODE)
    return re.sub(r"\s+", "-", text) or "tape"


def unique_path(folder: Path, stem: str, ext: str = ".mkv") -> Path:
    path = folder / f"{stem}{ext}"
    n = 2
    while path.exists():
        path = folder / f"{stem}_{n}{ext}"
        n += 1
    return path


def fmt_hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return ""


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("VHS Capture")
        self.settings = QSettings("vhs-capture", "VHS Capture")
        self.engine = CaptureEngine(self)
        self.detector = EndOfTapeDetector()
        self.mode: devices.VideoMode | None = None
        self._close_after_finalize = False
        self._last_audio_db = -100.0
        self._last_luma = (0.0, 0, 0.0)
        self._reconnecting = False
        # A recording "session" spans several part files when the source drops out mid-tape;
        # they are joined into one file when the session ends.
        self._session_t0: float | None = None  # None once the user stopped (no resuming)
        self._parts: list[Path] = []
        self._content_since: float | None = None  # for auto-start
        self._trim_at: float | None = None  # seconds into the last part where the blank tail starts
        self._resume_pending = False
        self._resume_timer = QTimer(self, singleShot=True, timeout=self._resume_recording)
        self._give_up_timer = QTimer(self, singleShot=True, timeout=self._give_up_resume)
        self._joiner = PartJoiner(self)
        self._joiner.progress.connect(lambda f: setattr(self, "_join_frac", f))
        self._joiner.finished.connect(self._on_join_finished)
        self._join_frac = 0.0
        self._probe_pool = ThreadPoolExecutor(max_workers=1)
        self._probe_job: tuple[Future, str] | None = None
        self._reconnect_timer = QTimer(self, singleShot=True, timeout=self._try_reconnect)
        self._probe_poll = QTimer(self, interval=100, timeout=self._check_reconnect_probe)

        self._build_ui()
        self._connect()
        self._load_settings()
        self.refresh_devices(start=True)

        self._status_timer = QTimer(self, interval=250, timeout=self._update_status)
        self._status_timer.start()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        self.video = VideoWidget()
        self.meter = LevelMeter()
        self.mute = QCheckBox("Mute monitor")
        self.volume = QSlider(Qt.Orientation.Horizontal, minimum=0, maximum=150, value=100)
        self.volume.setMaximumWidth(160)

        meter_row = QHBoxLayout()
        meter_row.addWidget(QLabel("Audio"))
        meter_row.addWidget(self.meter, 1)
        meter_row.addWidget(self.mute)
        meter_row.addWidget(QLabel("Vol"))
        meter_row.addWidget(self.volume)

        self.btn_preview = QPushButton("▶  Preview")
        self.btn_preview.setCheckable(True)
        self.btn_record = QPushButton("●  Record")
        self.btn_record.setStyleSheet("QPushButton:enabled { color: #d22; font-weight: bold; }")
        self.btn_stop = QPushButton("■  Stop recording")
        for b in (self.btn_preview, self.btn_record, self.btn_stop):
            b.setMinimumHeight(36)
        self.lbl_elapsed = QLabel("00:00:00")
        f = self.lbl_elapsed.font()
        f.setPointSize(f.pointSize() + 6)
        f.setBold(True)
        self.lbl_elapsed.setFont(f)
        self.lbl_info = QLabel("")
        self.lbl_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        transport = QHBoxLayout()
        transport.addWidget(self.btn_preview)
        transport.addWidget(self.btn_record)
        transport.addWidget(self.btn_stop)
        transport.addSpacing(16)
        transport.addWidget(self.lbl_elapsed)
        transport.addSpacing(12)
        transport.addWidget(self.lbl_info, 1)

        left = QVBoxLayout()
        left.addWidget(self.video, 1)
        left.addLayout(meter_row)
        left.addLayout(transport)

        # --- Source
        self.cb_video = QComboBox()
        self.cb_audio = QComboBox()
        self.btn_refresh = QPushButton("Refresh")
        self.lbl_mode = QLabel("—")
        self.cb_aspect = QComboBox()
        for label, val in ASPECTS:
            self.cb_aspect.addItem(label, val)
        vrow = QHBoxLayout()
        vrow.addWidget(self.cb_video)
        vrow.addWidget(self.btn_refresh)
        vrow.addStretch(1)
        src = form()
        src.addRow("Video", vrow)
        src.addRow("Signal", self.lbl_mode)
        src.addRow("Audio", self.cb_audio)
        src.addRow("Display aspect", self.cb_aspect)
        g_src = QGroupBox("Source")
        g_src.setLayout(src)

        # --- Encoding
        self.lbl_gpu = QLabel(devices.gpu_name())
        self.lbl_gpu.setWordWrap(True)
        self.cb_encoder = QComboBox()
        self.sp_qp = QSpinBox(minimum=10, maximum=40, value=22)
        self.sp_qp.setToolTip("Constant quantiser: lower = better quality, bigger files")
        self.cb_acodec = QComboBox()
        self.cb_acodec.addItem("AAC", "aac")
        self.cb_acodec.addItem("FLAC (lossless)", "flac")
        self.sp_abr = QSpinBox(minimum=96, maximum=320, value=192, singleStep=32, suffix=" kb/s")
        enc = form()
        enc.addRow("GPU", self.lbl_gpu)
        enc.addRow("Video codec", self.cb_encoder)
        enc.addRow("Quality (QP)", self.sp_qp)
        enc.addRow("Audio codec", self.cb_acodec)
        enc.addRow("AAC bitrate", self.sp_abr)
        g_enc = QGroupBox("Encoding")
        g_enc.setLayout(enc)

        # --- Output
        self.le_folder = QLineEdit(str(Path.home() / "Videos"))
        self.btn_browse = QToolButton(text="…")  # tool button: no minimum text-button width
        frow = QHBoxLayout()
        frow.addWidget(self.le_folder, 1)
        frow.addWidget(self.btn_browse)
        self.le_tape = QLineEdit()
        self.le_tape.setPlaceholderText("e.g. Wedding 1994")
        self.lbl_file = QLabel()
        self.lbl_file.setWordWrap(True)
        self.lbl_file.setStyleSheet("color: gray;")
        out = form()
        out.addRow("Folder", frow)
        out.addRow("Tape label", self.le_tape)
        out.addRow("File", self.lbl_file)
        g_out = QGroupBox("Output")
        g_out.setLayout(out)

        # --- Auto-stop
        self.te_limit = QTimeEdit(QTime(0, 0))
        self.te_limit.setDisplayFormat("HH:mm")
        self.te_limit.setToolTip("Stop after this long (00:00 = no limit)")
        self.ck_autostart = QCheckBox("Start when the tape plays")
        self.ck_autostart.setToolTip(
            "Start recording as soon as the picture stops being blank (by the same spread and "
            "motion thresholds as the end-of-tape test), e.g. when you press Play on the VCR.\n"
            "It starts one recording, then unchecks itself, so you can set the next tape's name.")
        self.ck_eot = QCheckBox("Stop at end of tape")
        self.ck_eot.setChecked(True)
        self.sp_hold = QSpinBox(minimum=5, maximum=600, value=30, suffix=" s")
        self.sp_flat = QSpinBox(minimum=1, maximum=60, value=10)
        self.sp_flat.setToolTip(
            "A picture counts as blank when most of it (80 % of the pixels, edges ignored) lies "
            "within this many brightness levels (0–255).\nA blue or black screen, even with the "
            "VCR's menu text on it, is 0–3; tape content is mostly above 40.")
        self.sp_still = QDoubleSpinBox(decimals=1, minimum=0.1, maximum=5.0, value=1.0, singleStep=0.1)
        self.sp_still.setToolTip(
            "A picture also counts as blank when it is frozen: the average brightness change "
            "between frames (0–255 levels, 5 per second) is below this.\nThe VCR's idle screen "
            "measures about 0.25 (just noise); moving tape content is far higher.")
        self.ck_silence = QCheckBox("…and audio silent")
        self.ck_silence.setChecked(True)
        self.ck_trim = QCheckBox("Trim the blank tail")
        self.ck_trim.setChecked(True)
        self.ck_trim.setToolTip(
            "After an end-of-tape stop, cut the blank stretch that was waited through "
            f"(keeping {TRIM_KEEP_S:.0f} s of it), losslessly.")
        self.sp_sil = QDoubleSpinBox(decimals=0, minimum=-90, maximum=-20, value=-50, suffix=" dB")
        self.lbl_live = QLabel("—")
        self.lbl_live.setWordWrap(True)
        self.lbl_live.setStyleSheet("color: gray;")
        self.lbl_eot = QLabel("")
        auto = form()
        auto.addRow(self.ck_autostart)
        auto.addRow("Time limit", self.te_limit)
        auto.addRow(self.ck_eot)
        auto.addRow("Blank for", self.sp_hold)
        auto.addRow("Blank if spread <", self.sp_flat)
        auto.addRow("…or motion <", self.sp_still)
        auto.addRow(self.ck_silence)
        auto.addRow("Silent if below", self.sp_sil)
        auto.addRow(self.ck_trim)
        auto.addRow("Live", self.lbl_live)
        auto.addRow("", self.lbl_eot)
        g_auto = QGroupBox("Auto start / stop")
        g_auto.setLayout(auto)

        right = QVBoxLayout()
        for g in (g_src, g_enc, g_out, g_auto):
            right.addWidget(g)
        right.addStretch(1)
        rwidget = QWidget()
        rwidget.setLayout(right)
        scroll = QScrollArea()
        scroll.setWidget(rwidget)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._side_scroll, self._side_panel = scroll, rwidget

        fit_to_contents(
            self.btn_preview, self.btn_record, self.btn_stop, self.btn_refresh, self.btn_browse,
            self.cb_video, self.cb_audio, self.cb_aspect, self.cb_encoder, self.cb_acodec,
            self.sp_qp, self.sp_abr, self.te_limit, self.sp_hold, self.sp_flat, self.sp_still, self.sp_sil,
        )
        self._fit_side_panel()

        root = QHBoxLayout()
        root.addLayout(left, 1)
        root.addWidget(scroll)
        central = QWidget()
        central.setLayout(root)
        self.setCentralWidget(central)
        self.resize(1280, 760)

        self._source_controls = [self.cb_video, self.cb_audio, self.btn_refresh, self.cb_aspect]
        self._record_controls = [self.cb_encoder, self.sp_qp, self.cb_acodec, self.sp_abr,
                                 self.le_folder, self.btn_browse, self.le_tape]

        QShortcut(QKeySequence("Ctrl+R"), self, activated=self.toggle_record)

    def _fit_side_panel(self) -> None:
        """Widen the settings panel so its widest row fits without clipping (combo contents
        change when devices are refreshed)."""
        def apply():
            self._side_panel.layout().invalidate()  # drop size hints cached before the change
            self._side_panel.layout().activate()
            bar = self._side_scroll.verticalScrollBar().sizeHint().width()
            frame = 2 * self._side_scroll.frameWidth()
            self._side_scroll.setMinimumWidth(self._side_panel.sizeHint().width() + bar + frame)

        apply()
        QTimer.singleShot(0, apply)  # again once pending layout updates have run

    def _connect(self) -> None:
        e = self.engine
        e.frame_ready.connect(self.video.set_image)
        e.levels.connect(self._on_levels)
        e.analysis.connect(self._on_analysis)
        e.preview_state.connect(self._on_preview_state)
        e.recording_started.connect(self._on_rec_started)
        e.recording_finished.connect(self._on_rec_finished)
        e.error.connect(self._on_error)
        e.source_lost.connect(self._on_source_lost)

        self.btn_preview.clicked.connect(self._toggle_preview)
        self.btn_record.clicked.connect(self.start_recording)
        self.btn_stop.clicked.connect(self.stop_recording)
        self.btn_refresh.clicked.connect(self._manual_refresh)
        self.btn_browse.clicked.connect(self._browse)
        self.cb_video.activated.connect(lambda _: self._restart_preview(reprobe=True))
        self.cb_audio.activated.connect(lambda _: self._restart_preview())
        self.cb_aspect.activated.connect(self._aspect_changed)
        self.mute.toggled.connect(self._monitor_changed)
        self.volume.valueChanged.connect(self._monitor_changed)
        self.cb_acodec.currentIndexChanged.connect(
            lambda _: self.sp_abr.setEnabled(self.cb_acodec.currentData() == "aac"
                                             and not self.engine.recording))
        for w in (self.le_folder, self.le_tape):
            w.textChanged.connect(self._update_file_label)
        for w in (self.sp_hold, self.sp_flat, self.sp_still, self.sp_sil):
            w.valueChanged.connect(self._update_detector)
        self.ck_silence.toggled.connect(self._update_detector)
        self._update_buttons()

    # ------------------------------------------------------------- settings

    def _load_settings(self) -> None:
        s = self.settings
        self.le_folder.setText(s.value("folder", self.le_folder.text()))
        self.sp_qp.setValue(int(s.value("qp", 22)))
        self.cb_acodec.setCurrentIndex(max(0, self.cb_acodec.findData(s.value("acodec", "aac"))))
        self.sp_abr.setValue(int(s.value("abr", 192)))
        self.cb_aspect.setCurrentIndex(max(0, self.cb_aspect.findText(s.value("aspect", "4:3"))))
        self.ck_eot.setChecked(s.value("eot", True, type=bool))
        self.sp_hold.setValue(int(s.value("hold", 30)))
        self.sp_flat.setValue(int(s.value("flat_spread", 10)))
        self.sp_still.setValue(float(s.value("still_motion", 1.0)))
        self.ck_silence.setChecked(s.value("need_silence", True, type=bool))
        self.ck_trim.setChecked(s.value("trim_tail", True, type=bool))
        self.sp_sil.setValue(float(s.value("silence_db", -50)))
        self.volume.setValue(int(s.value("volume", 100)))
        self.mute.setChecked(s.value("mute", False, type=bool))
        self._update_detector()
        self._update_file_label()

    def _save_settings(self) -> None:
        s = self.settings
        s.setValue("folder", self.le_folder.text())
        s.setValue("video", self.cb_video.currentData())
        s.setValue("audio", self.cb_audio.currentData())
        s.setValue("encoder", self.cb_encoder.currentData())
        s.setValue("qp", self.sp_qp.value())
        s.setValue("acodec", self.cb_acodec.currentData())
        s.setValue("abr", self.sp_abr.value())
        s.setValue("aspect", self.cb_aspect.currentText())
        s.setValue("eot", self.ck_eot.isChecked())
        s.setValue("hold", self.sp_hold.value())
        s.setValue("flat_spread", self.sp_flat.value())
        s.setValue("still_motion", self.sp_still.value())
        s.setValue("need_silence", self.ck_silence.isChecked())
        s.setValue("trim_tail", self.ck_trim.isChecked())
        s.setValue("silence_db", self.sp_sil.value())
        s.setValue("volume", self.volume.value())
        s.setValue("mute", self.mute.isChecked())

    # -------------------------------------------------------------- devices

    def refresh_devices(self, start: bool = False) -> None:
        if self.engine.recording:
            return
        self.engine.stop()
        cur_v = self.cb_video.currentData() or self.settings.value("video")
        cur_a = self.cb_audio.currentData() or self.settings.value("audio")
        cur_e = self.cb_encoder.currentData() or self.settings.value("encoder", "vah265enc")

        self.cb_video.clear()
        for d in devices.list_video_devices():
            self.cb_video.addItem(d.name, d.path)
            self.cb_video.setItemData(self.cb_video.count() - 1, d.path, Qt.ItemDataRole.ToolTipRole)
        self.cb_audio.clear()
        self.cb_audio.addItem("(none)", None)
        auds = devices.list_audio_devices()
        for d in auds:
            self.cb_audio.addItem(d.name, d.alsa)
        self.cb_encoder.clear()
        for enc in devices.list_encoders():
            self.cb_encoder.addItem(enc.label, enc.element)
            self.cb_encoder.setItemData(self.cb_encoder.count() - 1, enc, Qt.ItemDataRole.UserRole + 1)

        self._select(self.cb_video, cur_v)
        if not self._select(self.cb_audio, cur_a):
            # Default: the audio device whose name matches the video device (e.g. Cam Link)
            vname = (self.cb_video.currentText() or "").lower()
            for i, d in enumerate(auds, start=1):
                if vname and vname.split()[0] in d.name.lower():
                    self.cb_audio.setCurrentIndex(i)
                    break
        self._select(self.cb_encoder, cur_e)

        if not self.cb_encoder.count():
            self._on_error("No VA-API GPU encoders found (is gst-plugin-va installed?)")
        self._probe()
        self._fit_side_panel()
        if start and self.mode:
            self.start_preview()
        self._update_buttons()

    @staticmethod
    def _select(combo: QComboBox, data) -> bool:
        i = combo.findData(data) if data is not None else -1
        if i >= 0:
            combo.setCurrentIndex(i)
        return i >= 0

    def _probe(self) -> None:
        dev = self.cb_video.currentData()
        self.mode = devices.probe_mode(dev) if dev else None
        if self.mode:
            self.lbl_mode.setText(self.mode.label())
            if self.mode.fps_num / self.mode.fps_den not in (25, 50) and self.mode.height in (576, 720, 1080):
                self.lbl_mode.setText(self.mode.label() + "  (PAL tapes: prefer 50 Hz)")
        else:
            self.lbl_mode.setText("No signal / device busy")
        self.video.clear("No signal" if dev else "No video device")

    # -------------------------------------------------------------- preview

    def _source_config(self) -> SourceConfig | None:
        dev = self.cb_video.currentData()
        if not dev or not self.mode:
            return None
        return SourceConfig(dev, self.mode, self.cb_audio.currentData(),
                            self.cb_aspect.currentData())

    def start_preview(self) -> bool:
        if self.engine.running:
            return True
        if not self.mode:
            self._probe()
        cfg = self._source_config()
        if cfg is None:
            self._on_error("No video signal detected. Check the converter and press Refresh.")
            self._update_buttons()
            return False
        self._set_display_aspect()
        self.engine.set_monitor(self.volume.value() / 100, self.mute.isChecked())
        ok = self.engine.start_preview(cfg)
        self._update_buttons()
        return ok

    def _toggle_preview(self, checked: bool) -> None:
        self._cancel_reconnect()
        self._end_session()
        if checked:
            self.start_preview()
        elif self.engine.recording:
            self.btn_preview.setChecked(True)
        else:
            self.engine.stop()

    def _restart_preview(self, reprobe: bool = False) -> None:
        if self.engine.recording:
            return
        was = self.engine.running
        self.engine.stop()
        if reprobe:
            self._probe()
        if was or reprobe:
            self.start_preview()

    def _aspect_changed(self) -> None:
        self._set_display_aspect()
        self._restart_preview()  # pixel aspect is written into the stream

    def _set_display_aspect(self) -> None:
        val = self.cb_aspect.currentData()
        if val:
            self.video.display_aspect = float(val)
        elif self.mode:
            self.video.display_aspect = self.mode.width / self.mode.height

    def _monitor_changed(self) -> None:
        self.engine.set_monitor(self.volume.value() / 100, self.mute.isChecked())

    def _on_preview_state(self, running: bool) -> None:
        if not running:
            self.video.clear("Preview stopped")
            self.meter.reset()
        self._update_buttons()

    # -------------------------------------------------------- auto-reconnect

    def _manual_refresh(self) -> None:
        resume = self.engine.running or self._reconnecting
        self._cancel_reconnect()
        self.refresh_devices(start=resume)

    def _on_source_lost(self, interrupted_recording: bool) -> None:
        """The capture device failed (the Cam Link re-connects on USB when its HDMI input
        glitches). Wait for a signal and resume the preview — and the recording, if one
        was running, into a new file."""
        self._resume_timer.stop()
        if interrupted_recording and self._session_t0 is not None:
            self._resume_pending = True
            self._give_up_timer.start(RESUME_GIVE_UP_MS)
        self._reconnecting = True
        self.video.clear("Signal lost — reconnecting…"
                         + ("\nThe recording will resume" if self._resume_pending else ""))
        self._update_buttons()
        self.lbl_mode.setText("Reconnecting…")
        self._reconnect_timer.start(1500)

    def _cancel_reconnect(self) -> None:
        self._reconnecting = False
        self._reconnect_timer.stop()
        self._probe_poll.stop()
        self._probe_job = None

    def _try_reconnect(self) -> None:
        if not self._reconnecting or self.engine.running:
            return
        devs = devices.list_video_devices()
        want = self.cb_video.currentData()
        path = want if any(d.path == want for d in devs) else (devs[0].path if devs else None)
        if path is None:
            self._reconnect_timer.start(1500)
            return
        self._probe_job = (self._probe_pool.submit(devices.probe_mode, path), path)
        self._probe_poll.start()

    def _check_reconnect_probe(self) -> None:
        if not self._probe_job or not self._probe_job[0].done():
            return
        self._probe_poll.stop()
        fut, _path = self._probe_job
        self._probe_job = None
        if not self._reconnecting:
            return
        if fut.result() is None:
            self._reconnect_timer.start(2000)  # no signal yet
            return
        self._reconnecting = False
        self.statusBar().showMessage("Signal back — preview resumed", 5000)
        self.refresh_devices(start=True)
        if self._resume_pending:
            # Give the device a moment: it often drops out again right after coming back.
            self._resume_timer.start(2000)

    def _resume_recording(self) -> None:
        if not self._resume_pending or self.engine.recording or self._reconnecting:
            return
        if not self.engine.running:
            return  # lost again; _on_source_lost will retry
        self._resume_pending = False
        self._give_up_timer.stop()
        self.start_recording(resume=True)
        if self.engine.recording:
            self.statusBar().showMessage("Signal back — recording resumed", 10000)
        else:
            self._end_session()

    def _give_up_resume(self) -> None:
        if self._resume_pending and not self.engine.recording:
            self.statusBar().showMessage(
                f"No signal for {RESUME_GIVE_UP_MS // 60000} minutes — recording ended")
            self._end_session()

    def _end_session(self) -> None:
        """No more resuming; join the parts recorded so far and cut the end-of-tape blank tail."""
        self._resume_pending = False
        self._resume_timer.stop()
        self._give_up_timer.stop()
        self._session_t0 = None
        parts, self._parts = self._parts, []
        trim, self._trim_at = self._trim_at, None
        if parts:
            self._join_frac = 0.0
            self._joiner.start(parts, self.le_tape.text().strip(), trim)
        self._update_buttons()

    def _on_join_finished(self, ok: bool, message: str) -> None:
        if ok:
            self.statusBar().showMessage(message)
        else:
            self._on_error(message)
        self._update_file_label()
        self._update_buttons()
        if self._close_after_finalize:
            self.close()

    # ------------------------------------------------------------ recording

    def _next_path(self) -> Path:
        folder = Path(self.le_folder.text()).expanduser()
        stem = f"{dt.date.today():%Y-%m-%d}_{safe_name(self.le_tape.text())}"
        return unique_path(folder, stem)

    def _update_file_label(self) -> None:
        if not self.engine.recording:
            self.lbl_file.setText(self._next_path().name)

    def start_recording(self, resume: bool = False) -> None:
        if self.engine.recording:
            return
        if not resume:
            self._end_session()
        if not self.engine.running and not self.start_preview():
            return
        enc = self.cb_encoder.currentData(Qt.ItemDataRole.UserRole + 1)
        if enc is None:
            self._on_error("No encoder selected")
            return
        folder = Path(self.le_folder.text()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self._on_error(f"Cannot create folder: {e}")
            return
        free = shutil.disk_usage(folder).free
        if resume and free < 1024**3:
            self._on_error("Disk almost full — not resuming the recording")
            return
        if not resume and free < LOW_DISK_BYTES:
            r = QMessageBox.warning(self, "Low disk space",
                                    f"Less than {fmt_bytes(LOW_DISK_BYTES)} free in {folder}. Record anyway?",
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if r != QMessageBox.StandardButton.Yes:
                return
        if resume:
            first = self._parts[0]
            path = first.with_name(f"{first.stem}.part{len(self._parts) + 1}.mkv")
        else:
            path = self._next_path()
        cfg = RecordConfig(str(path), enc, self.sp_qp.value(), self.cb_acodec.currentData(),
                           self.sp_abr.value() * 1000, self.le_tape.text().strip())
        if resume:
            self.detector.resume()  # stay armed: the dropout may be the end of the tape
        else:
            self.detector.reset()
        if self.engine.start_recording(cfg):
            self._parts = self._parts + [path] if resume else [path]
            if self._session_t0 is None:
                self._session_t0 = time.monotonic()
        self._update_buttons()

    def stop_recording(self) -> None:
        if self._resume_pending and not self.engine.recording:
            self._end_session()
            self.statusBar().showMessage("Recording stopped; it will not resume", 5000)
            return
        # Keep the parts: they are joined once the last one is finalised (_on_rec_finished).
        self._resume_pending = False
        self._resume_timer.stop()
        self._session_t0 = None
        if self.engine.recording:
            self.btn_stop.setEnabled(False)
            self.lbl_info.setText("Finalising file…")
            self.engine.stop_recording()

    def toggle_record(self) -> None:
        self.stop_recording() if self.engine.recording else self.start_recording()

    def _on_rec_started(self, path: str) -> None:
        self.video.recording = True
        self.lbl_file.setText(Path(path).name)
        self.statusBar().showMessage(f"Recording to {path}")
        self._update_buttons()

    def _on_rec_finished(self, path: str, interrupted: bool) -> None:
        self.video.recording = False
        p = Path(path)
        size = fmt_bytes(p.stat().st_size) if p.exists() else "?"
        self.statusBar().showMessage(f"Saved {path} ({size})")
        self.lbl_eot.setText("")
        if not (interrupted and self._session_t0 is not None):
            self._end_session()  # otherwise _on_source_lost arranges the resume
        self._update_file_label()
        self._update_buttons()
        if self._close_after_finalize and not self._joiner.running:
            self.close()

    def _on_error(self, text: str) -> None:
        self.statusBar().showMessage(f"⚠ {text}", 15000)
        print("error:", text)

    # ---------------------------------------------------------- monitoring

    def _on_levels(self, rms: list, peak: list) -> None:
        self.meter.set_levels(rms, peak)
        self._last_audio_db = max(rms) if rms else -100.0
        if self.engine.recording:
            self.detector.update_audio(time.monotonic(), self._last_audio_db)

    def _on_analysis(self, avg: float, spread: int, motion: float) -> None:
        self._last_luma = (avg, spread, motion)
        now = time.monotonic()
        if self.engine.recording:
            self.detector.update_video(now, spread, motion)
        elif self._autostart_waiting() and not self.detector.is_blank_picture(spread, motion):
            if self._content_since is None:
                self._content_since = now
            elif now - self._content_since >= AUTOSTART_CONFIRM_S:
                self._content_since = None
                self.ck_autostart.setChecked(False)  # one recording per arming
                self.statusBar().showMessage("Tape started playing — recording")
                self.start_recording()
            return
        self._content_since = None

    def _autostart_waiting(self) -> bool:
        return (self.ck_autostart.isChecked() and self.engine.running and not self.engine.recording
                and not self._resume_pending and not self._joiner.running)

    def _update_detector(self) -> None:
        self.detector.settings = DetectorSettings(
            hold_seconds=self.sp_hold.value(), flat_spread=self.sp_flat.value(), still_motion=self.sp_still.value(),
            silence_db=self.sp_sil.value(), require_silence=self.ck_silence.isChecked())

    def _update_status(self) -> None:
        avg, spread, motion = self._last_luma
        if self.engine.running:
            self.lbl_live.setText(f"luma {avg:.2f}, spread {spread}, motion {motion:.2f}, "
                                  f"audio {self._last_audio_db:.0f} dB")
        if not self.engine.recording:
            if self._joiner.running:
                self.lbl_info.setText(f"{self._joiner.action}… {self._join_frac:.0%}")
            elif self._resume_pending:
                self.lbl_info.setText(f"Waiting for signal to resume ({len(self._parts)} part(s) so far)")
            elif not self.engine.running:
                self.lbl_info.setText("")
            self.lbl_eot.setText("Auto-start: waiting for the tape to play"
                                 if self._autostart_waiting() else "")
            return
        now = time.monotonic()
        elapsed = now - self.engine.recording_started_at  # this file
        total = now - (self._session_t0 or self.engine.recording_started_at)  # all parts
        self.lbl_elapsed.setText(fmt_hms(total))
        path = Path(self.engine.recording_path)
        try:
            size = path.stat().st_size
            free = shutil.disk_usage(path.parent).free
        except OSError:
            size, free = 0, 0
        rate = size * 8 / elapsed / 1e6 if elapsed > 1 else 0
        info = f"{fmt_bytes(size)}  ·  {rate:.1f} Mb/s  ·  {fmt_bytes(free)} free"
        if rate > 0:
            info += f" (~{fmt_hms(free / (size / elapsed))})"
        if self.btn_stop.isEnabled():
            self.lbl_info.setText(info)

        limit = QTime(0, 0).secsTo(self.te_limit.time())
        if limit and total >= limit:
            self.statusBar().showMessage("Time limit reached — stopping")
            self.stop_recording()
            return
        if self.ck_eot.isChecked():
            blank = self.detector.blank_for(now)
            if not self.detector.armed:
                self.lbl_eot.setText("End-of-tape: waiting for picture")
            elif blank > 0:
                self.lbl_eot.setText(f"Blank for {blank:.0f} / {self.sp_hold.value()} s")
            else:
                self.lbl_eot.setText("End-of-tape: armed")
            if self.detector.is_end(now):
                self.statusBar().showMessage("End of tape detected — stopping")
                if self.ck_trim.isChecked():
                    self._trim_at = now - blank - self.engine.recording_started_at + TRIM_KEEP_S
                self.stop_recording()
        else:
            self.lbl_eot.setText("")
        if free and free < 1024**3:
            self.statusBar().showMessage("Disk almost full — stopping")
            self.stop_recording()

    def _update_buttons(self) -> None:
        running, rec = self.engine.running, self.engine.recording
        self.btn_preview.setChecked(running)
        self.btn_preview.setEnabled(not rec)
        pending = self._resume_pending
        self.btn_record.setEnabled(not rec and not pending and not self._joiner.running
                                   and self.cb_encoder.count() > 0)
        self.btn_stop.setEnabled(rec or pending)
        for w in self._source_controls:
            w.setEnabled(not rec)
        for w in self._record_controls:
            w.setEnabled(not rec)
        self.sp_abr.setEnabled(not rec and self.cb_acodec.currentData() == "aac")
        if not rec and not pending and self._session_t0 is None:
            self.lbl_elapsed.setText("00:00:00")

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Output folder", self.le_folder.text())
        if d:
            self.le_folder.setText(d)

    # ----------------------------------------------------------------- close

    def closeEvent(self, ev: QCloseEvent) -> None:
        if self.engine.recording:
            if not self._close_after_finalize:
                r = QMessageBox.question(
                    self, "Recording in progress", "Stop the recording, save the file and quit?")
                if r != QMessageBox.StandardButton.Yes:
                    ev.ignore()
                    return
                self._close_after_finalize = True
                self.stop_recording()
            ev.ignore()
            return
        self._cancel_reconnect()
        self._end_session()
        if self._joiner.running:
            self._close_after_finalize = True
            self.statusBar().showMessage(f"{self._joiner.action} — will quit when done")
            ev.ignore()
            return
        self._save_settings()
        self.engine.stop()
        self._probe_pool.shutdown(wait=False, cancel_futures=True)
        ev.accept()
