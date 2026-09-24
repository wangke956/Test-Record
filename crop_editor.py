# -*- coding: utf-8 -*-
"""可视化裁切编辑器（直接在画面上框选，无需填数值）。

- CropEditor：在一张预览图上叠加一个可拖动/缩放的裁切框（归一化 x,y,w,h）。
  交互：框内拖动=移动；四角手柄=缩放；框外按下拖动=重新框选。所见即所得。
- CropDialog：实时摄像头预览 + CropEditor + 全选/确定/取消。
  · 测试录像运行中：复用后端摄像头的「原始帧」（未裁切），不抢占设备；
  · 未运行：临时独占打开摄像头做预览，关闭对话框即释放。
  预览已应用旋转/翻转/亮度/对比度/饱和度（不含裁切），因此框选方向与最终画面一致。
"""
import threading
import time

import numpy as np
import cv2

from PyQt6.QtCore import Qt, QRectF, QTimer, QThread
from PyQt6.QtGui import QPainter, QPen, QColor, QImage, QFont, QBrush
from PyQt6.QtWidgets import (QWidget, QDialog, QVBoxLayout, QHBoxLayout,
                             QLabel, QPushButton, QSizePolicy, QDialogButtonBox)

import sources

HANDLE = 12          # 四角手柄命中边长(px)
MIN_SIDE = 0.02      # 归一化最小边长，避免退化


def bgr_to_qimage(bgr):
    """BGR ndarray -> QImage(RGB888)。返回独立副本（脱离 numpy 缓冲），失败为 None。"""
    if bgr is None:
        return None
    try:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
        return qimg.copy()
    except Exception:
        return None


