"""End-of-tape detection: a flat (blank/blue) picture together with silence for a while."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class DetectorSettings:
    hold_seconds: float = 30.0
    flat_spread: int = 10  # brightness spread in levels; blue screen (even with OSD text) 0–3, tape content mostly > 40
    still_motion: float = 1.0  # frame-to-frame change in levels; a frozen picture ~0.25 (noise)
    silence_db: float = -50.0
    require_silence: bool = True


class EndOfTapeDetector:
    """Feed it picture brightness-spread and audio RMS readings with timestamps (seconds).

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

    def is_blank_picture(self, spread: float, motion: float = 255.0) -> bool:
        """Blank = flat (one colour, maybe with a little text) or still (frozen: an idle/menu
        screen that isn't flat)."""
        return spread < self.settings.flat_spread or motion < self.settings.still_motion

    def update_video(self, t: float, spread: float, motion: float = 255.0) -> None:
        if self.is_blank_picture(spread, motion):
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
