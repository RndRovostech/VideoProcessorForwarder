import threading
import time
import os
import cv2
import numpy as np
from utils import output_size, DEFAULT_OUTPUT_FPS

PREVIEW_FPS = 10  # GUI preview throttled to this many frames per second
# --- Thread 2: Dedicated Video Processing Thread ---
class VideoProcessingThread(threading.Thread):
    def __init__(self, input_queue, output_queue, config, stats_callback, preview_signal):
        super().__init__(daemon=True)
        self.input_queue = input_queue
        self.output_queue = output_queue
        self.config = config
        self.stats_callback = stats_callback
        self.preview_signal = preview_signal
        self.running = True
        self.snapshot_request = None

        self.clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8,8))

        # White balance gains are measured every WB_UPDATE_EVERY frames and applied as a
        # lookup table in between -- the colour cast of the water changes slowly.
        self.wb_lut = None
        self.wb_counter = 0

        if self.config.get("gpu_filters", True) and cv2.ocl.useOpenCL():
            print(f"Filters running on GPU via OpenCL: {cv2.ocl.Device.getDefault().name()}")
        else:
            print("Filters running on CPU.")

    WB_UPDATE_EVERY = 10
    WB_MAX_GAIN = 3.0       # stops a nearly absent red channel being amplified into noise

    def fast_white_balance(self, frame):
        """Grayworld white balance: scale each channel so their averages match.

        Unlike cv2.xphoto's grayworld, which darkens the picture by pulling the strong
        channels down to the weakest, this keeps the overall brightness. Works on numpy
        arrays and on cv2.UMat (GPU) alike. The averages come from a 160x90 thumbnail,
        which is as accurate as the full frame for a global colour cast.
        """
        self.wb_counter = (self.wb_counter + 1) % self.WB_UPDATE_EVERY
        if self.wb_lut is None or self.wb_counter == 0:
            thumb = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
            means = cv2.mean(thumb)[:3]
            gray = sum(means) / 3.0
            ramp = np.arange(256, dtype=np.float32)
            self.wb_lut = np.dstack([
                np.clip(ramp * min(gray / max(m, 1.0), self.WB_MAX_GAIN), 0, 255)
                for m in means]).astype(np.uint8)
        return cv2.LUT(frame, self.wb_lut)

    def request_snapshot(self, target_dir, callback=None, depth=None):
        """Schedule an instant snapshot capture on the very next processed frame with 0ms latency."""
        self.snapshot_request = (target_dir, callback, depth)

    def apply_filters(self, frame):
        """### ADD YOUR OWN IMAGE PROCESSING HERE ###

        This is the one method you need to touch to change what the video looks like.

        Args:
            frame: an OpenCV BGR image, numpy uint8 array of shape (height, width, 3).
                   Exactly what cv2.imread() or cap.read() gives you.

        Returns:
            A BGR uint8 frame. Return a new array or modify and return the one you were
            given -- both are fine.

        Rules that matter:
          1. Stay BGR uint8 with 3 channels. If you convert to grayscale, HSV or LAB,
             convert back before returning, or the encoder will reject the frame.
          2. Keep the size consistent. The stream geometry locks to the first frame, so
             a later size change is rescaled back and wastes work.
          3. Watch the clock. Check "Processing Overhead" in the window: stay under
             33 ms to hold 30 FPS. Slower is not fatal -- frames get dropped, not
             queued -- but the video gets choppy.
          4. This runs on a worker thread. Do not touch Qt widgets from here; use
             self.stats_callback(...) to report numbers to the GUI instead.
          5. Build expensive objects once in __init__, not per frame (see self.clahe).
          6. Inside this method `f` may be a cv2.UMat (the frame on the GPU). Plain
             OpenCV calls work on it unchanged, but numpy indexing such as f[:, :, 0]
             does not -- use cv2.split / cv2.merge, or call f.get() to get numpy back.
        """
        # Upload once, run every filter on the GPU, download once at the end: the
        # copies are the expensive part, so never bounce to the CPU between filters.
        use_gpu = self.config.get("gpu_filters", True) and cv2.ocl.useOpenCL()
        f = cv2.UMat(frame) if use_gpu else frame

        # Scale first when shrinking, so every later filter works on fewer pixels.
        # Upscaling (1080p from a smaller camera) is left to the end for the same reason.
        h, w = frame.shape[:2]
        size = output_size(w, h, self.config.get("resolution", "Native"))
        upscale = size[1] > h
        if size != (w, h) and not upscale:
            f = cv2.resize(f, size, interpolation=cv2.INTER_AREA)

        if self.config["white_balance"]:
            f = self.fast_white_balance(f)

        if self.config["clahe"]:
            # CLAHE on the luma of YCrCb: visually close to LAB's L, about 2x cheaper
            y, cr, cb = cv2.split(cv2.cvtColor(f, cv2.COLOR_BGR2YCrCb))
            y = self.clahe.apply(y)
            f = cv2.cvtColor(cv2.merge((y, cr, cb)), cv2.COLOR_YCrCb2BGR)

        if upscale:
            f = cv2.resize(f, size, interpolation=cv2.INTER_LINEAR)

        # --- your own stages go here ---

        # The encoder needs a numpy array, so bring the frame back from the GPU
        return f.get() if isinstance(f, cv2.UMat) else f

    def run(self):
        last_dropped = -1
        last_preview = 0.0
        last_proc_stats = time.time()
        proc_frame_count = 0
        preview_interval = 1.0 / PREVIEW_FPS
        next_due = 0.0
        while self.running:
            frame = self.input_queue.get(timeout=0.1)
            if frame is None:
                continue

            # Only process as many frames as will be sent. A 60 FPS camera on a 30 FPS
            # stream would otherwise have every other frame filtered and then thrown away.
            # The quarter-period tolerance stops arrival jitter skipping frames at 30-on-30.
            interval = 1.0 / self.config.get("output_fps", DEFAULT_OUTPUT_FPS)
            now = time.perf_counter()
            if now < next_due - interval * 0.25:
                continue
            next_due = max(next_due + interval, now - interval)

            # Normalize odd source formats to 3-channel BGR before any filter sees them
            if frame.ndim == 2:
                frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
            elif frame.shape[2] == 4:
                frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)

            start_time = time.perf_counter()
            frame = self.apply_filters(frame)
            proc_time_ms = (time.perf_counter() - start_time) * 1000.0
            self.stats_callback("proc_time", f"{proc_time_ms:.1f} ms")

            proc_frame_count += 1
            now_time = time.time()
            if now_time - last_proc_stats >= 1.0:
                self.stats_callback("proc_fps", f"{proc_frame_count / (now_time - last_proc_stats):.1f} FPS")
                proc_frame_count = 0
                last_proc_stats = now_time

            # Capture snapshot immediately on this exact live frame (0ms latency, clean frame)
            if self.snapshot_request is not None:
                target_dir, cb, depth_val = self.snapshot_request
                self.snapshot_request = None
                snap_frame = frame.copy()

                def _save_snap(img, sdir, callback, depth):
                    try:
                        os.makedirs(sdir, exist_ok=True)
                        ts = time.strftime("%Y%m%d_%H%M%S")
                        ms = int((time.time() % 1) * 1000)
                        depth_str = f"_depth_{depth:.2f}m" if depth is not None else ""
                        fname = f"ROV_Capture_{ts}_{ms:03d}{depth_str}.jpg"
                        fpath = os.path.join(sdir, fname)
                        if cv2.imwrite(fpath, img, [cv2.IMWRITE_JPEG_QUALITY, 95]):
                            print(f"Snapshot saved: {fpath}")
                            if callback:
                                callback("capture_status", fname)
                        else:
                            print(f"Failed to write snapshot: {fpath}")
                            if callback:
                                callback("capture_status", "Save failed")
                    except Exception as ex:
                        print(f"Error saving snapshot: {ex}")
                        if callback:
                            callback("capture_status", "Error saving")

                threading.Thread(target=_save_snap, args=(snap_frame, target_dir, cb, depth_val), daemon=True).start()

            # Push to transmitter, then report end-to-end loss across both stages
            self.output_queue.put(frame)
            total_dropped = self.input_queue.dropped + self.output_queue.dropped
            if total_dropped != last_dropped:
                last_dropped = total_dropped
                self.stats_callback("dropped", str(total_dropped))

            # Send back to GUI Thread via safe Signal.
            # Throttled: emitting all 30 FPS of 1080p frames outruns the Qt event loop
            # and the queued-signal backlog grows without bound.
            now = time.perf_counter()
            if now - last_preview >= preview_interval:
                last_preview = now
                self.preview_signal.emit(frame)