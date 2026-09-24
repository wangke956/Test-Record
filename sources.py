# -*- coding: utf-8 -*-
"""
多画面来源（测试录像模式的采集层）

三个来源，各自独立后台线程持续更新“最新帧”(BGR ndarray)，供合成器按需取用：
- CameraSource  : 摄像头（OpenCV VideoCapture）
- DesktopSource : 桌面（dxcam 优先：WGC 支持 HDR，DDA 次之；mss/GDI 兜底）
- AdbScreenSource: 安卓投屏（优先 adb screenrecord 裸 H.264 流 + PyAV 解码，
                   失败自动回退 screencap 轮询；无设备则优雅降级）

统一接口：start()/stop()/get_frame()->(ts,bgr)|None/get_bgr()->bgr|None/status()->dict
任何来源不可用都不会抛异常影响其他来源与录制，只是没有最新帧（合成器画占位图）。

依赖：opencv-python、numpy；桌面需 mss，可选 dxcam[winrt]（GPU 抓屏 + HDR 正确）；
安卓流畅解码需 av(PyAV) + 系统 adb。
"""
import os
import re
import time
import subprocess
import threading
from collections import deque

# MSMF 后端：关闭硬件变换可显著加快 VideoCapture 打开速度（否则枚举 HW 变换可能耗时数秒）
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")

import numpy as np
import cv2

# adb 可执行文件：默认走 PATH，可用配置覆盖
DEFAULT_ADB = os.environ.get("DAKA_ADB", "adb")


# ---------------------------------------------------------------------- #
# 画面调整
#   · 软件调整：旋转/翻转/裁切/亮度/对比度/饱和度（作用于采集帧，跨设备一致）
#   · 曝光：改用摄像头硬件参数（CAP_PROP_AUTO_EXPOSURE / CAP_PROP_EXPOSURE），
#           见 CameraSource.set_hw；不再用软件增益模拟（那只是“调亮度”）。
# ---------------------------------------------------------------------- #
# 旋转角度 -> cv2.rotate 旋转码（0 表示不旋转）
_ROTATION_CODES = {
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}
# 翻转方式 -> cv2.flip 的 flipCode（1=水平镜像, 0=垂直翻转, -1=两者）
_FLIP_CODES = {"h": 1, "v": 0, "both": -1}

# 默认（恒等）软件调整参数：不做任何处理
DEFAULT_ADJUST = {
    "brightness": 0,                   # 亮度偏移 -100..100（0=原样）
    "contrast": 100,                   # 对比度百分比 0..200（100=原样）
    "saturation": 100,                 # 饱和度百分比 0..200（100=原样）
    "rotation": 0,                     # 旋转角度 0/90/180/270
    "flip": "none",                    # 翻转 none|h|v|both
    "crop": [0.0, 0.0, 1.0, 1.0],      # 归一化裁切 x,y,w,h（保留区域，作用于旋转/翻转后）
}

# 默认摄像头硬件参数（曝光）：真实相机参数，非软件模拟
DEFAULT_HW = {
    "auto_exposure": True,             # True=自动曝光；False=手动（用下面的 exposure）
    "exposure": -6,                    # 手动曝光值（log2 秒，设备相关，常见 -13..-1）
}


def sanitize_adjust(a):
    """清洗并夹取软件画面调整参数，返回结构完整、数值合法的 dict。"""
    a = a or {}

    def _num(key, lo, hi, dflt):
        try:
            v = float(a.get(key, dflt))
        except (TypeError, ValueError):
            v = float(dflt)
        if v != v:                       # NaN 兜底
            v = float(dflt)
        return max(lo, min(hi, v))

    rot = int(round(_num("rotation", 0, 270, 0)))
    if rot not in (0, 90, 180, 270):
        rot = 0
    flip = a.get("flip")
    if flip not in ("none", "h", "v", "both"):
        flip = "none"
    raw = a.get("crop") or [0.0, 0.0, 1.0, 1.0]
    try:
        cx, cy, cw, ch = (float(v) for v in list(raw)[:4])
    except (TypeError, ValueError):
        cx, cy, cw, ch = 0.0, 0.0, 1.0, 1.0
    cx = max(0.0, min(1.0, cx))
    cy = max(0.0, min(1.0, cy))
    cw = max(0.02, min(1.0 - cx, cw))
    ch = max(0.02, min(1.0 - cy, ch))
    return {
        "brightness": _num("brightness", -100, 100, 0),
        "contrast": _num("contrast", 0, 200, 100),
        "saturation": _num("saturation", 0, 200, 100),
        "rotation": rot,
        "flip": flip,
        "crop": [cx, cy, cw, ch],
    }


