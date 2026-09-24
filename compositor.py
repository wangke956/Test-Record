# -*- coding: utf-8 -*-
"""
画面合成器（测试录像模式的合成层）

统一模型：一张画布 canvas(w,h) + 每个来源一个归一化矩形 rect(x,y,w,h ∈ 0..1) + 图层顺序 z。
按 z 从小到大叠加，即可表达：
- solo      单画面铺满
- hsplit    左右拼接（N 个来源等宽竖条）
- vsplit    上下拼接（N 个来源等高横条）
- pip       画中画（base 铺满打底，其余小窗叠加在角落，保持比例）
- custom    完全自定义（拖动/缩放后的矩形）

“打底”由 layout["base"] 指定：solo/pip 时它铺满画布并处于最底层；
hsplit/vsplit 时它排在第一个（最左/最上）。任意来源都可选为打底。

每个来源另有“锁定原始比例”开关 layout["fit"][name]：True=保持比例居中留黑边，
False=拉伸填满矩形；该开关在 solo/hsplit/vsplit/pip/custom 所有模式下都覆盖预设默认值。

每个来源另有“可见”开关 layout["vis"][name]（缺省 True）：False=合成时跳过该图层
（录制与预览同步生效），在所有模式下覆盖预设默认 visible；编辑器仍以虚线框显示便于重新启用。

layout["native"]=True（原始流保真，默认开）时，预设模式优先采用 layout["native_rects"]
（由录制器按各路来源的实测原始分辨率计算）：画布自动定为恰好容纳全部原始流，
每个来源按 1:1 原始像素贴入——不拉伸、不重采样；仅在 hsplit 高度不齐 / vsplit 宽度不齐
时留必要黑边，pip 小窗大于底画布一半时按比例缩小（保比例）。

无信号的来源画占位图（灰底 + 英文标签 + NO SIGNAL），不影响其它来源与录制。
"""
import numpy as np
import cv2

DEFAULT_CANVAS = {"w": 3840, "h": 1080}
PRESET_MODES = ["solo", "hsplit", "vsplit", "pip", "custom"]
SOURCE_LABELS = {"camera": "Camera", "desktop": "Desktop", "adb": "Android"}


def default_rect(x=0.0, y=0.0, w=1.0, h=1.0, z=0, visible=True, fit=False):
    return {"x": float(x), "y": float(y), "w": float(w), "h": float(h),
            "z": int(z), "visible": bool(visible), "fit": bool(fit)}


def new_layout(canvas=None, mode="hsplit", base="camera", order=None, rects=None,
               fit=None, vis=None, native=True, native_rects=None):
    c = dict(DEFAULT_CANVAS)
    if canvas:
        c.update({k: int(canvas.get(k, c[k])) for k in ("w", "h")})
    return {
        "canvas": c,
        "mode": mode if mode in PRESET_MODES else "hsplit",
        "base": base or "camera",
        "order": list(order) if order else ["camera", "desktop", "adb"],
        "rects": dict(rects or {}),
        "fit": dict(fit or {}),
        "vis": dict(vis or {}),
        "native": bool(native),
        "native_rects": dict(native_rects or {}),
    }


def _clamp01(v):
    return max(0.0, min(1.0, float(v)))


def sanitize_rect(r):
    r = r or {}
    return default_rect(
        x=_clamp01(r.get("x", 0.0)), y=_clamp01(r.get("y", 0.0)),
        w=max(0.02, _clamp01(r.get("w", 1.0))), h=max(0.02, _clamp01(r.get("h", 1.0))),
        z=int(r.get("z", 0)), visible=bool(r.get("visible", True)),
        fit=bool(r.get("fit", False)))


