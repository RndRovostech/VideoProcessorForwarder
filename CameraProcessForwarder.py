import ctypes
import os
import sys
import threading

import cv2
import numpy as np
from PyQt5.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
                             QLabel, QLineEdit, QComboBox, QPushButton, QGroupBox, QCheckBox)
from PyQt5.QtCore import pyqtSignal, Qt
from PyQt5.QtGui import QImage, QPixmap, QIcon

from utils import DEFAULT_OUTPUT_FPS, FPS_CHOICES, RESOLUTIONS, get_app_dir, resource_path
from VideoStreamHelper import VideoInputThread, VideoOutputThread
from VideoProcessing import VideoProcessingThread
from frame_queue import FrameQueue
from hardware_profile import detect_hardware, describe_profile

APP_ICON = os.path.join("images", "AppIcon.ico")
APP_ID = "Rovostech.VideoProcessorForwarder"   # see the taskbar note in __main__


def load_app_icon():
    """Return the application icon, or an empty QIcon if the file is missing."""
    path = resource_path(APP_ICON)
    if os.path.exists(path):
        return QIcon(path)
    # Not fatal -- the app just falls back to the default Qt icon.
    print("Warning: app icon not found at %s (using the default)." % path)
    return QIcon()

# --- Main Application Logic & GUI ---
class ROVProcessorApp(QWidget):
    stats_updated = pyqtSignal(str, str)
    preview_updated = pyqtSignal(np.ndarray)
    hardware_detected = pyqtSignal(object)

    def __init__(self):
        super().__init__()

        self.input_queue = FrameQueue(maxsize=3)
        self.output_queue = FrameQueue(maxsize=3)
        self.input_thread = None
        self.process_thread = None
        self.output_thread = None
        self.processing_active = False
        self.latest_frame = None
        self.capture_dir = os.path.join(get_app_dir(), "captures")
        # self.record_dir = os.path.join(get_app_dir(), "videos")


        self.proc_config = {
            "resolution": "720p",   # caps output at 720p; never upscales
            "output_fps": DEFAULT_OUTPUT_FPS,
            "white_balance": False,
            "clahe": False,
            "gpu_filters": True,
            "record_enabled": False,
            "record_mode": "Processed",
            "source_type": "Video_File"
        }

        self.default_sources = {
            "Video_File": "./UnderwaterVideoPlayback720.mp4",
            "RTSP": "rtsp://192.168.2.160:774",
            "UDP H264": "5000"
        }

        self.hardware_profile = None

        self.initUI()

        self.stats_updated.connect(self.update_stats_label)
        self.preview_updated.connect(self.update_preview_window)
        self.hardware_detected.connect(self.apply_hardware_profile)
        self.start_hardware_detection()

    def initUI(self):
        self.setWindowTitle("Rovostech Video Processor Forwarder")
        self.resize(720, 900)
        main_layout = QHBoxLayout()

        # --- LEFT PANEL ---
        left_panel = QVBoxLayout()

        src_group = QGroupBox("Source Selection")
        src_layout = QVBoxLayout()
        self.source_type = QComboBox()
        self.source_type.addItems(["UDP H264", "RTSP", "Video_File"])
        self.source_input = QLineEdit("5000")
        src_layout.addWidget(QLabel("Type:"))
        src_layout.addWidget(self.source_type)
        src_layout.addWidget(QLabel("URI / Filepath / Port:"))
        src_layout.addWidget(self.source_input)
        src_group.setLayout(src_layout)
        left_panel.addWidget(src_group)

        hw_group = QGroupBox("Acceleration Selection")
        hw_layout = QHBoxLayout()
        self.decoder_select = QComboBox()
        self.decoder_select.addItems(["Auto", "NVDEC", "Intel", "Software"])
        self.encoder_select = QComboBox()
        self.encoder_select.addItems(["Auto", "NVENC", "Intel QSV", "AMD AMF", "Software"])
        hw_layout.addWidget(QLabel("Dec:"))
        hw_layout.addWidget(self.decoder_select)
        hw_layout.addWidget(QLabel("Enc:"))
        hw_layout.addWidget(self.encoder_select)
        hw_group.setLayout(hw_layout)
        left_panel.addWidget(hw_group)

        fmt_group = QGroupBox("Output Video")
        fmt_layout = QHBoxLayout()
        self.res_select = QComboBox()
        self.res_select.addItems(list(RESOLUTIONS))
        self.res_select.setCurrentText(self.proc_config["resolution"])
        self.res_select.setToolTip("Lower = lighter on the computer and the tether. "
                                   "Only 1080p ever upscales.")
        self.fps_select = QComboBox()
        self.fps_select.addItems([str(f) for f in FPS_CHOICES])
        self.fps_select.setCurrentText(str(self.proc_config["output_fps"]))
        fmt_layout.addWidget(QLabel("Resolution:"))
        fmt_layout.addWidget(self.res_select)
        fmt_layout.addWidget(QLabel("FPS:"))
        fmt_layout.addWidget(self.fps_select)
        fmt_group.setLayout(fmt_layout)
        left_panel.addWidget(fmt_group)

        proc_group = QGroupBox("Processing Filters")
        proc_layout = QVBoxLayout()
        self.chk_wb = QCheckBox("White Balance")
        self.chk_clahe = QCheckBox("CLAHE")
        # Copying frames to the GPU and back costs about what it saves at 720p on a fast
        # CPU; it pays off when the CPU is the bottleneck. Compare Processing Overhead.
        self.chk_gpu = QCheckBox("Run filters on GPU (OpenCL)")
        self.chk_gpu.setChecked(cv2.ocl.useOpenCL())
        self.chk_gpu.setEnabled(cv2.ocl.useOpenCL())
        proc_layout.addWidget(self.chk_wb)
        proc_layout.addWidget(self.chk_clahe)
        proc_layout.addWidget(self.chk_gpu)
        proc_group.setLayout(proc_layout)
        left_panel.addWidget(proc_group)

        rec_group = QGroupBox("Recording Options")
        rec_layout = QVBoxLayout()
        self.chk_record = QCheckBox("Enable Local Recording")
        self.rec_mode = QComboBox()
        self.rec_mode.addItems(["Processed", "Raw Original"])
        rec_layout.addWidget(self.chk_record)
        rec_layout.addWidget(QLabel("Mode:"))
        rec_layout.addWidget(self.rec_mode)
        rec_group.setLayout(rec_layout)
        left_panel.addWidget(rec_group)

        out_group = QGroupBox("Transmission Destination")
        out_layout = QVBoxLayout()
        self.dest_port = QLineEdit("5600")
        out_layout.addWidget(QLabel("QGroundControl UDP Port:"))
        out_layout.addWidget(self.dest_port)
        out_group.setLayout(out_layout)
        left_panel.addWidget(out_group)

        profile_group = QGroupBox("Hardware Profile (auto-detected)")
        profile_layout = QVBoxLayout()
        self.lbl_hw = QLabel("Not detected yet")
        self.lbl_hw.setWordWrap(True)
        self.lbl_hw.setStyleSheet("font-size: 11px;")
        self.btn_detect = QPushButton("Re-detect && apply best settings")
        self.btn_detect.clicked.connect(self.start_hardware_detection)
        profile_layout.addWidget(self.lbl_hw)
        profile_layout.addWidget(self.btn_detect)
        profile_group.setLayout(profile_layout)
        left_panel.addWidget(profile_group)

        self.btn_start = QPushButton("Start Processing Pipeline")
        self.btn_start.clicked.connect(self.toggle_pipelines)
        self.btn_start.setStyleSheet("font-weight: bold; background-color: #2e7d32; color: white; padding: 10px;")
        left_panel.addWidget(self.btn_start)

        self.btn_capture = QPushButton("📸 Capture Snapshot")
        self.btn_capture.clicked.connect(self.take_snapshot)
        self.btn_capture.setShortcut("Space")
        self.btn_capture.setToolTip("Capture current frame to captures/ folder (Shortcut: Space)")
        self.btn_capture.setStyleSheet("font-weight: bold; background-color: #1976d2; color: white; padding: 8px;")
        left_panel.addWidget(self.btn_capture)

        stats_group = QGroupBox("Diagnostic Telemetry")
        stats_layout = QVBoxLayout()
        self.lbl_in_fps = QLabel("Input Stream Rate: 0 FPS")
        self.lbl_proc_fps = QLabel("Processed Rate: 0 FPS")
        self.lbl_proc_time = QLabel("Processing Overhead: 0.0 ms")
        self.lbl_bitrate = QLabel("Network Bitrate: 0.00 Mbps")
        self.lbl_dropped = QLabel("Dropped Frames: 0")
        self.lbl_rec_status = QLabel("Recording: Inactive")
        self.lbl_capture_status = QLabel("Last Capture: None")
        stats_layout.addWidget(self.lbl_in_fps)
        stats_layout.addWidget(self.lbl_proc_fps)
        stats_layout.addWidget(self.lbl_proc_time)
        stats_layout.addWidget(self.lbl_bitrate)
        stats_layout.addWidget(self.lbl_dropped)
        stats_layout.addWidget(self.lbl_rec_status)
        stats_layout.addWidget(self.lbl_capture_status)
        stats_group.setLayout(stats_layout)
        left_panel.addWidget(stats_group)

        main_layout.addLayout(left_panel, 1)

        # --- RIGHT PANEL ---
        self.preview_label = QLabel("Video Stream Preview")
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setStyleSheet("background-color: black; border: 2px solid #333; color: white;")
        self.preview_label.setMinimumSize(480, 270)
        main_layout.addWidget(self.preview_label, 2)

        self.setLayout(main_layout)

        self.res_select.currentTextChanged.connect(self.sync_config)
        self.fps_select.currentTextChanged.connect(self.sync_config)
        self.chk_gpu.stateChanged.connect(self.sync_config)
        self.chk_wb.stateChanged.connect(self.sync_config)
        self.chk_clahe.stateChanged.connect(self.sync_config)
        self.chk_record.stateChanged.connect(self.sync_config)
        self.rec_mode.currentIndexChanged.connect(self.sync_config)
        self.source_type.currentTextChanged.connect(self.handle_source_type_change)

    def handle_source_type_change(self, selected_text):
        if selected_text in self.default_sources:
            self.source_input.setText(self.default_sources[selected_text])
        self.sync_config()

    def sync_config(self):
        self.proc_config["resolution"] = self.res_select.currentText()
        self.proc_config["output_fps"] = int(self.fps_select.currentText())
        self.proc_config["gpu_filters"] = self.chk_gpu.isChecked()
        self.proc_config["white_balance"] = self.chk_wb.isChecked()
        self.proc_config["clahe"] = self.chk_clahe.isChecked()
        self.proc_config["record_enabled"] = self.chk_record.isChecked()
        self.proc_config["record_mode"] = self.rec_mode.currentText()
        self.proc_config["source_type"] = self.source_type.currentText()

        # Dynamically toggle recording while pipeline is actively running
        if self.processing_active:
            rec_on = self.proc_config["record_enabled"]
            rec_mode = self.proc_config["record_mode"]
            if self.input_thread:
                self.input_thread.set_recording(rec_on and rec_mode == "Raw Original")
            if self.output_thread:
                self.output_thread.set_recording(rec_on and rec_mode == "Processed", rec_mode)

    def handle_thread_stats(self, stat_type, value):
        self.stats_updated.emit(stat_type, value)

    def update_stats_label(self, stat_type, value):
        if stat_type == "input_fps":
            self.lbl_in_fps.setText(f"Input Stream Rate: {value}")
        elif stat_type == "proc_fps":
            self.lbl_proc_fps.setText(f"Processed Rate: {value}")
        elif stat_type == "bitrate":
            self.lbl_bitrate.setText(f"Network Bitrate: {value}")
        elif stat_type == "proc_time":
            self.lbl_proc_time.setText(f"Processing Overhead: {value}")
        elif stat_type == "dropped":
            self.lbl_dropped.setText(f"Dropped Frames: {value}")
        elif stat_type == "rec_status":
            self.lbl_rec_status.setText(value)
        elif stat_type == "capture_status":
            self.lbl_capture_status.setText(f"Last Capture: {value}")

    def update_preview_window(self, frame):
        if frame is None or frame.size == 0:
            return

        self.latest_frame = frame

        if frame.ndim == 2:
            frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
        elif frame.shape[2] == 4:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)

        src_h, src_w = frame.shape[:2]
        box_w = max(self.preview_label.width(), 1)
        box_h = max(self.preview_label.height(), 1)

        # Fit inside the label without distorting the aspect ratio
        scale = min(box_w / src_w, box_h / src_h)
        target_w = max(int(src_w * scale), 1)
        target_h = max(int(src_h * scale), 1)

        small_frame = np.ascontiguousarray(
            cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_LINEAR))

        # Qt >= 5.14 reads BGR directly, saving a full-frame colour conversion
        if hasattr(QImage, "Format_BGR888"):
            q_img = QImage(small_frame.data, target_w, target_h, target_w * 3,
                           QImage.Format_BGR888)
        else:
            small_frame = np.ascontiguousarray(cv2.cvtColor(small_frame, cv2.COLOR_BGR2RGB))
            q_img = QImage(small_frame.data, target_w, target_h, target_w * 3,
                           QImage.Format_RGB888)
        self.preview_label.setPixmap(QPixmap.fromImage(q_img))

    def take_snapshot(self):
        """Request an instant snapshot directly from the video processing thread with 0ms latency."""
        if not self.processing_active or self.process_thread is None:
            self.lbl_capture_status.setText("Last Capture: Stream inactive")
            print("Capture failed: video stream is not running.")
            return

        self.process_thread.request_snapshot(self.capture_dir, self.handle_thread_stats)

    def stop_pipelines(self):
        """Signal every worker to stop and wait for them, so a restart never runs two
        producers against the same queues."""
        self.latest_frame = None
        self.lbl_rec_status.setText("Recording: Inactive")
        self.lbl_in_fps.setText("Input Stream Rate: 0 FPS")
        self.lbl_proc_fps.setText("Processed Rate: 0 FPS")
        for thread in (self.input_thread, self.process_thread, self.output_thread):
            if thread:
                thread.running = False
        for thread in (self.input_thread, self.process_thread, self.output_thread):
            if thread and thread.is_alive():
                thread.join(timeout=3.0)
                if thread.is_alive():
                    print(f"Warning: {type(thread).__name__} did not stop within 3s "
                          f"(likely blocked on a dead network read).")
        self.input_thread = None
        self.process_thread = None
        self.output_thread = None
        self.processing_active = False

    def toggle_pipelines(self):
        if self.processing_active:
            self.btn_start.setEnabled(False)
            try:
                self.stop_pipelines()
            finally:
                self.btn_start.setEnabled(True)

            self.preview_label.clear()
            self.preview_label.setText("Video Stream Preview")
            self.btn_start.setText("Start Processing Pipeline")
            self.btn_start.setStyleSheet("font-weight: bold; background-color: #2e7d32; color: white; padding: 10px;")
            self.btn_detect.setEnabled(True)
            self.res_select.setEnabled(True)
            self.fps_select.setEnabled(True)
        else:
            try:
                while self.input_queue.get(0.01) is not None: pass
            except Exception as e:
                print("Error: ", e)
            while self.output_queue.get(0.01) is not None: pass
            self.input_queue.reset_stats()
            self.output_queue.reset_stats()
            self.lbl_dropped.setText("Dropped Frames: 0")

            self.sync_config()
            self.processing_active = True

            record_enabled = self.proc_config["record_enabled"]
            record_mode = self.proc_config["record_mode"]

            self.input_thread = VideoInputThread(
                source_type=self.source_type.currentText(),
                source_path=self.source_input.text(),
                decoder=self.decoder_select.currentText(),
                input_queue=self.input_queue,
                stats_callback=self.handle_thread_stats,
                encoder=self.encoder_select.currentText(),
                # "Raw Original" is archived at the source, before any filter runs
                record_raw=record_enabled and record_mode == "Raw Original"
            )
            self.input_thread.start()

            self.process_thread = VideoProcessingThread(
                input_queue=self.input_queue,
                output_queue=self.output_queue,
                config=self.proc_config,
                stats_callback=self.handle_thread_stats,
                preview_signal=self.preview_updated
            )
            self.process_thread.start()

            self.output_thread = VideoOutputThread(
                dest_port=self.dest_port.text(),
                encoder=self.encoder_select.currentText(),
                output_queue=self.output_queue,
                stats_callback=self.handle_thread_stats,
                record_enabled=record_enabled,
                record_mode=record_mode,
                output_fps=self.proc_config["output_fps"]
            )
            self.output_thread.start()
            # The stream's size and rate are fixed when FFmpeg starts, and thread counts
            # must not change mid-stream: lock these until the pipeline is stopped.
            self.btn_detect.setEnabled(False)
            self.res_select.setEnabled(False)
            self.fps_select.setEnabled(False)

            self.btn_start.setText("Stop Processing Pipeline")
            self.btn_start.setStyleSheet("font-weight: bold; background-color: #c62828; color: white; padding: 10px;")

    def start_hardware_detection(self):
        """Measure this computer in the background, then apply the best settings.

        Runs off the GUI thread (it takes a few seconds: test encodes plus short
        pipeline trials) and is only allowed while the pipeline is stopped.
        """
        if self.processing_active:
            return
        self.btn_start.setEnabled(False)
        self.btn_detect.setEnabled(False)
        self.btn_start.setText("Detecting hardware...")
        self.lbl_hw.setText("Testing encoders and GPU, a few seconds...")

        def work():
            try:
                profile = detect_hardware()
            except Exception as e:
                print(f"Hardware detection failed: {e}")
                profile = None
            self.hardware_detected.emit(profile)

        threading.Thread(target=work, daemon=True).start()

    def apply_hardware_profile(self, profile):
        """Set the controls to the detected best settings. The user can still change any."""
        self.btn_start.setEnabled(True)
        self.btn_detect.setEnabled(True)
        self.btn_start.setText("Start Processing Pipeline")
        if profile is None:
            self.lbl_hw.setText("Detection failed -- using safe defaults (see console).")
            return

        self.hardware_profile = profile
        self.encoder_select.setCurrentText(profile["encoder"])
        self.decoder_select.setCurrentText(profile["decoder"])
        self.chk_gpu.setEnabled(cv2.ocl.useOpenCL())
        self.chk_gpu.setChecked(profile["gpu_filters"])
        self.res_select.setCurrentText(profile["resolution"])
        self.fps_select.setCurrentText(str(profile["output_fps"]))
        self.sync_config()

        summary = describe_profile(profile)
        self.lbl_hw.setText(summary)
        print("Hardware profile applied:\n  " + summary.replace("\n", "\n  "))

    def closeEvent(self, event):
        self.stop_pipelines()
        event.accept()


if __name__ == "__main__":
    # Windows groups taskbar buttons by AppUserModelID, and a plain Python script
    # inherits python.exe's. Without this the taskbar shows the Python icon however
    # many times setWindowIcon is called -- the title bar updates, the taskbar does
    # not. Needed when running from source; harmless once frozen.
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass    # not Windows, or the call is unavailable -- the icon still works

    app = QApplication(sys.argv)
    app.setWindowIcon(load_app_icon())     # applies to the window and any dialogs
    ex = ROVProcessorApp()
    ex.show()
    sys.exit(app.exec_())