def sanitize_hw(h):
    """清洗摄像头硬件参数（曝光：自动/手动 + 手动曝光值）。"""
    h = h or {}
    auto = bool(h.get("auto_exposure", True))
    try:
        exp = float(h.get("exposure", -6))
    except (TypeError, ValueError):
        exp = -6.0
    if exp != exp:                       # NaN 兜底
        exp = -6.0
    return {"auto_exposure": auto, "exposure": max(-13.0, min(0.0, exp))}


def adjust_is_identity(a):
    """判断（已清洗的）软件调整参数是否等价于“原样输出”，用于跳过无谓运算。"""
    a = a or {}
    cx, cy, cw, ch = (a.get("crop") or [0.0, 0.0, 1.0, 1.0])
    crop_full = cx <= 1e-6 and cy <= 1e-6 and cw >= 1 - 1e-6 and ch >= 1 - 1e-6
    return (abs(a.get("brightness", 0)) < 1e-6
            and abs(a.get("contrast", 100) - 100) < 1e-6
            and abs(a.get("saturation", 100) - 100) < 1e-6
            and int(a.get("rotation", 0)) == 0
            and a.get("flip", "none") == "none"
            and crop_full)


def adjust_frame(frame, params):
    """对单帧 BGR 图像应用软件画面调整；params 为空或全默认时原样返回（零拷贝）。

    处理顺序：旋转 -> 翻转 -> 裁切 -> 亮度/对比度（一次线性变换）-> 饱和度。
    裁切放在旋转/翻转之后，使可视化框选“所见即所得”（与预览方向一致）。
    几何变换（旋转/翻转/裁切）会改变输出尺寸，下游按调整后尺寸取用即可。
    """
    if frame is None:
        return None
    a = sanitize_adjust(params)
    if adjust_is_identity(a):
        return frame
    img = frame
    # 1) 旋转
    code = _ROTATION_CODES.get(int(a["rotation"]))
    if code is not None:
        img = cv2.rotate(img, code)
    # 2) 翻转
    fc = _FLIP_CODES.get(str(a["flip"]))
    if fc is not None:
        img = cv2.flip(img, fc)
    # 3) 归一化裁切（保留区域，作用于旋转/翻转后的画面）
    cx, cy, cw, ch = a["crop"]
    if not (cx <= 1e-6 and cy <= 1e-6 and cw >= 1 - 1e-6 and ch >= 1 - 1e-6):
        H, W = img.shape[:2]
        x0 = max(0, min(W - 1, int(round(cx * W))))
        y0 = max(0, min(H - 1, int(round(cy * H))))
        x1 = max(x0 + 1, min(W, int(round((cx + cw) * W))))
        y1 = max(y0 + 1, min(H, int(round((cy + ch) * H))))
        img = img[y0:y1, x0:x1]
    # 4) 对比度+亮度：合并为一次 out = img*alpha + beta（自动夹取 0..255）
    cfac = a["contrast"] / 100.0
    alpha = cfac
    beta = 128.0 * (1.0 - cfac) + a["brightness"]
    if abs(alpha - 1.0) > 1e-6 or abs(beta) > 1e-6:
        img = cv2.convertScaleAbs(img, alpha=alpha, beta=beta)
    # 5) 饱和度：在 HSV 空间缩放 S 通道
    sfac = a["saturation"] / 100.0
    if abs(sfac - 1.0) > 1e-6:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        hsv[:, :, 1] = cv2.convertScaleAbs(hsv[:, :, 1], alpha=sfac, beta=0)
        img = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    return img


