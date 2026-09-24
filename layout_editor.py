# -*- coding: utf-8 -*-
"""
合成布局编辑器（PyQt6 自定义控件）

在一张按画布宽高比显示的预览区上，把每个启用来源的归一化矩形画成可拖动/缩放的彩框：
- 底图：运行时喂入合成帧(JPEG)，未运行时为黑底 + 提示；
- 彩框：打底来源橙色，其余按来源配色；隐藏(visible=False)用虚线半透明；右下角为缩放手柄；
- 交互：框内拖动=移动，手柄拖动=缩放；首次操作会把当前预设"烘焙"为 custom 布局，使微调粘住。

生效矩形直接调用 compositor.effective_rects（唯一真源，无需在前端镜像后端逻辑）。
"""
import copy

from PyQt6.QtCore import Qt, pyqtSignal, QSize, QRectF
from PyQt6.QtGui import QPainter, QPen, QColor, QImage, QFont, QBrush
from PyQt6.QtWidgets import QWidget, QSizePolicy

from compositor import effective_rects

SRC_LABELS = {"camera": "摄像头", "desktop": "桌面", "adb": "安卓投屏"}
SRC_COLORS = {"camera": "#38bdf8", "desktop": "#a3e635", "adb": "#f472b6"}
BASE_COLOR = "#f59e0b"
HANDLE = 14          # 缩放手柄命中边长(px)
CANON_ORDER = ["camera", "desktop", "adb"]


