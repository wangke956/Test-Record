# -*- coding: utf-8 -*-
"""
测试录像模式（行车记录仪式循环录制 · 多画面合成）

在原有“循环缓冲 + 标记保存 + 手动录制”的基础上，采集层升级为多来源合成：
- 摄像头 / 桌面 / 安卓投屏（见 sources.py），各源独立线程更新最新帧；
- 合成器（见 compositor.py）按布局把启用的来源叠加到一张画布（打底/左右/上下/画中画/自定义拖动）；
- 录制循环以 compose_fps 节奏合成一帧，写入滚动缓冲 / 前置录像 / 手动录制；
  录像文件由独立写入线程（见 video_writer.AsyncFrameRecorder）按「时间栅格」写恒定帧率：
  采集掉帧时用上一帧补位、来帧过密时丢弃，保证「视频时长 == 真实墙钟时长」，播放不会加速。

「前置录像」：点击后从『当前时刻前 N 秒』（取自滚动缓冲）开始，持续录制到再次点击停止，
              整段（前置缓冲 + 实时画面）保存为一个 H.264 mp4；N 秒可自定义。
「开始/停止录制」：手动录制开关（无前置缓冲），停止时把整段保存为一个 H.264 mp4。
视频统一写入 camera_records 目录，可在 Web「录制视频」页播放/下载/删除。

说明：本模式与摄像头运动/人物检测（打卡附属功能）相互独立，
      但同一物理摄像头无法被两者同时占用，请勿对同一序号同时开启。

依赖：opencv-python、numpy、imageio + imageio-ffmpeg（H.264 编码）；
      桌面需 mss；安卓流畅投屏需 av(PyAV) + 系统 adb；
      麦克风录音复用 imageio-ffmpeg 自带的 ffmpeg（DirectShow 后端，无需额外依赖）。
"""
import os
import time
import threading
from collections import deque
from datetime import datetime

import cv2

try:
    from app_config import BASE_DIR
except Exception:  # 独立运行兜底
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

from sources import SourceManager
from compositor import (Compositor, new_layout, sanitize_layout, effective_rects,
                        compute_native_layout, order_names)
from audio_source import MicrophoneSource, write_wav, mux_audio_into_video, get_ffmpeg_exe
from video_writer import AsyncFrameRecorder

# 滚动缓冲占用内存上限（MB）：大画布下单帧 JPEG 可达数百 KB，只按帧数封顶会吃掉数 GB 内存。
# 缓冲帧质量提到 95 后单帧更大，相应提高上限以保住完整的前置录像时长（60s@60fps 约 1.4GB）。
BUFFER_MAX_MB = 2048


