# -*- coding: utf-8 -*-
"""
麦克风音频来源（测试录像模式的音频采集层）

设计目标：
- 零新增 Python 依赖：直接调用 imageio-ffmpeg 自带的 ffmpeg 可执行文件，
  用 DirectShow 后端 (Windows) 打开麦克风，读取 s16le 原始 PCM 到内存。
- 后台线程持续读取，环形缓冲按时间戳存 (ts, np.ndarray float32 mono)，
  与视频滚动缓冲的时序一致，便于导出时按同一时间窗口截取。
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

        # 环形缓冲：(ts, np.ndarray float32 shape=[n_samples, channels])
        # 每块 ~100ms，总块数 = buffer_seconds / 0.1
        self._chunk_seconds = 0.1
        self._chunk_samples = max(1, int(self.sample_rate * self._chunk_seconds))
        self._buf_lock = threading.Lock()
        maxlen = max(4, int(self.buffer_seconds / self._chunk_seconds) + 8)
        self._buffer = deque(maxlen=maxlen)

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
        """返回时间窗口 [t_from, t_to] 内的 PCM 拼接结果 (np.ndarray float32, [N, channels])。

        超出缓冲范围的时段静默丢弃；无数据返回 None。
        """
        with self._buf_lock:
            chunks = [(ts, a) for (ts, a) in self._buffer if t_from <= ts <= t_to]
        if not chunks:
            return None
        # 按时间戳排序后拼接
        chunks.sort(key=lambda t: t[0])
        try:
            return np.concatenate([a for _ts, a in chunks], axis=0)
        except Exception:
            return None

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
            try:
                arr = np.frombuffer(buf[:chunk_bytes], dtype=np.int16)
                arr = arr.astype(np.float32) / 32768.0
                if self.channels > 1:
                    arr = arr.reshape(-1, self.channels)
                else:
                    arr = arr.reshape(-1, 1)
            except Exception as e:
                self.last_error = f"PCM 解析失败：{e}"
                buf = b""
                continue
            buf = buf[chunk_bytes:]
            # 计算电平（RMS + Peak）
            try:
                mono = arr[:, 0] if self.channels == 1 else arr.mean(axis=1)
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
                self._buffer.append((now, arr))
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


def mux_audio_into_video(video_in, audio_wav, output, ffmpeg_exe=None, timeout=120):
    """用 ffmpeg 把 wav 音轨 mux 到已写好的视频文件中。

    命令：ffmpeg -y -i video_in -i audio_wav -c:v copy -c:a aac -b:a 128k -shortest output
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
           "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
           "-shortest", output]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except Exception as e:
        return False, f"ffmpeg 执行失败：{e}"
    if r.returncode != 0:
        err = (r.stderr or b"").decode(errors="ignore").strip()
        return False, f"ffmpeg mux 失败（rc={r.returncode}）：{err[:400]}"
    return True, output
