# -*- coding: utf-8 -*-
"""精简后的两个功能页：实时录制（StudioPage）与来源/设备（SourcesPage）。

配置项只保留：摄像头设备/分辨率/帧率、显示器选择（含跨屏拼接）、麦克风设备；
音频固定 16bit · 41000Hz · 单声道（app_config 常量），界面不再暴露采样率/声道。
合成布局默认左右拼接 3840×1080（32:9），预览区彩框仍可拖动微调，「复位布局」一键回默认。
界面结构由代码构建（控件 objectName 与 style.qss 对应），逻辑复用 page_dashcam 的
后台探测/拍照线程与悬浮窗，后端编排统一走 AppState。
"""
import time

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (QWidget, QHBoxLayout, QVBoxLayout, QFormLayout,
                             QCheckBox, QLabel, QPushButton, QComboBox, QSpinBox,
                             QProgressBar, QMessageBox, QApplication, QFrame)

import sources
import audio_source
from app_config import (get_dashcam_config, save_config, get_snapshot_dir,
                        AUDIO_FIXED_SAMPLE_RATE, AUDIO_FIXED_CHANNELS)
from compositor import new_layout
from layout_editor import LayoutEditor, CANON_ORDER, SRC_LABELS
from page_dashcam import (repolish, _fill_combo, _CamScanThread, _AudioScanThread,
                          _SnapshotThread, DashcamFloatWindow)

# 摄像头分辨率常用预设（选预设即写入宽/高步进；手动改步进则落到「自定义」）
RES_PRESETS = [("1920 × 1080", (1920, 1080)), ("1280 × 720", (1280, 720)),
               ("2560 × 1440", (2560, 1440)), ("3840 × 2160", (3840, 2160)),
               ("640 × 480", (640, 480)), ("自定义", None)]
# 默认合成布局：左右拼接 32:9
DEFAULT_CANVAS = {"w": 3840, "h": 1080}


def _card(title=None, horizontal=False):
    """柔和圆角卡片容器；返回 (card, 内部布局)。"""
    card = QWidget()
    card.setObjectName("card")
    lay = QHBoxLayout(card) if horizontal else QVBoxLayout(card)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(8)
    if title:
        lb = QLabel(title)
        lb.setObjectName("card_title")
        lay.addWidget(lb)
    return card, lay


def _hint(text):
    lb = QLabel(text)
    lb.setProperty("hint", True)
    lb.setWordWrap(True)
    return lb


def _spin(lo, hi, val, suffix=""):
    sp = QSpinBox()
    sp.setRange(lo, hi)
    sp.setValue(val)
    if suffix:
        sp.setSuffix(suffix)
    sp.setKeyboardTracking(False)
    return sp


