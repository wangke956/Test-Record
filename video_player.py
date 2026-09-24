# -*- coding: utf-8 -*-
"""软件内视频播放器：OpenCV 解码 + QLabel 渲染（不依赖 PyQt6.QtMultimedia）。

VideoPlayerWidget 作为提升控件挂在 ui/page_videos.ui 中（骨架：黑色观看区
QLabel#videoView + 播放/暂停、停止、进度滑条、倍速、时间标签的控制行），
页面 load_ui 之后调用一次 wire() 完成信号接线与倍速选项填充。

解码线程按帧时间戳（CAP_PROP_POS_MSEC）定速出帧，支持暂停、拖动定位、
0.5x~4x 倍速；录像为无声视频，故不回放音轨。
"""
import threading
import time

import cv2
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import QWidget

SPEEDS = [("0.5x", 0.5), ("1x", 1.0), ("1.5x", 1.5), ("2x", 2.0), ("4x", 4.0)]


def fmt_ts(sec):
    """秒 → mm:ss（超过 1 小时为 h:mm:ss）。"""
    sec = max(0, int(sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


class _DecodeThread(QThread):
    """解码线程：按帧 pts/倍速定速出帧；控制指令经互斥锁从主线程传入。"""
    frame = pyqtSignal(object, float)   # (QImage, pts 秒)
    meta = pyqtSignal(float, float)     # (时长秒, fps)
    ended = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self._path = path
        self._lock = threading.Lock()
        self._stop = False
        self._paused = False
        self._seek_ms = None
        self._speed = 1.0

    # ---- 控制（主线程调用，线程安全） ---- #
    def stop(self):
        with self._lock:
            self._stop = True

    def set_paused(self, paused):
        with self._lock:
            self._paused = bool(paused)

    def is_paused(self):
        with self._lock:
            return self._paused

    def seek(self, ms):
        with self._lock:
            self._seek_ms = float(ms)

    def set_speed(self, v):
        with self._lock:
            self._speed = max(0.25, min(8.0, float(v)))

    # ---- 解码循环 ---- #
    def run(self):
        cap = cv2.VideoCapture(self._path)
        if not cap.isOpened():
            self.failed.emit("无法打开该视频（编码不支持或文件损坏）")
            return
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        n = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        self.meta.emit((n / fps) if fps > 0 else 0.0, fps)
        pts0 = 0.0                          # 本播放段的 pts 锚点（暂停/定位后重设）
        wall0 = time.perf_counter()         # 锚点对应的墙钟时刻
        last_pts = 0.0
        try:
            while True:
                with self._lock:
                    stop, paused, speed = self._stop, self._paused, self._speed
                    seek = self._seek_ms
                    self._seek_ms = None
                if stop:
                    break
                if seek is not None:
                    cap.set(cv2.CAP_PROP_POS_MSEC, seek)
                    pts0 = seek / 1000.0
                    wall0 = time.perf_counter()
                    continue
                if paused:
                    pts0 = last_pts
                    wall0 = time.perf_counter()
                    self.msleep(40)
                    continue
                ok, bgr = cap.read()
                if not ok or bgr is None:
                    self.ended.emit()
                    break
                last_pts = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
                h, w = bgr.shape[:2]
                img = QImage(bgr.data, w, h, int(bgr.strides[0]),
                             QImage.Format.Format_BGR888).copy()
                self.frame.emit(img, last_pts)
                # 定速：目标墙钟 = (pts - 锚点) / 倍速
                delay = (last_pts - pts0) / speed - (time.perf_counter() - wall0)
                if delay > 0:
                    self.msleep(int(delay * 1000))
        finally:
            cap.release()


class VideoPlayerWidget(QWidget):
    """播放控制区。子控件（view/btn_play_pause/btn_stop/slider/lbl_time/cmb_speed）
    由 ui/page_videos.ui 以提升控件方式注入，故接线放在 wire()（load_ui 后调用）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread = None
        self._path = None
        self._dur = 0.0
        self._scrub = False       # 进度条拖动中（暂停回写位置）
        self._finished = False
        self._last_img = None

    def wire(self):
        """load_ui 完成后调用一次：回收子控件、填充倍速选项并接线控制信号。

        PyQt6 uic 载入 .ui 时把具名子控件的属性挂在顶层窗口而非提升控件实例上，
        故用 findChild 从自身子树回收（骨架见 ui/page_videos.ui）。
        """
        for n in ("videoView", "btn_play_pause", "btn_stop", "slider",
                  "lbl_time", "cmb_speed"):
            setattr(self, n, self.findChild(QWidget, n))
        for text, val in SPEEDS:
            self.cmb_speed.addItem(text, val)
        i = self.cmb_speed.findData(1.0)
        self.cmb_speed.setCurrentIndex(i if i >= 0 else 0)
        self.btn_play_pause.clicked.connect(self.toggle)
        self.btn_stop.clicked.connect(self.rewind)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(self._on_scrub_begin)
        self.slider.sliderReleased.connect(self._on_scrub_end)
        self.cmb_speed.currentIndexChanged.connect(self._on_speed_changed)

    # ---- 对外接口 ---- #
    def current_path(self):
        return self._path

    def shutdown(self):
        """停止并回收解码线程（页面关闭 / 删除文件前调用）。"""
        th, self._thread = self._thread, None
        if th is not None:
            th.stop()
            th.wait(2000)

    def load(self, path):
        """载入并从头部开始播放。"""
        self.shutdown()
        self._path = path
        self._finished = False
        self._last_img = None
        self._dur = 0.0
        self.slider.setRange(0, 0)
        self.lbl_time.setText("00:00 / 00:00")
        self.videoView.clear()
        self.videoView.setText("加载中…")
        th = _DecodeThread(path, self)
        th.meta.connect(self._on_meta)
        th.frame.connect(self._on_frame)
        th.ended.connect(self._on_ended)
        th.failed.connect(self._on_failed)
        self._thread = th
        th.start()
        self.btn_play_pause.setText("⏸ 暂停")

    def toggle(self):
        """播放/暂停切换；播完或加载失败后再按则从头重播。"""
        th = self._thread
        if th is None or self._finished:
            if self._path:
                self.load(self._path)
            return
        paused = not th.is_paused()
        th.set_paused(paused)
        self.btn_play_pause.setText("▶ 播放" if paused else "⏸ 暂停")

    def rewind(self):
        """停止：暂停并回到片头。"""
        th = self._thread
        if th is None:
            return
        th.set_paused(True)
        th.seek(0)
        self.slider.setValue(0)
        self.lbl_time.setText(f"00:00 / {fmt_ts(self._dur)}")
        self.btn_play_pause.setText("▶ 播放")

    # ---- 控制槽 ---- #
    def _on_scrub_begin(self):
        self._scrub = True

    def _on_scrub_end(self):
        self._scrub = False
        ms = self.slider.value()
        self.lbl_time.setText(f"{fmt_ts(ms / 1000.0)} / {fmt_ts(self._dur)}")
        th = self._thread
        if th is not None and not self._finished:
            th.seek(ms)

    def _on_speed_changed(self):
        th = self._thread
        if th is not None:
            th.set_speed(self.cmb_speed.currentData() or 1.0)

    # ---- 解码线程信号槽 ---- #
    def _on_meta(self, dur, fps):
        self._dur = float(dur or 0.0)
        self.slider.setRange(0, int(self._dur * 1000))
        self.lbl_time.setText(f"00:00 / {fmt_ts(self._dur)}")

    def _on_frame(self, img, pts):
        self._last_img = img
        self._show(img)
        if not self._scrub:
            self.slider.setValue(int(pts * 1000))
            self.lbl_time.setText(f"{fmt_ts(pts)} / {fmt_ts(self._dur)}")

    def _on_ended(self):
        self._finished = True
        self.btn_play_pause.setText("↻ 重播")
        if not self._scrub:
            self.slider.setValue(self.slider.maximum())

    def _on_failed(self, msg):
        self._finished = True
        self._thread = None
        self.videoView.setText(msg)
        self.btn_play_pause.setText("▶ 播放")

    # ---- 渲染 ---- #
    def _show(self, img):
        pm = QPixmap.fromImage(img)
        self.videoView.setPixmap(pm.scaled(self.videoView.size(),
                                      Qt.AspectRatioMode.KeepAspectRatio,
                                      Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        """窗口/分栏缩放时按新尺寸重绘最后一帧，画面始终 contain 适配。"""
        super().resizeEvent(event)
        if self._last_img is not None:
            self._show(self._last_img)