# ---------------------------------------------------------------------- #
# 基类
# ---------------------------------------------------------------------- #
class FrameSource:
    """所有画面来源的基类：后台线程更新最新帧。"""

    name = "base"
    label = "Source"          # ASCII 标签（cv2.putText 不支持中文，占位图用）
    cn_label = "来源"          # 中文标签（Web UI 展示用）

    def __init__(self, verbose=True):
        self.verbose = verbose
        self.enabled = True
        self.last_error = ""
        self._running = False
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._latest = None            # (ts, bgr)
        self._fps_lock = threading.Lock()
        self._fps_samples = deque(maxlen=30)

    # ---- 帧存取 ---- #
    def _store(self, bgr):
        now = time.time()
        with self._lock:
            self._latest = (now, bgr)
        with self._fps_lock:
            self._fps_samples.append(now)

    def get_frame(self):
        with self._lock:
            return self._latest

    def get_bgr(self):
        f = self.get_frame()
        return None if f is None else f[1]

    def measured_fps(self):
        with self._fps_lock:
            s = list(self._fps_samples)
        if len(s) >= 2 and (s[-1] - s[0]) > 0:
            return round((len(s) - 1) / (s[-1] - s[0]), 1)
        return 0.0

    @property
    def is_running(self):
        return self._running

    # ---- 生命周期 ---- #
    def start(self):
        if self._running:
            return
        self._stop.clear()
        self._running = True
        self.last_error = ""
        self._thread = threading.Thread(target=self._safe_loop, name=f"src-{self.name}", daemon=True)
        self._thread.start()

    def stop(self, wait=True):
        if not self._running:
            return
        self._running = False
        self._stop.set()
        self._cleanup()
        if wait and self._thread is not None:
            self._thread.join(timeout=6)

    def _cleanup(self):
        """子类可覆盖：释放资源（如终止子进程）。"""
        pass

    def _safe_loop(self):
        try:
            self._loop()
        except Exception as e:
            self.last_error = str(e)
            self._log(f"❌ 采集异常：{e}")
        finally:
            self._running = False

    def _loop(self):
        raise NotImplementedError

    def _log(self, msg):
        if self.verbose:
            print(f"【来源·{self.cn_label}】{msg}")

    def status(self):
        f = self.get_frame()
        return {
            "name": self.name,
            "cn_label": self.cn_label,
            "running": self._running,
            "has_frame": f is not None,
            "fps": self.measured_fps(),
            "size": (None if f is None else [int(f[1].shape[1]), int(f[1].shape[0])]),
            "last_error": self.last_error,
        }


