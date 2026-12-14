import os
import re
import subprocess
import threading
import time
from collections import deque

import cv2
import numpy as np

from utils import (DEFAULT_OUTPUT_FPS, HWACCEL, close_process, drain_pipe,
                   find_gstreamer_path, fit_to, parse_port, report_child_failure,
                   resolve_encoder, start_recorder)

class FFmpegFrameReader:
    """Read decoded BGR frames from an FFmpeg subprocess we drive ourselves.

    cv2.VideoCapture buffers roughly 0.6s on live network sources and ignores FFmpeg's
    low-latency options however they are passed (OPENCV_FFMPEG_CAPTURE_OPTIONS included).
    Driving FFmpeg directly, with -fflags nobuffer / -flags low_delay / tiny probesize,
    measured ~110ms of ingest latency against ~600ms through VideoCapture on the same
    stream -- by far the largest single latency saving available in this pipeline.
    """

    LOW_LATENCY = ["-fflags", "nobuffer", "-flags", "low_delay",
                   "-probesize", "32", "-analyzeduration", "0"]

    def __init__(self, url, extra_input=()):
        self.url = url
        self.extra_input = list(extra_input)
        self.proc = None
        self.width = None
        self.height = None
        self.frame_bytes = 0
        self.tail = deque(maxlen=25)

    def open(self, timeout=15.0):
        """Start FFmpeg and wait until it reports the decoded frame geometry."""
        cmd = ["ffmpeg", "-nostats", *self.LOW_LATENCY, *self.extra_input,
               "-i", self.url, "-f", "rawvideo", "-pix_fmt", "bgr24",
               "-fps_mode", "passthrough", "-"]
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except Exception as e:
            print(f"Failed to start FFmpeg reader: {e}")
            return False

        found = {}

        def watch(line):
            if "wh" not in found:
                m = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", line)
                if m:
                    found["wh"] = (int(m.group(1)), int(m.group(2)))

        self.tail = drain_pipe(self.proc.stderr, on_line=watch)

        deadline = time.time() + timeout
        while time.time() < deadline and "wh" not in found:
            if self.proc.poll() is not None:
                break
            time.sleep(0.02)

        if "wh" not in found:
            print(f"Error: FFmpeg could not open '{self.url}'.")
            report_child_failure("ffmpeg-in", self.proc, self.tail)
            close_process(self.proc, grace=0)
            self.proc = None
            return False

        self.width, self.height = found["wh"]
        self.frame_bytes = self.width * self.height * 3
        print(f"Ingesting {self.width}x{self.height} via FFmpeg (low-latency mode)")
        return True

    def read(self):
        """Return the next frame as a writable HxWx3 BGR array, or None at end of stream."""
        if self.proc is None or self.proc.stdout is None:
            return None
        buf = bytearray(self.frame_bytes)
        view = memoryview(buf)
        filled = 0
        while filled < self.frame_bytes:
            try:
                n = self.proc.stdout.readinto(view[filled:])
            except (OSError, ValueError):
                return None
            if not n:
                return None
            filled += n
        return np.frombuffer(buf, np.uint8).reshape(self.height, self.width, 3)

    def release(self):
        if self.proc:
            close_process(self.proc, grace=0)
            self.proc = None

