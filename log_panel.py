# -*- coding: utf-8 -*-
"""底部运行日志面板。

后端各子系统（来源/录制/音频/编码）统一用 print 输出运行日志；这里在进程入口
把 sys.stdout 包一层 tee：原样写回控制台的同时，把每行带时间戳存入环形缓冲，
LogPanel 用 QTimer 轮询增量追加到只读文本视图（线程安全，不阻塞采集线程）。

面板能力：自动滚动开关、清空、折叠/展开（折叠后仅留标题条，主操作区让出高度）。
"""
import os
import sys
import time
import threading
from collections import deque

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (QWidget, QHBoxLayout, QVBoxLayout, QLabel,
                             QPushButton, QCheckBox, QPlainTextEdit)

# 环形缓冲容量（行）：超出后最旧的行被淘汰，面板视图另有 maximumBlockCount 兜底
_BUFFER_LINES = 4000


class _StdoutTee:
    """sys.stdout 代理：写回原流 + 行级入缓冲（带序号/时间戳）。"""

    def __init__(self, orig):
        self._orig = orig
        self._lock = threading.Lock()
        self._lines = deque(maxlen=_BUFFER_LINES)
        self._seq = 0
        self._pending = ""          # 跨 write 的半行拼接

    # ---- 原流代理 ---- #
    def write(self, s):
        try:
            self._orig.write(s)
        except Exception:
            pass
        if not s:
            return
        with self._lock:
            self._pending += s
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                line = line.rstrip()
                if line:
                    self._seq += 1
                    self._lines.append((self._seq, time.strftime("%H:%M:%S"), line))

    def flush(self):
        try:
            self._orig.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._orig.isatty()
        except Exception:
            return False

    @property
    def encoding(self):
        return getattr(self._orig, "encoding", "utf-8")

    # ---- 面板取增量 ---- #
    def drain(self, after_seq):
        """返回序号 > after_seq 的行列表 [(seq, ts, text)]（快照，调用方持锁外使用）。"""
        with self._lock:
            return [t for t in self._lines if t[0] > after_seq]

    @property
    def seq(self):
        with self._lock:
            return self._seq


_TEE = None


def install_tee():
    """进程入口调用一次：把 sys.stdout 换成 tee，返回 tee 实例。"""
    global _TEE
    # --windowed 打包后无控制台，sys.stdout/stderr 为 None；先垫 devnull 避免三方库写流崩溃
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    if _TEE is None:
        _TEE = _StdoutTee(sys.stdout)
        sys.stdout = _TEE
    return _TEE


def _line_color(text):
    """按日志标记着色：错误红 / 警告琥珀 / 保存成功绿 / 其余默认。"""
    if "❌" in text or "失败" in text or "异常" in text:
        return "#ff6b78"
    if "⚠" in text:
        return "#e0a63a"
    if "💾" in text or "已保存" in text:
        return "#4cc38a"
    return "#b9c4d4"


class LogPanel(QWidget):
    """底部日志面板：标题条（计数/自动滚动/清空/折叠）+ 只读日志视图。"""

    collapsedChanged = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("log_panel")
        self._tee = install_tee()
        self._last_seq = self._tee.seq      # 启动前的历史输出不回填
        self._collapsed = False
        self._total = 0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        bar = QWidget()
        bar.setObjectName("log_bar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(12, 6, 8, 6)
        bl.setSpacing(8)
        title = QLabel("运行日志")
        title.setObjectName("panel_title")
        bl.addWidget(title)
        self.lbl_count = QLabel("0 行")
        self.lbl_count.setProperty("hint", True)
        bl.addWidget(self.lbl_count)
        bl.addStretch(1)
        self.chk_scroll = QCheckBox("自动滚动")
        self.chk_scroll.setChecked(True)
        bl.addWidget(self.chk_scroll)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setProperty("compact", True)
        self.btn_clear.setToolTip("清空日志视图（Ctrl+L）")
        self.btn_clear.clicked.connect(self.clear)
        bl.addWidget(self.btn_clear)
        self.btn_fold = QPushButton("▼")
        self.btn_fold.setProperty("compact", True)
        self.btn_fold.setToolTip("折叠/展开日志面板")
        self.btn_fold.clicked.connect(lambda: self.set_collapsed(not self._collapsed))
        bl.addWidget(self.btn_fold)
        outer.addWidget(bar)

        self.view = QPlainTextEdit()
        self.view.setObjectName("log_view")
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(3000)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        f = QFont("Cascadia Mono")
        f.setStyleHint(QFont.StyleHint.Monospace)
        f.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI"])
        f.setPointSize(9)
        self.view.setFont(f)
        outer.addWidget(self.view, 1)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(400)

    # ------------------------------------------------------------------ #
    def _poll(self):
        rows = self._tee.drain(self._last_seq)
        if not rows:
            return
        self._last_seq = rows[-1][0]
        sb = self.view.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 4
        for _seq, ts, text in rows:
            color = _line_color(text)
            self.view.appendHtml(
                f'<span style="color:#66748a">{ts}</span> '
                f'<span style="color:{color};white-space:pre-wrap">{_esc(text)}</span>')
            self._total += 1
        self.lbl_count.setText(f"{self._total} 行")
        if self.chk_scroll.isChecked() or at_bottom:
            sb.setValue(sb.maximum())

    def clear(self):
        self.view.clear()
        self._last_seq = self._tee.seq
        self._total = 0
        self.lbl_count.setText("0 行")

    def set_collapsed(self, on):
        self._collapsed = bool(on)
        self.view.setVisible(not self._collapsed)
        self.btn_fold.setText("▲" if self._collapsed else "▼")
        # 折叠后允许 splitter 把高度压到标题条；展开时恢复最小高度
        self.setMinimumHeight(0 if self._collapsed else 120)
        self.collapsedChanged.emit(self._collapsed)

    def is_collapsed(self):
        return self._collapsed


def _esc(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))