# ---------------------------------------------------------------------- #
# 摄像头
# ---------------------------------------------------------------------- #
class CameraSource(FrameSource):
    name = "camera"
    label = "Camera"
    cn_label = "摄像头"

    def __init__(self, index=0, width=640, height=480, fps=20, adjust=None, hw=None, verbose=True):
        super().__init__(verbose)
        self.index = int(index)
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self._cap = None
        self._adjust_lock = threading.Lock()
        self._adjust = sanitize_adjust(adjust)
        # 硬件曝光：自动/手动 + 曝光值；运行中改动仅置脏位，由采集线程应用到设备，
        # 避免跨线程对同一 VideoCapture 并发 read/set 造成后端崩溃。
        self._hw_lock = threading.Lock()
        self._hw = sanitize_hw(hw)
        self._hw_dirty = False
        self._raw = None               # 最近一帧原始帧（未裁切/未调整），供可视化裁切预览
        self._logged_frame_size = False  # 每次打开只记录一次实际分辨率，避免刷屏

    def set_adjust(self, params):
        """运行中实时更新软件画面调整参数（下一帧即生效）。"""
        with self._adjust_lock:
            self._adjust = sanitize_adjust(params)
        return self.get_adjust()

    def get_adjust(self):
        with self._adjust_lock:
            return dict(self._adjust)

    def set_hw(self, hw):
        """运行中实时更新摄像头硬件曝光参数；置脏位，采集线程下一轮写入设备。"""
        with self._hw_lock:
            self._hw = sanitize_hw(hw)
            self._hw_dirty = True
            return dict(self._hw)

    def get_hw(self):
        with self._hw_lock:
            return dict(self._hw)

    def get_raw_bgr(self):
        """返回最近一帧原始（未裁切/未调整）BGR 帧，供可视化裁切编辑器预览；无则 None。"""
        with self._lock:
            return self._raw

    def _apply_hw(self, cap, hw):
        """把曝光硬件参数写入已打开的 VideoCapture（设备不支持则静默忽略）。

        DSHOW 约定：CAP_PROP_AUTO_EXPOSURE 0.75=自动、0.25=手动；手动时再写 EXPOSURE。
        """
        try:
            if hw.get("auto_exposure"):
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75)
            else:
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25)
                cap.set(cv2.CAP_PROP_EXPOSURE, float(hw.get("exposure", -6)))
        except Exception:
            pass

    def _open_capture(self):
        """按后端优先级打开摄像头：MSMF 优先（Windows 下能自动协商压缩格式，
        高分辨率仍能跑满标称帧率），失败再退回 DirectShow、系统默认后端。"""
        for backend in (cv2.CAP_MSMF, cv2.CAP_DSHOW, cv2.CAP_ANY):
            try:
                cap = cv2.VideoCapture(self.index, backend)
            except Exception:
                continue
            if cap.isOpened():
                return cap
            try:
                cap.release()
            except Exception:
                pass
        return None

    def _open(self):
        cap = self._open_capture()
        if cap is None:
            return None
        # 先请求 MJPG（压缩）像素格式：否则 1080p 下 DSHOW 默认走 YUY2（未压缩），
        # 会因 USB 带宽不足把实际帧率压到个位数；MJPG 才能让高分辨率达到帧率上限。
        try:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        except Exception:
            pass
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_FPS, self.fps)
        with self._hw_lock:
            hw = dict(self._hw)
            self._hw_dirty = False
        self._apply_hw(cap, hw)
        return cap

    def _log_capture_settings(self):
        """记录摄像头实际协商到的分辨率/帧率/像素格式。

        set() 请求的值常被设备改写（如请求 4K 但只支持 1080p），get() 属性也可能
        不准，配合首帧真实尺寸一起看，便于确认采集规格是否达到设备上限。
        """
        try:
            w = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fps = self._cap.get(cv2.CAP_PROP_FPS)
            v = int(self._cap.get(cv2.CAP_PROP_FOURCC))
            fourcc = "".join(chr((v >> (8 * i)) & 0xFF) for i in range(4)) if v else "----"
            self._log(f"已打开：请求 {self.width}x{self.height}@{self.fps:.0f} -> "
                      f"实际 {w}x{h}@{fps:.0f} fourcc={fourcc.strip()}")
        except Exception:
            pass

    def _loop(self):
        self._cap = self._open()
        if self._cap is None:
            self.last_error = f"无法打开摄像头 index={self.index}（未连接或被占用）"
            self._log(self.last_error)
            return
        self._log_capture_settings()
        while not self._stop.is_set():
            # 运行中修改的硬件曝光在采集线程内应用（与 read 同线程，安全）
            with self._hw_lock:
                dirty = self._hw_dirty
                hw = dict(self._hw)
            if dirty:
                self._apply_hw(self._cap, hw)
                with self._hw_lock:
                    self._hw_dirty = False
            ok, frame = self._cap.read()
            if not ok:
                time.sleep(0.3)
                try:
                    self._cap.release()
                except Exception:
                    pass
                self._cap = self._open()
                if self._cap is None:
                    self.last_error = "摄像头重连失败"
                    break
                self._logged_frame_size = False
                self._log_capture_settings()
                continue
            with self._adjust_lock:
                adj = self._adjust
            adjusted = adjust_frame(frame, adj)
            if not self._logged_frame_size:
                self._logged_frame_size = True
                self._log(f"首帧实际尺寸：原始 {frame.shape[1]}x{frame.shape[0]}"
                          f" -> 调整后 {adjusted.shape[1]}x{adjusted.shape[0]}")
            with self._lock:
                self._raw = frame          # 保留原始帧供裁切编辑器预览
            self._store(adjusted)

    def _cleanup(self):
        try:
            if self._cap is not None:
                self._cap.release()
        except Exception:
            pass


