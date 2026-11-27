"""Discovery of capture hardware: V4L2 video devices, ALSA capture devices, VA encoders."""

from __future__ import annotations

import glob
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

# V4L2 fourcc -> GStreamer raw video format
FOURCC_TO_GST = {
    "YUYV": "YUY2",
    "UYVY": "UYVY",
    "NV12": "NV12",
    "YU12": "I420",
    "YV12": "YV12",
}

# (GStreamer element, label, parser element)
KNOWN_ENCODERS = [
    ("vah265enc", "H.265 / HEVC (GPU, VA-API)", "h265parse"),
    ("vah264enc", "H.264 / AVC (GPU, VA-API)", "h264parse"),
]


@dataclass(frozen=True)
class VideoDevice:
    path: str  # stable /dev/v4l/by-id path when available
    name: str


@dataclass(frozen=True)
class AudioDevice:
    alsa: str  # e.g. hw:CARD=C4K,DEV=0 (stable across reboots, unlike hw:2,0)
    name: str


@dataclass(frozen=True)
class VideoMode:
    width: int
    height: int
    fps_num: int
    fps_den: int
    fourcc: str

    @property
    def gst_format(self) -> str | None:
        return FOURCC_TO_GST.get(self.fourcc)

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den

    def label(self) -> str:
        fps = f"{self.fps:.3f}".rstrip("0").rstrip(".")
        return f"{self.width}×{self.height} @ {fps} fps ({self.fourcc})"


@dataclass(frozen=True)
class Encoder:
    element: str
    label: str
    parser: str


def _read(path: str | Path) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def _tidy(name: str) -> str:
    """'Cam Link 4K: Cam Link 4K' -> 'Cam Link 4K'."""
    a, sep, b = name.partition(": ")
    return a if sep and b.strip().startswith(a.strip()) else name


def list_video_devices() -> list[VideoDevice]:
    """Capture nodes, preferring /dev/v4l/by-id links (stable when USB re-enumerates)."""
    devices: list[VideoDevice] = []
    seen: set[str] = set()
    for link in sorted(glob.glob("/dev/v4l/by-id/*-video-index0")):
        real = os.path.realpath(link)
        seen.add(real)
        name = _read(f"/sys/class/video4linux/{Path(real).name}/name") or Path(link).name
        devices.append(VideoDevice(link, _tidy(name)))
    for node in sorted(glob.glob("/dev/video*")):
        if node in seen:
            continue
        sysdir = f"/sys/class/video4linux/{Path(node).name}"
        if _read(f"{sysdir}/index") not in ("", "0"):
            continue  # metadata / secondary nodes
        devices.append(VideoDevice(node, _tidy(_read(f"{sysdir}/name")) or node))
    return devices


_CARD_RE = re.compile(r"^\s*(\d+)\s+\[(\S+)\s*\]:\s*(.*?)\s*$")


def list_audio_devices() -> list[AudioDevice]:
    """ALSA capture PCMs from /proc/asound, addressed by card id."""
    devices: list[AudioDevice] = []
    for line in _read("/proc/asound/cards").splitlines():
        m = _CARD_RE.match(line)
        if not m:
            continue
        num, card_id, desc = m.groups()
        long_name = desc.split(" - ", 1)[-1]
        for pcm in sorted(glob.glob(f"/proc/asound/card{num}/pcm*c")):
            dev = re.search(r"pcm(\d+)c$", pcm).group(1)
            pcm_name = _read(f"{pcm}/info")
            pcm_name = next(
                (l.split(":", 1)[1].strip() for l in pcm_name.splitlines() if l.startswith("name:")),
                "",
            )
            label = long_name if not pcm_name or pcm_name in long_name else f"{long_name} – {pcm_name}"
            devices.append(AudioDevice(f"hw:CARD={card_id},DEV={dev}", f"{label} (dev {dev})"))
    return devices


def _v4l2ctl(args: list[str], timeout: float = 5.0) -> str:
    try:
        return subprocess.run(
            ["v4l2-ctl", *args], capture_output=True, text=True, timeout=timeout
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def probe_mode(device: str) -> VideoMode | None:
    """Return the mode currently delivered by the device.

    The Cam Link only refreshes its advertised format after streaming once following an
    input change, so stream a frame first and then ask for the active format.
    Returns None when no signal is present or the device is busy.
    """
    _v4l2ctl(["-d", device, "--stream-mmap", "--stream-count=1", "--stream-to=/dev/null"])
    fmt = _v4l2ctl(["-d", device, "--get-fmt-video"])
    parm = _v4l2ctl(["-d", device, "--get-parm"])
    wh = re.search(r"Width/Height\s*:\s*(\d+)/(\d+)", fmt)
    pix = re.search(r"Pixel Format\s*:\s*'(\w+)", fmt)
    fps = re.search(r"Frames per second:\s*[\d.]+\s*\((\d+)/(\d+)\)", parm)
    if not (wh and pix):
        return None
    num, den = (int(fps.group(1)), int(fps.group(2))) if fps else (0, 1)
    if num == 0:
        return None
    return VideoMode(int(wh.group(1)), int(wh.group(2)), num, den, pix.group(1))


def list_encoders() -> list[Encoder]:
    """GPU encoders registered by GStreamer's VA plugin (it registers only supported ones)."""
    from gi.repository import Gst

    return [
        Encoder(el, label, parser)
        for el, label, parser in KNOWN_ENCODERS
        if Gst.ElementFactory.find(el) is not None
    ]


def gpu_name(render_node: str = "/dev/dri/renderD128") -> str:
    try:
        slot = Path(os.path.realpath(f"/sys/class/drm/{Path(render_node).name}/device")).name
        out = subprocess.run(["lspci", "-s", slot], capture_output=True, text=True, timeout=3).stdout
        name = out.split(": ", 1)[1].strip() if ": " in out else ""
        m = re.search(r"\[([^\[\]]*Radeon[^\[\]]*|[^\[\]]*GeForce[^\[\]]*|[^\[\]]*Graphics[^\[\]]*)\]", name)
        return (m.group(1) if m else name) or render_node
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return render_node
