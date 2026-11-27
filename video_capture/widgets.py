"""Custom widgets: video preview and audio level meter."""

from __future__ import annotations

import math

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget


class VideoWidget(QWidget):
    """Draws the latest frame letterboxed at the configured display aspect ratio."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._image: QImage | None = None
        self.display_aspect = 4 / 3
        self.recording = False
        self.overlay_text = "No preview"
        self.setMinimumSize(320, 240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)

    def set_image(self, img: QImage) -> None:
        self._image = img
        self.update()

    def clear(self, text: str = "No preview") -> None:
        self._image = None
        self.overlay_text = text
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), Qt.GlobalColor.black)
        w, h = self.width(), self.height()
        if w / h > self.display_aspect:
            tw, th = h * self.display_aspect, h
        else:
            tw, th = w, w / self.display_aspect
        target = QRectF((w - tw) / 2, (h - th) / 2, tw, th)
        if self._image is not None:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            p.drawImage(target, self._image)
        else:
            p.setPen(QColor(150, 150, 150))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.overlay_text)
        if self.recording:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setBrush(QColor(220, 30, 30))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(int(target.left()) + 14, int(target.top()) + 14, 16, 16)
            p.setPen(QColor(255, 255, 255))
            f = QFont(self.font())
            f.setBold(True)
            p.setFont(f)
            p.drawText(int(target.left()) + 38, int(target.top()) + 28, "REC")
        p.end()


class LevelMeter(QWidget):
    """Horizontal per-channel RMS bar with peak tick, -60..0 dBFS."""

    FLOOR = -60.0

    def __init__(self, channels: int = 2, parent=None):
        super().__init__(parent)
        self._rms = [self.FLOOR] * channels
        self._peak = [self.FLOOR] * channels
        self.setMinimumHeight(10 * channels + 4)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_levels(self, rms: list[float], peak: list[float]) -> None:
        clean = lambda v: self.FLOOR if (v is None or math.isnan(v) or v < self.FLOOR) else min(v, 0.0)
        self._rms = [clean(v) for v in rms[:2]] or self._rms
        self._peak = [clean(v) for v in peak[:2]] or self._peak
        self.update()

    def reset(self) -> None:
        self._rms = [self.FLOOR] * len(self._rms)
        self._peak = [self.FLOOR] * len(self._peak)
        self.update()

    def _x(self, db: float) -> float:
        return (db - self.FLOOR) / -self.FLOOR * self.width()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(30, 30, 30))
        n = len(self._rms)
        bh = (self.height() - 2 * (n + 1)) / n
        for i, (rms, peak) in enumerate(zip(self._rms, self._peak)):
            y = 2 + i * (bh + 2)
            x = self._x(rms)
            for lo, hi, color in ((-60, -18, QColor(60, 180, 75)), (-18, -6, QColor(230, 200, 40)),
                                  (-6, 0, QColor(220, 50, 40))):
                a, b = self._x(lo), min(self._x(hi), x)
                if b > a:
                    p.fillRect(QRectF(a, y, b - a, bh), color)
            px = self._x(peak)
            p.fillRect(QRectF(max(0, px - 1), y, 2, bh), QColor(240, 240, 240))
        # -18 dB and -6 dB reference ticks
        p.setPen(QColor(90, 90, 90))
        for db in (-40, -18, -6):
            x = int(self._x(db))
            p.drawLine(x, 0, x, self.height())
        p.end()