class DashcamRecorder:
    """行车记录仪式循环录制器（测试录像模式，多画面合成）。"""

    def __init__(self,
                 camera_index=0,
                 save_dir="camera_records",
                 fps=20.0,
                 frame_width=640,
                 frame_height=480,
                 buffer_seconds=60,
                 pre_seconds=30,
                 jpeg_quality=95,
                 video_crf=20,
                 video_preset="superfast",
                 compose_fps=15.0,
                 sources_cfg=None,
                 layout=None,
                 audio_cfg=None,
                 verbose=True):
        """
        :param camera_index: 摄像头设备序号（未显式配置来源时，默认仅用该摄像头）
        :param save_dir: 视频保存目录（相对脚本目录）
        :param fps: 摄像头期望采集帧率
        :param frame_width/frame_height: 摄像头采集分辨率
        :param buffer_seconds: 滚动缓冲保留的最长时长（前置录像可回溯的最大时长）
        :param pre_seconds: 前置录像默认回溯时长（秒）
        :param jpeg_quality: 滚动缓冲帧的 JPEG 压缩质量
        :param video_crf: 录制 H.264 的 x264 CRF 恒定质量（0..51，越小画质越好体积越大；20=近无损）
        :param video_preset: 录制 H.264 的 x264 编码预设（ultrafast…medium；superfast=均衡，4MP 也不丢帧）
        :param compose_fps: 合成/录制输出帧率
        :param sources_cfg: 来源配置（见 SourceManager）；None 时默认仅摄像头
        :param layout: 合成布局（见 compositor.new_layout）；None 时用默认
        :param audio_cfg: 音频配置 {"enabled":bool,"device":str,"sample_rate":int,"channels":int}；None/未启用则不录音
        :param verbose: 是否打印日志
        """
        self.camera_index = int(camera_index)
        self.fps = float(fps) if fps and fps > 0 else 20.0
        self.frame_width = frame_width
        self.frame_height = frame_height
        self.buffer_seconds = float(buffer_seconds)
        self.pre_seconds = float(pre_seconds)
        self.jpeg_quality = int(jpeg_quality)
        self.video_crf = int(video_crf)
        self.video_preset = str(video_preset or "superfast")
        self.compose_fps = float(compose_fps) if compose_fps and compose_fps > 0 else 15.0
        self.verbose = verbose

        # 来源配置：默认仅摄像头（向后兼容单摄像头行为）
        if sources_cfg is None:
            sources_cfg = {
                "sources": {"camera": True},
                "camera_index": self.camera_index,
                "camera_width": self.frame_width,
                "camera_height": self.frame_height,
                "camera_fps": self.fps,
                "compose_fps": self.compose_fps,
            }
        sources_cfg.setdefault("compose_fps", self.compose_fps)
        self.sources_cfg = sources_cfg

        # 布局：默认按启用来源数量选择 solo / hsplit
        if layout is None:
            enabled = [k for k, v in (sources_cfg.get("sources", {}) or {}).items() if v]
            mode = "solo" if len(enabled) <= 1 else "hsplit"
            base = enabled[0] if enabled else "camera"
            layout = new_layout(mode=mode, base=base, order=["camera", "desktop", "adb"])
        self.layout = sanitize_layout(layout)
        self._native_sizes = {}          # {name:(w,h)} 各路来源实测原始分辨率
        self.canvas_w = int(self.layout["canvas"]["w"])
        self.canvas_h = int(self.layout["canvas"]["h"])

        self.save_dir = save_dir if os.path.isabs(save_dir) else os.path.join(BASE_DIR, save_dir)

        self._stop_event = threading.Event()
        self._thread = None
        self._running = False
        self.last_error = ""

        # 来源与合成器（start 时创建）
        self._src_mgr = None
        self._compositor = None
        self._layout_lock = threading.Lock()

        # 预览帧（合成后的一帧）
        self._frame_lock = threading.Lock()
        self._latest_frame = None

        # 滚动缓冲：存 (时间戳, JPEG字节)，按时间戳截取，省内存且计时准确。
        # 双上限：帧数上限（compose_fps × 时长）+ 字节上限（BUFFER_MAX_MB），
        # 超出任一上限就从最旧的帧开始淘汰（见 _buffer_append）
        self._buf_lock = threading.Lock()
        self._buffer = deque()
        self._buffer_frames_cap = max(2, int(self.compose_fps * (self.buffer_seconds + 10)) + 30)
        self._buffer_bytes = 0
        self._buffer_bytes_cap = int(BUFFER_MAX_MB * 1024 * 1024)

        # 实测帧率样本（最近若干帧的时间戳）
        self._fps_lock = threading.Lock()
        self._fps_samples = deque(maxlen=40)

        # 控制状态（前置录像 / 手动录制共用一个录制会话）；采集循环只持有一个
        # AsyncFrameRecorder 并往它队列里塞帧，文件写入全在写入线程内完成
        self._state_lock = threading.Lock()

        self._manual_recording = False
        self._manual_start_requested = False
        self._manual_stop_requested = False
        self._manual_rec = None         # AsyncFrameRecorder 实例（录制中）
        self._manual_file = None
        self._manual_mode = None        # "preroll"（前置录像）| "plain"（手动录制）
        self._manual_preroll = []       # 开录时快照的前置帧 [(ts, jpg), ...]

        # 音频（麦克风）：可选启用；启用后录制视频含声轨
        self.audio_cfg = dict(audio_cfg or {})
        self._audio = None              # MicrophoneSource 实例（start 时创建）
        self._ffmpeg_exe = get_ffmpeg_exe()

        # 已保存文件
        self._files_lock = threading.Lock()
        self.saved_files = []
        self.last_record = None         # 最近一次录制的写入统计（见 AsyncFrameRecorder.stats）

    # ------------------------------------------------------------------ #
    def _log(self, msg):
        if self.verbose:
            print(f"【测试录像】{msg}")

    def _safe_name(self):
        # 用启用的来源组合作为文件名标识
        try:
            names = [k for k, v in (self.sources_cfg.get("sources", {}) or {}).items() if v]
        except Exception:
            names = []
        tag = "+".join(names) if names else f"cam{self.camera_index}"
        return tag.replace("/", "_")

    @property
    def is_running(self):
        return self._running

    def get_jpeg(self, quality=70):
        """返回最新合成帧的 JPEG 字节（供网页实时预览），无帧返回 None。"""
        with self._frame_lock:
            frame = None if self._latest_frame is None else self._latest_frame.copy()
        if frame is None:
            return None
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        return buf.tobytes() if ok else None

    def _store_frame(self, frame):
        with self._frame_lock:
            self._latest_frame = frame

    def _buffer_append(self, ts, jpg):
        """写入滚动缓冲，并按「帧数 + 字节」双上限淘汰最旧帧。"""
        size = len(jpg)
        with self._buf_lock:
            self._buffer.append((ts, jpg))
            self._buffer_bytes += size
            while self._buffer and (len(self._buffer) > self._buffer_frames_cap
                                    or self._buffer_bytes > self._buffer_bytes_cap):
                _t, old = self._buffer.popleft()
                self._buffer_bytes -= len(old)

    def _measured_fps(self):
        with self._fps_lock:
            s = list(self._fps_samples)
        if len(s) >= 2:
            span = s[-1] - s[0]
            if span > 0:
                return (len(s) - 1) / span
        return self.compose_fps

    def _record_fps(self):
        """录像文件的声明帧率（= 时间栅格密度）：取配置 compose_fps，上限 30。

        注意不要拿「实测合成帧率」当声明帧率：
        - 播放速度已由时间栅格保证（时长 == 真实时长），与声明帧率无关；
        - 实测值是一瞬间的快照且抖动很大（编码/抓屏负载一来就掉），取得偏低会把
          真实帧白白丢掉（栅格只能容下声明帧率那么多帧），画面反而不顺；
        - 上限 30：30fps 已足够测试录像，再高体积翻倍收益有限（编码本身在 4MP 画布下 superfast 实测约 92fps，仍有余量）。
        """
        return max(5.0, min(30.0, float(self.compose_fps)))

    # ------------------------------------------------------------------ #
    # 布局（运行时可更新）
    # ------------------------------------------------------------------ #
    def set_layout(self, layout):
        with self._layout_lock:
            self.layout = sanitize_layout(layout)
            self._apply_native_preserve(wait_seconds=0.0)
            self.canvas_w = int(self.layout["canvas"]["w"])
            self.canvas_h = int(self.layout["canvas"]["h"])
            if self._compositor is not None:
                self._compositor.set_layout(self.layout)
        return self.layout

    def get_layout(self):
        with self._layout_lock:
            if self._compositor is not None:
                return self._compositor.get_layout()
            return sanitize_layout(self.layout)

    def set_camera_adjust(self, params):
        """运行中实时更新摄像头软件画面调整（亮度/旋转/裁切等）。:return: 是否生效"""
        with self._layout_lock:
            mgr = self._src_mgr
        if mgr is None:
            return False
        src = mgr.sources.get("camera")
        if src is None or not hasattr(src, "set_adjust"):
            return False
        try:
            src.set_adjust(params)
        except Exception as e:
            self.last_error = f"应用画面调整失败：{e}"
            return False
        return True

    def set_camera_hw(self, hw):
        """运行中实时更新摄像头硬件曝光（自动/手动 + 曝光值）。:return: 是否生效"""
        with self._layout_lock:
            mgr = self._src_mgr
        if mgr is None:
            return False
        src = mgr.sources.get("camera")
        if src is None or not hasattr(src, "set_hw"):
            return False
        try:
            src.set_hw(hw)
        except Exception as e:
            self.last_error = f"应用摄像头曝光失败：{e}"
            return False
        return True

    def get_camera_raw_bgr(self):
        """返回摄像头最近一帧原始（未裁切/未调整）BGR 帧，供可视化裁切预览；无则 None。"""
        with self._layout_lock:
            mgr = self._src_mgr
        if mgr is None:
            return None
        src = mgr.sources.get("camera")
        if src is None or not hasattr(src, "get_raw_bgr"):
            return None
        try:
            return src.get_raw_bgr()
        except Exception:
            return None

    def get_camera_bgr(self):
        """返回摄像头最近一帧（已应用旋转/翻转/裁切等软件调整）BGR 帧，供拍照；无则 None。"""
        with self._layout_lock:
            mgr = self._src_mgr
        if mgr is None:
            return None
        src = mgr.sources.get("camera")
        if src is None:
            return None
        try:
            return src.get_bgr()
        except Exception:
            return None

    def get_audio_level(self):
        """返回麦克风实时电平 (rms, peak)，均为 0..1；未启用/未运行返回 (0.0, 0.0)。"""
        if self._audio is None:
            return 0.0, 0.0
        try:
            return self._audio.get_level()
        except Exception:
            return 0.0, 0.0

    def get_audio_status(self):
        """返回音频采集状态 dict；未启用返回 None。"""
        if self._audio is None:
            return None
        try:
            return self._audio.status()
        except Exception:
            return None

    def _collect_native_sizes(self, timeout=4.0):
        """等待各路启用来源出首帧（最多 timeout 秒），返回 {name:(w,h)}；可能不全。"""
        names = list(self._src_mgr.sources.keys()) if self._src_mgr is not None else []
        sizes = {}
        deadline = time.time() + timeout
        while time.time() < deadline and not self._stop_event.is_set():
            for n in names:
                if n in sizes:
                    continue
                src = self._src_mgr.sources.get(n)
                # 注意：get_frame() 返回 (ts, bgr) 元组，取帧数组必须用 get_bgr()
                f = src.get_bgr() if src is not None else None
                if f is not None:
                    fh, fw = f.shape[:2]
                    if fw > 0 and fh > 0:
                        sizes[n] = (int(fw), int(fh))
            if len(sizes) >= len(names):
                break
            time.sleep(0.1)
        return sizes

    def _apply_native_preserve(self, wait_seconds=0.0):
        """预设模式且开启「原始流保真」时：按各路原始分辨率自动定画布并生成 native_rects。

        调用方需持有 self._layout_lock。:return: 是否生效
        """
        lay = self.layout
        if not lay.get("native") or lay.get("mode") == "custom":
            return False
        names = list(self._src_mgr.sources.keys()) if self._src_mgr is not None else []
        if not names:
            return False
        sizes = dict(self._native_sizes or {})
        if wait_seconds > 0:
            sizes.update(self._collect_native_sizes(wait_seconds))
        sizes = {n: sizes[n] for n in names if n in sizes}
        self._native_sizes = sizes
        ordered = order_names(lay.get("order") or [], names)
        canvas, rects = compute_native_layout(lay["mode"], ordered, lay["base"], sizes)
        if canvas is None:
            return False
        lay = dict(lay)
        lay["canvas"] = canvas
        lay["native_rects"] = rects
        self.layout = sanitize_layout(lay)
        self.canvas_w = int(self.layout["canvas"]["w"])
        self.canvas_h = int(self.layout["canvas"]["h"])
        self._log(f"原始流保真：画布自动定为 {self.canvas_w}x{self.canvas_h}，"
                  f"各路按 1:1 原始像素贴入（{sizes}）")
        return True

    def sources_status(self):
        if self._src_mgr is not None:
            return self._src_mgr.status()
        return []

    def _effective_rects(self):
        with self._layout_lock:
            if self._compositor is not None:
                return self._compositor.effective_rects()
            enabled = [k for k, v in (self.sources_cfg.get("sources", {}) or {}).items() if v]
            return effective_rects(self.layout, enabled)

    def status(self):
        with self._state_lock:
            manual = self._manual_recording
            rec = self._manual_rec
            manual_frames = rec.frames if rec is not None else 0
            manual_mode = self._manual_mode
            pre_s = self.pre_seconds
        with self._files_lock:
            saved = len(self.saved_files)
        with self._buf_lock:
            buffered = len(self._buffer)
            buf_span = (self._buffer[-1][0] - self._buffer[0][0]) if buffered >= 2 else 0.0
        audio_rms, audio_peak = self.get_audio_level()
        return {
            "index": self.camera_index,
            "running": self._running,
            "manual_recording": manual,
            "manual_frames": manual_frames,
            "manual_mode": manual_mode,
            "buffer_frames": buffered,
            "buffer_seconds": round(buf_span, 1),
            "buffer_capacity_seconds": self.buffer_seconds,
            "measured_fps": round(self._measured_fps(), 1),
            "saved_count": saved,
            "pre_seconds": pre_s,
            "fps": self.fps,
            "compose_fps": self.compose_fps,
            "canvas": {"w": self.canvas_w, "h": self.canvas_h},
            "layout": self.get_layout(),
            "effective_rects": self._effective_rects(),
            "sources": self.sources_status(),
            "enabled_sources": [k for k, v in (self.sources_cfg.get("sources", {}) or {}).items() if v],
            "has_frame": self._latest_frame is not None,
            "audio_enabled": self._audio is not None,
            "audio_rms": round(float(audio_rms), 4),
            "audio_peak": round(float(audio_peak), 4),
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def start(self):
        if self._running:
            self._log("已在运行中，忽略重复启动")
            return
        os.makedirs(self.save_dir, exist_ok=True)
        with self._layout_lock:
            self._src_mgr = SourceManager(self.sources_cfg, verbose=self.verbose)
            if not self._src_mgr.sources:
                self.last_error = "未启用任何画面来源（摄像头/桌面/安卓投屏至少选一个）"
                self._log("❌ " + self.last_error)
                self._src_mgr = None
                return
            self._compositor = Compositor(self._src_mgr.sources, self.layout)
            self.canvas_w = int(self._compositor.layout["canvas"]["w"])
            self.canvas_h = int(self._compositor.layout["canvas"]["h"])
        self._src_mgr.start_all()
        # 音频（麦克风）：启用且指定了设备名时启动；失败不影响视频录制
        if self.audio_cfg.get("enabled") and (self.audio_cfg.get("device") or "").strip():
            try:
                self._audio = MicrophoneSource(
                    device_name=self.audio_cfg.get("device") or "",
                    sample_rate=int(self.audio_cfg.get("sample_rate", 48000)),
                    channels=int(self.audio_cfg.get("channels", 1)),
                    buffer_seconds=max(self.buffer_seconds + 10.0, 90.0),
                    ffmpeg_exe=self._ffmpeg_exe,
                    verbose=self.verbose,
                )
                self._audio.start()
            except Exception as e:
                self._log(f"⚠️ 麦克风启动失败（不影响视频录制）：{e}")
                self._audio = None
        self._stop_event.clear()
        self._running = True
        self._thread = threading.Thread(target=self._run, name="DashcamRecorder", daemon=True)
        self._thread.start()
        audio_tag = "，麦克风=开" if self._audio is not None else ""
        self._log(f"✅ 已启动，来源={self._src_mgr.names()}，布局={self.layout['mode']}，"
                  f"画布={self.canvas_w}x{self.canvas_h}，循环缓冲 {self.buffer_seconds:.0f}s{audio_tag}")

    def stop(self, wait=True):
        if not self._running and self._src_mgr is None:
            return self.saved_files
        self._log("正在停止...")
        self._stop_event.set()
        if wait and self._thread is not None:
            self._thread.join(timeout=15)
        self._running = False
        if self._src_mgr is not None:
            self._src_mgr.stop_all()
        if self._audio is not None:
            try:
                self._audio.stop()
            except Exception:
                pass
            self._audio = None
        self._log(f"⏹ 已停止，本次共保存 {len(self.saved_files)} 个视频")
        return self.saved_files

    # ------------------------------------------------------------------ #
    # 控制接口（由 Web 线程调用，仅设置标志，实际写文件在采集循环线程完成）
    # ------------------------------------------------------------------ #
    def start_manual(self, preroll_seconds=None):
        """开始录制（前置录像 / 手动录制共用一个会话）。

        :param preroll_seconds: 前置回溯时长（秒）。>0 时先把滚动缓冲中最近这么多秒
                                作为「前置画面」写入，再继续实时录制（前置录像）；
                                None/0 为普通手动录制（无前置）。
        """
        now = time.time()
        pre = 0.0 if preroll_seconds is None else max(0.0, min(float(preroll_seconds), self.buffer_seconds))
        preroll = []
        if pre > 0:
            cutoff = now - pre
            with self._buf_lock:
                preroll = [(ts, j) for (ts, j) in self._buffer if ts >= cutoff]
        with self._state_lock:
            if not self._running:
                return False, "测试录像模式未启动"
            if self._manual_recording or self._manual_start_requested:
                return False, "已在录制中"
            self._manual_preroll = preroll
            self._manual_mode = "preroll" if preroll else "plain"
            self._manual_start_requested = True
        if preroll:
            pre_span = (preroll[-1][0] - preroll[0][0]) if len(preroll) >= 2 else 0.0
            note = "" if pre_span >= pre - 0.5 else f"（循环缓冲尚不足，前置实际约 {pre_span:.0f}s）"
            self._log(f"⏮ 前置录像：已取前置 {len(preroll)} 帧（≈{pre_span:.1f}s，请求 {pre:.0f}s），持续录制中…")
            return True, f"已开始前置录像（前置 {pre_span:.0f}s + 持续录制，点停止结束）{note}"
        return True, "已开始手动录制"

    def stop_manual(self):
        with self._state_lock:
            if not self._manual_recording and not self._manual_start_requested:
                return False, "当前未在录制"
            self._manual_stop_requested = True
        return True, "停止录制并保存中..."

    # ------------------------------------------------------------------ #
    # 采集循环（合成 -> 缓冲/录制）
    # ------------------------------------------------------------------ #
    def _wait_first_frame(self, timeout=4.0):
        """等待任意来源出帧，最多 timeout 秒（不阻塞过久）。"""
        deadline = time.time() + timeout
        while time.time() < deadline and not self._stop_event.is_set():
            if self._compositor is not None:
                for src in self._compositor.sources.values():
                    if src.get_frame() is not None:
                        return True
            time.sleep(0.15)
        return False

    def _run(self):
        interval = 1.0 / max(1.0, self.compose_fps)
        try:
            if self._compositor is None:
                self.last_error = "合成器未初始化"
                self._running = False
                return
            self._wait_first_frame(timeout=4.0)
            # 原始流保真：等各路原始分辨率到齐后自动定画布，并同步给合成器
            with self._layout_lock:
                if self._apply_native_preserve(wait_seconds=4.0):
                    if self._compositor is not None:
                        self._compositor.set_layout(self.layout)

            while not self._stop_event.is_set():
                t0 = time.time()
                with self._layout_lock:
                    compositor = self._compositor
                frame = compositor.compose() if compositor is not None else None
                if frame is None:
                    time.sleep(interval)
                    continue
                now = time.time()
                self._store_frame(frame)
                with self._fps_lock:
                    self._fps_samples.append(now)

                # 编码一次 JPEG 仅供滚动缓冲（前置录像回溯用；原始帧留存 30~60s 需十几 GB 内存，不可行）
                okj, jpgbuf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality])
                jpg = jpgbuf.tobytes() if okj else None
                if jpg is not None:
                    self._buffer_append(now, jpg)

                # 录制：把 (时间戳, 原始 BGR 帧) 交给独立写入线程（非阻塞），实时帧零 JPEG 损失直编（仿 OBS）；
                # H.264 编码不在本循环内做，避免拖慢采集造成丢帧。
                # fallback=jpg：前置录像回溯段编码积压时，原始帧（4MP 约 12MB）可能撑满写入队列
                # 字节上限而被丢弃，导致成片长时间冻结；传入上面已为滚动缓冲编码好的同帧 JPEG 作兜底，
                # 写入线程放不下原始帧时改入队 JPEG（体积小一个数量级），不丢帧、不增加采集端编码开销。
                finishing = None
                with self._state_lock:
                    if self._manual_start_requested and not self._manual_recording:
                        self._open_manual_locked()
                    if self._manual_recording and self._manual_rec is not None:
                        self._manual_rec.put(now, frame, fallback=jpg)
                    if self._manual_stop_requested and self._manual_recording:
                        finishing = self._detach_manual_locked()
                if finishing is not None:
                    # 收尾（等写入线程落盘 + 音频合流）可能耗时数秒，放到锁外做，
                    # 免得长时间持锁阻塞状态轮询
                    self._finish_manual(finishing)

                dt = time.time() - t0
                if dt < interval:
                    time.sleep(interval - dt)

        except Exception as e:
            self.last_error = str(e)
            self._log(f"❌ 采集线程异常：{e}")
        finally:
            try:
                with self._state_lock:
                    finishing = self._detach_manual_locked() if self._manual_recording else None
                if finishing is not None:
                    self._finish_manual(finishing)
            except Exception:
                pass
            self._running = False
            self._log("采集线程已退出")

    # ------------------------------------------------------------------ #
    # 录制（前置录像 / 手动录制）
    # 开录/摘状态需在采集循环线程内持 _state_lock；等写入线程落盘与音频合流在锁外做
    # ------------------------------------------------------------------ #
    def _open_manual_locked(self):
        mode = self._manual_mode or "plain"
        preroll = self._manual_preroll or []
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = "testcam_preroll" if mode == "preroll" else "testcam_manual"
        filename = os.path.join(self.save_dir, f"{prefix}_{self._safe_name()}_{ts}.mp4")
        fps = self._record_fps()
        # 前置帧直接交给写入线程（带原始时间戳），由它先于实时帧写入；
        # 不再在采集循环里分块排空——那会把采集堵死，造成实时段大幅加速
        rec = AsyncFrameRecorder(filename, fps=fps, preroll=preroll, log=self._log,
                                 crf=self.video_crf, preset=self.video_preset)
        rec.start()
        # 录制期间解除音频环形缓冲上限：否则长录制只能取到最后 ~90s 音频，
        # mux 时视频会被截断到音频长度（表现为“录多久都只剩一分半”）
        if self._audio is not None:
            try:
                self._audio.begin_tap()
            except Exception:
                pass
        self._manual_start_requested = False
        self._manual_preroll = []
        self._manual_rec = rec
        self._manual_file = filename
        self._manual_recording = True
        label = "前置录像" if mode == "preroll" else "手动录制"
        pre_tag = f"（前置 {len(preroll)} 帧）" if preroll else ""
        self._log(f"⏺ {label}开始{pre_tag}：{filename} @ {fps:.1f}fps（按时间栅格对齐真实时长）")

    def _detach_manual_locked(self):
        """摘除当前录制会话状态，返回收尾任务 (rec, filename, mode)；无会话返回 None。"""
        if not self._manual_recording:
            return None
        job = (self._manual_rec, self._manual_file, self._manual_mode)
        self._manual_rec = None
        self._manual_file = None
        self._manual_mode = None
        self._manual_recording = False
        self._manual_stop_requested = False
        self._manual_start_requested = False
        self._manual_preroll = []
        return job

    def _finish_manual(self, job):
        """等写入线程把队列内剩余帧写完落盘，再按视频真实时间窗合流音频（锁外调用）。"""
        rec, filename, mode = job
        try:
            st = rec.finish() if rec is not None else None
            self.last_record = st
            if not st or st.get("frames", 0) <= 0 or not os.path.exists(filename or ""):
                self._log(f"❌ 录制保存失败：{(st or {}).get('error') or '未写入任何帧'}")
                return
            if st.get("error"):
                # 写入中途出错（如 ffmpeg 管道断开）：已写部分仍是可播放的 mp4，保留不丢
                self._log(f"⚠️ 录制未完整结束，已保留 {st['frames']} 帧：{st['error']}")
            # 音频时间窗取视频的真实起止时间戳（而不是「现在」），否则声轨会与画面错位
            final_path = self._mux_audio_if_enabled(filename, st.get("start_ts"), st.get("end_ts"))
            if final_path:
                with self._files_lock:
                    self.saved_files.append(final_path)
                audio_tag = "（含声轨）" if final_path != filename else ""
                label = "前置录像" if mode == "preroll" else "手动录制"
                self._log(f"💾 {label}已保存{audio_tag}"
                          f"（{st['frames']} 帧 / {st['duration']:.1f}s）：{final_path}")
        finally:
            # 音频 tap 必须在 mux 取完音频之后才恢复环形上限（提前恢复会淘汰长录制前段）
            if self._audio is not None:
                try:
                    self._audio.end_tap()
                except Exception:
                    pass

    # ------------------------------------------------------------------ #
    # 音频 mux：把麦克风环形缓冲中对应时间窗的 PCM 写成 wav，再与视频合流
    # ------------------------------------------------------------------ #
    def _mux_audio_if_enabled(self, video_path, t_from, t_to):
        """启用麦克风且采集正常时，为视频文件附加声轨。

        :return: 最终视频路径（成功时为新文件，否则为原文件；失败也返回原文件以保证不丢视频）
        """
        if not video_path or self._audio is None:
            return video_path
        if not t_from or not t_to or t_to <= t_from:
            return video_path
        try:
            pcm = self._audio.get_range(t_from, t_to)
        except Exception as e:
            self._log(f"⚠️ 提取音频失败（保留无声视频）：{e}")
            return video_path
        if pcm is None or pcm.size == 0:
            self._log("⚠️ 时间窗内无音频数据，保留无声视频")
            return video_path
        sr = int(self.audio_cfg.get("sample_rate", 48000))
        ch = int(self.audio_cfg.get("channels", 1))
        base, _ext = os.path.splitext(video_path)
        wav_path = base + ".audio.wav"
        out_path = base + ".muxed.mp4"
        if not write_wav(wav_path, pcm, sr, ch):
            self._log("⚠️ WAV 写入失败，保留无声视频")
            return video_path
        ok, msg = mux_audio_into_video(video_path, wav_path, out_path,
                                       ffmpeg_exe=self._ffmpeg_exe,
                                       duration=t_to - t_from)
        # 清理中间文件
        try:
            os.remove(wav_path)
        except Exception:
            pass
        if not ok:
            self._log(f"⚠️ 音频 mux 失败（保留无声视频）：{msg}")
            try:
                if os.path.exists(out_path):
                    os.remove(out_path)
            except Exception:
                pass
            return video_path
        # mux 成功：删除无声原文件，重命名为原名（保持命名约定）
        try:
            os.remove(video_path)
            os.replace(out_path, video_path)
            return video_path
        except Exception as e:
            self._log(f"⚠️ 重命名 mux 文件失败：{e}，使用新文件：{out_path}")
            return out_path


# ---------------------------------------------------------------------- #
if __name__ == "__main__":
    # 独立自测：python dashcam.py  ->  运行约 25 秒，中途前置录像一段、手动录制一段
    print("测试录像模式自测启动（约 25 秒，仅摄像头）...")
    rec = DashcamRecorder(buffer_seconds=10, pre_seconds=3, verbose=True)
    rec.start()
    try:
        time.sleep(5)
        print("开始前置录像（前置 3s）：", rec.start_manual(preroll_seconds=3))
        time.sleep(5)
        print("停止前置录像：", rec.stop_manual())
        time.sleep(2)
        print("开始手动录制：", rec.start_manual())
        time.sleep(5)
        print("停止手动录制：", rec.stop_manual())
        time.sleep(3)
    except KeyboardInterrupt:
        pass
    finally:
        rec.stop()
        time.sleep(3)  # 等待后台写完
        print("保存文件：", rec.saved_files)