# ---------------------------------------------------------------------- #
# 桌面（mss）
# ---------------------------------------------------------------------- #
class DesktopSource(FrameSource):
    name = "desktop"
    label = "Desktop"
    cn_label = "桌面"

    def __init__(self, monitor=1, region=None, fps=15, verbose=True):
        super().__init__(verbose)
        self.monitor = int(monitor)
        self.region = region          # dict(left,top,width,height) 或 None（整屏）
        self.fps = float(fps)
        self._dxcam = None            # dxcam 抓屏实例（可用时优先于 mss）
        self.backend = ""             # 实际生效的后端：dxcam-winrt / dxcam-dxgi / mss

    # ------------------------------------------------------------------ #
    # 抓屏后端一：dxcam（GPU 侧拷贝，WGC / DDA 两种实现）
    # mss 走 GDI BitBlt，2880x1620 整屏要拷 18.7MB/帧（实测 ~80ms），
    # 桌面源被压在 ~11fps；dxcam 在 GPU 上完成拷贝，同尺寸通常 <10ms/帧。
    # 任何一步不可用都返回 False，交给 mss 兜底，保证有画面。
    # ------------------------------------------------------------------ #
    def _dxcam_output_for_monitor(self, dxcam, want):
        """把 mss 的显示器索引映射到 dxcam 的 (device_idx, output_idx)。

        按桌面坐标矩形精确匹配 dxcam 输出的 DesktopCoordinates；
        矩形对不上时退而求其次按分辨率匹配（缩放/旋转导致的偏差）。
        :param want: 目标显示器的桌面矩形 (left, top, w, h)
        :return: (device_idx, output_idx)，匹配不到返回 None
        """
        factory = getattr(dxcam, "__factory", None)
        if factory is None:
            return None
        fallback = None
        for didx, outs in enumerate(getattr(factory, "outputs", None) or []):
            for oidx, out in enumerate(outs):
                try:
                    out.update_desc()
                    c = out.desc.DesktopCoordinates
                    rect = (c.left, c.top, c.right - c.left, c.bottom - c.top)
                except Exception:
                    continue
                if rect == want:
                    return didx, oidx
                if fallback is None and rect[2:] == want[2:]:
                    fallback = (didx, oidx)
        return fallback

    def _loop_dxcam(self):
        """dxcam 抓屏主循环；成功跑完返回 True，不可用/失败返回 False 交给 mss。"""
        if self.monitor == 0:      # mss 的 0 号是拼接虚拟屏，跨多个物理输出，WGC/DDA 都抓不了
            return False
        try:
            import mss
            import dxcam
        except Exception:
            return False
        try:
            with mss.mss() as sct:
                mons = sct.monitors
            if not (0 <= self.monitor < len(mons)):
                return False
            m = mons[self.monitor]
            want = (int(m["left"]), int(m["top"]), int(m["width"]), int(m["height"]))
            picked = self._dxcam_output_for_monitor(dxcam, want)
            if picked is None:
                return False
            # desktop_region 是虚拟屏坐标，换算成该输出的本地坐标（dxcam 的 region 语义）
            region = None
            if self.region:
                r = self.region
                x0 = max(0, int(r["left"]) - want[0])
                y0 = max(0, int(r["top"]) - want[1])
                x1 = min(want[2], int(r["left"]) + int(r["width"]) - want[0])
                y1 = min(want[3], int(r["top"]) + int(r["height"]) - want[1])
                if x1 - x0 >= 2 and y1 - y0 >= 2:
                    region = (x0, y0, x1, y1)
            # 后端优先级：winrt(WGC) > dxgi(DDA) > mss(GDI)。
            # HDR 屏上 dxgi 拿到的是 HDR 表面硬转 BGRA8（不做色调映射），
            # 暗部全部削白、画面过曝；WGC 默认 IsHdrEnabled=false，
            # 由系统做 HDR→SDR 映射，颜色才正确。缺 winrt 依赖时自动落 dxgi。
            cam = None
            chosen = ""
            for be in ("winrt", "dxgi"):
                try:
                    cam = dxcam.create(device_idx=picked[0], output_idx=picked[1],
                                       output_color="BGR", region=region, backend=be)
                    chosen = be
                    break
                except Exception as e:
                    self._log(f"⚠️ dxcam {be} 后端不可用：{e}")
                    if be == "winrt":
                        # 落到 dxgi 后 HDR 屏必然过曝，这里把补救办法直接说出来
                        self._log("⚠️ 将退回 DXGI(DDA) 后端：HDR 显示器下画面会发白过曝，"
                                  '请安装 winrt 依赖：pip install "dxcam[winrt]"')
            if cam is None:
                return False
        except Exception as e:
            self._log(f"⚠️ dxcam 抓屏不可用，回退 mss：{e}")
            return False
        self._dxcam = cam
        self.backend = f"dxcam-{chosen}"
        interval = 1.0 / max(1.0, self.fps)
        held = None                  # 最近一次真正变化的帧（自有内存，可重复输出）
        try:
            self._log(f"桌面抓屏后端=dxcam/{chosen}"
                      f"{'(WGC，HDR 自动映射为 SDR)' if chosen == 'winrt' else '(DDA)'}"
                      f" output={picked} region={region}")
            while not self._stop.is_set():
                t0 = time.time()
                # 不用 cam.start()：dxcam 的后台采集线程碰上 winrt(WGC) 后端会
                # 跨线程释放 COM 指针，实测在编码负载下直接把进程打挂
                # （0xC0000409）。改成在自己的采集线程里一次性 grab，
                # COM 调用全程单线程，两个后端都稳定。
                # new_frame_only=True：屏幕没变化时立即返回 None（dxgi 非阻塞、
                # winrt 最多等 2ms），避开每次轮询白拷一整帧的开销。
                frame = cam.grab(new_frame_only=True, copy=True)
                if frame is not None:
                    held = frame
                # WGC/DDA 都是事件驱动：屏幕不变就不产新帧，若「有变化才存帧」，
                # 来源帧率会跟着画面动静起伏（静止时跌到个位数）。
                # OBS 的稳定帧率靠的是按固定节奏重复上一帧，这里同样处理：
                # 有新帧就换 held，没有也按 interval 节奏重复输出，帧率恒定。
                if held is not None:
                    self._store(held)
                dt = time.time() - t0
                if dt < interval:
                    time.sleep(interval - dt)
            return True
        except Exception as e:
            self.last_error = f"dxcam 抓屏异常：{e}"
            self._log(f"⚠️ {self.last_error}，回退 mss")
            return False
        finally:
            # COM 对象必须在创建它的那个线程里释放：本方法跑在采集线程，
            # 相机也是在这里 create 的，就地 release 才合套间规则。
            # （之前由主线程的 stop()->_cleanup() 释放，实测触发
            # access violation，严重时直接把整个进程打挂。）
            self._dxcam = None
            self.backend = ""
            try:
                cam.release()          # release() 内部已含 stop()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # 抓屏后端二：mss（GDI BitBlt，兜底）
    # ------------------------------------------------------------------ #
    def _loop_mss(self):
        self.backend = "mss"
        try:
            import mss
        except Exception as e:
            self.last_error = f"mss 不可用：{e}"
            self._log(self.last_error)
            return
        interval = 1.0 / max(1.0, self.fps)
        with mss.mss() as sct:
            mons = sct.monitors
            idx = self.monitor if 0 <= self.monitor < len(mons) else (1 if len(mons) > 1 else 0)
            base = mons[idx]
            grab_region = dict(self.region) if self.region else base
            while not self._stop.is_set():
                t0 = time.time()
                try:
                    shot = sct.grab(grab_region)
                    arr = np.asarray(shot)               # BGRA
                    bgr = np.ascontiguousarray(arr[:, :, :3])
                    self._store(bgr)
                except Exception as e:
                    self.last_error = f"抓屏失败：{e}"
                    time.sleep(0.5)
                    continue
                dt = time.time() - t0
                if dt < interval:
                    time.sleep(interval - dt)

    def _loop(self):
        if self._loop_dxcam():
            return
        self._loop_mss()

    def _cleanup(self):
        """释放 dxcam 资源（stop 时由基类在主线程调用）；mss 无需清理。

        基类 stop() 是「先置停止位 -> 调本方法 -> 再 join」，所以进来时采集
        线程往往还活着。COM 对象不能跨线程释放，这种情况就交给采集线程
        自己在 _loop_dxcam 的 finally 里收尾；只有线程确实不在跑了才就地释放。
        """
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            return
        cam = self._dxcam
        self._dxcam = None
        if cam is None:
            return
        try:
            cam.release()          # release() 内部已含 stop()
        except Exception:
            pass

    def status(self):
        st = super().status()
        st["backend"] = self.backend or "-"
        return st


