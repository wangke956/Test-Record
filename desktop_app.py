# -*- coding: utf-8 -*-
"""PyQt6 桌面控制台入口。

MainWindow 用 QTabWidget 承载三个功能页（测试录像 / 录制视频 / 参数配置），
共享同一 AppState 后端编排器；关闭窗口时统一停止 dashcam 录制，避免残留进程与设备占用。

运行方式：python desktop_app.py
"""
import json
import os
import sys

from PyQt6.QtCore import QByteArray, QTimer
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QApplication, QMainWindow

from app_state import AppState
from page_dashcam import DashcamPage
from page_videos import VideosPage
from page_config import ConfigPage
from ui_res import load_ui, load_style

APP_TITLE = "测试记录工具"

# UI 几何存档（窗口尺寸/位置 + 测试录像页分栏宽度）：关闭时写入、启动时恢复，
# 使手动调整过的尺寸与内部布局比例在下次启动时保持不变。
UI_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_state.json")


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
    """无存档时的首启默认尺寸：取自实机手动调整后的窗口（逻辑像素 1176×972），
    并 clamp 到当前屏幕可用区，避免超出小屏。"""
    w, h = 1176, 972
    avail = QGuiApplication.primaryScreen().availableGeometry()
    w = min(w, avail.width() - 16)
    h = min(h, avail.height() - 16)
    return max(900, w), max(620, h)


# 全局样式表已迁出到 style.qss（由 ui_res.load_style() 读取，main() 中应用到 QApplication）。
# 主窗口与各页面的界面结构均在 ui/*.ui（Qt Designer 格式），运行时用 uic.loadUi 加载。


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        # 窗口骨架（中央 QTabWidget self.tabs + 状态栏）见 ui/main_window.ui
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

        # 共享后端编排器（测试录像）
        self.state = AppState(verbose=True)

        # 三个功能页仍由代码构造（需要传入共享 state），再挂到 .ui 里的 self.tabs
        self.page_dashcam = DashcamPage(self.state)
        self.page_videos = VideosPage(self.state)
        self.page_config = ConfigPage(self.state)
        self.tabs.addTab(self.page_dashcam, "测试录像")
        self.tabs.addTab(self.page_videos, "录制视频")
        self.tabs.addTab(self.page_config, "参数配置")
        self.tabs.currentChanged.connect(self._on_tab_changed)

    # ------------------------------------------------------------------ #
    def showEvent(self, event):
        """首帧布局完成后恢复/套用分栏宽度（存档优先，否则用默认比例）。"""
        super().showEvent(event)
        if self._split_applied:
            return
        self._split_applied = True
        sizes = self._ui_state.get("dashcam_split")
        QTimer.singleShot(0, lambda: self._apply_split(sizes))

    def _apply_split(self, sizes):
        try:
            if sizes:
                self.page_dashcam.set_split_sizes(sizes)
            else:
                self.page_dashcam.apply_split_ratio()
        except Exception:
            pass

    def _on_tab_changed(self, index):
        w = self.tabs.widget(index)
        if w is self.page_videos:
            self.page_videos.reload()
        elif w is self.page_dashcam:
            self.page_dashcam.auto_refresh()   # 进页静默自检设备/摄像头

    # ------------------------------------------------------------------ #
    def closeEvent(self, event):
        """退出前保存 UI 几何，并统一停止播放与 dashcam 录制。"""
        try:
            _save_ui_state({
                "window_geometry": bytes(self.saveGeometry().toHex()).decode("ascii"),
                "dashcam_split": self.page_dashcam.split_sizes(),
            })
        except Exception:
            pass
        try:
            self.page_videos.stop_playback()
        except Exception:
            pass
        try:
            # 独立悬浮窗（parent=None）不会随主窗自动销毁，退出前显式关闭
            self.page_dashcam.close_float()
        except Exception:
            pass
        try:
            self.state.shutdown()
        except Exception:
            pass
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setStyleSheet(load_style())
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
