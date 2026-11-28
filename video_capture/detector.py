"""End-of-tape detection: a flat (blank/blue) picture together with silence for a while."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class DetectorSettings:
    hold_seconds: float = 30.0
    flat_variance: float = 0.002  # luma variance (0..1 scale); tape content ~0.03, blue screen 0
    silence_db: float = -50.0
    require_silence: bool = True


class EndOfTapeDetector:
    """Feed it luma-variance and audio RMS readings with timestamps (seconds).

    It only arms once real content (a non-flat picture) has been seen, so blank leader
    at the start of a tape does not stop the recording.
    """

    def __init__(self, settings: DetectorSettings | None = None):
        self.settings = settings or DetectorSettings()
        self.reset()

    def reset(self) -> None:
        self.armed = False
        self._flat_since: float | None = None
        self._silent_since: float | None = None

    def resume(self) -> None:
        """Continue after a capture dropout: stay armed, but time blankness afresh."""
        self._flat_since = None
        self._silent_since = None

    def update_video(self, t: float, variance: float) -> None:
        if variance < self.settings.flat_variance:
            if self._flat_since is None:
                self._flat_since = t
        else:
            self._flat_since = None
            self.armed = True

    def update_audio(self, t: float, rms_db: float) -> None:
        if rms_db < self.settings.silence_db:
            if self._silent_since is None:
                self._silent_since = t
        else:
            self._silent_since = None

    def blank_for(self, t: float) -> float:
        """Seconds the end-of-tape condition has held continuously (0 if not holding)."""
        if not self.armed or self._flat_since is None:
            return 0.0
        start = self._flat_since
        if self.settings.require_silence:
            if self._silent_since is None:
                return 0.0
            start = max(start, self._silent_since)
        return max(0.0, t - start)

    def is_end(self, t: float) -> bool:
        return self.blank_for(t) >= self.settings.hold_seconds
