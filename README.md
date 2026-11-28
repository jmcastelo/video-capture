# VHS Capture

A small Qt GUI for digitising VHS tapes. The capture chain is:

VCR → StarTech VID2HDCON (composite/S-Video → HDMI) → Elgato Cam Link 4K (USB) → this app

It shows a live preview with sound and records to Matroska (`.mkv`) with GPU encoding (VA-API,
HEVC by default). Recording starts and stops without interrupting the preview. It can stop
automatically when the tape ends.

## Converter settings (PAL tapes)

- **Mode** switch (side) → **HD**. PC mode only outputs 60 Hz, which adds judder to 50 Hz PAL video.
- **Resolution** switch (back) → **480P / 576P**. The Cam Link then receives 720×576 at 50 fps,
  PAL's native frame size and rate. The app records with a 4:3 aspect flag.

After moving a switch, press **Refresh** in the app. The Cam Link re-connects and the app reads
the new mode from it.

## Setup

System packages (Arch):

    sudo pacman -S --needed gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugin-va \
        gst-libav gst-plugin-pipewire gobject-introspection cairo meson ninja pkgconf v4l-utils
    # optional: lets the app write the tape label into the file's title
    sudo pacman -S mkvtoolnix-cli

Python environment:

    python -m venv .venv
    .venv/bin/pip install -r requirements.txt

## Run

    source .venv/bin/activate
    python -m video_capture

Ctrl+R starts or stops recording. Files are named `YYYY-MM-DD_<tape-label>.mkv`. An existing file
is never overwritten; a `_2`, `_3`, … suffix is added instead.

## Auto start / stop

- **Auto-start** ("Start when the tape plays"): while the preview runs, start recording once the
  picture has stopped being blank for 1 s, by the same spread and motion thresholds as the
  end-of-tape test (for example when Play is pressed and the VCR's idle screen gives way to the
  tape). It starts one recording and then unchecks itself, so the next tape gets its own name.
- **Time limit**: stop after HH:MM (`00:00` = off).
- **End of tape**: stop when the picture has been blank for the hold time (30 s by default) **and**
  the audio is silent. A picture counts as blank when 80 % of its pixels (edges ignored) lie
  within the *spread* threshold (10 brightness levels by default). The VCR's blue screen, even
  with its menu text, measures 0–3, and tape content is mostly above 40. A picture also counts
  as blank when it is frozen: the average change between frames (*motion*) is below the
  threshold. A frozen idle screen measures about 0.25, which is just analogue noise.
  Detection only starts after real picture content has appeared, so blank leader at the start
  of a tape doesn't trigger it.
  The *Live* readout shows the current values to help with tuning.
  With **Trim the blank tail** on (the default), the blank stretch waited through is then cut
  from the end of the file, losslessly with ffmpeg, keeping 2 s of it. If the trim fails, the
  file is left as recorded.
- Recording also stops if free disk space drops below 1 GB.

## Signal dropouts

If the HDMI signal glitches (for example on a worn part of the tape), the Cam Link drops off
USB and reconnects. The current file is saved and the app waits for the signal to come back.
It then resumes recording into `<name>.part2.mkv`, `<name>.part3.mkv`, and so on. When the
recording ends, the parts are joined losslessly into `<name>.mkv` with ffmpeg, and the part
files are deleted only if the join succeeds. Press **Stop** while it is waiting to end the
recording there. It gives up after 5 minutes without a signal. Recordings are written at a
constant 50 fps, because the Cam Link sends bursts of frames after a glitch.

## Layout

- `video_capture/devices.py`: finds V4L2 devices, ALSA devices, the current signal mode and the VA encoders
- `video_capture/engine.py`: GStreamer pipeline (preview, analysis, monitor, and a recording branch attached on demand)
- `video_capture/detector.py`: end-of-tape logic
- `video_capture/joiner.py`: joins the parts of a recording split by dropouts and trims the blank tail
- `video_capture/main_window.py`, `widgets.py`: UI

Tests: `.venv/bin/python -m unittest discover -s tests`
