# -*- coding: utf-8 -*-
"""测试录像页 + 悬浮控制窗（多画面合成）。

三源（摄像头/桌面/安卓投屏）合成：来源与设备选择、布局模式/打底/画布、
可拖动缩放的 LayoutEditor（运行时以合成帧为底图实时预览）、标记保存、手动录制。
悬浮控制窗 DashcamFloatWindow 为独立置顶无边框窗口，与主页共享同一 AppState，
两处轮询同一后端状态，操作互相可见。
"""
import copy
import os
import time

from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (QWidget, QMessageBox, QHBoxLayout, QVBoxLayout,
                             QFormLayout, QCheckBox, QLabel, QPushButton, QApplication)

import sources
import audio_source
from app_config import get_dashcam_config, save_config, get_snapshot_dir
from compositor import sanitize_layout, new_layout, effective_rects
from layout_editor import SRC_LABELS, CANON_ORDER
from crop_editor import CropDialog, bgr_to_qimage
from ui_res import load_ui

MODES = [("单画面铺满", "solo"), ("左右拼接", "hsplit"), ("上下拼接", "vsplit"),
         ("画中画", "pip"), ("自定义(拖动)", "custom")]
BASES = [("摄像头", "camera"), ("桌面", "desktop"), ("安卓投屏", "adb")]
RATIOS = [("32:9", "3840x1080"), ("16:9", "1280x720"), ("4:3", "1280x960"), ("1:1", "1080x1080"),
          ("9:16", "720x1280"), ("3:4", "960x1280"), ("21:9", "2560x1080"),
          ("自定义", "custom")]
ADB_METHODS = [("自动(H.264优先)", "auto"), ("H.264流畅", "h264"), ("截图轮询", "screencap")]
# 摄像头画面调整：旋转角度 / 翻转方式（写入 layout 无关，直接作用于采集帧）
ROTATIONS = [("0°（不旋转）", 0), ("顺时针 90°", 90), ("180°", 180), ("逆时针 90°", 270)]
FLIPS = [("不翻转", "none"), ("水平镜像", "h"), ("垂直翻转", "v"), ("水平+垂直", "both")]
# 摄像头曝光模式（硬件）：自动 / 手动（手动时用曝光值滑块写 CAP_PROP_EXPOSURE）
EXPOSURE_MODES = [("自动曝光", "auto"), ("手动曝光", "manual")]
# 麦克风采样率 / 声道预设（dshow 后端常见值）
AUDIO_RATES = [("48000 Hz（推荐）", 48000), ("44100 Hz", 44100),
               ("32000 Hz", 32000), ("16000 Hz（语音）", 16000)]
AUDIO_CHANNELS = [("单声道", 1), ("立体声", 2)]
# 首次启动（无 ui_state.json 存档）时左右分栏的默认宽度占比，取自实机手动调整后的比例
DEFAULT_SPLIT_LEFT_FRAC = 0.554


class CollapsibleSection(QWidget):
    """可折叠节：标题按钮（▸/▾ + 标题 + 摘要）+ 内容容器。

    把低频微调控件（画布尺寸步进、标记时长步进）默认收起，精简页面高度与
    按钮数量；点标题展开，收起时标题括注当前值摘要，信息不丢失。
    """

    def __init__(self, title="", parent=None, expanded=False):
        super().__init__(parent)
        self._title = title
        self._summary = ""
        self._expanded = bool(expanded)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        self._toggle = QPushButton()
        self._toggle.setCheckable(True)
        self._toggle.setChecked(self._expanded)
        self._toggle.setFlat(True)
        self._toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle.setProperty("collapsible", True)
        self._toggle.toggled.connect(self._on_toggled)
        outer.addWidget(self._toggle)
        self._content = QWidget()
        self._clay = QHBoxLayout(self._content)
        self._clay.setContentsMargins(0, 0, 0, 0)
        self._clay.setSpacing(6)
        self._content.setVisible(self._expanded)
        outer.addWidget(self._content)
        self._refresh_toggle()

    def content_layout(self):
        """内容容器的布局；把要折叠的控件（或其容器）addWidget 进来。"""
        return self._clay

    def set_expanded(self, on):
        self._toggle.setChecked(bool(on))

    def is_expanded(self):
        return self._expanded

    def set_summary(self, text):
        """设置收起时标题括注的摘要（如当前画布尺寸 / 标记时长）。"""
        self._summary = text or ""
        self._refresh_toggle()

    def _refresh_toggle(self):
        # ▶/▼ 为雅黑必含几何字形（▸/▾ 在部分环境缺字形显示为方框）
        arrow = "▼" if self._expanded else "▶"
        txt = f"{arrow} {self._title}"
        if self._summary:
            txt += f"（{self._summary}）"
        self._toggle.setText(txt)

    def _on_toggled(self, on):
        self._expanded = bool(on)
        self._content.setVisible(on)
        self._refresh_toggle()


def repolish(btn, kind):
    """切换按钮语义色（对应 style.qss 的 QPushButton[kind=...]）后重新抛光。"""
    btn.setProperty("kind", kind)
    st = btn.style()
    st.unpolish(btn)
    st.polish(btn)


def _fill_combo(combo, options, current):
    """按 (文本, 值) 列表重建下拉框，尽量保留原选中值。"""
    combo.blockSignals(True)
    combo.clear()
    for text, val in options:
        combo.addItem(text, val)
    i = combo.findData(current)
    combo.setCurrentIndex(i if i >= 0 else 0)
    combo.blockSignals(False)


def _probe_cameras(max_index=8):
    """逐个序号打开摄像头并读帧，返回 [(序号, 宽, 高)]（后台线程调用）。"""
    import cv2
    found = []
    for i in range(max_index):
        cap = None
        try:
            cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
            if not cap.isOpened():
                cap = cv2.VideoCapture(i)
            if not cap.isOpened():
                continue
            ok, frame = False, None
            for _ in range(15):
                ok, frame = cap.read()
                if ok and frame is not None:
                    break
                time.sleep(0.1)
            if ok and frame is not None:
                h, w = frame.shape[:2]
                found.append((i, int(w), int(h)))
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
    return found


class _CamScanThread(QThread):
    """后台摄像头探测线程，避免打开设备阻塞 UI。"""
    result = pyqtSignal(object)

    def run(self):
        try:
            self.result.emit(_probe_cameras())
        except Exception as e:
            self.result.emit({"error": str(e)})


class _AudioScanThread(QThread):
    """后台音频设备枚举线程（ffmpeg dshow 子进程约 1-2 秒，不能阻塞 UI）。"""
    result = pyqtSignal(object)

    def run(self):
        try:
            self.result.emit(audio_source.list_audio_input_devices())
        except Exception as e:
            self.result.emit({"devices": [], "error": str(e)})