def sanitize_layout(layout):
    layout = layout or {}
    canvas = layout.get("canvas") or {}
    w = int(canvas.get("w", DEFAULT_CANVAS["w"]))
    h = int(canvas.get("h", DEFAULT_CANVAS["h"]))
    w = max(64, min(7680, w - w % 2))
    h = max(64, min(4320, h - h % 2))
    mode = layout.get("mode", "hsplit")
    rects = {}
    for k, v in (layout.get("rects") or {}).items():
        rects[k] = sanitize_rect(v)
    order = layout.get("order") or ["camera", "desktop", "adb"]
    fit = {}
    for k, v in (layout.get("fit") or {}).items():
        fit[str(k)] = bool(v)
    vis = {}
    for k, v in (layout.get("vis") or {}).items():
        vis[str(k)] = bool(v)
    native_rects = {}
    for k, v in (layout.get("native_rects") or {}).items():
        native_rects[str(k)] = sanitize_rect(v)
    return {
        "canvas": {"w": w, "h": h},
        "mode": mode if mode in PRESET_MODES else "hsplit",
        "base": layout.get("base", "camera") or "camera",
        "order": [str(x) for x in order],
        "rects": rects,
        "fit": fit,
        "vis": vis,
        "native": bool(layout.get("native", False)),
        "native_rects": native_rects,
    }


def _order_active(active, base):
    """把 base 排到最前，其余按给定顺序。"""
    active = [n for n in active]
    if base in active:
        return [base] + [n for n in active if n != base]
    return active


def compute_preset_rects(mode, active, base):
    """按预设模式计算每个来源的归一化矩形。active 应为已启用来源名列表。"""
    ordered = _order_active(active, base)
    rects = {}
    n = max(1, len(ordered))
    if mode == "solo":
        for i, name in enumerate(ordered):
            rects[name] = default_rect(0, 0, 1, 1, z=i, visible=(i == 0))
        return rects
    if mode == "hsplit":
        for i, name in enumerate(ordered):
            rects[name] = default_rect(x=i / n, y=0.0, w=1.0 / n, h=1.0, z=i, visible=True)
        return rects
    if mode == "vsplit":
        for i, name in enumerate(ordered):
            rects[name] = default_rect(x=0.0, y=i / n, w=1.0, h=1.0 / n, z=i, visible=True)
        return rects
    if mode == "pip":
        base_name = ordered[0]
        rects[base_name] = default_rect(0, 0, 1, 1, z=0, visible=True, fit=False)
        # 其余叠加到角落，保持比例
        corners = [(0.74, 0.66), (0.74, 0.03), (0.03, 0.66), (0.03, 0.03)]
        ow, oh = 0.23, 0.31
        for i, name in enumerate(ordered[1:]):
            cx, cy = corners[i % len(corners)]
            rects[name] = default_rect(x=cx, y=cy, w=ow, h=oh, z=i + 1, visible=True, fit=True)
        return rects
    # custom / 未知：铺满兜底
    for i, name in enumerate(ordered):
        rects[name] = default_rect(0, 0, 1, 1, z=i, visible=(i == 0))
    return rects