class SourcesPage(QWidget):
    """来源与设备：摄像头（设备/分辨率/帧率）、桌面（显示器/拼接）、麦克风（设备+电平）。"""

    sourcesChanged = pyqtSignal(list)     # 启用来源名列表（供预览编辑器联动）

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self._loading = True
        self._running = False
        self._cam_thread = None
        self._audio_thread = None
        self._cam_scan_ts = 0.0
        self._audio_preview = None
        self._build()
        self._load_from_config()
        self._loading = False

        self._lock_timer = QTimer(self)
        self._lock_timer.timeout.connect(self._poll_running)
        self._lock_timer.start(600)
        self._level_timer = QTimer(self)
        self._level_timer.timeout.connect(self._refresh_level)
        self._level_timer.start(150)

    # ------------------------------------------------------------------ #
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)

        # ---- 摄像头 ---- #
        cam_card, cam_lay = _card("摄像头")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.chk_camera = QCheckBox("启用摄像头")
        self.chk_camera.toggled.connect(self._on_changed)
        row.addWidget(self.chk_camera)
        row.addStretch(1)
        self.btn_cam_refresh = QPushButton("刷新设备")
        self.btn_cam_refresh.setProperty("compact", True)
        self.btn_cam_refresh.clicked.connect(lambda: self._start_camera_scan(force=True))
        row.addWidget(self.btn_cam_refresh)
        cam_lay.addLayout(row)
        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.cmb_cam = QComboBox()
        self.cmb_cam.currentIndexChanged.connect(self._on_changed)
        form.addRow("设备", self.cmb_cam)
        res_row = QHBoxLayout()
        res_row.setSpacing(6)
        self.cmb_res = QComboBox()
        for text, val in RES_PRESETS:
            self.cmb_res.addItem(text, val)
        self.cmb_res.currentIndexChanged.connect(self._on_res_preset)
        res_row.addWidget(self.cmb_res, 1)
        self.spn_cam_w = _spin(64, 7680, 1920)
        self.spn_cam_h = _spin(64, 4320, 1080)
        self.spn_cam_w.valueChanged.connect(self._on_res_manual)
        self.spn_cam_h.valueChanged.connect(self._on_res_manual)
        res_row.addWidget(self.spn_cam_w)
        res_row.addWidget(QLabel("×"))
        res_row.addWidget(self.spn_cam_h)
        form.addRow("分辨率", res_row)
        self.spn_cam_fps = _spin(1, 120, 30, " fps")
        self.spn_cam_fps.valueChanged.connect(self._on_changed)
        form.addRow("帧率", self.spn_cam_fps)
        cam_lay.addLayout(form)
        self.lbl_cam_hint = _hint("设备不支持请求规格时自动协商到最近可用规格，实际值见运行日志。")
        cam_lay.addWidget(self.lbl_cam_hint)
        outer.addWidget(cam_card)

        # ---- 桌面 ---- #
        desk_card, desk_lay = _card("桌面")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.chk_desktop = QCheckBox("启用桌面")
        self.chk_desktop.toggled.connect(self._on_changed)
        row.addWidget(self.chk_desktop)
        row.addStretch(1)
        desk_lay.addLayout(row)
        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.cmb_monitor = QComboBox()
        self.cmb_monitor.currentIndexChanged.connect(self._on_changed)
        form.addRow("显示器", self.cmb_monitor)
        desk_lay.addLayout(form)
        desk_lay.addWidget(_hint("「拼接显示器」为跨所有物理屏的虚拟整屏（横向拼接），"
                                 "适合多屏测试过程一次录全。"))
        outer.addWidget(desk_card)

        # ---- 麦克风 ---- #
        mic_card, mic_lay = _card("麦克风")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.chk_audio = QCheckBox("启用录音")
        self.chk_audio.toggled.connect(self._on_audio_toggled)
        row.addWidget(self.chk_audio)
        row.addStretch(1)
        self.btn_audio_refresh = QPushButton("刷新设备")
        self.btn_audio_refresh.setProperty("compact", True)
        self.btn_audio_refresh.clicked.connect(lambda: self._start_audio_scan(force=True))
        row.addWidget(self.btn_audio_refresh)
        mic_lay.addLayout(row)
        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.cmb_audio_device = QComboBox()
        self.cmb_audio_device.currentIndexChanged.connect(self._on_audio_device)
        form.addRow("设备", self.cmb_audio_device)
        mic_lay.addLayout(form)
        lv = QHBoxLayout()
        lv.setSpacing(8)
        self.bar_level = QProgressBar()
        self.bar_level.setObjectName("level_bar")
        self.bar_level.setRange(0, 100)
        self.bar_level.setValue(0)
        self.bar_level.setTextVisible(False)
        self.bar_level.setFixedHeight(8)
        lv.addWidget(self.bar_level, 1)
        self.lbl_level = QLabel("未启用")
        self.lbl_level.setProperty("hint", True)
        self.lbl_level.setMinimumWidth(150)
        lv.addWidget(self.lbl_level)
        mic_lay.addLayout(lv)
        mic_lay.addWidget(_hint(f"音频固定 16 bit · {AUDIO_FIXED_SAMPLE_RATE} Hz · 单声道；"
                                 "采样计数时间轴保证音画同步，无需手动对齐。"))
        outer.addWidget(mic_card)

        outer.addStretch(1)
        outer.addWidget(_hint("以上更改立即保存，并在下次「启动采集」时生效；运行中设备项锁定。"))

    # ------------------------------------------------------------------ #
    def _load_from_config(self):
        cfg = get_dashcam_config()
        d = cfg["sources_cfg"]
        self.chk_camera.setChecked(bool(d["sources"].get("camera")))
        self.chk_desktop.setChecked(bool(d["sources"].get("desktop")))
        self.spn_cam_w.setValue(int(d.get("camera_width", 1920)))
        self.spn_cam_h.setValue(int(d.get("camera_height", 1080)))
        self.spn_cam_fps.setValue(int(d.get("camera_fps", 30)))
        self._sync_res_combo()
        self.chk_audio.setChecked(bool(d.get("audio_enabled")))
        self._refresh_monitors()
        cur_dev = (d.get("audio_device") or "").strip()
        _fill_combo(self.cmb_audio_device, [("（不录音）", "")], cur_dev)
        if cur_dev:
            _fill_combo(self.cmb_audio_device,
                        [("（不录音）", ""), (cur_dev, cur_dev)], cur_dev)
        # 摄像头列表先放保存值，后台探测完成后替换
        idx = int(cfg["index"])
        _fill_combo(self.cmb_cam, [(f"摄像头 {idx}（保存值）", idx)], idx)
        self._sync_lock()

    def _refresh_monitors(self):
        cur = self.cmb_monitor.currentData()
        if cur is None:
            cur = int(get_dashcam_config()["sources_cfg"].get("desktop_monitor", 1))
        mons = (sources.list_monitors() or {}).get("monitors") or []
        opts = []
        for i, m in enumerate(mons):
            w, h = int(m.get("width", 0)), int(m.get("height", 0))
            if i == 0:
                opts.append((f"拼接显示器（全部屏幕 {w}×{h}）", 0))
            else:
                opts.append((f"显示器 {i}（{w}×{h}）", i))
        if not opts:
            opts = [("显示器 1（默认）", 1)]
        _fill_combo(self.cmb_monitor, opts, cur)

    # ---- 分辨率预设 / 手动联动 ---- #
    def _on_res_preset(self, *_):
        if self._loading:
            return
        val = self.cmb_res.currentData()
        if val:
            self.spn_cam_w.blockSignals(True)
            self.spn_cam_h.blockSignals(True)
            self.spn_cam_w.setValue(int(val[0]))
            self.spn_cam_h.setValue(int(val[1]))
            self.spn_cam_w.blockSignals(False)
            self.spn_cam_h.blockSignals(False)
        self._on_changed()

    def _on_res_manual(self, *_):
        if self._loading:
            return
        self._sync_res_combo()
        self._on_changed()

    def _sync_res_combo(self):
        # QVariant 对 Python tuple 不做值比较，逐项用 Python 相等判断
        pair = (self.spn_cam_w.value(), self.spn_cam_h.value())
        idx = len(RES_PRESETS) - 1
        for i in range(self.cmb_res.count()):
            if self.cmb_res.itemData(i) == pair:
                idx = i
                break
        self.cmb_res.blockSignals(True)
        self.cmb_res.setCurrentIndex(idx)
        self.cmb_res.blockSignals(False)

    # ---- 变更：保存 + 联动 ---- #
    def _on_changed(self, *_):
        if self._loading:
            return
        self._persist()
        self._sync_lock()
        self.sourcesChanged.emit(self.enabled_names())

    def _on_audio_toggled(self, *_):
        if self._loading:
            return
        self._persist()
        self._sync_lock()
        self._restart_audio_preview()

    def _on_audio_device(self, *_):
        if self._loading:
            return
        self._persist()
        self._restart_audio_preview()

    def _persist(self):
        save_config({"dashcam": {
            "ENABLE_CAMERA": self.chk_camera.isChecked(),
            "ENABLE_DESKTOP": self.chk_desktop.isChecked(),
            "ENABLE_ADB": False,
            "DASHCAM_INDEX": max(0, self._cam_index()),
            "CAM_WIDTH": self.spn_cam_w.value(),
            "CAM_HEIGHT": self.spn_cam_h.value(),
            "DASHCAM_FPS": self.spn_cam_fps.value(),
            "DESKTOP_MONITOR": int(self.cmb_monitor.currentData() or 1),
            "ENABLE_AUDIO": self.chk_audio.isChecked(),
            "AUDIO_DEVICE": (self.cmb_audio_device.currentData() or "").strip(),
            "AUDIO_SAMPLE_RATE": AUDIO_FIXED_SAMPLE_RATE,
            "AUDIO_CHANNELS": AUDIO_FIXED_CHANNELS,
        }})

    def enabled_names(self):
        en = []
        if self.chk_camera.isChecked():
            en.append("camera")
        if self.chk_desktop.isChecked():
            en.append("desktop")
        return [n for n in CANON_ORDER if n in en]

    def _cam_index(self):
        try:
            return int(self.cmb_cam.currentData())
        except (TypeError, ValueError):
            return -1

    def collect(self):
        """启动采集所需的覆盖参数（画面调整/曝光沿用配置中的设备标定值）。"""
        sc = get_dashcam_config()["sources_cfg"]
        dev = (self.cmb_audio_device.currentData() or "").strip()
        return {
            "index": self._cam_index(),
            "sources": {"camera": self.chk_camera.isChecked(),
                        "desktop": self.chk_desktop.isChecked(), "adb": False},
            "source_params": {
                "camera_width": self.spn_cam_w.value(),
                "camera_height": self.spn_cam_h.value(),
                "desktop_monitor": int(self.cmb_monitor.currentData() or 1),
                "camera_adjust": sc.get("camera_adjust"),
                "camera_hw": sc.get("camera_hw"),
            },
            "audio_params": {
                "enabled": bool(self.chk_audio.isChecked() and dev),
                "device": dev,
                "sample_rate": AUDIO_FIXED_SAMPLE_RATE,
                "channels": AUDIO_FIXED_CHANNELS,
            },
        }

    # ---- 运行锁定 ---- #
    def _poll_running(self):
        try:
            run = bool(self.state.dashcam_status().get("running"))
        except Exception:
            return
        if run != self._running:
            self._running = run
            if run:
                self._stop_audio_preview()
            self._sync_lock()
            if not run:
                self._restart_audio_preview()

    def _sync_lock(self):
        run = self._running
        cam_on = self.chk_camera.isChecked()
        desk_on = self.chk_desktop.isChecked()
        mic_on = self.chk_audio.isChecked()
        self.chk_camera.setEnabled(not run)
        self.chk_desktop.setEnabled(not run)
        self.chk_audio.setEnabled(not run)
        self.btn_cam_refresh.setEnabled(not run)
        self.btn_audio_refresh.setEnabled(not run)
        self.cmb_cam.setEnabled(not run and cam_on)
        self.cmb_res.setEnabled(not run and cam_on)
        self.spn_cam_w.setEnabled(not run and cam_on)
        self.spn_cam_h.setEnabled(not run and cam_on)
        self.spn_cam_fps.setEnabled(not run and cam_on)
        self.cmb_monitor.setEnabled(not run and desk_on)
        self.cmb_audio_device.setEnabled(not run and mic_on)

    # ---- 设备探测 ---- #
    def auto_refresh(self):
        if self._running:
            return
        self._refresh_monitors()
        self._start_camera_scan()
        self._start_audio_scan()

    def _start_camera_scan(self, force=False):
        now = time.time()
        if not force and now - self._cam_scan_ts < 30:
            return
        if self._cam_thread is not None and self._cam_thread.isRunning():
            return
        self._cam_scan_ts = now
        self._cam_thread = _CamScanThread(self)
        self._cam_thread.result.connect(self._apply_camera_scan)
        self._cam_thread.start()

    def _apply_camera_scan(self, found):
        if isinstance(found, dict):
            self.lbl_cam_hint.setText("摄像头检测失败：" + str(found.get("error")))
            return
        cur = self._cam_index()
        opts = [(f"摄像头 {i}（{w}×{h}）", i) for i, w, h in found]
        if not opts:
            opts = [("未检测到摄像头（检查连接后点刷新）", -1)]
            self.lbl_cam_hint.setText("未检测到可用摄像头；请检查连接后点「刷新设备」。")
        elif cur not in [v for _t, v in opts]:
            opts.append((f"摄像头 {cur}（保存值·本次未检测到）", cur))
        _fill_combo(self.cmb_cam, opts, cur)
        self._sync_lock()

    def _start_audio_scan(self, force=False):
        if self._audio_thread is not None and self._audio_thread.isRunning():
            return
        self.btn_audio_refresh.setEnabled(False)
        self.lbl_level.setText("枚举中…")
        self._audio_thread = _AudioScanThread(self)
        self._audio_thread.result.connect(self._apply_audio_scan)
        self._audio_thread.start()

    def _apply_audio_scan(self, res):
        self.btn_audio_refresh.setEnabled(not self._running)
        if not isinstance(res, dict):
            self.lbl_level.setText("枚举失败")
            return
        devices = res.get("devices") or []
        cur = self.cmb_audio_device.currentData() or ""
        opts = [("（不录音）", "")]
        for d in devices:
            name = d.get("name") or ""
            if name:
                opts.append((name, name))
        if cur and cur not in [v for _t, v in opts]:
            opts.append((f"{cur}（本次未检测到）", cur))
        _fill_combo(self.cmb_audio_device, opts, cur)
        if res.get("error") and not devices:
            self.lbl_level.setText(f"无设备：{res['error']}")
        self._sync_lock()
        self._restart_audio_preview()

    # ---- 麦克风电平（未运行时用短缓冲预览源） ---- #
    def _restart_audio_preview(self):
        self._stop_audio_preview()
        if self._running or not self.chk_audio.isChecked():
            return
        dev = (self.cmb_audio_device.currentData() or "").strip()
        if not dev:
            return
        try:
            self._audio_preview = audio_source.MicrophoneSource(
                device_name=dev, sample_rate=AUDIO_FIXED_SAMPLE_RATE,
                channels=AUDIO_FIXED_CHANNELS, buffer_seconds=5.0, verbose=False)
            self._audio_preview.start()
        except Exception as e:
            self.lbl_level.setText(f"预览启动失败：{e}")
            self._audio_preview = None

    def _stop_audio_preview(self):
        if self._audio_preview is not None:
            try:
                self._audio_preview.stop()
            except Exception:
                pass
            self._audio_preview = None

    def _refresh_level(self):
        rms, peak, txt = 0.0, 0.0, ""
        if self._running:
            rms, peak = self.state.dashcam_audio_level()
            st = self.state.dashcam_audio_status() or {}
            if not st.get("running"):
                txt = "未启用" if not self.chk_audio.isChecked() else "启动中…"
            elif st.get("last_error"):
                txt = f"错误：{st['last_error']}"
            else:
                txt = f"录音中 · RMS {int(rms * 100)}% · Peak {int(peak * 100)}%"
        elif self._audio_preview is not None:
            try:
                rms, peak = self._audio_preview.get_level()
                err = self._audio_preview.last_error
                txt = f"预览错误：{err}" if err else f"预览中 · RMS {int(rms * 100)}%"
            except Exception as e:
                txt = f"预览异常：{e}"
        else:
            txt = ("未启用" if not self.chk_audio.isChecked()
                   else ("未选择设备" if not (self.cmb_audio_device.currentData() or "").strip()
                         else "未启动"))
        self.bar_level.setValue(int(round(min(1.0, max(0.0, rms)) ** 0.5 * 100)))
        self.lbl_level.setText(txt)

    def shutdown(self):
        self._stop_audio_preview()


