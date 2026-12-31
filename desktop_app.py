# -*- coding: utf-8 -*-
"""PyQt6 桌面控制台入口（工程工具布局）。

骨架：侧边栏功能树（实时录制 / 来源与设备 / 合成布局 / 录制视频）+ 主操作区（QStackedWidget）
+ 底部运行日志面板（可折叠/清空/自动滚动），两级 QSplitter 均可拖动调比例。
配置项精简为：摄像头设备/分辨率/帧率、显示器（含跨屏拼接）、麦克风设备；
音频固定 16bit·41000Hz·单声道；合成默认左右拼接 3840×1080（32:9）。
视觉为扁平深色工程风（style.qss）：柔和圆角卡片、浅分割线、无渐变无动效；
高 DPI 走 PassThrough 缩放策略 + @2x 图标资产。

运行方式：python desktop_app.py
"""
import json
import os
import sys


def _prep_qt_dll_path():
    """把 wheel 自带 Qt 运行库目录置于 DLL 搜索最前。

    CPython 加载 .pyd 不走 os.add_dll_directory 的 USER_DIRS，若 PATH 里存在
    conda 等旧版 Qt6Core.dll 会被优先命中，与新 bindings 混配即 0xC0000409。
    必须在任何 PyQt6 import 之前执行。
    """
    import importlib.util
    spec = importlib.util.find_spec("PyQt6")
    if not spec or not spec.origin:
        return
    qt_bin = os.path.join(os.path.dirname(spec.origin), "Qt6", "bin")
    if os.path.isdir(qt_bin):
        os.environ["PATH"] = qt_bin + os.pathsep + os.environ.get("PATH", "")
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(qt_bin)


_prep_qt_dll_path()

from PyQt6.QtCore import QByteArray, QTimer, Qt
from PyQt6.QtGui import QGuiApplication, QKeySequence, QShortcut, QColor, QFont
from PyQt6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QMainWindow,
                             QPushButton, QTreeWidgetItem)

from app_state import AppState
from app_config import BASE_DIR
from log_panel import LogPanel, install_tee
from page_studio import StudioPage, SourcesPage
from page_layout import LayoutPage
from page_videos import VideosPage
from ui_res import load_ui, load_style
from updater import Updater
from version import __version__

APP_TITLE = "测试记录工具"

# UI 几何存档（窗口尺寸/位置 + 两级分栏 + 日志折叠态）：关闭时写入、启动时恢复
UI_STATE_PATH = os.path.join(BASE_DIR, "ui_state.json")

# 侧边栏默认宽度 / 日志面板默认高度（逻辑像素）
SIDEBAR_W = 224
LOG_H = 190


