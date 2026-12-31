# -*- coding: utf-8 -*-
"""录制视频页：列出 camera_records 下的视频、软件内播放、删除。

播放使用 VideoPlayerWidget（OpenCV 解码 + QLabel 渲染，见 video_player.py），
不依赖 PyQt6.QtMultimedia，任何环境都能内嵌播放；另保留「↗ 系统播放器」按钮
调用系统默认播放器打开所选文件。
"""
import os
from datetime import datetime

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QWidget, QListWidgetItem, QMessageBox, QAbstractItemView

from app_config import get_video_dir
from ui_res import load_ui
# .ui 中 customwidget 由 uic 运行期按模块名动态 import；此处显式静态引用，
# 保证 PyInstaller 等打包工具能收集到 video_player（否则 exe 启动即 ModuleNotFoundError）
from video_player import VideoPlayerWidget  # noqa: F401

VIDEO_EXTS = (".mp4", ".avi", ".mov", ".mkv")


def fmt_size(b):
    if b < 1024:
        return f"{b} B"
    if b < 1048576:
        return f"{b / 1024:.1f} KB"
    return f"{b / 1048576:.1f} MB"


class VideosPage(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self._dir = get_video_dir()
        self._build()
        self.reload()

    def _build(self):
        """列表/分栏/播放器骨架均见 ui/page_videos.ui（播放器为提升控件 VideoPlayerWidget）。"""
        load_ui("page_videos.ui", self)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.player.wire()        # 提升控件的子控件由 loadUi 注入，接线需在载入后进行
        self.split.setStretchFactor(0, 2)
        self.split.setStretchFactor(1, 3)

        self.btn_play.clicked.connect(self._on_play)
        self.btn_open_sys.clicked.connect(self._on_open_sys)
        self.btn_refresh.clicked.connect(self.reload)
        self.btn_delete.clicked.connect(self._on_delete)
        self.list.itemDoubleClicked.connect(lambda _it: self._on_play())

    # ------------------------------------------------------------------ #
    def reload(self):
        self._dir = get_video_dir()
        self.lbl_dir.setText(f"目录：{self._dir}")
        items = []
        try:
            for name in os.listdir(self._dir):
                full = os.path.join(self._dir, name)
                if os.path.isfile(full) and name.lower().endswith(VIDEO_EXTS):
                    st = os.stat(full)
                    items.append((name, full, st.st_size, st.st_mtime))
        except Exception:
            items = []
        items.sort(key=lambda x: x[3], reverse=True)
        self.list.clear()
        for name, full, size, mtime in items:
            ts = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
            it = QListWidgetItem(f"{name}\n{ts} · {fmt_size(size)}")
            it.setData(Qt.ItemDataRole.UserRole, full)
            self.list.addItem(it)
        if not items:
            self.list.addItem("（暂无录制视频）")

    def _current_path(self):
        it = self.list.currentItem()
        if it is None:
            return None
        return it.data(Qt.ItemDataRole.UserRole)

    def _on_play(self):
        """软件内播放所选视频（OpenCV 解码，无需 QtMultimedia）。"""
        path = self._current_path()
        if not path or not os.path.exists(path):
            QMessageBox.information(self, "播放", "请先选择一个有效的视频文件")
            return
        self.player.load(path)
        self.lbl_now.setText(f"正在播放：{os.path.basename(path)}")

    def _on_open_sys(self):
        """用系统默认播放器打开所选视频（需要完整功能播放器时使用）。"""
        path = self._current_path()
        if not path or not os.path.exists(path):
            QMessageBox.information(self, "播放", "请先选择一个有效的视频文件")
            return
        opened = QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        if not opened and os.name == "nt":
            try:
                os.startfile(path)  # noqa: S606 - Windows 本地文件
                opened = True
            except Exception as e:
                QMessageBox.warning(self, "打开失败", str(e))
                return
        if opened:
            self.lbl_now.setText(f"已用系统播放器打开：{os.path.basename(path)}")

    def _on_delete(self):
        path = self._current_path()
        if not path:
            QMessageBox.information(self, "删除", "请先选择要删除的视频")
            return
        name = os.path.basename(path)
        if QMessageBox.question(self, "确认删除", f"确定删除 {name} ?") != QMessageBox.StandardButton.Yes:
            return
        try:
            # 正在播放该文件时先回收解码线程，释放文件句柄（Windows 下占用会导致删除失败）
            if self.player.current_path() == path:
                self.player.shutdown()
                self.lbl_now.setText("未播放")
            os.remove(path)
        except Exception as e:
            QMessageBox.warning(self, "删除失败", str(e))
            return
        self.reload()

    def stop_playback(self):
        """主窗口关闭/切页钩子：停止播放并回收解码线程。"""
        try:
            self.player.shutdown()
        except Exception:
            pass
