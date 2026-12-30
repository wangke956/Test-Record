# -*- coding: utf-8 -*-
"""
麦克风音频来源（测试录像模式的音频采集层）

设计目标：
- 零新增 Python 依赖：直接调用 imageio-ffmpeg 自带的 ffmpeg 可执行文件，
  用 DirectShow 后端 (Windows) 打开麦克风，读取 s16le 原始 PCM 到内存。
- 后台线程持续读取，环形缓冲按「采样计数推算的起始时间戳」存 (ts, np.ndarray int16)，
  与视频滚动缓冲的时序一致，便于导出时按同一时间窗口做样本级精确截取。
- 录制期间可 begin_tap() 解除缓冲容量上限，整段录音完整保留（不被环形淘汰截断）。
- 实时电平（RMS + Peak，0..1）由采集线程计算，UI 侧只需 get_level() 轮询。
- 设备不可用/未连接/被占用时优雅降级：last_error 提示，不影响视频录制。

依赖：imageio-ffmpeg（项目已有），numpy。
"""
import os
import re
import time
import subprocess
import threading
from collections import deque

import numpy as np


# ---------------------------------------------------------------------- #
# ffmpeg 可执行文件：优先 imageio-ffmpeg，其次 PATH
# ---------------------------------------------------------------------- #
def get_ffmpeg_exe():
    """返回可用的 ffmpeg 可执行文件路径；找不到返回 None。"""
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    for name in ("ffmpeg", "ffmpeg.exe"):
        try:
            r = subprocess.run([name, "-version"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=4)
            if r.returncode == 0:
                return name
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------- #
# 设备枚举
# ---------------------------------------------------------------------- #
def list_audio_input_devices(ffmpeg_exe=None, timeout=8.0):
    """枚举系统音频输入设备（Windows 走 dshow；其他平台走各自默认后端）。

    :return: {"devices": [{"name": str, "alt_name": str}], "error": str|None}
    """
    exe = ffmpeg_exe or get_ffmpeg_exe()
    if not exe:
        return {"devices": [], "error": "未找到 ffmpeg 可执行文件（imageio-ffmpeg 未安装？）"}
    # Windows: dshow；macOS: avfoundation；Linux: alsa/pulse（这里以 Windows 为主）
    if os.name == "nt":
        cmd = [exe, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"]
        backend = "dshow"
    else:
        # 非 Windows 平台兜底：尝试用 -sources 参数（不同后端支持度不同）
        cmd = [exe, "-hide_banner", "-sources", "-f", "alsa", "-i", "default"]
        backend = "alsa"
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except Exception as e:
        return {"devices": [], "error": f"ffmpeg 执行失败：{e}"}
    # 设备列表输出到 stderr；ffmpeg 7+ 输出 UTF-8，优先 utf-8 解码，失败兜底系统代码页
    raw = r.stderr or b""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            import locale
            text = raw.decode(locale.getpreferredencoding(False) or "gbk", errors="ignore")
        except Exception:
            text = raw.decode("utf-8", errors="ignore")
    devices = []
    if backend == "dshow":
        in_audio = False      # 旧格式（ffmpeg<7）「DirectShow audio devices」分段标记
        pending_name = None
        for line in text.splitlines():
            # 旧格式分段标题
            if "DirectShow audio devices" in line:
                in_audio = True
                continue
            if "DirectShow video devices" in line:
                in_audio = False
                continue
            # 新格式（ffmpeg 7+）：设备行尾带 (audio)/(video) 标记，无分段标题
            m = re.search(r'\]\s+"([^"]+)"\s*\(audio\)\s*$', line)
            if m:
                pending_name = m.group(1)
                continue
            if re.search(r'\]\s+"([^"]+)"\s*\(video\)\s*$', line):
                pending_name = None
                continue
            # 旧格式：audio 段内设备行（无 (audio) 后缀）
            m = re.search(r'\]\s+"([^"]+)"\s*$', line)
            if m and in_audio and "Alternative name" not in line:
                pending_name = m.group(1)
                continue
            # Alternative name 行（新旧格式通用）
            m = re.search(r'Alternative name\s+"([^"]+)"', line)
            if m and pending_name:
                devices.append({"name": pending_name, "alt_name": m.group(1)})
                pending_name = None
                continue
        if pending_name:
            devices.append({"name": pending_name, "alt_name": ""})
    return {"devices": devices, "error": None if devices else "未检测到音频输入设备"}


# ---------------------------------------------------------------------- #
# 音频采集源
# ---------------------------------------------------------------------- #
class MicrophoneSource:
    """麦克风音频采集：ffmpeg 子进程 -> s16le PCM -> 环形缓冲 + 实时电平。

    统一接口：start()/stop()/get_level()/get_range(t0,t1)/status()
    """

    def __init__(self, device_name="", sample_rate=48000, channels=1,
                 buffer_seconds=90, ffmpeg_exe=None, verbose=True):
        """
        :param device_name: DirectShow 设备友好名（如 "Microphone (Realtek Audio)"）；
                            空字符串表示用系统默认（由 ffmpeg 决定，通常不生效，
                            建议始终传具体名字）
        :param sample_rate: 采样率（Hz）
        :param channels: 声道数（1=单声道，2=立体声）
        :param buffer_seconds: 环形缓冲时长（秒），应 ≥ 视频滚动缓冲
        :param ffmpeg_exe: ffmpeg 可执行文件路径；None 时自动探测
        :param verbose: 是否打印日志
        """
        self.device_name = str(device_name or "")
        self.sample_rate = int(sample_rate) if sample_rate and int(sample_rate) > 0 else 48000
        self.channels = int(channels) if channels and int(channels) > 0 else 1
        self.buffer_seconds = float(buffer_seconds) if buffer_seconds and buffer_seconds > 0 else 90.0
        self.ffmpeg_exe = ffmpeg_exe or get_ffmpeg_exe()
        self.verbose = verbose

        self._running = False
        self._stop = threading.Event()
        self._proc = None
        self._proc_lock = threading.Lock()
        self._thread = None
        self.last_error = ""

        # 环形缓冲：(起始时间戳, np.ndarray int16 shape=[n_samples, channels])
        # 每块 ~100ms，总块数 = buffer_seconds / 0.1；int16 存储比 float32 省一半内存
        self._chunk_seconds = 0.1
        self._chunk_samples = max(1, int(self.sample_rate * self._chunk_seconds))
        self._buf_lock = threading.Lock()
        self._ring_maxlen = max(4, int(self.buffer_seconds / self._chunk_seconds) + 8)
        self._buffer = deque(maxlen=self._ring_maxlen)

        # 样本级时间轴：首块到达时锚定流起点，之后每块起始时间 = 起点 + 累计采样数/采样率。
        # 不能用「读满一块的到达时刻」当时间戳——那受线程调度/编码负载抖动影响，
        # 会导致截取窗口逐段偏移，成片音画不同步。
        self._stream_t0 = None
        self._samples_total = 0
        self._tap_depth = 0             # begin/end_tap 嵌套计数（上一段收尾中又开新段时不误恢复上限）

        # 实时电平（RMS + Peak）：0.0..1.0
        self._level_lock = threading.Lock()
        self._rms = 0.0
        self._peak = 0.0
        self._peak_decay_ts = 0.0

    # ------------------------------------------------------------------ #
    def _log(self, msg):
        if self.verbose:
            print(f"【来源·麦克风】{msg}")

    @property
    def is_running(self):
        return self._running

    def get_level(self):
        """返回 (rms, peak)，均为 0..1 浮点；peak 带 0.6s 衰减便于肉眼观察。"""
        now = time.time()
        with self._level_lock:
            rms = self._rms
            peak = self._peak
            decay = max(0.0, 1.0 - (now - self._peak_decay_ts) / 0.6) if self._peak_decay_ts else 0.0
        return rms, peak * decay

    def get_range(self, t_from, t_to):
        """返回时间窗口 [t_from, t_to] 的 PCM (np.ndarray float32, [N, channels])。

        样本级精确对齐：输出长度恒等于 round((t_to-t_from)*sample_rate)，
        每块按采样时间轴裁剪到窗口内精确位置，缓冲缺口/超窗时段补静音。
        这样声轨与视频时间轴严格对齐（不整体偏移、不累积漂移），
        且时长与视频一致，mux 时不会截断视频。无数据返回 None。
        """
        if t_to <= t_from:
            return None
        sr = self.sample_rate
        n_total = int(round((t_to - t_from) * sr))
        if n_total <= 0:
            return None
        with self._buf_lock:
            chunks = list(self._buffer)
        out = np.zeros((n_total, self.channels), dtype=np.int16)
        got = False
        for ts, a in chunks:            # ts = 该块首个样本的时间戳
            n = a.shape[0]
            c_from = max(t_from, ts)
            c_to = min(t_to, ts + n / sr)
            if c_to <= c_from:
                continue
            i0 = int(round((c_from - ts) * sr))
            i1 = min(n, int(round((c_to - ts) * sr)))
            o0 = int(round((c_from - t_from) * sr))
            o1 = min(n_total, o0 + (i1 - i0))
            if i1 > i0 and o1 > o0:
                out[o0:o1] = a[i0:i0 + (o1 - o0)]
                got = True
        if not got:
            return None
        return out.astype(np.float32) / 32768.0

    def begin_tap(self):
        """开始录制时调用：解除环形缓冲容量上限，录制期间音频完整保留。

        否则长录制只能取到最后 buffer_seconds 秒的音频，mux 时视频会被截断。
        int16 存储下 48kHz 单声道约 5.6MB/分钟，长录制内存可控。
        """
        with self._buf_lock:
            self._tap_depth += 1
            if self._buffer.maxlen is not None:
                self._buffer = deque(self._buffer, maxlen=None)

    def end_tap(self):
        """录制收尾（含音频 mux）完成后调用：恢复环形缓冲容量上限。

        注意不能在 mux 取音频之前调用——恢复上限会立即淘汰旧块，
        长录制的前段音频会丢失。嵌套计数保证多段交叠时不误恢复。
        """
        with self._buf_lock:
            self._tap_depth = max(0, self._tap_depth - 1)
            if self._tap_depth == 0 and self._buffer.maxlen is None:
                self._buffer = deque(self._buffer, maxlen=self._ring_maxlen)

    def status(self):
        rms, peak = self.get_level()
        return {
            "name": "audio",
            "cn_label": "麦克风",
            "running": self._running,
            "device": self.device_name,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "rms": round(float(rms), 4),
            "peak": round(float(peak), 4),
            "buffer_chunks": len(self._buffer),
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def start(self):
        if self._running:
            return
        if not self.ffmpeg_exe:
            self.last_error = "未找到 ffmpeg 可执行文件（imageio-ffmpeg 未安装？）"
            self._log(self.last_error)
            return
        if not self.device_name:
            self.last_error = "未指定麦克风设备（请在页面上选择具体设备）"
            self._log(self.last_error)
            return
        self._stop.clear()
        self._running = True
        self.last_error = ""
        self._thread = threading.Thread(target=self._safe_loop, name="src-audio", daemon=True)
        self._thread.start()

    def stop(self, wait=True):
        if not self._running:
            return
        self._running = False
        self._stop.set()
        self._terminate_proc()
        if wait and self._thread is not None:
            self._thread.join(timeout=5)

    def _terminate_proc(self):
        with self._proc_lock:
            proc = self._proc
        if proc is None:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        with self._proc_lock:
            if self._proc is proc:
                self._proc = None

    # ------------------------------------------------------------------ #
    def _build_cmd(self):
        """构造 ffmpeg 命令行：dshow 输入 -> s16le PCM 到 stdout。"""
        if os.name == "nt":
            cmd = [self.ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                   "-f", "dshow", "-i", f"audio={self.device_name}"]
        else:
            # Linux/macOS 兜底：alsa/avfoundation（本项目主要面向 Windows）
            cmd = [self.ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                   "-f", "alsa", "-i", self.device_name]
        cmd += ["-ac", str(self.channels),
                "-ar", str(self.sample_rate),
                "-f", "s16le", "-acodec", "pcm_s16le",
                "-"]
        return cmd

    def _safe_loop(self):
        try:
            self._loop()
        except Exception as e:
            self.last_error = str(e)
            self._log(f"❌ 音频采集异常：{e}")
        finally:
            self._running = False
            self._terminate_proc()

    def _loop(self):
        cmd = self._build_cmd()
        self._log(f"启动 ffmpeg 采集：device={self.device_name}, "
                  f"rate={self.sample_rate}, ch={self.channels}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, bufsize=0)
        except Exception as e:
            self.last_error = f"启动 ffmpeg 失败：{e}"
            self._log(self.last_error)
            return
        with self._proc_lock:
            self._proc = proc

        # 每块字节数：samples * channels * 2 (s16le)
        chunk_bytes = self._chunk_samples * self.channels * 2
        chunk_seconds = self._chunk_samples / self.sample_rate
        buf = b""
        first_ts = None
        deadline_first = time.time() + 6.0     # 首块超时保护
        while not self._stop.is_set():
            try:
                data = proc.stdout.read(chunk_bytes - len(buf))
            except Exception as e:
                self.last_error = f"读取音频流失败：{e}"
                break
            if not data:
                # 流结束：设备被拔/驱动异常
                if first_ts is None:
                    self.last_error = "ffmpeg 无音频输出（设备不可用/被占用/名称不匹配）"
                    self._log(self.last_error)
                else:
                    self.last_error = "音频流意外结束"
                break
            buf += data
            if len(buf) < chunk_bytes:
                if first_ts is None and time.time() > deadline_first:
                    self.last_error = "音频首块超时（设备无响应）"
                    break
                continue
            # 完整一块：转换并存入缓冲
            now = time.time()
            if first_ts is None:
                first_ts = now
                # 锚定样本时间轴：首块内容覆盖 [now-块长, now]
                self._stream_t0 = now - chunk_seconds
                self._samples_total = 0
            # 块起始时间由采样计数推算（与到达抖动无关）
            start_ts = self._stream_t0 + self._samples_total / self.sample_rate
            # 到达比名义时刻晚超过 1s：视为流不连续（设备丢样/重启），
            # 重新锚定时间轴，缺口由 get_range 补静音，避免后续音频整体提前
            if now - (start_ts + chunk_seconds) > 1.0:
                self._stream_t0 = now - chunk_seconds - self._samples_total / self.sample_rate
                start_ts = now - chunk_seconds
                self._log("⚠️ 音频流不连续，已重新锚定时间轴")
            self._samples_total += self._chunk_samples
            try:
                arr = np.frombuffer(buf[:chunk_bytes], dtype=np.int16)
                arr = arr.reshape(-1, self.channels).copy()
            except Exception as e:
                self.last_error = f"PCM 解析失败：{e}"
                buf = b""
                continue
            buf = buf[chunk_bytes:]
            # 计算电平（RMS + Peak）
            try:
                mono = arr[:, 0] if self.channels == 1 else arr.mean(axis=1)
                mono = mono.astype(np.float32) / 32768.0
                rms = float(np.sqrt(np.mean(mono * mono)))
                peak = float(np.max(np.abs(mono))) if mono.size else 0.0
            except Exception:
                rms, peak = 0.0, 0.0
            with self._level_lock:
                self._rms = rms
                if peak >= self._peak:
                    self._peak = peak
                    self._peak_decay_ts = now
                # peak 自然衰减：超过 0.6s 未刷新则清零（get_level 也做视觉衰减）
                elif now - self._peak_decay_ts > 0.6:
                    self._peak = peak
                    self._peak_decay_ts = now
            with self._buf_lock:
                self._buffer.append((start_ts, arr))
            self.last_error = ""


# ---------------------------------------------------------------------- #
# WAV 写入辅助（用于导出时把 PCM 写成 wav，再由 ffmpeg mux 进视频）
# ---------------------------------------------------------------------- #
def write_wav(filename, pcm, sample_rate, channels):
    """把 float32 PCM 数组写成 16bit WAV 文件。pcm shape=[N, channels]。"""
    import wave
    if pcm is None or pcm.size == 0:
        return False
    try:
        pcm_i16 = np.clip(pcm * 32767.0, -32768, 32767).astype(np.int16)
        with wave.open(filename, "wb") as w:
            w.setnchannels(int(channels))
            w.setsampwidth(2)
            w.setframerate(int(sample_rate))
            w.writeframes(pcm_i16.tobytes())
        return True
    except Exception:
        return False


def mux_audio_into_video(video_in, audio_wav, output, ffmpeg_exe=None, timeout=120,
                         duration=None):
    """用 ffmpeg 把 wav 音轨 mux 到已写好的视频文件中。

    以视频为主：传 duration 时用 -t 按视频时长截齐。
    注意不能用 -shortest：音频短于视频时（如环形缓冲只剩尾部一段）
    会把整段视频截断到音频长度。
    :return: (ok: bool, msg: str)
    """
    exe = ffmpeg_exe or get_ffmpeg_exe()
    if not exe:
        return False, "未找到 ffmpeg 可执行文件"
    if not os.path.exists(video_in):
        return False, f"视频文件不存在：{video_in}"
    if not os.path.exists(audio_wav):
        return False, f"音频文件不存在：{audio_wav}"
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-y",
           "-i", video_in, "-i", audio_wav,
           "-c:v", "copy", "-c:a", "aac", "-b:a", "128k"]
    if duration and float(duration) > 0:
        cmd += ["-t", f"{float(duration):.3f}"]
    cmd.append(output)
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except Exception as e:
        return False, f"ffmpeg 执行失败：{e}"
    if r.returncode != 0:
        err = (r.stderr or b"").decode(errors="ignore").strip()
        return False, f"ffmpeg mux 失败（rc={r.returncode}）：{err[:400]}"
    return True, output