class StudioPage(QWidget):
    """实时录制：合成预览（可拖动微调）+ 常驻操作条 + 状态摘要。"""

    layoutEdited = pyqtSignal(dict, bool)   # 预览拖动/复位结果，回同步给合成布局页

    def __init__(self, state, sources_page, parent=None):
        super().__init__(parent)
        self.state = state
        self.sources_page = sources_page
        self._running = False
        self._manual = False
        self._float = None
        self._snap_thread = None
        self._layout = new_layout(canvas=DEFAULT_CANVAS, mode="hsplit",
                                  base="camera", order=list(CANON_ORDER), native=False)
        self._build()
        cfg = get_dashcam_config()
        self._layout = cfg["layout"]
        self.editor.set_layout(self._layout)
        self.editor.set_enabled(sources_page.enabled_names())
        self.spn_pre.setValue(int(cfg["pre_seconds"]))
        sources_page.sourcesChanged.connect(self._on_sources_changed)

        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self.refresh)
        self._status_timer.start(500)
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._refresh_preview)
        self._preview_timer.start(66)
        self.refresh()

    # ------------------------------------------------------------------ #
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 12)
        outer.setSpacing(10)

        bar, bl = _card(horizontal=True)
        bl.setSpacing(8)
        self.btn_run = QPushButton("▶ 启动采集")
        self.btn_run.setToolTip("启动/停止多画面采集（F9）")
        self.btn_run.clicked.connect(self.toggle_run)
        repolish(self.btn_run, "green")
        bl.addWidget(self.btn_run)
        self.btn_preroll = QPushButton("⏮ 前置录像")
        self.btn_preroll.setToolTip("从当前时刻回溯 N 秒开始录制，再按一次停止保存（F11）")
        self.btn_preroll.clicked.connect(self.toggle_preroll)
        repolish(self.btn_preroll, "primary")
        bl.addWidget(self.btn_preroll)
        self.btn_manual = QPushButton("● 手动录制")
        self.btn_manual.setToolTip("从当前时刻开始录制，再按一次停止保存（F10）")
        self.btn_manual.clicked.connect(self.toggle_manual)
        repolish(self.btn_manual, "primary")
        bl.addWidget(self.btn_manual)
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setObjectName("vsep")
        bl.addWidget(sep)
        bl.addWidget(QLabel("回溯"))
        self.spn_pre = _spin(1, 600, 30, " s")
        self.spn_pre.setFixedWidth(86)
        self.spn_pre.setToolTip("前置录像回溯时长（秒）")
        self.spn_pre.valueChanged.connect(self._on_pre_changed)
        bl.addWidget(self.spn_pre)
        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.VLine)
        sep2.setObjectName("vsep")
        bl.addWidget(sep2)
        self.btn_snap = QPushButton("拍照")
        self.btn_snap.setToolTip("保存当前摄像头画面为 PNG")
        self.btn_snap.clicked.connect(self._on_snapshot)
        bl.addWidget(self.btn_snap)
        self.btn_float = QPushButton("悬浮窗")
        self.btn_float.setToolTip("独立置顶小窗：预览 + 启停/录制，主窗可最小化")
        self.btn_float.clicked.connect(self._on_float)
        bl.addWidget(self.btn_float)
        self.btn_reset = QPushButton("复位布局")
        self.btn_reset.setToolTip(f"恢复默认左右拼接 {DEFAULT_CANVAS['w']}×{DEFAULT_CANVAS['h']}（32:9）")
        self.btn_reset.clicked.connect(self.reset_layout)
        bl.addWidget(self.btn_reset)
        bl.addStretch(1)
        outer.addWidget(bar)

        prev_card, pl = _card()
        pl.setContentsMargins(6, 6, 6, 6)
        self.editor = LayoutEditor()
        self.editor.setObjectName("camView")
        self.editor.layoutChanged.connect(self._on_layout_changed)
        pl.addWidget(self.editor, 1)
        outer.addWidget(prev_card, 1)

        info = QHBoxLayout()
        info.setSpacing(16)
        self.lbl_meta = QLabel("")
        self.lbl_meta.setProperty("hint", True)
        info.addWidget(self.lbl_meta)
        info.addStretch(1)
        self.lbl_src = QLabel("")
        self.lbl_src.setProperty("hint", True)
        self.lbl_src.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        info.addWidget(self.lbl_src)
        outer.addLayout(info)

    # ------------------------------------------------------------------ #
    def _on_sources_changed(self, names):
        self.editor.set_enabled(names)
        if not self._running:
            self.editor.set_preview_jpeg(None)

    def _on_pre_changed(self, val):
        save_config({"dashcam": {"MARK_PRE_SECONDS": int(val)}})

    def _on_layout_changed(self, lay, final):
        self.apply_layout(lay, final)
        self.layoutEdited.emit(lay, bool(final))

    def apply_layout(self, lay, final=False):
        """应用外部布局（合成布局页控件/启动后后端清洗）到预览与运行中录制器。"""
        if not isinstance(lay, dict):
            return
        self._layout = lay
        self.editor.set_layout(lay)
        if self._running:
            self.state.dashcam_set_layout(lay)
        if final:
            self._save_layout(lay)

    def _save_layout(self, lay):
        c = lay.get("canvas") or {}
        save_config({"dashcam": {
            "CANVAS_WIDTH": int(c.get("w", 3840)), "CANVAS_HEIGHT": int(c.get("h", 1080)),
            "LAYOUT_MODE": lay.get("mode", "hsplit"), "BASE_SOURCE": lay.get("base", "camera"),
            "SOURCE_ORDER": list(lay.get("order") or CANON_ORDER),
            "RECTS": dict(lay.get("rects") or {}), "FIT_MAP": dict(lay.get("fit") or {}),
            "VIS_MAP": dict(lay.get("vis") or {}),
            "PRESERVE_NATIVE": bool(lay.get("native", False)),
        }})

    def reset_layout(self):
        self._layout = new_layout(canvas=DEFAULT_CANVAS, mode="hsplit", base="camera",
                                  order=list(CANON_ORDER), native=False,
                                  fit={n: True for n in CANON_ORDER})
        self.apply_layout(self._layout, True)
        self.layoutEdited.emit(self._layout, True)
        print(f"【操作】布局已复位：左右拼接 {DEFAULT_CANVAS['w']}×{DEFAULT_CANVAS['h']}")

    # ---- 操作 ---- #
    def toggle_run(self):
        if self._running:
            self.state.stop_dashcam()
            print("【操作】停止采集")
        else:
            p = self.sources_page.collect()
            if not any(p["sources"].values()):
                QMessageBox.warning(self, "无法启动", "请至少启用一个画面来源（摄像头/桌面）。")
                return
            self.sources_page._stop_audio_preview()   # 预览与录制不能同占麦克风
            try:
                _st, msg = self.state.start_dashcam(
                    index=p["index"], sources=p["sources"],
                    source_params=p["source_params"], audio_params=p["audio_params"],
                    layout=self.editor.get_layout())
            except Exception as e:
                QMessageBox.warning(self, "启动失败", str(e))
                return
            # 后端可能按保真/清洗改写布局（如画布自动跟随来源），回同步预览与布局页
            st = _st or {}
            lay = st.get("layout") or self._layout
            self.apply_layout(lay, False)
            self.editor.set_enabled(st.get("enabled_sources") or self.sources_page.enabled_names())
            self.layoutEdited.emit(lay, False)
            print(f"【操作】{msg}")
        self.refresh()

    def toggle_manual(self):
        ok, msg = self.state.dashcam_manual(recording=not self._manual)
        print(f"【操作】{msg}")
        self.refresh()

    def toggle_preroll(self):
        if self._manual:
            ok, msg = self.state.dashcam_preroll(recording=False)
        else:
            ok, msg = self.state.dashcam_preroll(self.spn_pre.value(), recording=True)
        print(f"【操作】{msg}")
        self.refresh()

    def _on_snapshot(self):
        if self._snap_thread is not None and self._snap_thread.isRunning():
            return
        p = self.sources_page.collect()
        sc = get_dashcam_config()["sources_cfg"]
        self.btn_snap.setEnabled(False)
        self._snap_thread = _SnapshotThread(
            self.state, p["index"], p["source_params"]["camera_width"],
            p["source_params"]["camera_height"], self.spn_cam_fps_value(),
            sc.get("camera_adjust"), sc.get("camera_hw"), get_snapshot_dir(), self)
        self._snap_thread.result.connect(self._on_snapshot_done)
        self._snap_thread.start()

    def spn_cam_fps_value(self):
        return int(self.sources_page.spn_cam_fps.value())

    def _on_snapshot_done(self, res):
        self.btn_snap.setEnabled(True)
        if res.get("error"):
            QMessageBox.warning(self, "拍照失败", str(res["error"]))
            return
        path = res.get("path")
        print(f"【操作】拍照已保存：{path}")
        try:
            from crop_editor import bgr_to_qimage
            QApplication.clipboard().setImage(bgr_to_qimage(res["bgr"]))
        except Exception:
            pass
        QMessageBox.information(self, "拍照完成", f"已保存并复制到剪贴板：\n{path}")

    def _on_float(self):
        if self._float is None:
            self._float = DashcamFloatWindow(self.state)
        self._float.show()
        self._float.raise_()
        self._float.activateWindow()

    def close_float(self):
        if self._float is not None:
            try:
                self._float.close()
            except Exception:
                pass

    # ---- 刷新 ---- #
    def refresh(self):
        try:
            st = self.state.dashcam_status()
        except Exception:
            return
        run = bool(st.get("running"))
        manual = bool(st.get("manual_recording"))
        if run != self._running:
            self._running = run
            if not run:
                self.editor.set_preview_jpeg(None)
        self._manual = manual
        self.btn_run.setText("■ 停止采集" if run else "▶ 启动采集")
        repolish(self.btn_run, "danger" if run else "green")
        self.btn_preroll.setEnabled(run)
        self.btn_manual.setEnabled(run)
        frames = st.get("manual_frames", 0)
        if manual:
            repolish(self.btn_manual, "danger")
            repolish(self.btn_preroll, "danger")
            self.btn_manual.setText(f"■ 停止({frames})")
            self.btn_preroll.setText(f"■ 停止({frames})")
        else:
            repolish(self.btn_manual, "primary")
            repolish(self.btn_preroll, "primary")
            self.btn_manual.setText("● 手动录制")
            self.btn_preroll.setText("⏮ 前置录像")
        c = st.get("canvas") or {}
        if run:
            self.lbl_meta.setText(
                f"画布 {c.get('w')}×{c.get('h')} · 合成 {st.get('compose_fps')}fps · "
                f"实测 {st.get('measured_fps', 0):.0f}fps · 缓冲 {st.get('buffer_seconds', 0):.0f}s · "
                f"已保存 {st.get('saved_count', 0)}")
            parts = []
            for s in st.get("sources") or []:
                size = s.get("size") or [0, 0]
                tag = SRC_LABELS.get(s.get("name"), s.get("name"))
                extra = f"·{s.get('backend')}" if s.get("name") == "desktop" and s.get("backend") else ""
                bad = "·异常" if s.get("last_error") else ""
                parts.append(f"{tag} {size[0]}×{size[1]}@{s.get('fps', 0):.0f}{extra}{bad}")
            ast = self.state.dashcam_audio_status() or {}
            parts.append("麦克风 录音中" if ast.get("running") else "麦克风 关")
            self.lbl_src.setText("　|　".join(parts))
        else:
            self.lbl_meta.setText(
                f"待启动 · 默认画布 {c.get('w')}×{c.get('h')} · "
                f"回溯 {self.spn_pre.value()}s · 已保存 {st.get('saved_count', 0)}")
            self.lbl_src.setText("来源：" + ("、".join(
                SRC_LABELS.get(n, n) for n in self.sources_page.enabled_names()) or "未启用"))

    def _refresh_preview(self):
        if not self._running or not self.isVisible():
            return
        self.editor.set_preview_jpeg(self.state.dashcam_jpeg(80))