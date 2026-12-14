"""Hardware detection: pick the best settings for whatever computer this runs on.

The app was developed on a high-end PC but has to run in real time on much weaker field
laptops. Instead of guessing from model names, detect_hardware() measures this machine:
it test-encodes, times the real filter code on CPU and GPU, and runs short real trials of
the filters feeding the encoder until it finds a resolution and frame rate that fit.
"""
import contextlib
import io
import os
import subprocess
import time

import cv2
import numpy as np

from utils import (ENCODERS, AUTO_ENCODER_ORDER, DEFAULT_OUTPUT_FPS, encoder_works,
                   set_auto_encoder, output_size, close_process)
from VideoProcessing import VideoProcessingThread

# Tried best-first until one fits. Resolution drops before frame rate does, down to 540p,
# because a pilot notices stutter sooner than softness; after that both keep dropping.
QUALITY_LADDER = [("720p", 30), ("720p", 25), ("540p", 30), ("540p", 25), ("480p", 25),
                  ("480p", 20), ("360p", 20), ("360p", 15), ("360p", 10)]

# The trial leaves out decoding, the output pacer, the preview and thread switching, so it
# must run this many times faster than the stream needs. Calibrated against full-pipeline
# runs with CPU cores restricted: one core sustained ~75 FPS in the trial but held 30 FPS
# live only at the very limit, while 25 FPS held exactly.
TRIAL_HEADROOM = 3.0


def synthetic_frames(width, height, count=8):
    """Test frames with a colour cast, gradients and fresh noise in each, so the encoder
    cannot coast on identical frames (if anything this is harder to encode than video)."""
    rng = np.random.default_rng(0)
    ramp = np.linspace(40, 200, width, dtype=np.float32)
    base = np.dstack([ramp * 0.5, ramp * 0.9, ramp * 0.8]).repeat(height, axis=0)
    return [np.clip(base + rng.normal(0, 6, base.shape), 0, 255).astype(np.uint8)
            for _ in range(count)]


def _make_processor(config):
    with contextlib.redirect_stdout(io.StringIO()):         # keep the log tidy
        return VideoProcessingThread(None, None, config, lambda *a: None, None)