# --- Thread 3: Video Transmission ---
class VideoOutputThread(threading.Thread):
    def __init__(self, dest_port, encoder, output_queue, stats_callback, record_enabled=False,
                 record_mode="Processed", forward_enabled=True, output_fps=DEFAULT_OUTPUT_FPS):
        super().__init__(daemon=True)
        self.dest_port = dest_port
        self.output_fps = output_fps
        self.encoder = encoder
        self.output_queue = output_queue
        self.stats_callback = stats_callback
        self.record_enabled = record_enabled
        self.record_mode = record_mode
        self.forward_enabled = forward_enabled
        self.running = True
        self.ffmpeg_process = None
        self.ffmpeg_tail = deque()
        self.record_process = None
        self.record_tail = deque()
        self.frame_size = None

    def run(self):
        """Emit frames to FFmpeg on a true constant-rate cadence.

        FFmpeg is told the stream is CFR at self.output_fps, so it stamps every frame
        exactly 1/fps apart no matter when it actually arrives. Simply forwarding frames
        as they turn up therefore makes RTP timestamps advance slower than real time
        whenever the pipeline runs below that rate, and the receiver's media clock falls
        progressively further behind -- measured at +16.5% of elapsed time at 25 FPS,
        i.e. unbounded, ever-growing delay in QGroundControl.

        Pacing the writer instead -- repeating the newest frame when starved, skipping
        stale ones when the source runs fast -- makes the declared rate honest and locks
        the media clock to the wall clock.
        """
        port = parse_port(self.dest_port)
        if port is None:
            print(f"Error: '{self.dest_port}' is not a valid destination port (expected 1-65535).")
            return

        frame_period = 1.0 / self.output_fps
        latest = None
        next_send = None
        window_start = None
        window_recv = 0

        while self.running:
            now = time.perf_counter()
            wait = frame_period if next_send is None else max(0.0, next_send - now)
            frame = self.output_queue.get(timeout=min(wait, frame_period) or 0.001)

            if frame is not None:
                if self.frame_size is None:
                    if not self.start_stream(frame, port):
                        return
                    next_send = window_start = time.perf_counter()
                # Keep the array, not a bytes copy: .tobytes() would duplicate ~6 MB per
                # frame (187 MB/s at 1080p30) for nothing. FFmpeg's stdin takes the buffer
                # directly, and holding the array alive keeps that memoryview valid.
                latest = np.ascontiguousarray(fit_to(frame, self.frame_size))
                window_recv += 1

            if latest is None or next_send is None:
                continue

            now = time.perf_counter()
            if now < next_send:
                continue                      # not due yet -- keep draining for a fresher frame

            if now - window_start >= 5.0:
                self.report_source_rate(window_recv / (now - window_start))
                window_start, window_recv = now, 0

            if not self.send(latest):
                break

            next_send += frame_period
            # If we fell badly behind (encoder stall, machine hiccup), resync rather than
            # bursting a catch-up flood that would spike latency all over again.
            if time.perf_counter() - next_send > 0.5:
                next_send = time.perf_counter() + frame_period

        self.cleanup()

    def start_stream(self, frame, port):
        """Lock the stream geometry to the first frame, then start FFmpeg and recording.

        The geometry has to be fixed: FFmpeg is fed headerless rawvideo, so a mid-stream
        size change would desync every frame that followed it.
        """
        h, w = frame.shape[:2]
        # Force even dimensions to prevent YUV420p chroma subsampling corruption at edges
        w = w - (w % 2)
        h = h - (h % 2)
        self.frame_size = (w, h)
        if self.forward_enabled:
            print(f"Forwarding frame to QGroundControl on UDP port {port}")
            enc_codec, enc_opts = resolve_encoder(self.encoder)
            if not self.start_ffmpeg(port, enc_codec, enc_opts, w, h):
                return False
        if self.record_enabled and self.record_mode == "Processed":
            self.record_process, self.record_tail, rec_file = start_recorder(
                w, h, self.encoder, "processed", fps=self.output_fps)
            if rec_file:
                self.stats_callback("rec_status", f"Recording: {os.path.basename(rec_file)}")
        return True

    def set_recording(self, enabled, mode="Processed"):
        self.record_enabled = enabled
        self.record_mode = mode
        if not enabled and self.record_process:
            close_process(self.record_process, self.record_tail, "ffmpeg-rec")
            self.record_process = None
            self.stats_callback("rec_status", "Recording: Inactive")
        elif enabled and self.record_mode == "Processed" and self.record_process is None and self.frame_size is not None:
            w, h = self.frame_size
            self.record_process, self.record_tail, rec_file = start_recorder(
                w, h, self.encoder, "processed", fps=self.output_fps)
            if rec_file:
                self.stats_callback("rec_status", f"Recording: {os.path.basename(rec_file)}")

    def send(self, frame):
        """Write one frame to the stream and, if active, the recorder. False if the
        stream pipe died and the thread should stop."""
        if self.forward_enabled and self.ffmpeg_process:
            try:
                self.ffmpeg_process.stdin.write(frame.data)
            except OSError:
                print("FFmpeg streaming pipe closed.")
                return False

        if self.record_process:
            try:
                self.record_process.stdin.write(frame.data)
            except OSError:
                print("Recorder pipe closed; stopping local archive.")
                report_child_failure("ffmpeg-rec", self.record_process, self.record_tail)
                self.record_process = None
                self.stats_callback("rec_status", "Recording: Error")
        return True

    def report_source_rate(self, src_fps):
        """Warn when the pipeline is running meaningfully below the stream rate.

        The rate is measured by counting arrivals, not repeated sends: two unsynchronized
        30 Hz clocks beat against each other, so even a source keeping up perfectly lands
        ~18% of sends just before a frame arrives. Inferring the rate from repeats reports
        a healthy 30 FPS feed as 24 FPS.
        """
        if src_fps < self.output_fps * 0.9:
            print(f"Note: source delivering ~{src_fps:.1f} FPS, below the "
                  f"{self.output_fps} FPS stream rate; frames are being repeated "
                  f"to hold cadence (stream stays real-time).")

    def on_ffmpeg_progress(self, line):
        """Report the true encoded network bitrate straight from FFmpeg's -progress feed.

        Measuring the rawvideo bytes written into the pipe instead would report the
        uncompressed throughput (hundreds of Mbps), not what actually hits the tether.
        """
        if not line.startswith("bitrate="):
            return
        value = line.split("=", 1)[1].strip()
        if not value.endswith("kbits/s"):   # FFmpeg emits "N/A" until the first frames land
            return
        try:
            kbps = float(value[:-len("kbits/s")])
        except ValueError:
            return
        self.stats_callback("bitrate", f"{kbps / 1000.0:.2f} Mbps")

    def start_ffmpeg(self, port, enc_codec, enc_opts, width, height):
        ffmpeg_cmd = [
            "ffmpeg", "-y",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{width}x{height}",
            "-r", str(self.output_fps),
            "-i", "-",
            "-c:v", enc_codec,
            *enc_opts,
            # Without this libx264 infers yuv444p from bgr24 input and emits a High 4:4:4
            # stream that QGroundControl and most hardware decoders refuse to play.
            "-pix_fmt", "yuv420p",
            # One keyframe per second. The default GOP is 250 frames (~8s), so a receiver
            # joining late -- or recovering from tether packet loss -- would sit frozen or
            # garbled for up to 8 seconds waiting on the next IDR.
            "-g", str(self.output_fps),
            # Don't let the RTP muxer hold packets back (default muxdelay is 0.7s).
            "-muxdelay", "0", "-max_delay", "0",
            # Prepend SPS/PPS extradata to every keyframe so QGroundControl immediately syncs
            # without green/blurred macroblocks upon connection or packet recovery.
            "-bsf:v", "dump_extra",
            "-an",
            "-nostats", "-progress", "pipe:1",
            "-f", "rtp",
            f"rtp://127.0.0.1:{port}?pkt_size=1200"
        ]
        try:
            self.ffmpeg_process = subprocess.Popen(
                ffmpeg_cmd, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            drain_pipe(self.ffmpeg_process.stdout, on_line=self.on_ffmpeg_progress)
            self.ffmpeg_tail = drain_pipe(self.ffmpeg_process.stderr)
            print(f"Streaming {width}x{height} {enc_codec} to rtp://127.0.0.1:{port}")
            return True
        except Exception as e:
            print(f"Failed to start FFmpeg streaming: {e}")
            self.running = False
            return False

    def set_forwarding(self, enabled):
        """Enable or disable RTP forwarding while the thread is running."""
        if self.forward_enabled == enabled:
            return
        self.forward_enabled = enabled
        if enabled:
            # Start RTP forwarding
            if self.frame_size is None:
                print("Forwarding enabled; waiting for first frame to start FFmpeg.")
                return
            if self.ffmpeg_process is None:
                port = parse_port(self.dest_port)
                if port is None:
                    print(
                        f"Error: '{self.dest_port}' is not a valid destination port "
                        "(expected 1-65535)."
                    )
                    self.forward_enabled = False
                    return
                w, h = self.frame_size
                enc_codec, enc_opts = resolve_encoder(self.encoder)
                print(f"Forwarding enabled → UDP port {port}")
                if not self.start_ffmpeg(
                    port,
                    enc_codec,
                    enc_opts,
                    w,
                    h
                ):
                    self.forward_enabled = False
        else:
            # Stop RTP forwarding
            print("Forwarding disabled.")
            if self.ffmpeg_process:
                close_process(
                    self.ffmpeg_process,
                    self.ffmpeg_tail,
                    "ffmpeg-rtp"
                )
                self.ffmpeg_process = None
                self.ffmpeg_tail = deque()

    def cleanup(self):
        close_process(self.ffmpeg_process, self.ffmpeg_tail, "ffmpeg-rtp")
        self.ffmpeg_process = None
        close_process(self.record_process, self.record_tail, "ffmpeg-rec")
        self.record_process = None
        self.stats_callback("rec_status", "Recording: Inactive")

# --- Thread 1: Video Capture ---
class VideoInputThread(threading.Thread):
    def __init__(self, source_type, source_path, decoder, input_queue, stats_callback,
                 encoder="Software", record_raw=False):
        super().__init__(daemon=True)
        self.source_type = source_type
        self.source_path = source_path
        self.decoder = decoder
        self.input_queue = input_queue
        self.stats_callback = stats_callback
        self.encoder = encoder
        self.record_raw = record_raw
        self.running = True
        self.gst_process = None
        self.gst_tail = deque()
        self.record_process = None
        self.record_tail = deque()
        self.raw_size = None
        self.reader = None

    def run(self):
        opened = self.open_source()
        if opened is None:
            self.cleanup()
            return
        cap, fps_target = opened
        try:
            self.capture_loop(cap, fps_target)
        finally:
            self.cleanup(cap)

    def open_source(self):
        """Resolve the configured source. Returns (cap, fps_target), or None on failure.

        Local files use OpenCV, which handles seeking so playback can loop. Live network
        sources instead set self.reader (FFmpeg direct) and return cap=None, because
        cv2.VideoCapture buffers ~0.6s on them -- see FFmpegFrameReader.
        """
        if self.source_type == "Video_File":
            if self.decoder == "Software":
                cap = cv2.VideoCapture(self.source_path)
            else:
                cap = cv2.VideoCapture(self.source_path, cv2.CAP_FFMPEG,
                                       [cv2.CAP_PROP_HW_ACCELERATION,
                                        cv2.VIDEO_ACCELERATION_ANY])
            if not cap.isOpened():
                print(f"Error: could not open video file '{self.source_path}'.")
                return None
            file_fps = cap.get(cv2.CAP_PROP_FPS)
            return cap, (file_fps if file_fps > 0 else 30.0)

        if self.source_type == "UDP H264":
            url = self.launch_gst_bridge()
            if url is None:
                return None
        else:
            print(f"Configuring RTSP source... to {self.source_path}")
            url = self.source_path

        self.reader = FFmpegFrameReader(url, HWACCEL.get(self.decoder, []))
        if not self.reader.open():
            self.reader = None
            return None
        return None, 30.0

    def launch_gst_bridge(self):
        """Start the GStreamer RTP->MPEG-TS bridge; returns its loopback URL, or None.

        FFmpeg ingests raw RTP poorly without an SDP, so GStreamer depayloads the
        incoming stream and republishes it as MPEG-TS on the next port up.
        """
        listen_port = parse_port(self.source_path)
        if listen_port is None:
            print(f"Error: '{self.source_path}' is not a valid UDP port (expected 1-65535).")
            return None
        if listen_port == 65535:
            print("Error: UDP port must be below 65535 (the bridge needs port+1).")
            return None
        bridge_port = listen_port + 1

        gst_executable = find_gstreamer_path()
        if not gst_executable:
            print("Error: Could not find GStreamer installation on this PC. Please verify it is installed.")
            return None

        print(f"Bridging RTP/H264 on udp:{listen_port} -> MPEG-TS on udp:{bridge_port}")
        print(f"  using {gst_executable}")
        gst_cmd = [
            gst_executable, "-q",
            "udpsrc", f"port={listen_port}",
            # Full caps are mandatory: rtpjitterbuffer/rtph264depay cannot negotiate
            # without media, clock-rate and encoding-name.
            "caps=application/x-rtp,media=(string)video,clock-rate=(int)90000,encoding-name=(string)H264",
            # Shallow jitter buffer: it is pure added latency on a short tether run.
            # Raise it only if packet reordering causes visible tearing.
            "!", "rtpjitterbuffer", "latency=20",
            "!", "rtph264depay",
            "!", "h264parse",
            "!", "mpegtsmux",
            "!", "udpsink", "host=127.0.0.1", f"port={bridge_port}"
        ]

        try:
            self.gst_process = subprocess.Popen(
                gst_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            )
            self.gst_tail = drain_pipe(self.gst_process.stderr)
            time.sleep(0.5)         # let GStreamer bind the port before FFmpeg connects
            if self.gst_process.poll() is not None:
                report_child_failure("gstreamer", self.gst_process, self.gst_tail)
                return None
        except Exception as e:
            print(f"Error launching background GStreamer process: {e}")
            return None

        return f"udp://127.0.0.1:{bridge_port}?overrun_nonfatal=1&fifo_size=50000000"

    def read_frame(self, cap):
        """Next frame from whichever backend this source uses, or None."""
        if cap is not None:
            ok, frame = cap.read()
            return frame if ok else None
        return self.reader.read() if self.reader else None

    def capture_loop(self, cap, fps_target):
        time_per_frame = 1.0 / fps_target
        last_time = time.time()
        frame_count = 0
        read_failures = 0
        # File playback clock: frame n is due at clock_start + n * time_per_frame.
        clock_start = time.perf_counter()
        frame_index = 0

        while self.running:
            if cap is not None:
                frame_index = self.pace_file(cap, clock_start, frame_index, time_per_frame)
            frame = self.read_frame(cap)

            if frame is None:
                if cap is not None:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)     # loop the file
                    clock_start, frame_index = time.perf_counter(), 0
                    continue
                read_failures += 1
                if read_failures % 500 == 0:
                    print(f"Warning: {read_failures} consecutive empty reads from {self.source_type} source.")
                time.sleep(0.01)
                continue
            read_failures = 0
            frame_index += 1

            if self.record_raw:
                self.write_raw(frame)

            self.input_queue.put(frame)
            frame_count += 1

            now = time.time()
            if now - last_time >= 1.0:
                self.stats_callback("input_fps", f"{frame_count / (now - last_time):.1f} FPS")
                frame_count = 0
                last_time = now


    @staticmethod
    def pace_file(cap, clock_start, frame_index, time_per_frame):
        """Hold file playback to real time. Returns the updated frame index.

        Files have no natural clock (live sources arrive at their own pace). Sleeping a
        fixed interval per frame played a 59.94 FPS file at 0.55x -- slow motion --
        because Windows' sleep() under Python < 3.11 rounds up to ~15.6 ms steps, so
        every 16.7 ms frame took ~30 ms. Pacing against an absolute timeline instead
        makes an oversleep self-correcting (the next frame is simply read at once), and
        when the computer genuinely cannot keep up, whole frames are skipped with grab()
        -- no colour conversion -- so the video stays real time rather than slowing down.
        """
        due = clock_start + frame_index * time_per_frame
        now = time.perf_counter()
        if now < due:
            time.sleep(due - now)
            return frame_index
        for _ in range(int((now - due) / time_per_frame)):
            if not cap.grab():
                break                   # end of file: the next read loops it
            frame_index += 1
        return frame_index

    def set_recording(self, enabled):
        self.record_raw = enabled
        if not enabled and self.record_process:
            close_process(self.record_process, self.record_tail, "ffmpeg-raw")
            self.record_process = None
            self.stats_callback("rec_status", "Recording: Inactive")

    def write_raw(self, frame):
        """Archive the untouched source frame ("Raw Original" recording mode)."""
        if self.record_process is None:
            h, w = frame.shape[:2]
            self.record_process, self.record_tail, rec_file = start_recorder(
                w, h, self.encoder, "raw", fps=None)   # arrives at the camera's rate
            if self.record_process is None:
                self.record_raw = False
                self.stats_callback("rec_status", "Recording: Failed to start")
                return
            self.raw_size = (w, h)
            if rec_file:
                self.stats_callback("rec_status", f"Recording: {os.path.basename(rec_file)}")
        try:
            frame = np.ascontiguousarray(fit_to(frame, self.raw_size))
            self.record_process.stdin.write(frame.data)
        except OSError:
            print("Raw recorder pipe closed; stopping raw archive.")
            report_child_failure("ffmpeg-raw", self.record_process, self.record_tail)
            self.record_process = None
            self.record_raw = False
            self.stats_callback("rec_status", "Recording: Error")

    def cleanup(self, cap=None):
        if cap is not None:
            cap.release()
        if self.reader:
            self.reader.release()
            self.reader = None
        close_process(self.record_process, self.record_tail, "ffmpeg-raw")
        self.record_process = None
        if self.gst_process:
            # gst-launch never exits on its own -- go straight to terminate
            close_process(self.gst_process, grace=0)
            self.gst_process = None
        self.stats_callback("rec_status", "Recording: Inactive")