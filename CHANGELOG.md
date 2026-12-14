# Changelog & Roadmap

Working record for `CameraProcessForwarder.py` — what changed, what improved, and what is worth doing next.

- [Version history](#version-history)
- [Changes made — 14 Dec 2026 (lightweight laptop pass)](#changes-made--14-dec-2026-lightweight-laptop-pass)
- [Changes made — 20 Jul 2026](#changes-made--20-jul-2026)
- [Measured improvements](#measured-improvements)
- [Future improvements](#future-improvements)
- [Things already tried that did not work](#things-already-tried-that-did-not-work)
- [Notes to self](#notes-to-self)

---

## Version history

| Version | Notes |
|---|---|
| `old/main.py` | First attempt. Basic capture and display. |
| `old/main2.py` | Added GStreamer, threading, GUI. GStreamer path hardcoded to `D:\gstreamer`. |
| `CameraProcessForwarder.py` | Current — was `main3.py`. Auto-detects GStreamer, cleaner source handling. **Reviewed and repaired 20 Jul 2026.** |

**Housekeeping, 20 Jul 2026:** `main3.py` renamed to `CameraProcessForwarder.py`; earlier
versions moved into `old/`; leftover `ROV_Record_*.mp4` test files deleted. All documentation
references updated.

---

## Changes made — 14 Dec 2026 (lightweight laptop pass)

Goal: the app was developed on a high-end PC (28 threads, RTX 4070 SUPER) but has to run in
real time on a much weaker field laptop. Branch `lightweight-laptop`, built on `8e18ac4`.

### Added

| # | Change | Why |
|---|---|---|
| 1 | **Automatic hardware detection** (`hardware_profile.py`) at launch and on a *Re-detect* button: test-encodes each hardware encoder, times filters on CPU vs GPU, sets OpenCV threads, and walks a resolution/FPS ladder running a 1.5 s real filters→encoder trial at each step. Shown in a *Hardware Profile* panel. | Picks what the actual computer can sustain instead of the user guessing. |
| 2 | **Output resolution** (Native / 1080p / 720p / 540p / 480p / 360p), replacing *Resize (1080p)*. Scales down only, except 1080p. Default 720p. | Lets a weak laptop, or a thin tether, drop below 720p. |
| 3 | **Output FPS** (30 / 25 / 20 / 15 / 10). Frames above the rate are skipped *before* filtering. | Lower rate saves processing, not just bandwidth; a 60 FPS camera is processed at 30. |
| 4 | **`Auto` encoder detects hardware** (NVENC → QSV → AMF, real test encode), and **AMD AMF** added. | `Auto` meant software encoding; AMD laptops had no hardware option. |
| 5 | **`Dec:` box wired up**: Auto → `-hwaccel auto`, NVDEC → `cuda`, Intel → `d3d11va`; video files use OpenCV's `VIDEO_ACCELERATION_ANY`. | Was a dead control. |
| 6 | **Filters can run on the GPU via OpenCL (`cv2.UMat`)**, with a checkbox. One upload, one download per frame. | Frees the CPU. Falls back to CPU automatically. |
| 7 | **CLAHE on YCrCb luma**; **White Balance** replaced by a LUT-based grayworld (gains every 10 frames, capped 3×). | ~2× cheaper each, both work on the GPU, `opencv-contrib-python` no longer needed. The xphoto version darkened dim scenes (74 → 27 brightness on one test frame). |
| 8 | `cv2.setNumThreads` limited (retuned by detection); preview drawn as BGR directly. | OpenCV competed with FFmpeg for every core; one colour conversion less per preview. |

### Fixed

| # | Problem | Fix |
|---|---|---|
| 9 | **Video files played in slow motion — 0.54×** for the 59.94 FPS test file. Each frame slept `1/fps − work`, but Windows `sleep()` under Python 3.9 rounds up to ~15.6 ms steps, so every 16.7 ms frame took ~30 ms. *Present since July.* | Paced against an absolute timeline; frames skipped with `grab()` if the computer falls behind. Measured **1.00×**, also on one core. Live sources were never affected. |
| 10 | **Raw recordings played at half speed with a 60 FPS source** — 10 s became a 19.8 s file. Since `4bdaab3` recordings are stamped at a fixed `-r 30`; correct for the processed recording (fed at the paced stream rate) but not for raw frames arriving at the camera's rate. Fix 9 made it visible. | Raw recording stamps frames by arrival time again (`-use_wallclock_as_timestamps`, VFR). Processed recording keeps the fixed rate, now following the FPS setting. Measured 10.0 s for 10 s; processed at 15 FPS 11.8 s for ~12 s. |

### Measured — 14 Dec 2026

Full pipeline (real threads, White Balance + CLAHE on, `UnderwaterVideoPlayback720.mp4`).
"Weak laptop" = CPU affinity limited to one physical core, OpenCL disabled, software encoder.

| Test | Result |
|---|---|
| This PC, detection | 2.7 s → NVENC, GPU filters (2.5 vs 4.2 ms), **720p @ 30** (trial 295 FPS) |
| This PC, streaming | 59.9 FPS in, **30.0 FPS** sent, 0 drops |
| Simulated weak laptop, detection | 2.2 s → software encoder, **720p @ 25** (trial 88 FPS; 720p@30 rejected) |
| Simulated weak laptop, streaming at 720p @ 25 | **25.0 FPS** sent, 0 drops |
| Simulated live 60 FPS camera (UDP) | 59.9 FPS in, 29.9 FPS sent, 0 drops |
| GUI end to end | detect → stream → snapshot saved → stop; controls lock while streaming |

**Detection calibration.** Timing filters and encoder separately judged a 1-core machine fit
for 720p@30, which the full pipeline could not quite hold (29.3 FPS, decoder at its limit). The
combined trial still omits decoding, the pacer and the preview, so it must exceed the target by
**3×** — calibrated from full-pipeline runs on the July code base: one core held 25.1 FPS at
720p@25, 30.0 at 540p@30, 20.0 at 480p@20, 15.0 at 360p@15.

**Not yet measured:** ingest latency with hardware decoding on a live source, and a run on the
real field laptop (Intel QSV / AMD AMF cannot be tested on this PC).

---

## Changes made — 20 Jul 2026

### Fixed — stream-breaking

| # | Problem | Fix |
|---|---|---|
| 1 | FFmpeg's `stderr` pipe was never read. Once the 64 KB buffer filled, the encoder froze permanently. | All child pipes drained by a background thread, which also keeps the last lines for error reporting. |
| 2 | UDP bridge port hardcoded to `5001`. Any source port except 5000 received nothing. | Derived from the configured port. |
| 3 | GStreamer caps missing `media`, `clock-rate`, `encoding-name` — the depayloader could not negotiate. | Full caps string restored (as `main2.py` had). |
| 4 | Frame size hardcoded to 1920×1080. With *Resize* off and a 720p source, every frame desynced. | Geometry locks to the first frame; later sizes rescaled. |
| 5 | Stream encoded as yuv444p, which QGroundControl refuses to play. | Forced `yuv420p`. |

### Fixed — silent data loss

| # | Problem | Fix |
|---|---|---|
| 6 | "Raw Original" recording produced **0-byte files** (see `ROV_Record_1784251954.mp4`). Frames were only written in *Processed* mode. | Raw archiving moved into the capture thread, the only stage holding unfiltered frames. |
| 7 | `terminate()` fired immediately after closing FFmpeg's input, truncating the MP4 before its index was written. | Shutdown waits for FFmpeg to finish. |
| 8 | Recordings played at the wrong speed — 6 s of capture became a 3.3 s file. | Arrival-time timestamps + variable-rate muxing. Verified 6.04 s for 6 s. |

### Fixed — wrong telemetry

| # | Problem | Fix |
|---|---|---|
| 9 | "Network Bitrate" showed ~694 Mbps instead of 7 Mbps — it measured raw frames entering the pipe, not encoded output. | Read from FFmpeg's own progress output. |
| 10 | "Dropped Frames" was permanently 0. `FrameQueue.put()` evicted the oldest frame and still returned success — but the eviction *is* the drop. | Counted across both queues. |
| 11 | The "frames repeated" warning I added was itself wrong — it checked the current loop iteration, but the loop runs several times between sends. A perfect 30.1 FPS source still triggered it. | Rewritten to measure arrival rate directly. |

### Fixed — latency (the main issue)

| # | Problem | Fix |
|---|---|---|
| 12 | **Delay grew over time.** FFmpeg stamped frames 1/30 s apart regardless of arrival, so a slow pipeline made the stream clock run behind real time — +16.5% of elapsed time at 25 FPS, unbounded. | Output paced to a true 30 FPS: repeat the newest frame when starved, send only the freshest when fast. |
| 13 | **Constant ~0.5 s delay.** `cv2.VideoCapture` buffers ~0.6 s on network sources and ignores FFmpeg's low-latency flags, including via `OPENCV_FFMPEG_CAPTURE_OPTIONS`. | New `FFmpegFrameReader` drives FFmpeg directly. Local files still use OpenCV (needs seeking). |
| 14 | FFmpeg duplicated every frame (`dup=713`) — a small `probesize` stops it inferring the frame rate, so it padded to a guessed CFR. *(Introduced by fix 13, found by measurement.)* | Added `-fps_mode passthrough`. |

### Fixed — robustness

- Threads are daemons and are joined on stop. Previously a restart could leave two producers
  on one queue, and a dead RTSP source could stop the app closing.
- Port validation — an invalid port used to crash.
- Missing `cv2.xphoto` degrades to a warning instead of killing the GUI.
- Preview throttled to 15 FPS — the Qt event queue could previously grow without bound.
- GStreamer discovery now checks the installer's environment variable and drives C:–G:.
  **My install is on `D:\`**, which the original C:-only list would have missed had it not
  also been on `PATH`.
- Keyframe every second (was every 250 frames ≈ 8 s), so QGC recovers quickly after packet loss.

### Improved — efficiency

- Removed `.tobytes()` from the frame path: **187 MB/s of pointless copying**, 0.88 ms per frame.
  FFmpeg accepts the array buffer directly.
- Removed ~100% frame duplication in the decoder (fix 14).
- Preview cost halved by throttling.

### Improved — structure

- `VideoInputThread.run()` was ~130 lines doing five jobs → split into `open_source()`,
  `launch_gst_bridge()`, `read_frame()`, `capture_loop()`.
- `VideoOutputThread.run()` → split into `start_stream()`, `send()`, `report_source_rate()`.
- **Added `apply_filters()` as a single, documented extension point** so others can add their
  own image processing without touching the threading code.
- Removed dead code (`cap_api` for RTSP, unused variables).
- Moved design rationale from inline comment blocks into docstrings.
- Extracted `fit_to()` for resize logic repeated in three places.

---

## Measured improvements

| Metric | Before | After |
|---|---|---|
| End-to-end latency | ~630 ms | **~128 ms** |
| Ingest latency | 611 ms | **109 ms** |
| Clock drift at 25 FPS | +16.5% of elapsed, unbounded | **−0.1%** |
| Memory copying | 187 MB/s | **0** |
| Frames decoded per 30 FPS source | ~60 (half duplicates) | **30.4** |
| Longest function | ~130 lines | **62 lines** |

**Latency breakdown now:** ingest 109 ms · queues 0.1 ms · filters 1.0 ms · pacer 13.4 ms ·
encode 4.0 ms = **~128 ms total**.

---

## Future improvements

### High value

**1. ~~GPU filters via `cv2.UMat`.~~** Done 14 Dec 2026.

**2. ~~Wire up the `Dec:` box.~~** Done 14 Dec 2026. Still to do: measure ingest latency with
`-hwaccel` on the live ROV source against the 109 ms baseline (flip test). If worse, default
to `Software`.

**3. Configurable destination address.**
Fixed at `127.0.0.1`, so QGC must run on the same machine. Add a host field next to the port.

### Medium value

**4. Bundle each child process with its error log.**
The `(process, error_tail)` pairing repeats four times. A small wrapper class would remove the
duplication. *Deliberately skipped in the July pass — it touches many call sites and the
priority was keeping verified behaviour intact.*

**5. Try dropping GStreamer entirely.**
FFmpeg can read RTP directly given an SDP file. That would remove a whole process and a whole
dependency. Risk: needs SPS/PPS in-band, which depends on the camera. Test with the real ROV
camera before committing.

**6. ~~Selectable output frame rate.~~** Done 14 Dec 2026 (30–10 FPS). A 60 FPS option is
still missing.

**6b. Adapt automatically during a dive.** Detection runs only at launch or on request. The
output thread already knows when the source falls below the stream rate; it could step the
resolution/FPS down by itself (needs an FFmpeg restart, so a brief glitch).

**6c. White Balance in green water.** Grayworld pushes shadows purple when a scene really is
mostly green or yellow. A lower gain cap (~2×) or partial correction (~70%) would tame it.

**7. Save the settings.**
Source, ports and filter choices reset every launch. A small JSON config would help.

### Lower value / nice to have

**8.** Multiple cameras at once.
**9.** Record and stream at different resolutions.
**10.** Snapshot button — save a single frame as PNG.

---

## Things already tried that did not work

Keep this list. These all look like obvious fixes and are not.

| Idea | Result |
|---|---|
| Wallclock timestamps on the **stream** | **838 ms worse.** Correct for recordings, wrong for live RTP. |
| `OPENCV_FFMPEG_CAPTURE_OPTIONS` for low latency | **No effect at all** — 600.1 ms with, 600.1 ms without. OpenCV discards them. |
| Blaming MPEG-TS remuxing for ingest delay | Removing the container entirely still left 537 ms. |
| `-threads 1` / `thread_type slice` on the decoder | No measurable difference. |
| Short GOP and `muxdelay` for latency | No local effect. Kept anyway for packet-loss recovery, but they were not the fix. |
| Sleeping a fixed `1/fps − work` per frame to pace file playback | **Slow motion (0.54×)** on Windows / Python 3.9 — sleep rounds up to ~15.6 ms. Pace against an absolute timeline. |
| A fixed `-r` for the **raw** recording | Half-speed files from a 60 FPS camera. Fixed rates suit only feeds that are already paced. |
| Expecting OpenCL to speed up 720p filtering on a fast CPU | Slightly **slower** in the full pipeline (6.2 vs 5.4 ms) — the GPU copies cost about what they save. Helps when CPU-bound. |
| Timing filters and encoder separately to pick settings | Overestimated a 1-core machine (said 720p@30; it held 29.3). Measure them running together. |
| Inferring source FPS from repeated sends | Unreliable — two unsynchronised 30 Hz clocks beat, making a healthy 30 FPS feed read as 24. Count arrivals instead. |

---

## Notes to self

- **Test with `Video_File` first.** It loops, is repeatable, and needs no hardware.
- **The test scripts are worth rebuilding if lost.** Five harnesses were used: file+raw
  recording, processed recording at 1080p, UDP bridge with a real RTP sender, media-clock
  drift via captured RTP timestamps, and ingest latency via a black↔white flip test. The flip
  test is the one that found the 611 ms — a visual transition survives H.264 compression
  intact, so it measures true end-to-end delay.
- **Measure, do not assume.** Every wrong turn in the table above looked correct on paper.
- **If QGC video looks late again:** a *constant* delay is QGC's own buffer (100–200 ms,
  outside our control). A delay that *grows* means the media-clock fault is back — check the
  output pacer first.
- The 0-byte and tiny `ROV_Record_*.mp4` files in the project folder are from the old raw
  recording bug. Safe to delete.

## Refactor Summary
- Switched to passive GStreamer UDP reader, removing all BlueOS REST interactions.
- Added configurable UDP port (default 5000, user can set 4000).
- Integrated MAVLink depth‑triggered snapshot thread into shutdown sequence.
- Improved documentation in README to explain passive ingestion and port changes.
- Updated snapshot handling to avoid repeated captures at stable depth (debounce note).