# ---------------------------------------------------------------------- #
# 安卓投屏（ADB）
# ---------------------------------------------------------------------- #
class AdbScreenSource(FrameSource):
    name = "adb"
    label = "Android"
    cn_label = "安卓投屏"

    def __init__(self, serial=None, adb_path=DEFAULT_ADB, method="auto",
                 max_long=1280, bit_rate=4_000_000, fps=15, verbose=True):
        """
        :param serial: 设备序列号；空则自动选择第一个已授权设备
        :param method: auto | h264 | screencap
        :param max_long: H.264 模式下屏幕长边上限（降低解码/带宽压力）
        :param fps: screencap 回退模式的目标帧率
        """
        super().__init__(verbose)
        self.serial = serial or None
        self.adb = adb_path or DEFAULT_ADB
        self.method = (method or "auto").lower()
        self.max_long = int(max_long)
        self.bit_rate = int(bit_rate)
        self.fps = float(fps)
        self._proc = None
        self._proc_lock = threading.Lock()

    def _adb_cmd(self, *args):
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd += list(args)
        return cmd

    def _has_device(self):
        try:
            out = subprocess.run([self.adb, "devices"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=10).stdout.decode(errors="ignore")
        except Exception as e:
            self.last_error = f"adb 执行失败：{e}（请确认已安装并加入 PATH）"
            return False
        devs = []
        for line in out.splitlines()[1:]:
            p = line.split()
            if len(p) >= 2 and p[1] == "device":
                devs.append(p[0])
        if not devs:
            self.last_error = "未检测到已授权的 ADB 设备（请连接并允许 USB 调试）"
            return False
        if not self.serial or self.serial not in devs:
            self.serial = devs[0]
        return True

    def _device_size(self):
        """查询设备分辨率，按长边上限缩放到偶数尺寸；失败返回 None（用设备默认）。"""
        try:
            out = subprocess.run(self._adb_cmd("shell", "wm", "size"), stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=8).stdout.decode(errors="ignore")
            m = re.findall(r"(\d+)x(\d+)", out)
            if not m:
                return None
            w, h = map(int, m[-1])
            long_side = max(w, h)
            if long_side > self.max_long:
                scale = self.max_long / float(long_side)
                w, h = int(w * scale), int(h * scale)
            w -= w % 2
            h -= h % 2
            if w < 2 or h < 2:
                return None
            return f"{w}x{h}"
        except Exception:
            return None

    def _wake_screen(self):
        """尽力唤醒设备屏幕：屏幕休眠/做梦(Dreaming)时录屏几乎不产生新帧。
        仅发送 WAKEUP(224)，不解锁、不导航，安全无副作用。"""
        try:
            subprocess.run(self._adb_cmd("shell", "input", "keyevent", "224"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6)
        except Exception:
            pass

    # ---- 主循环：auto 时先试 h264，失败回退 screencap ---- #
    def _loop(self):
        if not self._has_device():
            self._log(self.last_error)
            return
        self._wake_screen()
        self._log(f"设备 {self.serial}，采集方式={self.method}")
        method = self.method
        if method in ("auto", "h264"):
            ok = self._loop_h264()
            if ok or method == "h264" or self._stop.is_set():
                return
            self._log("H.264 不可用，回退 screencap 轮询")
        self._loop_screencap()

    # ---- 方式一：screenrecord 裸 H.264 流 + PyAV 解码（流畅） ---- #
    def _loop_h264(self):
        try:
            import av
        except Exception as e:
            self.last_error = f"PyAV(av) 不可用：{e}"
            return False
        size = self._device_size()
        got_first = False
        start_deadline = time.time() + 8.0
        while not self._stop.is_set():
            cmd = self._adb_cmd("exec-out", "screenrecord", "--output-format=h264",
                                "--bit-rate", str(self.bit_rate), "--time-limit", "170")
            if size:
                cmd += ["--size", size]
            cmd += ["-"]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)
            except Exception as e:
                self.last_error = f"启动 screenrecord 失败：{e}"
                return False
            with self._proc_lock:
                self._proc = proc
            codec = av.CodecContext.create("h264", "r")
            try:
                while not self._stop.is_set():
                    try:
                        chunk = proc.stdout.read(65536)
                    except Exception:
                        chunk = None
                    if not chunk:
                        break                      # 流结束（到达 time-limit）→ 重启
                    try:
                        packets = codec.parse(chunk)
                    except Exception:
                        continue
                    for pkt in packets:
                        try:
                            frames = codec.decode(pkt)
                        except Exception:
                            frames = []
                        for fr in frames:
                            try:
                                img = fr.to_ndarray(format="bgr24")
                            except Exception:
                                continue
                            self._store(np.ascontiguousarray(img))
                            got_first = True
                    if not got_first and time.time() > start_deadline:
                        break                      # 迟迟无首帧（静态屏/休眠）→ 中断转 screencap
            finally:
                self._terminate(proc)
                with self._proc_lock:
                    if self._proc is proc:
                        self._proc = None
            if not got_first:
                if time.time() > start_deadline:
                    self.last_error = "screenrecord 无 H.264 输出（设备可能不支持流式录制）"
                    return False
        return True

    # ---- 方式二：screencap -p 轮询（稳健、帧率低） ---- #
    def _loop_screencap(self):
        interval = 1.0 / max(1.0, self.fps)
        while not self._stop.is_set():
            t0 = time.time()
            try:
                r = subprocess.run(self._adb_cmd("exec-out", "screencap", "-p"),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
                data = r.stdout
                if data:
                    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                    if img is not None:
                        self._store(img)
                        self.last_error = ""
            except Exception as e:
                self.last_error = f"screencap 失败：{e}"
                time.sleep(0.5)
                continue
            dt = time.time() - t0
            if dt < interval:
                time.sleep(interval - dt)

    def _terminate(self, proc):
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _cleanup(self):
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            self._terminate(proc)


# ---------------------------------------------------------------------- #
# 来源管理器
# ---------------------------------------------------------------------- #
class SourceManager:
    """按配置创建并管理启用的来源。"""

    def __init__(self, cfg, verbose=True):
        """
        cfg 示例：
        {
          "sources": {"camera": True, "desktop": False, "adb": False},
          "camera_index": 0, "camera_width": 640, "camera_height": 480,
          "desktop_monitor": 1, "desktop_region": None,
          "adb_serial": "", "adb_path": "adb", "adb_method": "auto", "adb_max_long": 1280,
          "compose_fps": 15,
        }
        """
        self.verbose = verbose
        self.cfg = cfg or {}
        self.sources = {}
        s = self.cfg.get("sources", {}) or {}
        cfps = float(self.cfg.get("compose_fps", 15) or 15)
        if s.get("camera"):
            self.sources["camera"] = CameraSource(
                index=self.cfg.get("camera_index", 0),
                width=self.cfg.get("camera_width", 640),
                height=self.cfg.get("camera_height", 480),
                fps=self.cfg.get("camera_fps", 20),
                adjust=self.cfg.get("camera_adjust"),
                hw=self.cfg.get("camera_hw"),
                verbose=verbose)
        if s.get("desktop"):
            self.sources["desktop"] = DesktopSource(
                monitor=self.cfg.get("desktop_monitor", 1),
                region=self.cfg.get("desktop_region"),
                fps=cfps, verbose=verbose)
        if s.get("adb"):
            self.sources["adb"] = AdbScreenSource(
                serial=(self.cfg.get("adb_serial") or None),
                adb_path=(self.cfg.get("adb_path") or DEFAULT_ADB),
                method=self.cfg.get("adb_method", "auto"),
                max_long=self.cfg.get("adb_max_long", 1280),
                fps=cfps, verbose=verbose)

    def names(self):
        return list(self.sources.keys())

    def start_all(self):
        for src in self.sources.values():
            src.start()

    def stop_all(self):
        for src in self.sources.values():
            try:
                src.stop()
            except Exception:
                pass

    def status(self):
        return [s.status() for s in self.sources.values()]


# ---------------------------------------------------------------------- #
# Web 辅助：列设备 / 列显示器
# ---------------------------------------------------------------------- #
def list_adb_devices(adb_path=DEFAULT_ADB):
    try:
        out = subprocess.run([adb_path, "devices"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=10).stdout.decode(errors="ignore")
    except Exception as e:
        return {"devices": [], "error": str(e)}
    devices = []
    for line in out.splitlines()[1:]:
        p = line.split()
        if len(p) >= 2:
            devices.append({"serial": p[0], "state": p[1]})
    return {"devices": [d for d in devices if d["state"] == "device"],
            "all": devices}


def list_monitors():
    try:
        import mss
        with mss.mss() as sct:
            return {"monitors": sct.monitors}
    except Exception as e:
        return {"monitors": [], "error": str(e)}