class _SnapshotThread(QThread):
    """后台拍照线程：运行中直接取后端摄像头最新帧（已含画面调整，不抢占设备）；
    未运行时按当前界面参数临时独占打开摄像头抓一帧即释放。保存 PNG 后回传帧供剪贴板。"""
    result = pyqtSignal(object)

    def __init__(self, state, index, width, height, fps, adjust, hw, save_dir, parent=None):
        super().__init__(parent)
        self.state = state
        self.index = int(index)
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.adjust = dict(adjust or {})
        self.hw = dict(hw or {})
        self.save_dir = save_dir

    def _grab_frame(self):
        """取一帧已应用画面调整的 BGR；失败返回 (None, 错误信息)。"""
        st = self.state.dashcam_status() if self.state is not None else {}
        if st.get("running") and "camera" in (st.get("enabled_sources") or []):
            frame = self.state.dashcam_camera_bgr()
            if frame is None:
                return None, "摄像头暂无画面，请稍候重试"
            return frame, ""
        if self.index < 0:
            return None, "未选择有效摄像头"
        src = sources.CameraSource(self.index, self.width, self.height, self.fps,
                                   adjust=self.adjust, hw=self.hw, verbose=False)
        src.start()
        try:
            frame = None
            deadline = time.time() + 8.0
            while time.time() < deadline:
                frame = src.get_bgr()
                if frame is not None:
                    break
                time.sleep(0.1)
            if frame is not None:
                # 首帧曝光/白平衡尚未稳定，多读几帧取最新一帧
                time.sleep(0.5)
                newer = src.get_bgr()
                if newer is not None:
                    frame = newer
        finally:
            src.stop()
        if frame is None:
            return None, src.last_error or f"无法打开摄像头 {self.index}（未连接或被占用）"
        return frame, ""

    def run(self):
        import cv2
        try:
            frame, err = self._grab_frame()
            if frame is None:
                self.result.emit({"error": err})
                return
            frame = frame.copy()
            os.makedirs(self.save_dir, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            path = os.path.join(self.save_dir, f"snapshot_cam{self.index}_{ts}.png")
            ok, buf = cv2.imencode(".png", frame)
            if not ok:
                self.result.emit({"error": "PNG 编码失败"})
                return
            # imencode + tofile：项目路径含中文，cv2.imwrite 在非 ASCII 路径下会静默失败
            buf.tofile(path)
            self.result.emit({"path": path, "bgr": frame})
        except Exception as e:
            self.result.emit({"error": str(e)})


class DashcamPage(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self._layout = new_layout()
        self._dragging = False      # 编辑器拖动中（避免状态轮询回写导致抖动）
        self._running = False
        self._manual = False
        self._preview_on = False
        self._float = None
        self._cam_thread = None      # 摄像头后台探测线程
        self._cam_scan_ts = 0.0      # 上次探测时间（节流）
        self._snap_thread = None     # 拍照后台线程
        self._audio_thread = None    # 音频设备后台枚举线程
        self._audio_preview = None   # 预览用 MicrophoneSource（未启动录像时测试麦克风）
        self._crop = [0.0, 0.0, 1.0, 1.0]   # 当前裁切保留区（归一化，由可视化对话框设置）
        self._build()
        self._load_from_config()
        self._refresh_devices(adb=False)

        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self._refresh_status)
        self._status_timer.start(1000)

        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._refresh_preview)
        self._preview_timer.start(66)     # ~15fps 预览

        # 麦克风电平轮询：~10Hz，运行中读 dashcam、未运行时读预览源
        self._audio_level_timer = QTimer(self)
        self._audio_level_timer.timeout.connect(self._refresh_audio_level)
        self._audio_level_timer.start(100)

        self._refresh_status()
        QTimer.singleShot(200, self.auto_refresh)   # 进页即静默自检设备/摄像头

    # ================================================================== #
    # 构建 UI
    # ================================================================== #
    def _build(self):
        """界面结构见 ui/page_dashcam.ui；此处只做选项填充、控件映射与信号接线。"""
        load_ui("page_dashcam.ui", self)

        # 下拉框选项携带 userData，无法写在 .ui 里，统一在代码中填充
        for combo, options in ((self.cmb_adb_method, ADB_METHODS), (self.cmb_mode, MODES),
                               (self.cmb_base, BASES), (self.cmb_ratio, RATIOS),
                               (self.cmb_rotation, ROTATIONS), (self.cmb_flip, FLIPS),
                               (self.cmb_exposure, EXPOSURE_MODES),
                               (self.cmb_audio_rate, AUDIO_RATES),
                               (self.cmb_audio_ch, AUDIO_CHANNELS)):
            for text, val in options:
                combo.addItem(text, val)

        # 「各来源状态」按来源名在 .ui 中静态命名，映射回字典；
        # 图层表（可见/锁比例/上下移）行随启用来源动态生成，见 _rebuild_layer_rows
        self.lbl_src = {n: getattr(self, "lbl_src_" + n) for n in CANON_ORDER}
        self.chk_fit = {}
        self.chk_vis = {}

        self.chk_camera.toggled.connect(self._on_enabled_toggled)
        self.chk_desktop.toggled.connect(self._on_enabled_toggled)
        self.chk_adb.toggled.connect(self._on_enabled_toggled)
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        self.chk_preserve.toggled.connect(self._on_preserve_toggled)

        # 画布宽/高与前置录像回溯时长的大号步进按钮（原生微调箭头已在 .ui 中隐藏）
        for btn, spin, step in ((self.btn_w_minus, self.spn_canvas_w, -1),
                                (self.btn_w_plus, self.spn_canvas_w, +1),
                                (self.btn_h_minus, self.spn_canvas_h, -1),
                                (self.btn_h_plus, self.spn_canvas_h, +1),
                                (self.btn_pre_minus, self.spn_pre, -1),
                                (self.btn_pre_plus, self.spn_pre, +1)):
            btn.clicked.connect(lambda _=False, s=spin, d=step: s.stepBy(d))

        # 画布尺寸 / 前置时长的步进微调默认收起（点标题展开），精简页面按钮与高度
        self.canvas_section = CollapsibleSection("微调", expanded=False)
        self.canvas_section.content_layout().addWidget(self.canvas_micro)
        self.canvas_micro.layout().setContentsMargins(0, 0, 0, 0)
        self.form_lay.setWidget(3, QFormLayout.ItemRole.FieldRole, self.canvas_section)
        self.mark_section = CollapsibleSection("微调", expanded=False)
        self.mark_section.content_layout().addWidget(self.mark_micro)
        self.mark_micro.layout().setContentsMargins(0, 0, 0, 0)
        self.form_mark.setWidget(0, QFormLayout.ItemRole.FieldRole, self.mark_section)
        self.spn_pre.valueChanged.connect(self._refresh_mark_summary)

        # 摄像头画面调整 / 麦克风 整组默认折叠（点标题展开），进一步压缩页面高度
        self.adjust_section = CollapsibleSection("摄像头画面调整", expanded=False)
        _aj = self.lay_right.indexOf(self.adjust_box)
        self.adjust_section.content_layout().addWidget(self.adjust_box)
        self.lay_right.insertWidget(_aj, self.adjust_section)
        self.audio_section = CollapsibleSection("麦克风", expanded=False)
        _au = self.lay_root.indexOf(self.audio_box)
        self.audio_section.content_layout().addWidget(self.audio_box)
        self.lay_root.insertWidget(_au, self.audio_section)
        self.chk_audio.toggled.connect(self._refresh_audio_summary)
        self.cmb_audio_device.currentIndexChanged.connect(self._refresh_audio_summary)

        self.cmb_mode.currentIndexChanged.connect(self._on_mode_changed)
        self.cmb_base.currentIndexChanged.connect(self._on_base_changed)
        self.cmb_ratio.currentIndexChanged.connect(self._on_ratio_changed)
        self.spn_canvas_w.valueChanged.connect(self._on_canvas_changed)
        self.spn_canvas_h.valueChanged.connect(self._on_canvas_changed)
        self.editor.layoutChanged.connect(self._on_layout_changed)

        # 软件画面调整：亮度/对比度/饱和度滑块 + 旋转/翻转下拉任一变化即实时应用（启动中）
        for sld in (self.sld_brightness, self.sld_contrast, self.sld_saturation):
            sld.valueChanged.connect(self._on_adjust_changed)
        self.cmb_rotation.currentIndexChanged.connect(self._on_adjust_changed)
        self.cmb_flip.currentIndexChanged.connect(self._on_adjust_changed)
        # 硬件曝光：模式切换 + 曝光值滑块，实时写入相机参数
        self.cmb_exposure.currentIndexChanged.connect(self._on_exposure_mode_changed)
        self.sld_exposure.valueChanged.connect(self._on_hw_changed)
        # 裁切：在画面上框选（可视化对话框，无需填数值）
        self.btn_crop.clicked.connect(self._on_crop_clicked)
        self.btn_adjust_reset.clicked.connect(self._on_adjust_reset)

        self.btn_save.clicked.connect(self._on_save)
        self.btn_reset.clicked.connect(self._on_reset)
        self.btn_start.clicked.connect(self._on_start)
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_float.clicked.connect(self._on_float)
        self.btn_mark.clicked.connect(self._on_preroll)
        self.btn_manual.clicked.connect(self._on_manual)
        self.btn_snapshot.clicked.connect(self._on_snapshot)

        # 麦克风面板：勾选/设备/采样率/声道变化 → 重启预览；刷新按钮 → 后台枚举
        self.chk_audio.toggled.connect(self._on_audio_toggled)
        self.cmb_audio_device.currentIndexChanged.connect(self._on_audio_device_changed)
        self.cmb_audio_rate.currentIndexChanged.connect(self._on_audio_param_changed)
        self.cmb_audio_ch.currentIndexChanged.connect(self._on_audio_param_changed)
        self.btn_audio_refresh.clicked.connect(self._on_audio_refresh_clicked)

        # 窗口缩放时按 55:45 分配增量，保持手动调整后的内部布局比例
        self.split.setStretchFactor(0, 55)
        self.split.setStretchFactor(1, 45)

    # ================================================================== #
    # 载入配置 / 设备枚举
    # ================================================================== #
    def _load_from_config(self):
        cfg = get_dashcam_config()
        sc = cfg["sources_cfg"]
        toggles = sc["sources"]
        self.chk_camera.setChecked(bool(toggles.get("camera")))
        self.chk_desktop.setChecked(bool(toggles.get("desktop")))
        self.chk_adb.setChecked(bool(toggles.get("adb")))
        cam_idx = int(sc.get("camera_index", 0))
        self.cmb_cam.addItem(f"摄像头 {cam_idx}（后台检测中…）", cam_idx)
        self.spn_cam_fps.setValue(int(sc.get("camera_fps", 30)))
        # 显示器：先按保存值预填一项，刷新时再按实际枚举恢复选中
        mon_idx = int(sc.get("desktop_monitor", 1))
        self.cmb_monitor.addItem(f"显示器 {mon_idx}", mon_idx)
        # 麦克风：恢复启用开关、设备名（先占位，后台枚举后刷新）、采样率、声道
        self.chk_audio.blockSignals(True)
        self.chk_audio.setChecked(bool(sc.get("audio_enabled", False)))
        self.chk_audio.blockSignals(False)
        saved_dev = (sc.get("audio_device") or "").strip()
        self.cmb_audio_device.blockSignals(True)
        self.cmb_audio_device.clear()
        self.cmb_audio_device.addItem(saved_dev if saved_dev else "（未选择：点右侧刷新枚举）",
                                      saved_dev)
        self.cmb_audio_device.blockSignals(False)
        _fill_combo(self.cmb_audio_rate, AUDIO_RATES, int(sc.get("audio_sample_rate", 48000)))
        _fill_combo(self.cmb_audio_ch, AUDIO_CHANNELS, int(sc.get("audio_channels", 1)))
        _fill_combo(self.cmb_adb_method, ADB_METHODS, sc.get("adb_method", "auto"))
        # 安卓设备：先给出「自动」+ 配置中的序列号，枚举交给「刷新」按钮
        serial = (sc.get("adb_serial") or "").strip()
        opts = [("自动（第一个设备）", "")]
        if serial:
            opts.append((f"{serial}（已保存）", serial))
        _fill_combo(self.cmb_adb, opts, serial)
        self.spn_pre.setValue(int(cfg.get("pre_seconds", 30)))
        self._apply_adjust_widgets(sc.get("camera_adjust") or {})
        self._apply_hw_widgets(sc.get("camera_hw") or {})

        lay = sanitize_layout(cfg["layout"])
        self._layout = copy.deepcopy(lay)
        self.spn_canvas_w.blockSignals(True)
        self.spn_canvas_h.blockSignals(True)
        self.spn_canvas_w.setValue(lay["canvas"]["w"])
        self.spn_canvas_h.setValue(lay["canvas"]["h"])
        self.spn_canvas_w.blockSignals(False)
        self.spn_canvas_h.blockSignals(False)
        self._sync_ratio_combo(lay["canvas"]["w"], lay["canvas"]["h"])
        _fill_combo(self.cmb_mode, MODES, lay["mode"])
        _fill_combo(self.cmb_base, BASES, lay["base"])
        # 「锁定原始比例」：无显式偏好时用当前模式的默认 fit 填充，保证开关显示与实际一致
        fit_map = dict(self._layout.get("fit") or {})
        eff_default = effective_rects(self._layout, list(CANON_ORDER))
        for name in CANON_ORDER:
            if name not in fit_map:
                fit_map[name] = bool(eff_default.get(name, {}).get("fit", False))
        self._layout["fit"] = fit_map
        self.chk_preserve.blockSignals(True)
        self.chk_preserve.setChecked(bool(lay.get("native", True)))
        self.chk_preserve.blockSignals(False)
        self.editor.set_layout(self._layout)
        self.editor.set_enabled(self._ui_enabled())
        self._sync_source_controls()
        self._rebuild_layer_rows()
        self._refresh_canvas_summary()
        self._refresh_audio_summary()

    def _refresh_devices(self, adb=True, silent=False):
        # 显示器（mss，快）
        cur_mon = self.cmb_monitor.currentData()
        self.cmb_monitor.blockSignals(True)
        self.cmb_monitor.clear()
        try:
            mons = sources.list_monitors().get("monitors") or []
        except Exception:
            mons = []
        if not mons:
            self.cmb_monitor.addItem("显示器 1", 1)
        else:
            # mss.monitors: [0]=所有屏拼接虚拟屏，[1..N]=各物理显示器
            multi = len(mons) > 2   # 2 条说明只有 1 个物理屏，无需显示“全部拼接”
            for i, m in enumerate(mons):
                if i == 0 and not multi:
                    continue        # 单屏时跳过索引 0（与索引 1 完全相同）
                w = m.get("width", "?")
                h = m.get("height", "?")
                left = m.get("left", 0)
                top = m.get("top", 0)
                if i == 0:
                    label = f"全部显示器（拼接 {w}x{h}）"
                elif i == 1:
                    label = f"显示器 {i}（主屏 {w}x{h}）"
                else:
                    label = f"显示器 {i}（{w}x{h} @ {left},{top}）"
                self.cmb_monitor.addItem(label, i)
        i = self.cmb_monitor.findData(cur_mon)
        if i < 0:
            i = self.cmb_monitor.findData(1)  # 回退到第一个物理显示器，而非“全部拼接”
        self.cmb_monitor.setCurrentIndex(max(0, i))
        self.cmb_monitor.blockSignals(False)
        # 安卓设备（adb 子进程，可能较慢，仅按需）
        if not adb:
            return
        cur_adb = self.cmb_adb.currentData()
        adb_path = get_dashcam_config()["sources_cfg"].get("adb_path") or "adb"
        try:
            devs = sources.list_adb_devices(adb_path).get("devices") or []
        except Exception:
            devs = []
        opts = [("自动（第一个设备）", "")]
        for d in devs:
            ser = d.get("serial")
            if ser:
                opts.append((f"{ser}（{d.get('state', 'device')}）", ser))
        if cur_adb and cur_adb not in [v for _t, v in opts]:
            opts.append((f"{cur_adb}（未连接?）", cur_adb))
        _fill_combo(self.cmb_adb, opts, cur_adb)
        msg = f"显示器 {self.cmb_monitor.count()} 个 · 已授权安卓设备 {len(devs)} 台"
        if silent:
            self.hint_src.setText("已刷新：" + msg + "；摄像头后台检测中…")
        else:
            QMessageBox.information(self, "刷新完成", msg)
        self._sync_source_controls()

    # ================================================================== #
    # 分栏几何（供主窗口持久化「手动调整的尺寸/比例」）
    # ================================================================== #
    def split_sizes(self):
        return [int(v) for v in self.split.sizes()]

    def set_split_sizes(self, sizes):
        """按绝对像素设置左右分栏宽度；非法输入忽略。"""
        try:
            vals = [int(v) for v in (sizes or [])]
        except (TypeError, ValueError):
            return
        if len(vals) != 2 or min(vals) < 0 or sum(vals) <= 0:
            return
        self.split.setSizes(vals)

    def apply_split_ratio(self, left_frac=DEFAULT_SPLIT_LEFT_FRAC):
        """按比例铺满当前分栏宽度（无存档时的首启默认）。"""
        total = int(self.split.width())
        if total <= 0:
            return
        left_frac = max(0.2, min(0.8, float(left_frac)))
        left = int(total * left_frac)
        self.split.setSizes([left, total - left])

    # ================================================================== #
    # 布局交互
    # ================================================================== #
    def _ui_enabled(self):
        en = []
        if self.chk_camera.isChecked():
            en.append("camera")
        if self.chk_desktop.isChecked():
            en.append("desktop")
        if self.chk_adb.isChecked():
            en.append("adb")
        return [n for n in CANON_ORDER if n in en]

    def _on_enabled_toggled(self, _=False):
        self.editor.set_enabled(self._ui_enabled())
        self._sync_source_controls()
        self._rebuild_layer_rows()

    def _on_fit_toggled(self, name, on):
        """图层表「锁比例」开关：写入 layout["fit"][name] 并实时生效。"""
        fit = dict(self._layout.get("fit") or {})
        fit[name] = bool(on)
        self._layout["fit"] = fit
        self.editor.set_layout(self._layout)
        self._live_apply()

    def _on_vis_toggled(self, name, on):
        """图层表「可见」开关：写入 layout["vis"][name]，合成器跳过隐藏图层（录制同步）。"""
        vis = dict(self._layout.get("vis") or {})
        vis[name] = bool(on)
        self._layout["vis"] = vis
        self.editor.set_layout(self._layout)
        self._live_apply()

    def _live_apply(self):
        if self._running:
            self.state.dashcam_set_layout(self._layout)

    def _on_preserve_toggled(self, _=False):
        """「原始流保真」开关：开启时录制器按各路原始分辨率自动定画布；手动画布/比例会自动取消勾选（见 _override_preserve）。"""
        self._layout["native"] = self.chk_preserve.isChecked()
        self.editor.set_layout(self._layout)
        self._live_apply()

    def _override_preserve(self):
        """手动调整画布宽×高或比例优先于「画布自动跟随来源」：取消保真，避免录制器把手动值改回。"""
        if self.chk_preserve.isChecked():
            self.chk_preserve.setChecked(False)

    # ================================================================== #
    # 摄像头画面调整（曝光=硬件参数；亮度/对比度/饱和度/旋转/翻转/裁切=软件）
    # ================================================================== #
    def _current_adjust(self):
        """从控件读取当前软件画面调整参数（裁切取可视化框选结果 self._crop）。"""
        return {
            "brightness": int(self.sld_brightness.value()),
            "contrast": int(self.sld_contrast.value()),
            "saturation": int(self.sld_saturation.value()),
            "rotation": int(self.cmb_rotation.currentData() or 0),
            "flip": self.cmb_flip.currentData() or "none",
            "crop": list(self._crop),
        }

    def _current_hw(self):
        """从控件读取摄像头硬件曝光参数（自动/手动 + 曝光值）。"""
        manual = (self.cmb_exposure.currentData() == "manual")
        return {
            "auto_exposure": not manual,
            "exposure": int(self.sld_exposure.value()),
        }

    def _apply_adjust_widgets(self, params):
        """把软件调整参数回写到控件（阻塞信号避免递归），并刷新标签与裁切状态。"""
        p = sources.sanitize_adjust(params)
        for sld, key in ((self.sld_brightness, "brightness"),
                         (self.sld_contrast, "contrast"), (self.sld_saturation, "saturation")):
            sld.blockSignals(True)
            sld.setValue(int(round(p[key])))
            sld.blockSignals(False)
        i = self.cmb_rotation.findData(int(p["rotation"]))
        self.cmb_rotation.blockSignals(True)
        self.cmb_rotation.setCurrentIndex(i if i >= 0 else 0)
        self.cmb_rotation.blockSignals(False)
        j = self.cmb_flip.findData(p["flip"])
        self.cmb_flip.blockSignals(True)
        self.cmb_flip.setCurrentIndex(j if j >= 0 else 0)
        self.cmb_flip.blockSignals(False)
        self._crop = [float(v) for v in p["crop"]]
        self._update_adjust_labels()

    def _apply_hw_widgets(self, hw):
        """把硬件曝光参数回写到控件（阻塞信号避免递归）。"""
        h = sources.sanitize_hw(hw)
        mode = "auto" if h["auto_exposure"] else "manual"
        k = self.cmb_exposure.findData(mode)
        self.cmb_exposure.blockSignals(True)
        self.cmb_exposure.setCurrentIndex(k if k >= 0 else 0)
        self.cmb_exposure.blockSignals(False)
        self.sld_exposure.blockSignals(True)
        self.sld_exposure.setValue(int(round(h["exposure"])))
        self.sld_exposure.blockSignals(False)
        self._update_adjust_labels()

    def _crop_status_text(self):
        """裁切状态标签文本：全画面或保留区百分比。"""
        cx, cy, cw, ch = self._crop
        full = cx <= 1e-6 and cy <= 1e-6 and cw >= 1 - 1e-6 and ch >= 1 - 1e-6
        if full:
            return "全画面（未裁切）"
        return (f"保留区 起点({int(round(cx * 100))}%,{int(round(cy * 100))}%) · "
                f"宽{int(round(cw * 100))}% × 高{int(round(ch * 100))}%")

    def _update_adjust_labels(self):
        self.lbl_exposure_val.setText(str(int(self.sld_exposure.value())))
        self.lbl_brightness_val.setText(str(int(self.sld_brightness.value())))
        self.lbl_contrast_val.setText(str(int(self.sld_contrast.value())))
        self.lbl_saturation_val.setText(str(int(self.sld_saturation.value())))
        # 曝光值滑块仅手动模式可用（自动曝光时置灰）
        self.sld_exposure.setEnabled(self.cmb_exposure.currentData() == "manual")
        self.lbl_crop_status.setText(self._crop_status_text())

    def _on_adjust_changed(self, *_):
        self._update_adjust_labels()
        if self._running:
            self.state.dashcam_set_camera_adjust(self._current_adjust())

    def _on_exposure_mode_changed(self, *_):
        self._update_adjust_labels()
        if self._running:
            self.state.dashcam_set_camera_hw(self._current_hw())

    def _on_hw_changed(self, *_):
        self._update_adjust_labels()
        if self._running:
            self.state.dashcam_set_camera_hw(self._current_hw())

    def _on_crop_clicked(self):
        """打开可视化裁切对话框，在实时画面上直接框选保留区（所见即所得）。"""
        sc = get_dashcam_config()["sources_cfg"]
        dlg = CropDialog(self.state, self._cam_index(), self._current_adjust(),
                         self._current_hw(),
                         cam_w=int(sc.get("camera_width", 1280)),
                         cam_h=int(sc.get("camera_height", 720)),
                         cam_fps=int(sc.get("camera_fps", 20)),
                         parent=self)
        if dlg.exec():
            self._crop = sources.sanitize_adjust({"crop": dlg.get_crop()})["crop"]
            self._update_adjust_labels()
            if self._running:
                self.state.dashcam_set_camera_adjust(self._current_adjust())

    def _on_adjust_reset(self):
        """一键复位为“原样”：软件调整归零 + 曝光恢复自动。"""
        self._apply_adjust_widgets(sources.DEFAULT_ADJUST)
        self._apply_hw_widgets(sources.DEFAULT_HW)
        if self._running:
            self.state.dashcam_set_camera_adjust(self._current_adjust())
            self.state.dashcam_set_camera_hw(self._current_hw())

    # ================================================================== #
    # 设备自检（摄像头后台探测 / 进页静默刷新）
    # ================================================================== #
    def _cam_index(self):
        """当前选中的摄像头序号；无有效选择时 -1。"""
        try:
            return int(self.cmb_cam.currentData())
        except (TypeError, ValueError):
            return -1

    def _sync_source_controls(self):
        """参数控件跟随来源勾选联动置灰；运行中全部锁定。"""
        run = self._running
        self.chk_camera.setEnabled(not run)
        self.chk_desktop.setEnabled(not run)
        self.chk_adb.setEnabled(not run)
        self.btn_refresh.setEnabled(not run)
        self.cmb_cam.setEnabled((not run) and self.chk_camera.isChecked())
        self.spn_cam_fps.setEnabled((not run) and self.chk_camera.isChecked())
        self.cmb_monitor.setEnabled((not run) and self.chk_desktop.isChecked())
        self.cmb_adb.setEnabled((not run) and self.chk_adb.isChecked())
        self.cmb_adb_method.setEnabled((not run) and self.chk_adb.isChecked())
        # 画面调整：仅在启用摄像头时可用；启动后仍可实时调整（不锁定）
        self.adjust_box.setEnabled(self.chk_camera.isChecked())
        # 麦克风：运行中锁定设备/采样率/声道（更改需重启录像）；勾选可取消（仅停止预览）
        self.chk_audio.setEnabled(not run)
        self.cmb_audio_device.setEnabled((not run) and self.chk_audio.isChecked())
        self.cmb_audio_rate.setEnabled((not run) and self.chk_audio.isChecked())
        self.cmb_audio_ch.setEnabled((not run) and self.chk_audio.isChecked())
        self.btn_audio_refresh.setEnabled(not run)

    def auto_refresh(self):
        """进入页面时静默刷新显示器/安卓设备 + 后台探测摄像头 + 枚举音频设备（不弹窗）。"""
        if self._running:
            return
        self._refresh_devices(adb=True, silent=True)
        self._start_camera_scan()
        self._start_audio_scan()

    def _on_refresh_clicked(self):
        self._refresh_devices(adb=True, silent=False)
        self._start_camera_scan(force=True)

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
            self.hint_src.setText("摄像头检测失败：" + str(found.get("error")))
            return
        cur = self._cam_index()
        opts = [(f"摄像头 {i}（{w}x{h}）", i) for i, w, h in found]
        if not opts:
            opts = [("未检测到摄像头（检查连接后点刷新）", -1)]
            self.hint_src.setText("未检测到可用摄像头；请检查连接后点「刷新」。")
        elif cur not in [v for _t, v in opts]:
            opts.append((f"摄像头 {cur}（保存值·本次未检测到）", cur))
        _fill_combo(self.cmb_cam, opts, cur)
        self._sync_source_controls()

    # ================================================================== #
    # 麦克风（音频）：设备枚举 / 预览源生命周期 / 实时电平
    # ================================================================== #
    def _on_audio_refresh_clicked(self):
        self._start_audio_scan(force=True)

    def _start_audio_scan(self, force=False):
        """后台线程枚举音频输入设备（ffmpeg dshow 约 1-2 秒）。"""
        if self._audio_thread is not None and self._audio_thread.isRunning():
            return
        self.btn_audio_refresh.setEnabled(False)
        self.lbl_audio_status.setText("枚举中…")
        self._audio_thread = _AudioScanThread(self)
        self._audio_thread.result.connect(self._apply_audio_scan)
        self._audio_thread.start()

    def _apply_audio_scan(self, res):
        self.btn_audio_refresh.setEnabled(True)
        if not isinstance(res, dict):
            self.lbl_audio_status.setText("枚举失败")
            return
        err = res.get("error")
        devices = res.get("devices") or []
        cur = self.cmb_audio_device.currentData() or ""
        # 首项为“不录音”（空值），后面是各设备友好名
        opts = [("（不录音）", "")]
        for d in devices:
            name = d.get("name") or ""
            if name:
                opts.append((name, name))
        if cur and cur not in [v for _t, v in opts]:
            opts.append((f"{cur}（本次未检测到）", cur))
        _fill_combo(self.cmb_audio_device, opts, cur)
        if err and not devices:
            self.lbl_audio_status.setText(f"无设备：{err}")
        else:
            self.lbl_audio_status.setText(f"检测到 {len(devices)} 个输入设备")
        self._sync_source_controls()
        self._refresh_audio_summary()
        # 若勾选了启用且选中了设备，开启预览源
        self._restart_audio_preview()

    def _on_audio_toggled(self, _on):
        self._sync_source_controls()
        self._restart_audio_preview()

    def _on_audio_device_changed(self, *_):
        self._restart_audio_preview()

    def _on_audio_param_changed(self, *_):
        self._restart_audio_preview()

    def _current_audio_params(self):
        """从控件读取当前音频参数（传给 start_dashcam / 预览源）。"""
        return {
            "enabled": bool(self.chk_audio.isChecked()),
            "device": (self.cmb_audio_device.currentData() or "").strip(),
            "sample_rate": int(self.cmb_audio_rate.currentData() or 48000),
            "channels": int(self.cmb_audio_ch.currentData() or 1),
        }

    def _restart_audio_preview(self):
        """重启预览麦克风源：仅在未运行录像 + 勾选启用 + 选中设备时开启。

        预览源与 dashcam 不能同时占用同一设备，启动录像前必须先停预览。
        """
        self._stop_audio_preview()
        if self._running:
            return
        p = self._current_audio_params()
        if not p["enabled"] or not p["device"]:
            return
        try:
            self._audio_preview = audio_source.MicrophoneSource(
                device_name=p["device"],
                sample_rate=p["sample_rate"],
                channels=p["channels"],
                buffer_seconds=5.0,      # 预览只需很短缓冲（不写盘）
                verbose=False,
            )
            self._audio_preview.start()
        except Exception as e:
            self.lbl_audio_status.setText(f"预览启动失败：{e}")
            self._audio_preview = None

    def _stop_audio_preview(self):
        if self._audio_preview is not None:
            try:
                self._audio_preview.stop()
            except Exception:
                pass
            self._audio_preview = None

    def _refresh_audio_level(self):
        """~10Hz 轮询麦克风电平并更新进度条/状态标签。

        运行中读 dashcam 的音频源；未运行时读预览源；都没有则清零。
        """
        rms, peak = 0.0, 0.0
        status_txt = ""
        if self._running:
            rms, peak = self.state.dashcam_audio_level()
            st = self.state.dashcam_audio_status() or {}
            if not st.get("running"):
                status_txt = "未启用" if not self.chk_audio.isChecked() else "启动中…"
            elif st.get("last_error"):
                status_txt = f"错误：{st['last_error']}"
            else:
                status_txt = f"运行中 · RMS {int(round(rms * 100))}% · Peak {int(round(peak * 100))}%"
        elif self._audio_preview is not None:
            try:
                rms, peak = self._audio_preview.get_level()
                err = self._audio_preview.last_error
                if err:
                    status_txt = f"预览错误：{err}"
                else:
                    status_txt = f"预览中 · RMS {int(round(rms * 100))}% · Peak {int(round(peak * 100))}%"
            except Exception as e:
                status_txt = f"预览异常：{e}"
        else:
            if not self.chk_audio.isChecked():
                status_txt = "未启用"
            elif not (self.cmb_audio_device.currentData() or "").strip():
                status_txt = "未选择设备"
            else:
                status_txt = "未启动"
        # RMS 转百分比（0..100），用平方根压缩让小声也能看到波动
        pct = int(round(min(1.0, max(0.0, rms)) ** 0.5 * 100))
        self.bar_audio_level.setValue(pct)
        self.lbl_audio_status.setText(status_txt)

    def _refresh_canvas_summary(self):
        """折叠节收起时在标题括注当前画布尺寸（多处 blockSignals 设值，故手动刷新）。"""
        self.canvas_section.set_summary(
            f"{self.spn_canvas_w.value()} × {self.spn_canvas_h.value()}")

    def _refresh_mark_summary(self, *_):
        """折叠节收起时在标题括注当前前置录像回溯时长。"""
        self.mark_section.set_summary(
            f"回溯 {self.spn_pre.value()} 秒")

    def _refresh_audio_summary(self, *_):
        """麦克风折叠节标题摘要：启用状态 + 当前设备。"""
        if not self.chk_audio.isChecked():
            self.audio_section.set_summary("未启用")
        else:
            dev = (self.cmb_audio_device.currentData() or "").strip()
            self.audio_section.set_summary("已启用 · " + (dev or "未选设备"))

    def _on_mode_changed(self):
        self._layout["mode"] = self.cmb_mode.currentData()
        self.editor.set_layout(self._layout)
        self._live_apply()

    def _on_base_changed(self):
        self._layout["base"] = self.cmb_base.currentData()
        self.editor.set_base(self._layout["base"])
        self._live_apply()
        self._rebuild_layer_rows()

    def _layer_stack(self):
        """当前启用来源按「顶→底」返回来源名列表（按生效矩形 z 降序）。"""
        enabled = self._ui_enabled()
        eff = effective_rects(self._layout, enabled)
        return sorted(enabled, key=lambda n: -int(eff.get(n, {}).get("z", 0)))

    def _rebuild_layer_rows(self):
        """按当前生效层级（顶→底）重建图层表行：[可见][来源名][锁比例][▲][▼]。

        行随启用来源动态生成（容器 layers_host / lay_layers 见 ui/page_dashcam.ui）。
        """
        lay = self.lay_layers
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        fit_map = self._layout.get("fit") or {}
        vis_map = self._layout.get("vis") or {}
        self.chk_fit = {}
        self.chk_vis = {}
        stack = self._layer_stack()
        for pos, name in enumerate(stack):
            row = QWidget(self.layers_host)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(6)
            cv = QCheckBox("可见", row)
            cv.setToolTip("在合成画面中显示/隐藏该图层（预览与录制同步生效；"
                          "编辑器中以虚线框显示便于重新启用）")
            cv.setChecked(bool(vis_map.get(name, True)))
            cv.toggled.connect(lambda on, n=name: self._on_vis_toggled(n, on))
            text = SRC_LABELS[name] + ("（打底）" if name == self._layout.get("base") else "")
            lb = QLabel(text, row)
            cf = QCheckBox("锁比例", row)
            cf.setToolTip("保持来源原始比例居中留黑边；取消则拉伸填满矩形")
            cf.setChecked(bool(fit_map.get(name, False)))
            cf.toggled.connect(lambda on, n=name: self._on_fit_toggled(n, on))
            rl.addWidget(cv)
            rl.addWidget(lb)
            rl.addWidget(cf)
            rl.addStretch(1)
            up = QPushButton("▲", row)
            dn = QPushButton("▼", row)
            for b in (up, dn):
                b.setFixedSize(28, 24)
                # 紧凑符号按钮：去掉 qss 默认内边距，避免小尺寸下符号被压空不可见
                b.setProperty("compact", True)
            up.setToolTip("上移一层（更靠上显示）")
            dn.setToolTip("下移一层（更靠下显示）")
            up.setEnabled(pos > 0)
            dn.setEnabled(pos < len(stack) - 1)
            up.clicked.connect(lambda _=False, n=name: self._on_layer_move(n, "up"))
            dn.clicked.connect(lambda _=False, n=name: self._on_layer_move(n, "down"))
            rl.addWidget(up)
            rl.addWidget(dn)
            lay.addWidget(row)
            self.chk_vis[name] = cv
            self.chk_fit[name] = cf
        if not stack:
            tip = QLabel("勾选至少一个画面来源后在此调整图层", self.layers_host)
            tip.setProperty("hint", True)
            lay.addWidget(tip)

    def _on_layer_move(self, name, kind):
        """调整指定来源的叠放层级：up/down 各移一层（图层表次序为顶→底）。"""
        old = self._layer_stack()
        if not name or name not in old or len(old) < 2:
            return
        i = old.index(name)
        stack = [n for n in old if n != name]
        if kind == "up":
            stack.insert(max(0, i - 1), name)
        else:
            stack.insert(min(len(stack), i + 1), name)
        if stack == old:
            return
        # 写回布局：order 即底→顶次序（预设模式下合成器仍会强制打底来源最底）；
        # custom 模式矩形 z 为权威，存在则一并重写
        bottom_up = list(reversed(stack))
        self._layout["order"] = bottom_up
        for idx, n in enumerate(bottom_up):
            if n in (self._layout.get("rects") or {}):
                self._layout["rects"][n]["z"] = idx
        self.editor.set_layout(self._layout)
        self._live_apply()
        self._rebuild_layer_rows()

    def _on_ratio_changed(self):
        """选择画面比例预设：按预设分辨率设置画布宽×高（「自定义」则交由宽/高微调）。"""
        self._override_preserve()
        data = self.cmb_ratio.currentData()
        if not data or data == "custom":
            return
        parts = str(data).split("x")
        if len(parts) != 2:
            return
        w, h = int(parts[0]), int(parts[1])
        self.spn_canvas_w.blockSignals(True)
        self.spn_canvas_h.blockSignals(True)
        self.spn_canvas_w.setValue(w)
        self.spn_canvas_h.setValue(h)
        self.spn_canvas_w.blockSignals(False)
        self.spn_canvas_h.blockSignals(False)
        self._on_canvas_changed()

    def _sync_ratio_combo(self, w, h):
        """按当前画布宽高匹配比例预设；无匹配则显示「自定义」（阻塞信号避免递归）。"""
        from math import gcd

        def red(a, b):
            g = gcd(int(a), int(b)) or 1
            return (int(a) // g, int(b) // g)

        cur = red(w, h)
        found = self.cmb_ratio.findData("custom")
        self.cmb_ratio.blockSignals(True)
        for i in range(self.cmb_ratio.count()):
            d = self.cmb_ratio.itemData(i)
            if d and d != "custom":
                pw, ph = str(d).split("x")
                if red(pw, ph) == cur:
                    found = i
                    break
        self.cmb_ratio.setCurrentIndex(found if found >= 0 else 0)
        self.cmb_ratio.blockSignals(False)

    def _on_canvas_changed(self):
        self._override_preserve()
        w = self.spn_canvas_w.value()
        h = self.spn_canvas_h.value()
        self._layout["canvas"] = {"w": w, "h": h}
        self._sync_ratio_combo(w, h)
        self.editor.set_layout(self._layout)
        self._live_apply()
        self._refresh_canvas_summary()

    def _on_layout_changed(self, layout, final):
        self._dragging = not final
        self._layout = layout
        mode = layout.get("mode", "custom")
        if self.cmb_mode.currentData() != mode:
            i = self.cmb_mode.findData(mode)
            if i >= 0:
                self.cmb_mode.blockSignals(True)
                self.cmb_mode.setCurrentIndex(i)
                self.cmb_mode.blockSignals(False)
        self._live_apply()
        if final:
            self._rebuild_layer_rows()

    def _sync_widgets_from_layout(self, lay):
        _fill_combo(self.cmb_mode, MODES, lay.get("mode"))
        _fill_combo(self.cmb_base, BASES, lay.get("base"))
        self.spn_canvas_w.blockSignals(True)
        self.spn_canvas_h.blockSignals(True)
        self.spn_canvas_w.setValue(int(lay["canvas"]["w"]))
        self.spn_canvas_h.setValue(int(lay["canvas"]["h"]))
        self.spn_canvas_w.blockSignals(False)
        self.spn_canvas_h.blockSignals(False)
        self._sync_ratio_combo(int(lay["canvas"]["w"]), int(lay["canvas"]["h"]))
        self._rebuild_layer_rows()
        self._refresh_canvas_summary()

    @staticmethod
    def _layout_sig(lay):
        lay = lay or {}
        c = lay.get("canvas") or {}
        rects = lay.get("rects") or {}
        rr = tuple(sorted((k, round(v.get("x", 0), 3), round(v.get("y", 0), 3),
                           round(v.get("w", 0), 3), round(v.get("h", 0), 3),
                           bool(v.get("visible", True))) for k, v in rects.items()))
        return (lay.get("mode"), lay.get("base"), int(c.get("w", 0)), int(c.get("h", 0)),
                tuple(lay.get("order") or []),
                tuple(sorted((lay.get("vis") or {}).items())), rr)

    def _current_layout_from_ui(self):
        lay = self.editor.get_layout()
        lay["canvas"] = {"w": self.spn_canvas_w.value(), "h": self.spn_canvas_h.value()}
        lay["mode"] = self.cmb_mode.currentData()
        lay["base"] = self.cmb_base.currentData()
        lay["order"] = list(CANON_ORDER)
        lay["fit"] = dict(self._layout.get("fit") or {})
        lay["vis"] = dict(self._layout.get("vis") or {})
        lay["native"] = self.chk_preserve.isChecked()
        return sanitize_layout(lay)

    def _on_reset(self):
        mode = self.cmb_mode.currentData()
        if mode == "custom":
            mode = "hsplit"
        lay = new_layout(canvas={"w": self.spn_canvas_w.value(), "h": self.spn_canvas_h.value()},
                         mode=mode, base=self.cmb_base.currentData(), order=list(CANON_ORDER),
                         fit=self._layout.get("fit") or {},
                         vis=self._layout.get("vis") or {},
                         native=self.chk_preserve.isChecked())
        self._layout = lay
        self.editor.set_layout(lay)
        self._sync_widgets_from_layout(lay)
        self._live_apply()

    # ================================================================== #
    # 控制动作
    # ================================================================== #
    def _on_start(self):
        src_toggle = {"camera": self.chk_camera.isChecked(),
                      "desktop": self.chk_desktop.isChecked(),
                      "adb": self.chk_adb.isChecked()}
        if not any(src_toggle.values()):
            QMessageBox.warning(self, "无法启动", "请至少选择一个画面来源（摄像头/桌面/安卓投屏）")
            return
        if src_toggle["camera"] and self._cam_index() < 0:
            QMessageBox.warning(self, "无法启动",
                                "未检测到可用摄像头：请连接后点「刷新」，或取消勾选摄像头")
            return
        audio_params = self._current_audio_params()
        if audio_params["enabled"] and not audio_params["device"]:
            QMessageBox.warning(self, "无法启动",
                                "已勾选启用麦克风录音，但未选择具体设备。\n"
                                "请点「↻ 刷新」枚举后选择一个麦克风，或取消勾选。")
            return
        # 启动前必须先停预览麦克风，释放设备给 dashcam 占用
        self._stop_audio_preview()
        lay = self._current_layout_from_ui()
        params = {
            "adb_serial": self.cmb_adb.currentData() or "",
            "adb_method": self.cmb_adb_method.currentData(),
            "desktop_monitor": self.cmb_monitor.currentData(),
            "camera_adjust": self._current_adjust(),
            "camera_hw": self._current_hw(),
        }
        try:
            st, _msg = self.state.start_dashcam(index=max(0, self._cam_index()),
                                                sources=src_toggle, layout=lay,
                                                source_params=params,
                                                audio_params=audio_params)
        except Exception as e:
            QMessageBox.warning(self, "启动失败", str(e))
            # 启动失败：恢复预览麦克风，方便用户继续调试
            self._restart_audio_preview()
            return
        self._layout = sanitize_layout(st.get("layout") or lay)
        self.editor.set_layout(self._layout)
        self.editor.set_enabled(st.get("enabled_sources") or self._ui_enabled())
        self._sync_widgets_from_layout(self._layout)
        self._refresh_status()

    def _on_stop(self):
        self.state.stop_dashcam()
        self.editor.set_preview_jpeg(None)
        self._preview_on = False
        self._refresh_status()
        # 停止后恢复预览麦克风（若仍勾选启用）
        self._restart_audio_preview()

    def _on_float(self):
        if self._float is None:
            # parent=None：作为独立顶层窗口，不成为主窗口的从属窗，
            # 因此主窗口最小化/隐藏时它不受影响（仍可看预览、按「标记」）。
            self._float = DashcamFloatWindow(self.state, None)
        self._float.show()
        self._float.raise_()
        self._float.activateWindow()

    def close_float(self):
        """主窗口关闭时一并关闭独立悬浮窗（parent=None 不会随主窗自动销毁）。"""
        if self._float is not None:
            try:
                self._float.close()
            except Exception:
                pass
            self._float = None
        # 拍照线程若仍在临时占用摄像头，等它拍完释放，避免销毁运行中的 QThread
        if self._snap_thread is not None and self._snap_thread.isRunning():
            self._snap_thread.wait(10000)
        # 释放预览麦克风（避免残留 ffmpeg 子进程占用设备）
        self._stop_audio_preview()

    def _on_preroll(self):
        if self._manual:
            ok, msg = self.state.dashcam_preroll(recording=False)
        else:
            ok, msg = self.state.dashcam_preroll(self.spn_pre.value(), recording=True)
        self.lbl_mark.setText(("⏮ " if ok else "⚠ ") + msg)
        if not ok:
            QMessageBox.information(self, "前置录像", msg)
        self._refresh_status()

    def _on_manual(self):
        ok, msg = self.state.dashcam_manual(recording=not self._manual)
        if not ok:
            QMessageBox.information(self, "手动录制", msg)
        self._refresh_status()

    # ================================================================== #
    # 拍照：保存当前摄像头画面并复制到剪贴板
    # ================================================================== #
    def _on_snapshot(self):
        if self._snap_thread is not None and self._snap_thread.isRunning():
            return
        sc = get_dashcam_config()["sources_cfg"]
        self.btn_snapshot.setEnabled(False)
        self.btn_snapshot.setText("📷 拍照中…")
        self.lbl_snapshot.setText("正在抓取摄像头画面…")
        self._snap_thread = _SnapshotThread(
            self.state, self._cam_index(),
            int(sc.get("camera_width", 1280)), int(sc.get("camera_height", 720)),
            int(self.spn_cam_fps.value()),
            self._current_adjust(), self._current_hw(),
            get_snapshot_dir(), self)
        self._snap_thread.result.connect(self._on_snapshot_done)
        self._snap_thread.start()

    def _on_snapshot_done(self, res):
        self.btn_snapshot.setEnabled(True)
        self.btn_snapshot.setText("📷 拍照")
        err = res.get("error")
        if err:
            self.lbl_snapshot.setText("⚠ 拍照失败：" + str(err))
            QMessageBox.warning(self, "拍照失败", str(err))
            return
        qimg = bgr_to_qimage(res.get("bgr"))
        copied = qimg is not None and not qimg.isNull()
        if copied:
            QApplication.clipboard().setImage(qimg)
        path = res.get("path") or ""
        self.lbl_snapshot.setText(("📷 已保存并复制到剪贴板：" if copied
                                   else "📷 已保存（剪贴板写入失败）：") + path)

    def _on_save(self):
        lay = self._current_layout_from_ui()
        mon = self.cmb_monitor.currentData()
        audio = self._current_audio_params()
        dc = {
            "ENABLE_CAMERA": self.chk_camera.isChecked(),
            "ENABLE_DESKTOP": self.chk_desktop.isChecked(),
            "ENABLE_ADB": self.chk_adb.isChecked(),
            "DASHCAM_INDEX": max(0, self._cam_index()),
            "DASHCAM_FPS": int(self.spn_cam_fps.value()),
            "MARK_PRE_SECONDS": int(self.spn_pre.value()),
            "ADB_SERIAL": self.cmb_adb.currentData() or "",
            "ADB_METHOD": self.cmb_adb_method.currentData(),
            "DESKTOP_MONITOR": int(mon) if mon is not None else 1,
            "CANVAS_WIDTH": lay["canvas"]["w"],
            "CANVAS_HEIGHT": lay["canvas"]["h"],
            "LAYOUT_MODE": lay["mode"],
            "BASE_SOURCE": lay["base"],
            "SOURCE_ORDER": lay["order"],
            "RECTS": lay["rects"],
            "FIT_MAP": lay.get("fit") or {},
            "VIS_MAP": lay.get("vis") or {},
            "PRESERVE_NATIVE": self.chk_preserve.isChecked(),
            "CAM_ADJUST": self._current_adjust(),
            "CAM_AUTO_EXPOSURE": bool(self._current_hw()["auto_exposure"]),
            "CAM_EXPOSURE": int(self._current_hw()["exposure"]),
            # 麦克风（音频）配置
            "ENABLE_AUDIO": bool(audio["enabled"]),
            "AUDIO_DEVICE": audio["device"],
            "AUDIO_SAMPLE_RATE": int(audio["sample_rate"]),
            "AUDIO_CHANNELS": int(audio["channels"]),
        }
        try:
            save_config({"dashcam": dc})
        except Exception as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        QMessageBox.information(self, "已保存", "来源与布局已保存到 config.json（下次启动同样生效）")

    # ================================================================== #
    # 轮询刷新
    # ================================================================== #
    def _refresh_status(self):
        st = self.state.dashcam_status()
        running = bool(st.get("running"))
        prev_running = self._running
        self._running = running
        self._manual = bool(st.get("manual_recording"))

        # 运行状态跳变：同步预览麦克风生命周期（兼容悬浮窗启停）
        if running and not prev_running:
            self._stop_audio_preview()
        elif prev_running and not running:
            self._restart_audio_preview()

        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.btn_mark.setEnabled(running)
        self.btn_manual.setEnabled(running)
        self._sync_source_controls()

        if running:
            c = st.get("canvas") or {}
            self.lbl_meta.setText(
                f"● 运行中 · 画布 {c.get('w')}x{c.get('h')} · 合成 {st.get('compose_fps')}fps"
                f"（实测 {st.get('measured_fps')}）· 缓冲 {st.get('buffer_seconds'):.0f}/"
                f"{st.get('buffer_capacity_seconds'):.0f}s · 已保存 {st.get('saved_count')}")
        else:
            self.lbl_meta.setText(f"○ 未启动 · 摄像头 {self._cam_index()}。"
                                  f"选择来源与布局后点「启动测试录像」。")
        err = st.get("last_error")
        if err:
            self.lbl_meta.setText(self.lbl_meta.text() + f"\n⚠ {err}")

        # 各来源状态
        by_name = {s.get("name"): s for s in (st.get("sources") or [])}
        for name in CANON_ORDER:
            lab = self.lbl_src[name]
            s = by_name.get(name)
            cn = SRC_LABELS[name]
            if not s:
                lab.setText(f"○ {cn}：未启用")
                lab.setStyleSheet("color:#9ca3af;")
                continue
            has = bool(s.get("has_frame"))
            dot = "●" if has else "○"
            size = s.get("size")
            size_txt = f"{size[0]}x{size[1]}" if size else "无画面"
            txt = f"{dot} {cn}：{s.get('fps', 0):.1f}fps · {size_txt}"
            if s.get("last_error"):
                txt += f" · {s['last_error']}"
            lab.setText(txt)
            lab.setStyleSheet("color:#4ade80;" if has else
                              ("color:#f87171;" if s.get("last_error") else "color:#9ca3af;"))

        # 前置录像 / 手动录制（共用一个录制会话，二者互为启停）
        mode = st.get("manual_mode")
        frames = st.get("manual_frames", 0)
        hint_mark = "前置录像：点击后从『当前时刻前 N 秒』开始录制，直到再次点击停止"
        hint_manual = "手动录制：连续录制合成画面直到停止"
        if self._manual:
            repolish(self.btn_mark, "danger")
            repolish(self.btn_manual, "danger")
            if mode == "preroll":
                self.btn_mark.setText(f"■ 停止前置录像({frames})")
                self.btn_manual.setText("■ 停止录制")
                self.lbl_mark.setText(f"⏮ 前置录像中… {frames} 帧")
                self.lbl_manual.setText(hint_manual)
            else:
                self.btn_manual.setText(f"■ 停止手动录制({frames})")
                self.btn_mark.setText("■ 停止录制")
                self.lbl_manual.setText(f"⏺ 手动录制中… {frames} 帧")
                self.lbl_mark.setText(hint_mark)
        else:
            repolish(self.btn_mark, "green")
            repolish(self.btn_manual, "green")
            self.btn_mark.setText("⏮ 开始前置录像")
            self.btn_manual.setText("● 开始手动录制")
            self.lbl_mark.setText(hint_mark)
            self.lbl_manual.setText(hint_manual)

        # 编辑器启用集 / 布局同步（拖动中不回写）
        self.editor.set_enabled(st.get("enabled_sources") if running else self._ui_enabled())
        if running and not self._dragging:
            blay = st.get("layout")
            if isinstance(blay, dict) and self._layout_sig(blay) != self._layout_sig(self.editor.get_layout()):
                self._layout = sanitize_layout(blay)
                self.editor.set_layout(self._layout)
                self._rebuild_layer_rows()

    def _refresh_preview(self):
        if not self._running:
            if self._preview_on:
                self.editor.set_preview_jpeg(None)
                self._preview_on = False
            return
        data = self.state.dashcam_jpeg(90)
        if data:
            self.editor.set_preview_jpeg(data)
            self._preview_on = True


# ====================================================================== #
# 悬浮控制窗（独立置顶无边框，可拖动；与主页共享 AppState）
# ====================================================================== #
class DashcamFloatWindow(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.FramelessWindowHint)
        # 独立顶层窗口：单独关闭它不应退出整个应用（主窗仍在时）
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self._drag_pos = None
        self._running = False
        self._manual = False
        self._build()

        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self._refresh)
        self._status_timer.start(800)
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._refresh_preview)
        self._preview_timer.start(66)
        self._refresh()

    def _build(self):
        """界面结构见 ui/dashcam_float.ui；深色主题由全局 style.qss 接管。"""
        # QWidget 子类需显式启用样式背景，全局 QSS 的 #DashcamFloatWindow 底色/描边才生效
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        load_ui("dashcam_float.ui", self)
        self.btn_close.clicked.connect(self.close)
        self.btn_start.clicked.connect(self._on_start)
        self.btn_stop.clicked.connect(self._on_stop)
        
        self.btn_mark.clicked.connect(self._on_preroll)
        self.btn_manual.clicked.connect(self._on_manual)
        # 前置录像回溯时长的大号步进按钮（原生微调箭头已在 .ui 中隐藏）
        for btn, spin, step in ((self.btn_pre_minus, self.spn_pre, -1),
                                (self.btn_pre_plus, self.spn_pre, +1)):
            btn.clicked.connect(lambda _=False, s=spin, d=step: s.stepBy(d))

    # ---- 动作（沿用配置中的来源/布局，快速启停）---- #
    def _on_start(self):
        try:
            _st, _msg = self.state.start_dashcam()
        except Exception as e:
            QMessageBox.warning(self, "启动失败", str(e))
            return
        self._refresh()

    def _on_stop(self):
        self.state.stop_dashcam()
        self._refresh()

    def _on_preroll(self):
        if self._manual:
            ok, msg = self.state.dashcam_preroll(recording=False)
        else:
            ok, msg = self.state.dashcam_preroll(self.spn_pre.value(), recording=True)
        self.lbl_status.setText(("⏮ " if ok else "⚠ ") + msg)
        self._refresh()

    def _on_manual(self):
        self.state.dashcam_manual(recording=not self._manual)
        self._refresh()

    # ---- 刷新 ---- #
    def _refresh(self):
        st = self.state.dashcam_status()
        running = bool(st.get("running"))
        self._running = running
        self._manual = bool(st.get("manual_recording"))
        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.btn_mark.setEnabled(running)
        self.btn_manual.setEnabled(running)
        if running:
            c = st.get("canvas") or {}
            self.lbl_status.setText(
                f"● 运行中 · {c.get('w')}x{c.get('h')} · {st.get('measured_fps')}fps · "
                f"已保存 {st.get('saved_count')}")
            self.lbl_status.setStyleSheet("color:#4ade80;")
        else:
            self.lbl_status.setText("○ 未启动（按配置中的来源/布局启动）")
            self.lbl_status.setStyleSheet("color:#9ca3af;")
        frames = st.get("manual_frames", 0)
        if self._manual:
            repolish(self.btn_manual, "danger")
            repolish(self.btn_mark, "danger")
            self.btn_manual.setText(f"■ 停止({frames})")
            self.btn_mark.setText(f"■ 停止({frames})")
        else:
            repolish(self.btn_manual, "green")
            repolish(self.btn_mark, "green")
            self.btn_manual.setText("● 手动录制")
            self.btn_mark.setText("⏮ 前置录像")
        if not running:
            self.preview.clear()
            self.preview.setText("未启动")

    def _refresh_preview(self):
        if not self._running:
            return
        data = self.state.dashcam_jpeg(82)
        if not data:
            return
        pm = QPixmap()
        if pm.loadFromData(bytes(data), "JPG"):
            self.preview.setPixmap(pm.scaled(self.preview.size(),
                                             Qt.AspectRatioMode.KeepAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation))

    # ---- 无边框窗口拖动 ---- #
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        event.accept()

    def showEvent(self, event):
        """重新显示时重启状态/预览定时器（支持关闭后再次打开仍能刷新）。"""
        super().showEvent(event)
        try:
            self._status_timer.start(800)
            self._preview_timer.start(66)
        except Exception:
            pass
        self._refresh()

    def closeEvent(self, event):
        try:
            self._status_timer.stop()
            self._preview_timer.stop()
        except Exception:
            pass
        super().closeEvent(event)
