# -*- coding: utf-8 -*-
"""合成布局页：拼接模式 / 打底来源 / 画布比例与尺寸 / 原始流保真 / 图层叠放。

默认左右拼接 3840×1080（32:9），其余拼接能力完整保留：单画面铺满、上下拼接、
画中画、自定义拖动，以及图层可见/锁比例/上下移。控件改动即时推送 layoutChanged，
由 StudioPage 应用到预览编辑器与运行中的录制器；预览区拖动结果反向同步回本页控件。
"""
import copy
from math import gcd

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (QWidget, QHBoxLayout, QVBoxLayout, QFormLayout,
                             QCheckBox, QLabel, QPushButton, QComboBox, QSpinBox)

from app_config import get_dashcam_config
from compositor import new_layout, sanitize_layout, effective_rects
from layout_editor import CANON_ORDER, SRC_LABELS
from page_dashcam import MODES, RATIOS, _fill_combo, repolish
from page_studio import _card, _hint, _spin, DEFAULT_CANVAS


def _ratio_key(w, h):
    g = gcd(int(w), int(h)) or 1
    return (int(w) // g, int(h) // g)


class LayoutPage(QWidget):
    """合成布局配置页（与实时录制页的预览编辑器双向同步）。"""

    layoutChanged = pyqtSignal(dict, bool)   # (layout, final)

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self._syncing = False
        self._enabled = []
        self._rows_sig = None
        self._layout = new_layout(canvas=DEFAULT_CANVAS, mode="hsplit", base="camera",
                                  order=list(CANON_ORDER), native=False,
                                  fit={n: True for n in CANON_ORDER})
        self._build()
        self.sync_from_layout(get_dashcam_config()["layout"])

    # ------------------------------------------------------------------ #
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)

        card, lay = _card("拼接方式")
        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.cmb_mode = QComboBox()
        _fill_combo(self.cmb_mode, MODES, "hsplit")
        self.cmb_mode.currentIndexChanged.connect(self._on_mode)
        form.addRow("拼接模式", self.cmb_mode)
        self.cmb_base = QComboBox()
        self.cmb_base.currentIndexChanged.connect(self._on_base)
        form.addRow("打底来源", self.cmb_base)
        self.cmb_ratio = QComboBox()
        for text, val in RATIOS:
            self.cmb_ratio.addItem(text, val)
        self.cmb_ratio.currentIndexChanged.connect(self._on_ratio)
        form.addRow("画布比例", self.cmb_ratio)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.spn_w = _spin(64, 7680, DEFAULT_CANVAS["w"])
        self.spn_h = _spin(64, 4320, DEFAULT_CANVAS["h"])
        self.spn_w.valueChanged.connect(self._on_canvas)
        self.spn_h.valueChanged.connect(self._on_canvas)
        row.addWidget(self.spn_w)
        row.addWidget(QLabel("×"))
        row.addWidget(self.spn_h)
        row.addStretch(1)
        form.addRow("画布尺寸", row)
        self.chk_preserve = QCheckBox("原始流保真（按各路原始分辨率自动定画布，1:1 贴入）")
        self.chk_preserve.toggled.connect(self._on_preserve)
        form.addRow("", self.chk_preserve)
        lay.addLayout(form)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.btn_reset = QPushButton(f"恢复默认 左右拼接 {DEFAULT_CANVAS['w']}×{DEFAULT_CANVAS['h']}")
        self.btn_reset.setToolTip("回到 32:9 左右拼接默认布局（保留图层可见/锁比例设置）")
        self.btn_reset.clicked.connect(self.reset_default)
        repolish(self.btn_reset, "primary")
        btns.addWidget(self.btn_reset)
        btns.addStretch(1)
        self.lbl_canvas = QLabel("")
        self.lbl_canvas.setProperty("hint", True)
        btns.addWidget(self.lbl_canvas)
        lay.addLayout(btns)
        lay.addWidget(_hint("在「实时录制」预览区拖动彩框可移动、拖右下角手柄缩放（自动切自定义模式）；"
                            "橙框为打底来源。运行中改动即时生效。"))
        outer.addWidget(card)

        card2, lay2 = _card("图层（顶 → 底）")
        self.layers_host = QWidget()
        self.lay_layers = QVBoxLayout(self.layers_host)
        self.lay_layers.setContentsMargins(0, 0, 0, 0)
        self.lay_layers.setSpacing(6)
        lay2.addWidget(self.layers_host)
        lay2.addWidget(_hint("「可见」控制合成与录制是否包含该路；「锁比例」保持原始比例居中留黑边，"
                             "取消则拉伸填满矩形；▲▼ 调整叠放次序。"))
        outer.addWidget(card2)
        outer.addStretch(1)

    # ------------------------------------------------------------------ #
    # 同步入口
    # ------------------------------------------------------------------ #
    def sync_from_layout(self, lay, _final=False):
        """外部（预览拖动/启动后后端清洗/复位）回写控件，不反向推送。"""
        if not isinstance(lay, dict):
            return
        self._syncing = True
        try:
            self._layout = copy.deepcopy(lay)
            _fill_combo(self.cmb_mode, MODES, lay.get("mode", "hsplit"))
            self._fill_base()
            c = lay.get("canvas") or {}
            self.spn_w.setValue(int(c.get("w", DEFAULT_CANVAS["w"])))
            self.spn_h.setValue(int(c.get("h", DEFAULT_CANVAS["h"])))
            self._sync_ratio()
            self.chk_preserve.setChecked(bool(lay.get("native", False)))
            # 拖动过程中（final=False）仅在图层结构变化时重建行，避免每帧重建控件
            sig = (lay.get("mode"), lay.get("base"), tuple(lay.get("order") or []),
                   tuple(sorted((lay.get("vis") or {}).items())),
                   tuple(sorted((lay.get("fit") or {}).items())), tuple(self._enabled))
            if _final or sig != self._rows_sig:
                self._rows_sig = sig
                self._rebuild_rows()
            self._refresh_summary()
        finally:
            self._syncing = False

    def set_enabled(self, names):
        self._enabled = [n for n in CANON_ORDER if n in (names or [])]
        for n in (names or []):
            if n not in self._enabled:
                self._enabled.append(n)
        self._syncing = True
        try:
            self._fill_base()
            self._rebuild_rows()
        finally:
            self._syncing = False
        # 打底来源被停用时的回退需要推送一次
        if self._layout.get("base") not in self._enabled and self._enabled:
            self._layout["base"] = self._enabled[0]
            self._push()

    def _fill_base(self):
        opts = [(SRC_LABELS.get(n, n), n) for n in self._enabled] or [("摄像头", "camera")]
        cur = self._layout.get("base", "camera")
        _fill_combo(self.cmb_base, opts, cur)

    def _refresh_summary(self):
        c = self._layout.get("canvas") or {}
        self.lbl_canvas.setText(f"当前画布 {c.get('w')}×{c.get('h')} · "
                                f"模式 {self.cmb_mode.currentText()}")

    # ------------------------------------------------------------------ #
    # 控件 -> 布局
    # ------------------------------------------------------------------ #
    def _push(self, final=True):
        if self._syncing:
            return
        self._refresh_summary()
        self.layoutChanged.emit(sanitize_layout(copy.deepcopy(self._layout)), bool(final))

    def _on_mode(self, *_):
        if self._syncing:
            return
        self._layout["mode"] = self.cmb_mode.currentData()
        self._push()

    def _on_base(self, *_):
        if self._syncing:
            return
        self._layout["base"] = self.cmb_base.currentData()
        self._push()

    def _on_ratio(self, *_):
        if self._syncing:
            return
        data = self.cmb_ratio.currentData()
        if not data or data == "custom":
            return
        w, h = (int(v) for v in str(data).split("x"))
        self._syncing = True
        self.spn_w.setValue(w)
        self.spn_h.setValue(h)
        self._syncing = False
        self._override_preserve()
        self._layout["canvas"] = {"w": w, "h": h}
        self._push()

    def _on_canvas(self, *_):
        if self._syncing:
            return
        self._override_preserve()
        self._layout["canvas"] = {"w": self.spn_w.value(), "h": self.spn_h.value()}
        self._syncing = True
        self._sync_ratio()
        self._syncing = False
        self._push()

    def _sync_ratio(self):
        cur = _ratio_key(self.spn_w.value(), self.spn_h.value())
        found = self.cmb_ratio.count() - 1
        for i in range(self.cmb_ratio.count()):
            d = self.cmb_ratio.itemData(i)
            if d and d != "custom":
                pw, ph = (int(v) for v in str(d).split("x"))
                if _ratio_key(pw, ph) == cur:
                    found = i
                    break
        self.cmb_ratio.setCurrentIndex(found)

    def _override_preserve(self):
        if self.chk_preserve.isChecked():
            self._syncing = True
            self.chk_preserve.setChecked(False)
            self._syncing = False
            self._layout["native"] = False

    def _on_preserve(self, on):
        if self._syncing:
            return
        self._layout["native"] = bool(on)
        self._push()

    def reset_default(self):
        self._layout = new_layout(canvas=DEFAULT_CANVAS, mode="hsplit", base="camera",
                                  order=list(CANON_ORDER), native=False,
                                  fit=dict(self._layout.get("fit") or {n: True for n in CANON_ORDER}),
                                  vis=dict(self._layout.get("vis") or {}))
        self.sync_from_layout(self._layout)
        self._push()

    # ------------------------------------------------------------------ #
    # 图层表
    # ------------------------------------------------------------------ #
    def _layer_stack(self):
        eff = effective_rects(self._layout, self._enabled)
        return sorted(self._enabled, key=lambda n: -int(eff.get(n, {}).get("z", 0)))

    def _rebuild_rows(self):
        lay = self.lay_layers
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        fit_map = self._layout.get("fit") or {}
        vis_map = self._layout.get("vis") or {}
        stack = self._layer_stack()
        for pos, name in enumerate(stack):
            row = QWidget(self.layers_host)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(8)
            cv = QCheckBox("可见")
            cv.setChecked(bool(vis_map.get(name, True)))
            cv.toggled.connect(lambda on, n=name: self._on_vis(n, on))
            rl.addWidget(cv)
            lb = QLabel(SRC_LABELS.get(name, name) +
                        ("（打底）" if name == self._layout.get("base") else ""))
            lb.setMinimumWidth(96)
            rl.addWidget(lb)
            cf = QCheckBox("锁比例")
            cf.setChecked(bool(fit_map.get(name, False)))
            cf.toggled.connect(lambda on, n=name: self._on_fit(n, on))
            rl.addWidget(cf)
            rl.addStretch(1)
            up = QPushButton("▲")
            dn = QPushButton("▼")
            for b in (up, dn):
                b.setFixedSize(28, 24)
                b.setProperty("compact", True)
            up.setToolTip("上移一层（更靠上显示）")
            dn.setToolTip("下移一层（更靠下显示）")
            up.setEnabled(pos > 0)
            dn.setEnabled(pos < len(stack) - 1)
            up.clicked.connect(lambda _=False, n=name: self._on_move(n, "up"))
            dn.clicked.connect(lambda _=False, n=name: self._on_move(n, "down"))
            rl.addWidget(up)
            rl.addWidget(dn)
            lay.addWidget(row)
        if not stack:
            tip = QLabel("先在「来源与设备」勾选至少一个画面来源")
            tip.setProperty("hint", True)
            lay.addWidget(tip)

    def _on_vis(self, name, on):
        vis = dict(self._layout.get("vis") or {})
        vis[name] = bool(on)
        self._layout["vis"] = vis
        self._push()

    def _on_fit(self, name, on):
        fit = dict(self._layout.get("fit") or {})
        fit[name] = bool(on)
        self._layout["fit"] = fit
        self._push()

    def _on_move(self, name, kind):
        old = self._layer_stack()
        if name not in old or len(old) < 2:
            return
        i = old.index(name)
        stack = [n for n in old if n != name]
        stack.insert(max(0, i - 1) if kind == "up" else min(len(stack), i + 1), name)
        if stack == old:
            return
        bottom_up = list(reversed(stack))
        self._layout["order"] = bottom_up
        for idx, n in enumerate(bottom_up):
            if n in (self._layout.get("rects") or {}):
                self._layout["rects"][n]["z"] = idx
        self._rebuild_rows()
        self._push()