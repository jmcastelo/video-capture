"""Join recording parts (split by capture dropouts) into one file and/or trim the blank tail
left by the end-of-tape auto-stop, losslessly, with ffmpeg."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, Signal


def _probe(*args: str) -> str:
    try:
        return subprocess.run(["ffprobe", "-v", "error", *args], capture_output=True,
                              text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _span(path: Path) -> tuple[float, float] | None:
    """(start, end) of a file: first timestamp, and where the last packet of any stream ends."""
    try:
        start, duration = (float(x) for x in _probe(
            "-show_entries", "format=start_time,duration", "-of", "csv=p=0", str(path)).strip().split(","))
    except ValueError:
        return None
    end = 0.0
    tail = _probe("-read_intervals", f"{max(0.0, start + duration - 5):.3f}%",
                  "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0", str(path))
    for line in tail.splitlines():
        try:
            pts, dur = (float(x) for x in line.split(",")[:2])
        except ValueError:
            continue
        end = max(end, pts + dur)
    return (start, end) if end > start else None


class PartJoiner(QObject):
    """Runs `ffmpeg -f concat -c copy` on the parts (possibly just one, to trim it). The first
    part is the final path itself; on success the result replaces it and the other parts are
    deleted. On failure all parts are left untouched. (mkvmerge can't append FLAC tracks,
    hence ffmpeg.)"""

    progress = Signal(float)  # 0..1
    finished = Signal(bool, str)  # ok, message

    def __init__(self, parent=None):
        super().__init__(parent)
        self._proc: QProcess | None = None
        self._job: dict | None = None
        self.action = ""  # what the running job does, for the status line

    @property
    def running(self) -> bool:
        return self._proc is not None

    def start(self, parts: list[Path], title: str = "", trim_last: float | None = None) -> bool:
        """trim_last: keep only this many seconds of the last part (cut its blank tail)."""
        if self._proc or not parts:
            return False
        spans = [_span(p) for p in parts]
        last = spans[-1]
        if trim_last is not None and not (last and 0 < trim_last < last[1] - last[0] - 1):
            trim_last = None  # nothing worth cutting (or unknown length)
        if len(parts) < 2 and trim_last is None:
            return False
        if not shutil.which("ffmpeg"):
            self.finished.emit(False, "ffmpeg not found; parts were left as separate files")
            return False
        final = parts[0]
        out = final.with_name(final.stem + ".joining.mkv")
        lengths = [s[1] - s[0] if s else 0.0 for s in spans]
        cut = lengths[-1] - trim_last if trim_last is not None else 0.0
        fd, listfile = tempfile.mkstemp(prefix="vhs-join-", suffix=".txt")
        with os.fdopen(fd, "w") as f:
            for i, (p, span) in enumerate(zip(parts, spans)):
                f.write("file '" + str(p.resolve()).replace("'", "'\\''") + "'\n")
                if i == len(parts) - 1 and trim_last is not None:
                    f.write(f"outpoint {span[0] + trim_last:.6f}\n")
                elif span:
                    # Each part follows the previous one's last packet (of any stream), so no
                    # timestamps overlap at the seams. The default (container duration) can
                    # end before the last video frame does.
                    f.write(f"duration {span[1] - span[0]:.6f}\n")
        args = ["-v", "error", "-nostdin", "-f", "concat", "-safe", "0", "-i", listfile,
                "-map", "0", "-c", "copy"]
        if title:
            args += ["-metadata", f"title={title}"]
        args += ["-progress", "pipe:1", "-nostats", "-y", str(out)]

        total = sum(lengths)
        self._job = {"parts": parts, "out": out, "list": listfile, "total": total - cut,
                     "keep": (total - cut) / total if total > 0 else 1.0, "cut": cut, "stderr": b""}
        if len(parts) > 1:
            self.action = "Joining parts and trimming" if cut else "Joining parts"
        else:
            self.action = "Trimming blank tail"
        proc = QProcess(self)
        proc.readyReadStandardOutput.connect(self._on_stdout)
        proc.readyReadStandardError.connect(
            lambda: self._job.__setitem__("stderr", self._job["stderr"] + proc.readAllStandardError().data()))
        proc.finished.connect(self._on_finished)
        self._proc = proc
        proc.start("ffmpeg", args)
        return True

    def wait(self, msecs: int = -1) -> None:
        if self._proc:
            self._proc.waitForFinished(msecs)

    def _on_stdout(self) -> None:
        total = self._job["total"]
        for line in self._proc.readAllStandardOutput().data().decode(errors="replace").splitlines():
            if line.startswith("out_time_us=") and total > 0:
                try:
                    self.progress.emit(min(1.0, int(line.split("=", 1)[1]) / 1e6 / total))
                except ValueError:
                    pass

    def _on_finished(self, code: int, _status) -> None:
        job, self._job = self._job, None
        self._proc.deleteLater()
        self._proc = None
        os.unlink(job["list"])
        parts, out = job["parts"], job["out"]
        expected = sum(p.stat().st_size for p in parts if p.exists()) * job["keep"]
        if code == 0 and out.exists() and out.stat().st_size > 0.9 * expected:
            os.replace(out, parts[0])
            for p in parts[1:]:
                p.unlink(missing_ok=True)
            done = [f"joined {len(parts)} parts"] if len(parts) > 1 else []
            if job["cut"]:
                done.append(f"trimmed {job['cut']:.0f} s of blank tail")
            self.finished.emit(True, f"{parts[0].name}: " + " and ".join(done))
        else:
            out.unlink(missing_ok=True)
            err = job["stderr"].decode(errors="replace").strip().splitlines()[-1:] or [f"exit {code}"]
            what = "join parts" if len(parts) > 1 else "trim the blank tail"
            left = "they were left as separate files" if len(parts) > 1 else "the file was left as recorded"
            self.finished.emit(False, f"Could not {what} ({err[0]}); {left}")