def benchmark_filters(use_gpu, size=(1280, 720), runs=30):
    """Median ms for White Balance + CLAHE on one frame, using the real filter code."""
    frame = synthetic_frames(*size, count=1)[0]
    proc = _make_processor({"resolution": "Native", "white_balance": True, "clahe": True,
                            "gpu_filters": use_gpu})
    for _ in range(5):                  # warm-up: the first OpenCL call compiles its kernels
        proc.apply_filters(frame)
    times = []
    for _ in range(runs):
        t = time.perf_counter()
        proc.apply_filters(frame)
        times.append((time.perf_counter() - t) * 1000.0)
    return sorted(times)[len(times) // 2]


def trial_pipeline(encoder, resolution, use_gpu, seconds=1.5, source=(1280, 720)):
    """Run the real filters into the real encoder flat out; return (frames/s, filter ms).

    Timing filters and encoder separately overestimates a small machine: the stages
    compete for the same cores, and the raw-frame pipe costs time too. Only running
    them together, as the stream does, shows what the computer can really sustain.
    """
    w, h = source
    frames = synthetic_frames(w, h)
    proc = _make_processor({"resolution": resolution, "white_balance": True, "clahe": True,
                            "gpu_filters": use_gpu})
    ow, oh = output_size(w, h, resolution)
    codec, opts = ENCODERS[encoder]
    cmd = ["ffmpeg", "-hide_banner", "-v", "error",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{ow}x{oh}", "-r", "30", "-i", "-",
           "-c:v", codec, *opts, "-pix_fmt", "yuv420p", "-f", "null", "-"]
    try:
        enc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except Exception:
        return 0.0, float("inf")

    count, filter_times = 0, []
    try:
        for i in range(5):              # warm-up: encoder start, OpenCL kernel compile
            enc.stdin.write(np.ascontiguousarray(proc.apply_filters(frames[i])).data)
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < seconds:
            t = time.perf_counter()
            out = proc.apply_filters(frames[count % len(frames)])
            filter_times.append((time.perf_counter() - t) * 1000.0)
            enc.stdin.write(np.ascontiguousarray(out).data)
            count += 1
        rate = count / (time.perf_counter() - t0)
    except OSError:                     # encoder died: this setting is not usable
        return 0.0, float("inf")
    finally:
        close_process(enc, grace=2)
    return rate, sorted(filter_times)[len(filter_times) // 2]


def detect_hardware():
    """Probe this computer and return recommended settings. Takes a few seconds.

    Every choice is measured, not guessed:
      * encoder      -- the first hardware encoder that survives a real test encode
      * GPU filters  -- only if the GPU actually beats the CPU on the real filter code
                        (copying frames to the GPU and back can cost more than it saves)
      * threads      -- OpenCV gets about a quarter of the CPU, leaving the rest to FFmpeg
      * resolution / -- the first QUALITY_LADDER step at which a short real trial of
        frame rate      filters (White Balance + CLAHE, the heaviest built-in load) feeding
                        the real encoder runs TRIAL_HEADROOM x faster than needed
    Assumes a 16:9 source. The user can still override every setting afterwards.
    """
    cpu_threads = os.cpu_count() or 4
    opencv_threads = max(1, min(4, cpu_threads // 4))
    cv2.setNumThreads(opencv_threads)

    hw_encoders = [n for n in AUTO_ENCODER_ORDER if encoder_works(*ENCODERS[n])]
    encoder = hw_encoders[0] if hw_encoders else "Software"
    set_auto_encoder(encoder)           # "Auto" now resolves without probing again

    cpu_ms = benchmark_filters(False)
    gpu_name, gpu_ms = None, None
    if cv2.ocl.haveOpenCL():
        cv2.ocl.setUseOpenCL(True)
        if cv2.ocl.useOpenCL():
            gpu_name = cv2.ocl.Device.getDefault().name()
            gpu_ms = benchmark_filters(True)

    # When the CPU must also encode, the GPU is worth it even if merely comparable,
    # because it takes the filter load off the cores the encoder needs.
    margin = 1.2 if encoder == "Software" else 0.9
    gpu_filters = gpu_ms is not None and gpu_ms < cpu_ms * margin

    trials, tried = {}, []
    choice = None
    for res, fps in QUALITY_LADDER:
        if res not in trials:
            trials[res] = trial_pipeline(encoder, res, gpu_filters)
        rate, filter_ms = trials[res]
        ok = rate >= TRIAL_HEADROOM * fps and filter_ms <= 0.5 * 1000.0 / fps
        tried.append(f"{res}@{fps}: sustained {rate:.0f} FPS, filters {filter_ms:.1f} ms "
                     f"-> {'OK' if ok else 'too slow'}")
        if ok:
            choice = (res, fps)
            break

    warnings = []
    if not hw_encoders:
        warnings.append("No hardware encoder found -- encoding on the CPU. "
                        "Updating the graphics driver may fix this.")
    if choice is None:
        choice = QUALITY_LADDER[-1]
        warnings.append("Even the lowest setting does not fit comfortably -- "
                        "turn filters off or close other programs.")
    elif choice != QUALITY_LADDER[0]:
        warnings.append("Reduced from 720p @ 30 FPS to fit this computer.")

    return {
        "cpu_threads": cpu_threads, "opencv_threads": opencv_threads,
        "hw_encoders": hw_encoders, "encoder": encoder,
        "decoder": "Auto" if hw_encoders else "Software",
        "gpu_name": gpu_name, "cpu_ms": cpu_ms, "gpu_ms": gpu_ms, "gpu_filters": gpu_filters,
        "resolution": choice[0], "output_fps": choice[1],
        "tried": tried, "warnings": warnings,
    }


def describe_profile(p):
    """Human-readable summary of a detect_hardware() result."""
    lines = [f"CPU: {p['cpu_threads']} threads (OpenCV uses {p['opencv_threads']})",
             f"GPU: {p['gpu_name'] or 'no OpenCL device'}",
             f"Encoder: {p['encoder']}"
             + (f"  (found: {', '.join(p['hw_encoders'])})" if p["hw_encoders"] else "")]
    if p["gpu_ms"] is not None:
        lines.append(f"Filters: GPU {p['gpu_ms']:.1f} ms vs CPU {p['cpu_ms']:.1f} ms "
                     f"-> {'GPU' if p['gpu_filters'] else 'CPU'}")
    else:
        lines.append(f"Filters: CPU {p['cpu_ms']:.1f} ms")
    lines.append(f"Output: {p['resolution']} @ {p['output_fps']} FPS")
    return "\n".join(lines + [f"! {w}" for w in p["warnings"]])