def compute_native_layout(mode, ordered, base, sizes):
    """按各路来源的原始分辨率计算画布与归一化矩形：所有来源 1:1 原始像素贴入。

    :param ordered: 已排序的启用来源名（打底在首）
    :param sizes: {name: (w, h)}，需覆盖 ordered 全部名称
    :return: (canvas{"w","h"}, rects{name: rect})；sizes 缺失/非法时 (None, None)
    """
    if not ordered or any(n not in sizes for n in ordered):
        return None, None
    sz = {}
    for n in ordered:
        w, h = int(sizes[n][0]), int(sizes[n][1])
        if w <= 0 or h <= 0:
            return None, None
        sz[n] = (w, h)
    rects = {}
    if mode == "solo":
        w, h = sz[ordered[0]]
        for i, n in enumerate(ordered):
            rects[n] = default_rect(0, 0, 1, 1, z=i, visible=(i == 0), fit=True)
        return {"w": w, "h": h}, rects
    if mode == "hsplit":
        W = sum(sz[n][0] for n in ordered)
        H = max(sz[n][1] for n in ordered)
        x = 0
        for i, n in enumerate(ordered):
            w, h = sz[n]
            rects[n] = default_rect(x / float(W), (H - h) / 2.0 / H,
                                    w / float(W), h / float(H), z=i, visible=True, fit=True)
            x += w
        return {"w": W, "h": H}, rects
    if mode == "vsplit":
        W = max(sz[n][0] for n in ordered)
        H = sum(sz[n][1] for n in ordered)
        y = 0
        for i, n in enumerate(ordered):
            w, h = sz[n]
            rects[n] = default_rect((W - w) / 2.0 / W, y / float(H),
                                    w / float(W), h / float(H), z=i, visible=True, fit=True)
            y += h
        return {"w": W, "h": H}, rects
    if mode == "pip":
        b = ordered[0]
        W, H = sz[b]
        rects[b] = default_rect(0, 0, 1, 1, z=0, visible=True, fit=True)
        # 小窗尽量保持原始分辨率；仅当原始尺寸超过底画布一半时才等比缩小
        corners = [(True, True), (True, False), (False, True), (False, False)]
        for i, n in enumerate(ordered[1:]):
            w, h = sz[n]
            s = min(1.0, (0.5 * W) / float(w), (0.5 * H) / float(h))
            ow, oh = w * s, h * s
            right, bottom = corners[i % len(corners)]
            x = (W - ow - 0.02 * W) if right else 0.02 * W
            y = (H - oh - 0.02 * H) if bottom else 0.02 * H
            rects[n] = default_rect(x / float(W), y / float(H),
                                    ow / float(W), oh / float(H), z=i + 1, visible=True, fit=True)
        return {"w": W, "h": H}, rects
    return None, None


def order_names(order, active):
    """按 layout.order 排序 active，未在 order 中的追加到末尾。"""
    active = list(active)
    ordered = [n for n in (order or []) if n in active]
    ordered += [n for n in active if n not in ordered]
    return ordered


def effective_rects(layout, active):
    """给定布局与启用来源名，计算每个来源最终生效的归一化矩形。
    （独立函数，便于后端状态与前端编辑器复用同一套逻辑）
    """
    L = sanitize_layout(layout)
    ordered = order_names(L["order"], active)
    if not ordered:
        return {}
    if L["mode"] == "custom":
        rects = {}
        for i, name in enumerate(ordered):
            r = L["rects"].get(name)
            rects[name] = sanitize_rect(r) if r else default_rect(z=i)
    elif L.get("native") and (L.get("native_rects") or {}) and \
            all(name in L["native_rects"] for name in ordered):
        # 原始流保真：采用录制器按各路原始分辨率算出的原生矩形（1:1 贴入）
        rects = {name: sanitize_rect(L["native_rects"][name]) for name in ordered}
    else:
        rects = compute_preset_rects(L["mode"], ordered, L["base"])
    # 每个来源的“锁定原始比例”开关（layout["fit"][name]）在所有模式下覆盖预设默认 fit
    fit_map = L.get("fit") or {}
    for name in ordered:
        if name in fit_map and name in rects:
            rects[name]["fit"] = bool(fit_map[name])
    # “可见”开关（layout["vis"][name]）同理覆盖预设默认 visible
    vis_map = L.get("vis") or {}
    for name in ordered:
        if name in vis_map and name in rects:
            rects[name]["visible"] = bool(vis_map[name])
    return rects