class CropEditor(QWidget):
    """在预览图上框选裁切区域（归一化 x,y,w,h，保留区）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._img = None                     # QImage 预览底图
        self._crop = [0.0, 0.0, 1.0, 1.0]    # 归一化保留区
        self._drag = None                    # {"mode","corner","orig","start"}
        self.setMouseTracking(True)
        sp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setSizePolicy(sp)
        self.setMinimumSize(480, 270)

    # ---- 对外接口 ---- #
    def set_image(self, qimg):
        self._img = qimg
        self.update()

    def set_crop(self, crop):
        c = sources.sanitize_adjust({"crop": list(crop or [])})["crop"]
        self._crop = [float(v) for v in c]
        self.update()

    def get_crop(self):
        return [float(v) for v in self._crop]

    # ---- 几何：内容区与预览图同宽高比、居中、contain ---- #
    def _content_rect(self):
        W = float(self.width())
        H = float(self.height())
        if self._img is None or self._img.isNull() or W <= 1.0 or H <= 1.0:
            return QRectF(0.0, 0.0, max(1.0, W), max(1.0, H))
        iw = float(self._img.width())
        ih = float(self._img.height())
        if iw <= 0 or ih <= 0:
            return QRectF(0.0, 0.0, W, H)
        scale = min(W / iw, H / ih)
        w = iw * scale
        h = ih * scale
        return QRectF((W - w) / 2.0, (H - h) / 2.0, w, h)

    def _crop_rect_px(self):
        cr = self._content_rect()
        x, y, w, h = self._crop
        return QRectF(cr.x() + x * cr.width(), cr.y() + y * cr.height(),
                      w * cr.width(), h * cr.height())

    @staticmethod
    def _corners(r):
        return [(r.x(), r.y()), (r.x() + r.width(), r.y()),
                (r.x(), r.y() + r.height()), (r.x() + r.width(), r.y() + r.height())]

    # ---- 绘制 ---- #
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(QRectF(0, 0, self.width(), self.height()), QColor("#000000"))
        cr = self._content_rect()
        if self._img is not None and not self._img.isNull():
            p.drawImage(cr, self._img)
        else:
            p.setPen(QPen(QColor("#8a8a92")))
            p.setFont(QFont(self.font().family(), 10))
            p.drawText(cr, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                       "正在打开摄像头预览…\n若长时间无画面，请检查摄像头连接，"
                       "或先停止正占用它的功能")
        p.setPen(QPen(QColor("#3a4150"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(cr)

        cpx = self._crop_rect_px()
        # 裁切框以外区域压暗，直观区分保留/裁掉
        dark = QColor(0, 0, 0, 130)
        top = max(0.0, cpx.y() - cr.y())
        bottom = max(0.0, (cr.y() + cr.height()) - (cpx.y() + cpx.height()))
        left = max(0.0, cpx.x() - cr.x())
        right = max(0.0, (cr.x() + cr.width()) - (cpx.x() + cpx.width()))
        p.fillRect(QRectF(cr.x(), cr.y(), cr.width(), top), dark)
        p.fillRect(QRectF(cr.x(), cpx.y() + cpx.height(), cr.width(), bottom), dark)
        p.fillRect(QRectF(cr.x(), cpx.y(), left, cpx.height()), dark)
        p.fillRect(QRectF(cpx.x() + cpx.width(), cpx.y(), right, cpx.height()), dark)
        # 保留框
        p.setPen(QPen(QColor("#38bdf8"), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(cpx)
        # 三分辅助线
        p.setPen(QPen(QColor(255, 255, 255, 70), 1))
        for i in (1, 2):
            gx = cpx.x() + cpx.width() * i / 3.0
            gy = cpx.y() + cpx.height() * i / 3.0
            p.drawLine(int(gx), int(cpx.y()), int(gx), int(cpx.y() + cpx.height()))
            p.drawLine(int(cpx.x()), int(gy), int(cpx.x() + cpx.width()), int(gy))
        # 四角手柄
        p.setPen(QPen(QColor("#ffffff"), 1))
        p.setBrush(QBrush(QColor("#38bdf8")))
        for hx, hy in self._corners(cpx):
            p.drawRect(QRectF(hx - HANDLE / 2, hy - HANDLE / 2, HANDLE, HANDLE))
        # 保留区像素尺寸标注
        if self._img is not None and not self._img.isNull():
            iw = self._img.width()
            ih = self._img.height()
            txt = f"{int(round(self._crop[2] * iw))}×{int(round(self._crop[3] * ih))}"
            p.setFont(QFont(self.font().family(), 9))
            fm_w = p.fontMetrics().horizontalAdvance(txt) + 10
            tag_y = cpx.y() - 20 if (cpx.y() - 20) >= cr.y() else cpx.y() + 2
            tag = QRectF(cpx.x() + 2, tag_y, fm_w, 18)
            p.fillRect(tag, QColor(0, 0, 0, 170))
            p.setPen(QPen(QColor("#ffffff")))
            p.drawText(tag, Qt.AlignmentFlag.AlignCenter, txt)
        p.end()

    # ---- 命中 / 坐标换算 ---- #
    def _hit_corner(self, pos):
        r = self._crop_rect_px()
        for name, (hx, hy) in zip(("tl", "tr", "bl", "br"), self._corners(r)):
            if QRectF(hx - HANDLE, hy - HANDLE, HANDLE * 2, HANDLE * 2).contains(pos):
                return name
        return None

    def _to_norm(self, pos):
        cr = self._content_rect()
        if cr.width() <= 1.0 or cr.height() <= 1.0:
            return 0.0, 0.0
        nx = (pos.x() - cr.x()) / cr.width()
        ny = (pos.y() - cr.y()) / cr.height()
        return max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny))

    # ---- 交互 ---- #
    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        nx, ny = self._to_norm(pos)
        corner = self._hit_corner(pos)
        if corner:
            self._drag = {"mode": "corner", "corner": corner,
                          "orig": list(self._crop), "start": (nx, ny)}
        elif self._crop_rect_px().contains(pos):
            self._drag = {"mode": "move", "orig": list(self._crop), "start": (nx, ny)}
        else:
            # 框外按下：从该点重新框选
            self._crop = [nx, ny, MIN_SIDE, MIN_SIDE]
            self._drag = {"mode": "new", "start": (nx, ny)}
            self.update()
        event.accept()

    def mouseMoveEvent(self, event):
        pos = event.position()
        nx, ny = self._to_norm(pos)
        if not self._drag:
            if self._hit_corner(pos):
                self.setCursor(Qt.CursorShape.SizeFDiagCursor)
            elif self._crop_rect_px().contains(pos):
                self.setCursor(Qt.CursorShape.SizeAllCursor)
            else:
                self.setCursor(Qt.CursorShape.CrossCursor)
            return
        d = self._drag
        if d["mode"] == "move":
            ox, oy, ow, oh = d["orig"]
            sx, sy = d["start"]
            self._crop = [max(0.0, min(1.0 - ow, ox + (nx - sx))),
                          max(0.0, min(1.0 - oh, oy + (ny - sy))), ow, oh]
        elif d["mode"] == "corner":
            ox, oy, ow, oh = d["orig"]
            x0, y0, x1, y1 = ox, oy, ox + ow, oy + oh
            c = d["corner"]
            if c in ("tl", "bl"):
                x0 = min(nx, x1 - MIN_SIDE)
            if c in ("tr", "br"):
                x1 = max(nx, x0 + MIN_SIDE)
            if c in ("tl", "tr"):
                y0 = min(ny, y1 - MIN_SIDE)
            if c in ("bl", "br"):
                y1 = max(ny, y0 + MIN_SIDE)
            x0 = max(0.0, x0)
            y0 = max(0.0, y0)
            self._crop = [x0, y0, min(1.0 - x0, x1 - x0), min(1.0 - y0, y1 - y0)]
        else:  # new：从起点到当前点 rubber-band
            sx, sy = d["start"]
            x0 = max(0.0, min(sx, nx))
            y0 = max(0.0, min(sy, ny))
            cw = max(MIN_SIDE, abs(nx - sx))
            ch = max(MIN_SIDE, abs(ny - sy))
            self._crop = [min(x0, 1.0 - cw), min(y0, 1.0 - ch),
                          min(cw, 1.0 - min(x0, 1.0 - cw)), min(ch, 1.0 - min(y0, 1.0 - ch))]
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag:
            self._drag = None
            self._crop = sources.sanitize_adjust({"crop": self._crop})["crop"]
            self.update()
        event.accept()

    def leaveEvent(self, event):
        self.unsetCursor()
        super().leaveEvent(event)


class _CameraGrabThread(QThread):
    """未运行测试录像时，临时独占打开摄像头做裁切预览（关闭对话框即释放）。"""

    def __init__(self, index, width, height, fps, hw, parent=None):
        super().__init__(parent)
        self.index = int(index)
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.hw = sources.sanitize_hw(hw)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest = None
        self.error = ""

    def latest(self):
        with self._lock:
            return self._latest

    def stop(self):
        self._stop.set()

    def run(self):
        cap = cv2.VideoCapture(self.index, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap = cv2.VideoCapture(self.index)
        if not cap.isOpened():
            self.error = f"无法打开摄像头 index={self.index}（未连接或被占用）"
            return
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            cap.set(cv2.CAP_PROP_FPS, self.fps)
            if self.hw.get("auto_exposure"):
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75)
            else:
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25)
                cap.set(cv2.CAP_PROP_EXPOSURE, float(self.hw.get("exposure", -6)))
            while not self._stop.is_set():
                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.05)
                    continue
                with self._lock:
                    self._latest = frame
        except Exception as e:
            self.error = str(e)
        finally:
            try:
                cap.release()
            except Exception:
                pass


class CropDialog(QDialog):
    """在实时画面上框选裁切区域；确定后经 get_crop() 取归一化保留区。"""

    def __init__(self, state, camera_index, adjust, hw,
                 cam_w=1280, cam_h=720, cam_fps=20, parent=None):
        super().__init__(parent)
        self.state = state
        self._adjust = sources.sanitize_adjust(adjust)
        self._hw = sources.sanitize_hw(hw)
        self._cam_index = int(camera_index) if camera_index is not None else 0
        self._cam_w = int(cam_w)
        self._cam_h = int(cam_h)
        self._cam_fps = float(cam_fps)
        self._grab = None
        self._use_backend = False
        self._timer = None
        self.setWindowTitle("在画面上框选裁切区域")
        self.resize(880, 640)
        self._build()
        self._start_preview()

    def _build(self):
        lay = QVBoxLayout(self)
        tip = QLabel("直接在画面上拖动框选要保留的区域：框内拖动=移动，四角手柄=缩放，"
                     "框外拖动=重新框选。预览已应用旋转/翻转/亮度等（不含裁切），所见即所得。")
        tip.setWordWrap(True)
        self.editor = CropEditor(self)
        self.editor.set_crop(self._adjust.get("crop"))
        self.lbl_info = QLabel("正在启动预览…")
        self.lbl_info.setProperty("hint", True)
        self.lbl_info.setWordWrap(True)
        self.btn_full = QPushButton("全选（不裁切）")
        self.btn_full.clicked.connect(self._on_full)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                               QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(self.btn_full)
        row.addStretch(1)
        row.addWidget(box)
        lay.addWidget(tip)
        lay.addWidget(self.editor, 1)
        lay.addWidget(self.lbl_info)
        lay.addLayout(row)

    def _start_preview(self):
        st = {}
        if self.state is not None:
            try:
                st = self.state.dashcam_status()
            except Exception:
                st = {}
        running = bool(st.get("running"))
        cam_on = "camera" in (st.get("enabled_sources") or [])
        self._use_backend = running and cam_on
        if self._use_backend:
            self.lbl_info.setText("预览来源：正在运行的测试录像（读取摄像头原始帧，不影响录制）")
        else:
            if self._cam_index < 0:
                self.lbl_info.setText("⚠ 未选择有效摄像头，无法预览")
            else:
                self._grab = _CameraGrabThread(self._cam_index, self._cam_w, self._cam_h,
                                               self._cam_fps, self._hw, self)
                self._grab.start()
                self.lbl_info.setText(f"预览来源：临时打开摄像头 {self._cam_index}（关闭对话框即释放）")
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(50)     # ~20fps

    def _raw_frame(self):
        if self._use_backend:
            try:
                return self.state.dashcam_camera_raw_bgr()
            except Exception:
                return None
        if self._grab is not None:
            return self._grab.latest()
        return None

    def _tick(self):
        raw = self._raw_frame()
        if raw is None:
            if self._grab is not None and self._grab.error:
                self.lbl_info.setText("⚠ " + self._grab.error)
            return
        # 应用「除裁切外」的软件调整，使预览方向/色彩与最终画面一致
        disp = sources.adjust_frame(raw, dict(self._adjust, crop=[0.0, 0.0, 1.0, 1.0]))
        qimg = bgr_to_qimage(disp)
        if qimg is None:
            return
        self.editor.set_image(qimg)
        try:
            h, w = disp.shape[:2]
            c = self.editor.get_crop()
            self.lbl_info.setText(
                f"画面 {w}×{h} · 保留区约 {int(round(c[2] * w))}×{int(round(c[3] * h))} 像素")
        except Exception:
            pass

    def _on_full(self):
        self.editor.set_crop([0.0, 0.0, 1.0, 1.0])

    def get_crop(self):
        return self.editor.get_crop()

    # ---- 生命周期：无论确定/取消/关闭，都停止预览并释放临时摄像头 ---- #
    def _stop_preview(self):
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
        if self._grab is not None:
            try:
                self._grab.stop()
                self._grab.wait(2000)
            except Exception:
                pass
            self._grab = None

    def done(self, r):
        self._stop_preview()
        super().done(r)

    def closeEvent(self, event):
        self._stop_preview()
        super().closeEvent(event)