class LayoutEditor(QWidget):
    """可拖动/缩放的合成布局编辑器。"""

    # (layout: dict, final: bool)  final=True 表示鼠标松手（可持久化/最终应用）
    layoutChanged = pyqtSignal(dict, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._layout = {"canvas": {"w": 3840, "h": 1080}, "mode": "hsplit",
                        "base": "camera", "order": list(CANON_ORDER), "rects": {}}
        self._enabled = []                 # 启用来源名（按 CANON_ORDER）
        self._preview = None               # QImage 或 None
        self._drag = None                  # {"name","mode","rect","pos"}
        self._boxes_px = {}                # name -> (x,y,w,h) 像素，绘制时缓存
        self._hint = "启动后此处显示合成画面；彩框可拖动移动、拖右下角手柄缩放（橙框=打底）"
        self.setMouseTracking(True)
        # 预览区自由填充可用空间；内容按画布宽高比居中留边(letterbox)，
        # 主窗口缩放只改变黑边大小，绝不改变合成画面比例。
        sp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setSizePolicy(sp)
        self.setMinimumWidth(320)
        self.setMinimumHeight(180)

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    def set_layout(self, layout):
        if not isinstance(layout, dict):
            return
        self._layout = copy.deepcopy(layout)
        self._layout.setdefault("canvas", {"w": 3840, "h": 1080})
        self._layout.setdefault("rects", {})
        self._layout.setdefault("order", list(CANON_ORDER))
        self.updateGeometry()
        self.update()

    def get_layout(self):
        return copy.deepcopy(self._layout)

    def set_enabled(self, names):
        ordered = [n for n in CANON_ORDER if n in (names or [])]
        for n in (names or []):
            if n not in ordered:
                ordered.append(n)
        self._enabled = ordered
        self.update()

    def set_preview_jpeg(self, data):
        """喂入合成帧(JPEG 字节)作为底图；None/空则清除。"""
        if not data:
            if self._preview is not None:
                self._preview = None
                self.update()
            return
        img = QImage()
        if img.loadFromData(bytes(data), "JPG"):
            self._preview = img
            self.update()

    def set_base(self, base):
        self._layout["base"] = base
        self.update()

    def effective(self):
        return effective_rects(self._layout, self._enabled)

    # ------------------------------------------------------------------ #
    # 几何：按画布宽高比
    # ------------------------------------------------------------------ #
    def _cw_ch(self):
        c = self._layout.get("canvas") or {}
        cw = int(c.get("w", 3840) or 3840)
        ch = int(c.get("h", 1080) or 1080)
        return max(16, cw), max(16, ch)

    def hasHeightForWidth(self):
        # 不再强制按宽求高：内容自行 letterbox，控件可填充任意可用空间
        return False

    def sizeHint(self):
        cw, ch = self._cw_ch()
        w = 760
        return QSize(w, max(180, int(w * ch / cw)))

    def minimumSizeHint(self):
        return QSize(320, 180)

    def _content_rect(self):
        """控件内与画布宽高比一致、居中且最大化(contain)的绘制区域。

        控件被主窗口拉伸时，仅黑边变化，合成画面比例恒定不变。
        """
        cw, ch = self._cw_ch()
        W = float(self.width())
        H = float(self.height())
        if W <= 1.0 or H <= 1.0:
            return QRectF(0.0, 0.0, max(1.0, W), max(1.0, H))
        scale = min(W / cw, H / ch)
        w = cw * scale
        h = ch * scale
        return QRectF((W - w) / 2.0, (H - h) / 2.0, w, h)

    # ------------------------------------------------------------------ #
    # 绘制
    # ------------------------------------------------------------------ #
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        W, H = self.width(), self.height()
        p.fillRect(QRectF(0, 0, W, H), QColor("#000000"))
        cr = self._content_rect()
        CW, CH = cr.width(), cr.height()
        if self._preview is not None and not self._preview.isNull():
            p.drawImage(cr, self._preview)
        else:
            p.setPen(QPen(QColor("#8a8a92")))
            p.setFont(QFont(self.font().family(), 10))
            p.drawText(cr, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self._hint)
        # 描出内容边界，直观区分“画面区域”与黑边
        p.setPen(QPen(QColor("#3a4150"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(cr)

        eff = self.effective()
        base = self._layout.get("base")
        self._boxes_px = {}
        # 按 z 升序画，后画（z 大）的框在上层，便于命中顶层
        items = []
        for name in self._enabled:
            r = eff.get(name)
            if not r:
                continue
            items.append((r.get("z", 0), name, r))
        items.sort(key=lambda t: t[0])
        for _z, name, r in items:
            x = cr.x() + r["x"] * CW
            y = cr.y() + r["y"] * CH
            w = r["w"] * CW
            h = r["h"] * CH
            self._boxes_px[name] = (x, y, w, h)
            visible = r.get("visible", True)
            color = QColor(BASE_COLOR if name == base else SRC_COLORS.get(name, "#38bdf8"))
            fill = QColor(color)
            fill.setAlpha(28 if visible else 14)
            p.fillRect(QRectF(x, y, w, h), fill)
            pen = QPen(color, 2)
            if not visible:
                pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(QRectF(x, y, w, h))
            # 标签
            label = SRC_LABELS.get(name, name) + ("（打底）" if name == base else "")
            if r.get("fit"):
                label += "·锁比例"
            if not visible:
                label += "·隐藏"
            p.setFont(QFont(self.font().family(), 9))
            fm_w = p.fontMetrics().horizontalAdvance(label) + 10
            tag_h = 18
            tag_rect = QRectF(x + 2, y + 2, min(fm_w, max(0, w - 4)), tag_h)
            p.fillRect(tag_rect, QColor(0, 0, 0, 165))
            p.setPen(QPen(QColor("#ffffff")))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, label)
            # 缩放手柄（右下角）
            if visible:
                hx = x + w - HANDLE / 2; hy = y + h - HANDLE / 2
                p.setPen(QPen(QColor("#ffffff"), 1))
                p.setBrush(QBrush(color))
                p.drawRect(QRectF(hx - HANDLE / 2, hy - HANDLE / 2, HANDLE, HANDLE))
        p.end()

    # ------------------------------------------------------------------ #
    # 命中检测
    # ------------------------------------------------------------------ #
    def _hit(self, pos):
        """返回 (name, mode) 或 None；优先顶层框、优先手柄。"""
        eff = self.effective()
        # 顶层优先：按 z 降序
        order = sorted(self._enabled, key=lambda n: -(eff.get(n, {}).get("z", 0)))
        for name in order:
            box = self._boxes_px.get(name)
            if not box:
                continue
            x, y, w, h = box
            hx, hy = x + w - HANDLE / 2, y + h - HANDLE / 2
            handle = QRectF(hx - HANDLE / 2, hy - HANDLE / 2, HANDLE, HANDLE)
            if handle.contains(pos):
                return name, "resize"
            if QRectF(x, y, w, h).contains(pos):
                return name, "move"
        return None

    # ------------------------------------------------------------------ #
    # 交互
    # ------------------------------------------------------------------ #
    def freeze_custom(self):
        """mode != custom 时把当前生效矩形烘焙进 rects 并切 custom，使拖动粘住。"""
        if self._layout.get("mode") == "custom":
            return
        eff = self.effective()
        rects = {}
        for name in self._enabled:
            if name in eff:
                rects[name] = copy.deepcopy(eff[name])
        self._layout["rects"] = rects
        self._layout["mode"] = "custom"

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        hit = self._hit(pos)
        if not hit:
            return
        name, mode = hit
        self.freeze_custom()
        eff = self.effective()
        rect = copy.deepcopy(eff.get(name) or {"x": 0, "y": 0, "w": 1, "h": 1, "z": 0,
                                               "visible": True, "fit": False})
        self._drag = {"name": name, "mode": mode, "rect": rect, "pos": pos}
        self._layout.setdefault("rects", {})[name] = copy.deepcopy(rect)
        event.accept()

    def mouseMoveEvent(self, event):
        pos = event.position()
        if not self._drag:
            # 悬停光标提示
            hit = self._hit(pos)
            if hit and hit[1] == "resize":
                self.setCursor(Qt.CursorShape.SizeFDiagCursor)
            elif hit and hit[1] == "move":
                self.setCursor(Qt.CursorShape.SizeAllCursor)
            else:
                self.unsetCursor()
            return
        cr = self._content_rect()
        CW = max(1.0, cr.width())
        CH = max(1.0, cr.height())
        d = self._drag
        r0 = d["rect"]
        dx = (pos.x() - d["pos"].x()) / CW
        dy = (pos.y() - d["pos"].y()) / CH
        r = self._layout["rects"][d["name"]]
        if d["mode"] == "move":
            r["x"] = max(0.0, min(1.0 - r["w"], r0["x"] + dx))
            r["y"] = max(0.0, min(1.0 - r["h"], r0["y"] + dy))
        else:
            r["w"] = max(0.05, min(1.0 - r["x"], r0["w"] + dx))
            r["h"] = max(0.05, min(1.0 - r["y"], r0["h"] + dy))
        self.update()
        self.layoutChanged.emit(self.get_layout(), False)
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag:
            self._drag = None
            self.update()
            self.layoutChanged.emit(self.get_layout(), True)
        event.accept()

    def leaveEvent(self, event):
        self._drag = None
        self.unsetCursor()
        super().leaveEvent(event)