class Compositor:
    """把多个来源帧合成到一张画布。"""

    def __init__(self, sources, layout=None):
        """
        :param sources: dict name->FrameSource（只包含已启用来源）
        :param layout: 布局 dict（见 new_layout / sanitize_layout）
        """
        self.sources = sources or {}
        self.layout = sanitize_layout(layout or new_layout())

    def set_layout(self, layout):
        self.layout = sanitize_layout(layout)

    def get_layout(self):
        return dict(self.layout)

    def _ordered_active(self):
        return order_names(self.layout.get("order") or [], list(self.sources.keys()))

    def effective_rects(self):
        return effective_rects(self.layout, list(self.sources.keys()))

    # ---- 合成 ---- #
    def compose(self):
        cw = int(self.layout["canvas"]["w"])
        ch = int(self.layout["canvas"]["h"])
        canvas = np.zeros((ch, cw, 3), np.uint8)
        rects = self.effective_rects()
        if not rects:
            self._center_text(canvas, "NO SOURCE ENABLED")
            return canvas
        for name, r in sorted(rects.items(), key=lambda kv: kv[1].get("z", 0)):
            if not r.get("visible", True):
                continue
            src = self.sources.get(name)
            frame = src.get_bgr() if src is not None else None
            label = getattr(src, "label", None) or SOURCE_LABELS.get(name, name)
            self._paste(canvas, frame, r, label)
        return canvas

    def _paste(self, canvas, frame, rect, label):
        H, W = canvas.shape[:2]
        x = int(round(rect["x"] * W)); y = int(round(rect["y"] * H))
        w = int(round(rect["w"] * W)); h = int(round(rect["h"] * H))
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(W, x + w), min(H, y + h)
        if x1 <= x0 or y1 <= y0 or w <= 0 or h <= 0:
            return
        if frame is None:
            self._placeholder(canvas, x0, y0, x1, y1, label)
            return
        tile = self._resize_to(frame, w, h, rect.get("fit", False))
        sx, sy = x0 - x, y0 - y
        sub = tile[sy:sy + (y1 - y0), sx:sx + (x1 - x0)]
        canvas[y0:y1, x0:x1] = sub

    def _resize_to(self, frame, pw, ph, fit):
        fh, fw = frame.shape[:2]
        if fw <= 0 or fh <= 0 or pw <= 0 or ph <= 0:
            return np.zeros((max(1, ph), max(1, pw), 3), np.uint8)
        if not fit:
            if (pw, ph) == (fw, fh):
                return frame.copy()   # 同尺寸零重采样
            # 缩小用 INTER_AREA（面积平均，最锐利）；放大用 INTER_CUBIC（INTER_AREA 放大会发虚）
            interp = cv2.INTER_AREA if (pw * ph) <= (fw * fh) else cv2.INTER_CUBIC
            return cv2.resize(frame, (pw, ph), interpolation=interp)
        scale = min(pw / float(fw), ph / float(fh))
        nw, nh = max(1, int(fw * scale)), max(1, int(fh * scale))
        if (nw, nh) == (fw, fh):
            small = frame             # 原始分辨率恰好命中：不重采样
        else:
            interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
            small = cv2.resize(frame, (nw, nh), interpolation=interp)
        if (pw, ph) == (nw, nh):
            return small if small is not frame else frame.copy()
        out = np.zeros((ph, pw, 3), np.uint8)
        ox, oy = (pw - nw) // 2, (ph - nh) // 2
        out[oy:oy + nh, ox:ox + nw] = small
        return out

    def _placeholder(self, canvas, x0, y0, x1, y1, label):
        canvas[y0:y1, x0:x1] = (38, 38, 42)
        cv2.rectangle(canvas, (x0, y0), (x1 - 1, y1 - 1), (96, 96, 100), 2)
        self._center_text(canvas, (label or "SOURCE").upper(), (x0, y0, x1, y1), scale=0.7, color=(170, 170, 175))
        self._center_text(canvas, "NO SIGNAL", (x0, y0 + int((y1 - y0) * 0.55), x1, y1), scale=0.55, color=(120, 120, 128))

    def _center_text(self, canvas, text, box=None, scale=0.8, color=(200, 200, 200)):
        H, W = canvas.shape[:2]
        if box is None:
            box = (0, 0, W, H)
        bx0, by0, bx1, by1 = box
        (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
        tx = bx0 + max(0, (bx1 - bx0 - tw) // 2)
        ty = by0 + max(th, (by1 - by0 + th) // 2)
        cv2.putText(canvas, text, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, scale, color, 2, cv2.LINE_AA)