def _load_ui_state():
    try:
        with open(UI_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_ui_state(state):
    try:
        with open(UI_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _default_window_size():
    w, h = 1280, 860
    avail = QGuiApplication.primaryScreen().availableGeometry()
    w = min(w, avail.width() - 16)
    h = min(h, avail.height() - 16)
    return max(1000, w), max(640, h)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        # 窗口骨架见 ui/main_window.ui：root_split(竖) = body_split(横: sidebar+stack) + log_host
        load_ui("main_window.ui", self)
        self.setWindowTitle(APP_TITLE)
        self._ui_state = _load_ui_state()
        geo = self._ui_state.get("window_geometry")
        restored = False
        if geo:
            try:
                restored = bool(self.restoreGeometry(QByteArray.fromHex(bytes(geo, "ascii"))))
            except Exception:
                restored = False
        if not restored:
            w, h = _default_window_size()
            self.resize(w, h)
        self._split_applied = False

        # 底部日志面板替换 .ui 占位容器（stdout tee 已在 main() 安装）
        idx = self.root_split.indexOf(self.log_host)
        self.log_panel = LogPanel()
        self.root_split.replaceWidget(idx, self.log_panel)
        self.log_host.deleteLater()
        self.log_panel.collapsedChanged.connect(self._on_log_collapsed)

        # 共享后端编排器
        self.state = AppState(verbose=True)

        # 功能页：实时录制 / 来源与设备 / 合成布局 / 录制视频
        self.page_sources = SourcesPage(self.state)
        self.page_studio = StudioPage(self.state, self.page_sources)
        self.page_layout = LayoutPage(self.state)
        self.page_videos = VideosPage(self.state)
        self.stack.addWidget(self.page_studio)
        self.stack.addWidget(self.page_sources)
        self.stack.addWidget(self.page_layout)
        self.stack.addWidget(self.page_videos)

        # 布局双向同步：布局页控件 -> 预览/录制器；预览拖动/复位 -> 布局页控件
        self.page_layout.layoutChanged.connect(self.page_studio.apply_layout)
        self.page_studio.layoutEdited.connect(self.page_layout.sync_from_layout)
        self.page_sources.sourcesChanged.connect(self.page_layout.set_enabled)
        self.page_layout.set_enabled(self.page_sources.enabled_names())

        self._build_nav()
        self.nav_tree.currentItemChanged.connect(self._on_nav_changed)

        # 快捷键：操作效率优先（与按钮 tooltip 一致）
        for key, fn in (("F9", self.page_studio.toggle_run),
                        ("F10", self.page_studio.toggle_manual),
                        ("F11", self.page_studio.toggle_preroll),
                        ("Ctrl+L", self.log_panel.clear)):
            sc = QShortcut(QKeySequence(key), self)
            sc.activated.connect(fn)
        for key, row in (("Ctrl+1", 0), ("Ctrl+2", 1), ("Ctrl+3", 2), ("Ctrl+4", 3)):
            sc = QShortcut(QKeySequence(key), self)
            sc.activated.connect(lambda r=row: self._select_nav(r))

        # 侧边栏底部：版本号 + 手动检查更新（启动自动检查由 main() 调度）
        self.lbl_version = QLabel(f"v{__version__}")
        self.lbl_version.setProperty("hint", True)
        self.btn_update = QPushButton("检查更新")
        self.btn_update.setToolTip("检查 GitHub Releases 是否有新版本")
        row_ver = QHBoxLayout()
        row_ver.addWidget(self.lbl_version)
        row_ver.addStretch(1)
        row_ver.addWidget(self.btn_update)
        self.lay_sidebar.addLayout(row_ver)

        # 侧边栏状态灯：与后端同源轮询（待机/运行中/录制中），变化时才重绘
        self._chip_state = None
        self._chip_timer = QTimer(self)
        self._chip_timer.timeout.connect(self._refresh_chip)
        self._chip_timer.start(1000)
        self._refresh_chip()
        self.statusBar().showMessage("就绪")

    # ------------------------------------------------------------------ #
    def _build_nav(self):
        """功能树：分组不可选，叶子节点切换主操作区页面。"""
        groups = [("录制台", [("实时录制", 0), ("来源与设备", 1), ("合成布局", 2)]),
                  ("媒体库", [("录制视频", 3)])]
        self._nav_items = []
        for gname, children in groups:
            g = QTreeWidgetItem([gname])
            g.setFlags(Qt.ItemFlag.ItemIsEnabled)
            g.setData(0, Qt.ItemDataRole.UserRole, -1)
            # 分组标题：弱色加粗，与可选叶子节点区分（角色色优先于 QSS）
            g.setForeground(0, QColor("#66748a"))
            gf = QFont()
            gf.setBold(True)
            gf.setPointSize(9)
            g.setFont(0, gf)
            self.nav_tree.addTopLevelItem(g)
            for cname, page in children:
                it = QTreeWidgetItem([cname])
                it.setData(0, Qt.ItemDataRole.UserRole, page)
                it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                g.addChild(it)
                self._nav_items.append(it)
        self.nav_tree.expandAll()
        self.nav_tree.setCurrentItem(self._nav_items[0])

    def _select_nav(self, row):
        if 0 <= row < len(self._nav_items):
            self.nav_tree.setCurrentItem(self._nav_items[row])

    def _on_nav_changed(self, cur, _prev):
        if cur is None:
            return
        page = cur.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(page, int) or page < 0:
            return
        self.stack.setCurrentIndex(page)
        if page == 3:
            self.page_videos.reload()
        elif page == 1:
            self.page_sources.auto_refresh()
        self.statusBar().showMessage(cur.text(0))

    # ------------------------------------------------------------------ #
    def _refresh_chip(self):
        try:
            st = self.state.dashcam_status()
        except Exception:
            return
        if st.get("manual_recording"):
            state, text = "rec", f"⏺ 录制中 · {st.get('manual_frames', 0)} 帧"
        elif st.get("running"):
            state, text = "live", f"● 运行中 · {st.get('measured_fps', 0):.0f}fps"
        else:
            state, text = "idle", "○ 待机"
        if state == self._chip_state and self.hdr_chip.text() == text:
            return
        self._chip_state = state
        self.hdr_chip.setText(text)
        self.hdr_chip.setProperty("chip", state)
        stl = self.hdr_chip.style()
        stl.unpolish(self.hdr_chip)
        stl.polish(self.hdr_chip)

    # ------------------------------------------------------------------ #
    def showEvent(self, event):
        super().showEvent(event)
        if self._split_applied:
            return
        self._split_applied = True
        QTimer.singleShot(0, self._apply_splits)

    def _apply_splits(self):
        try:
            body = self._ui_state.get("body_split")
            total_w = self.body_split.width()
            if body and len(body) == 2 and sum(body) > 0:
                self.body_split.setSizes([int(v) for v in body])
            else:
                self.body_split.setSizes([SIDEBAR_W, max(400, total_w - SIDEBAR_W)])
            root = self._ui_state.get("root_split")
            total_h = self.root_split.height()
            if self._ui_state.get("log_collapsed"):
                self.log_panel.set_collapsed(True)
            if root and len(root) == 2 and sum(root) > 0:
                self.root_split.setSizes([int(v) for v in root])
            else:
                self.root_split.setSizes([max(300, total_h - LOG_H), LOG_H])
        except Exception:
            pass

    def _on_log_collapsed(self, on):
        total = self.root_split.height()
        if total <= 0:
            return
        bar_h = 34
        if on:
            self.root_split.setSizes([max(200, total - bar_h), bar_h])
        else:
            self.root_split.setSizes([max(300, total - LOG_H), LOG_H])

    # ------------------------------------------------------------------ #
    def closeEvent(self, event):
        """退出前保存 UI 几何，并统一停止播放/预览麦克风/dashcam 录制。"""
        try:
            _save_ui_state({
                "window_geometry": bytes(self.saveGeometry().toHex()).decode("ascii"),
                "body_split": [int(v) for v in self.body_split.sizes()],
                "root_split": [int(v) for v in self.root_split.sizes()],
                "log_collapsed": self.log_panel.is_collapsed(),
            })
        except Exception:
            pass
        try:
            self.page_videos.stop_playback()
        except Exception:
            pass
        try:
            self.page_studio.close_float()
        except Exception:
            pass
        try:
            self.page_sources.shutdown()
        except Exception:
            pass
        try:
            self.state.shutdown()
        except Exception:
            pass
        super().closeEvent(event)


def main():
    # --smoke：CI/打包自检入口——离屏平台建窗跑 2.5s 后自动退出（退出码 0=正常）
    # --smoke-update：更新链路自检（配合 TESTREC_UPDATE_API 指向模拟服务）
    smoke = "--smoke" in sys.argv
    smoke_update = "--smoke-update" in sys.argv
    if smoke or smoke_update:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    # 高 DPI：分数缩放不取整（125%/150% 下文字与 1px 分割线保持清晰）
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    install_tee()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setApplicationVersion(__version__)
    app.setStyleSheet(load_style())
    win = MainWindow()
    win.show()
    # 更新检查：每次启动后台查 GitHub Releases，无新版静默；CI 自检不联网
    win.updater = Updater(win)
    win.btn_update.clicked.connect(win.updater.check_manual)
    if not smoke:
        QTimer.singleShot(800 if smoke_update else 1500, win.updater.check_startup)
    if smoke_update:
        print("UPDATE_SELFTEST_BEGIN", flush=True)
        QTimer.singleShot(90000, lambda: (print("SMOKE_UPDATE_FAIL timeout", flush=True),
                                          app.exit(1)))
    if smoke:
        def _smoke_done():
            # 打包自检除建窗外，还需要确认 ffmpeg 二进制已随包解包（录音/合流依赖）
            from audio_source import get_ffmpeg_exe
            ff = get_ffmpeg_exe()
            ok = bool(ff) and os.path.exists(ff)
            print(f"FFMPEG {ff} exists={ok}", flush=True)
            if not ok:
                print("SMOKE_FAIL: ffmpeg missing", flush=True)
                win.close()
                app.exit(1)
                return
            if "--smoke-record" in sys.argv:
                _smoke_record(win, app)
                return
            print("SMOKE_OK", flush=True)
            win.close()
            app.exit(0)
        QTimer.singleShot(2500, _smoke_done)
    sys.exit(app.exec())


def _smoke_record(win, app):
    """--smoke-record：冻结态真实录制链路自检（启动→手动 2s→停止→校验成片）。

    仅供本地/有硬件的环境验证 exe 内编码链路；CI 无摄像头只跑 --smoke。
    """
    import glob
    import time as _t
    from app_config import get_video_dir
    st = win.state
    t0 = _t.time()
    win.page_studio.toggle_run()

    def _manual_on():
        ok, msg = st.dashcam_manual(recording=True)
        print(f"REC_START {ok} {msg}", flush=True)

    def _manual_off():
        ok, msg = st.dashcam_manual(recording=False)
        print(f"REC_STOP {ok} {msg}", flush=True)

    def _finish():
        win.page_studio.toggle_run()

        def _check():
            files = [p for p in glob.glob(os.path.join(get_video_dir(), "*.mp4"))
                     if os.path.getmtime(p) >= t0]
            print(f"RECORD_FILES {len(files)}", flush=True)
            print("SMOKE_OK" if files else "SMOKE_FAIL: no record file", flush=True)
            win.close()
            app.exit(0 if files else 1)
        QTimer.singleShot(5000, _check)

    QTimer.singleShot(4000, _manual_on)
    QTimer.singleShot(7000, _manual_off)
    QTimer.singleShot(8000, _finish)


if __name__ == "__main__":
    main()