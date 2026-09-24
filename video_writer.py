# -*- coding: utf-8 -*-
"""视频写入辅助：恒定帧率写入器 + 时间栅格对齐 + 异步录制线程。

为什么需要「时间栅格」（FramePacer）：
    采集/合成循环的真实出帧率会随负载波动（编码、前置缓冲排空、来源掉帧），
    而 mp4 文件头里的 fps 是固定的。若按「配置 fps」或「开录瞬间实测 fps」写文件，
    实际写入帧数 ≠ fps × 真实时长，播放就会整体加速或减速。

    栅格做法：以首帧时间戳为原点，第 n 帧必须落在真实时刻 n/fps 上。
    - 输入帧来得比栅格密 → 丢弃多余帧（避免播放变慢）；
    - 输入帧来得比栅格疏（掉帧/卡顿）→ 用上一帧重复补位（避免播放变快）。
    于是「视频时长 == 真实墙钟时长」恒成立，与采集速率无关。

AsyncFrameRecorder 进一步把「H.264 编码」放到独立线程，采集循环只负责合成与入队，
不再被编码耗时拖慢（拖慢会直接造成丢帧）。实时帧以原始 BGR 直接入队（零 JPEG
损失，仿 OBS：合成后的原始帧直编）；仅前置录像回溯帧因内存受限仍以 JPEG 入队，
由本线程解码。
"""
import os
import queue
import threading
import time
from collections import deque

import cv2
import numpy as np


# ---------------------------------------------------------------------- #
# 底层写入器（H.264 优先，回退 OpenCV mp4v）
# ---------------------------------------------------------------------- #
def open_writer(filename, fps, size=None, log=None, crf=20, preset="superfast"):
    """打开视频写入器（H.264 恒定质量编码；失败回退 OpenCV mp4v）。

    画质用 CRF（恒定质量因子）而非固定码率控制：CRF 按场景复杂度自动分配码率，
    在保证观感一致的前提下最省体积。实测本机 1080p30 真实相机内容：CRF10≈34Mbps
    （旧默认，肉眼与 CRF20 无差别却极浪费）、CRF18≈6.4Mbps（视觉无损）、
    CRF20≈4.4Mbps（近无损）。preset 决定压缩效率与速度，录制要求编码速度≥采集帧率，
    实测本机 4MP 画布：ultrafast≈159fps / superfast≈92fps / veryfast≈41fps，
    superfast 对 30fps 录制留有约 3× 余量且体积远小于 ultrafast，故为默认。

    :param filename: 输出 mp4 路径
    :param fps: 声明帧率（写入文件头，播放速度由它决定）
    :param size: (w, h)，仅 OpenCV 回退路径需要；imageio 由首帧推断
    :param log: 日志回调（可选）
    :param crf: x264 恒定质量 0(无损)..51(最差)，越小画质越好、体积越大；
                18=视觉无损 / 20=近无损(默认) / 23=x264 默认。
    :param preset: x264 预设，ultrafast(最快最大)…medium(慢而小)；默认 superfast。
    :return: (writer, kind)；失败返回 (None, None)。kind ∈ {"imageio", "cv2"}
    """
    fps = float(fps) if fps and fps > 0 else 25.0
    try:
        import imageio.v2 as imageio
        # quality=None：不让 imageio 按内置公式推 crf（quality=8→CRF10 近乎无损、极浪费），
        # 改由 ffmpeg_params 显式给 -crf/-preset。ffmpeg_params 追加在编码命令末尾，参数
        # 精确生效，且选用压缩效率更高的 High profile（旧 ultrafast 走 Constrained Baseline）。
        w = imageio.get_writer(
            filename, fps=fps, codec="libx264", quality=None,
            pixelformat="yuv420p", macro_block_size=1,
            ffmpeg_params=["-crf", str(int(crf)), "-preset", str(preset)],
        )
        return w, "imageio"
    except Exception as e:
        if log:
            log(f"⚠️ imageio/H.264 写入器不可用（{e}），回退 OpenCV mp4v")
        w = h = 0
        if size:
            w, h = int(size[0]), int(size[1])
        if w <= 0 or h <= 0:
            if log:
                log("❌ 回退写入器缺少画面尺寸，无法创建视频文件")
            return None, None
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        cw = cv2.VideoWriter(filename, fourcc, fps, (w - w % 2, h - h % 2))
        if not cw.isOpened():
            if log:
                log(f"❌ 视频写入器创建失败：{filename}")
            return None, None
        return cw, "cv2"


def write_bgr(writer, kind, frame):
    """写入一帧 BGR（兼容 imageio / OpenCV）。"""
    if frame is None:
        return
    if kind == "imageio":
        # libx264 + yuv420p 要求宽高为偶数，必要时裁切
        h, w = frame.shape[:2]
        if h % 2 or w % 2:
            frame = frame[:h - h % 2, :w - w % 2]
        writer.append_data(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    else:
        writer.write(frame)


def close_writer(writer, kind):
    """关闭写入器（imageio=close / OpenCV=release），异常安全。"""
    if writer is None:
        return
    try:
        if kind == "imageio":
            writer.close()
        else:
            writer.release()
    except Exception:
        try:
            writer.close()
        except Exception:
            pass


# ---------------------------------------------------------------------- #
# 时间栅格：把不定速输入对齐到恒定 fps
# ---------------------------------------------------------------------- #
class FramePacer:
    """按墙钟时间把不定速的输入帧对齐到恒定 fps 栅格（见模块文档）。"""

    def __init__(self, fps, max_gap_seconds=60.0):
        """
        :param fps: 目标（声明）帧率
        :param max_gap_seconds: 单个空档最多补多少秒的重复帧（防止极端卡死把文件撑爆）
        """
        self.fps = max(1.0, float(fps))
        self.max_gap = int(self.fps * max(1.0, float(max_gap_seconds)))
        self._t0 = None
        self._written = 0
        self._last_ts = None
        self.capped = 0          # 因 max_gap 截断而少补的帧数（正常应为 0）

    # ---- 只读状态 ---- #
    @property
    def frames(self):
        return self._written

    @property
    def start_ts(self):
        return self._t0

    @property
    def last_ts(self):
        return self._last_ts

    @property
    def duration(self):
        """已写入内容对应的真实时长（秒）。"""
        return (self._written / self.fps) if self._written else 0.0

    @property
    def end_ts(self):
        """视频末帧对应的真实时间戳（用于按真实时间窗截取音频）。"""
        if self._t0 is None:
            return None
        return self._t0 + self.duration

    # ---- 栅格计算 ---- #
    def pace(self, ts):
        """返回这一帧应该写入几次：0=丢弃，1=正常，>1=补位重复。"""
        ts = float(ts)
        if self._t0 is None:
            self._t0 = ts
        target = int(round((ts - self._t0) * self.fps))
        if target < self._written:
            return 0                      # 来得比栅格密：丢掉，避免播放变慢
        gap = target - self._written
        if gap > self.max_gap:
            self.capped += gap - self.max_gap
            gap = self.max_gap
        self._written += gap + 1
        self._last_ts = ts
        return gap + 1


# ---------------------------------------------------------------------- #
# 异步录制线程：吃 (时间戳, 原始BGR | JPEG字节)，吐恒定帧率 H.264 mp4
# ---------------------------------------------------------------------- #
# 实时帧以原始 BGR 入队（大画布下单帧可达数十 MB），队列按字节封顶防止编码
# 偶发卡顿时吃满内存；超限帧直接丢弃，由时间栅格用上一帧补位，时长依旧准确。
MAX_QUEUE_BYTES = 512 * 1024 * 1024


class AsyncFrameRecorder(threading.Thread):
    """独立线程把帧序列写成时长准确的 H.264 mp4。

    帧有两种（按类型自动识别）：
    - 原始 BGR（numpy.ndarray）：实时录制帧，直接进 H.264 编码器，零 JPEG 往返损失
      （仿 OBS：合成后的原始帧直编，画质等同原始采集）；
    - JPEG 字节（bytes）：前置录像回溯帧，来自内存受限的循环缓冲（30~60s 原始帧
      需十几 GB 内存，不可行），在本线程解码后写入。

    - 采集循环只调用 put(ts, frame)（非阻塞），重活全在本线程；
    - 前置缓冲帧通过构造参数 preroll 一次性交给本线程，先于实时帧写入；
    - 队列超字节/条数上限时丢弃新帧并计数，栅格会自动用上一帧补位，时长依旧准确。
    """

    def __init__(self, filename, fps, preroll=None, queue_seconds=40.0,
                 log=None, name="video-writer", crf=20, preset="superfast"):
        super().__init__(name=name, daemon=True)
        self.filename = filename
        self.crf = int(crf)
        self.preset = str(preset)
        self.pacer = FramePacer(fps)
        self.preroll = deque(preroll or ())   # [(ts, jpg_bytes), ...] 已按时间升序
        # 条数上限按「秒」给；另有字节上限（见 MAX_QUEUE_BYTES）防止原始帧撑爆内存
        self._q = queue.Queue(maxsize=max(20, int(self.pacer.fps * float(queue_seconds))))
        self._q_bytes = 0
        self._q_lock = threading.Lock()
        self._stop_flag = False
        self._done = threading.Event()
        self._log = log or (lambda _m: None)
        # 统计
        self.dropped = 0        # 队列满丢弃的实时帧
        self.skipped = 0        # 栅格丢弃（输入比声明 fps 快）
        self.duplicated = 0     # 补位重复写入的帧数
        self.decoded_failed = 0
        self.write_failed = 0   # 单帧写入失败次数（不致命，连续失败过多才放弃）
        self.error = ""

    # ---- 生产端（采集循环调用，非阻塞） ---- #
    @property
    def fps(self):
        return self.pacer.fps

    @property
    def frames(self):
        return self.pacer.frames

    @staticmethod
    def _nbytes(data):
        return data.nbytes if isinstance(data, np.ndarray) else len(data)

    def put(self, ts, frame):
        """入队一帧实时画面（原始 BGR 优先，也兼容 JPEG 字节）。

        超字节/条数上限则丢弃（栅格补位保证时长）。:return: 是否入队
        """
        if frame is None or self._stop_flag:
            return False
        nbytes = self._nbytes(frame)
        with self._q_lock:
            if self._q_bytes + nbytes > MAX_QUEUE_BYTES:
                self.dropped += 1
                return False
            try:
                self._q.put_nowait((float(ts), frame))
            except queue.Full:
                self.dropped += 1
                return False
            self._q_bytes += nbytes
            return True

    def finish(self, timeout=180.0):
        """通知收尾（写完队列内剩余帧）并等待落盘。:return: stats()"""
        self._stop_flag = True
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        self.join(timeout=timeout)
        if self.is_alive():
            self.error = self.error or f"写入线程未在 {timeout:.0f}s 内结束"
        return self.stats()

    def stats(self):
        p = self.pacer
        return {
            "path": self.filename,
            "ok": (not self.error) and p.frames > 0 and os.path.exists(self.filename),
            "frames": p.frames,
            "fps": p.fps,
            "duration": round(p.duration, 2),
            "start_ts": p.start_ts,
            "end_ts": p.end_ts,
            "dropped": self.dropped,
            "skipped": self.skipped,
            "duplicated": self.duplicated,
            "write_failed": self.write_failed,
            "capped": p.capped,
            "error": self.error,
        }

    # ---- 消费端（本线程） ---- #
    def _take(self, nowait=False, timeout=0.2):
        """取一条队列项并扣减字节计数（哨兵 None 不计字节）。可能抛 queue.Empty。"""
        item = self._q.get_nowait() if nowait else self._q.get(timeout=timeout)
        if item is not None:
            with self._q_lock:
                self._q_bytes -= self._nbytes(item[1])
        return item

    def _items(self):
        """先吐前置缓冲帧，再吐实时队列；收到停止信号后清空队列剩余帧再退出。"""
        while self.preroll:
            yield self.preroll.popleft()
        while True:
            try:
                item = self._take(timeout=0.2)
            except queue.Empty:
                if self._stop_flag:
                    return
                continue
            if item is None:
                # 收尾：把已在队列里的帧写完（哨兵可能排在剩余帧之前），然后退出
                while True:
                    try:
                        rest = self._take(nowait=True)
                    except queue.Empty:
                        return
                    if rest is not None:
                        yield rest
            else:
                yield item

    def run(self):
        writer = kind = None
        t_start = time.time()
        fails = 0                 # 连续写入失败次数（单帧失败不致命，连续失败过多才放弃）
        try:
            for ts, data in self._items():
                if isinstance(data, np.ndarray):
                    bgr = data                  # 实时原始帧：直接进编码器，零 JPEG 损失
                else:
                    bgr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                    if bgr is None:
                        self.decoded_failed += 1
                        continue
                if writer is None:
                    h, w = bgr.shape[:2]
                    writer, kind = open_writer(self.filename, self.pacer.fps,
                                               size=(w, h), log=self._log,
                                               crf=self.crf, preset=self.preset)
                    if writer is None:
                        self.error = f"视频写入器创建失败：{self.filename}"
                        return
                n = self.pacer.pace(ts)
                if n == 0:
                    self.skipped += 1
                    continue
                try:
                    for _ in range(n):
                        write_bgr(writer, kind, bgr)
                    self.duplicated += n - 1
                    fails = 0
                except Exception as e:
                    # 单帧写入异常不能让整段录像作废（时长仍由栅格保证）；
                    # 但若是 ffmpeg 管道断开这类致命错误，会连续失败，此时放弃并保留已写部分
                    self.write_failed += 1
                    fails += 1
                    if fails >= 30:
                        self.error = f"连续 {fails} 帧写入失败，提前结束：{e}"
                        self._log(f"❌ {self.error}")
                        return
        except Exception as e:
            self.error = str(e)
            self._log(f"❌ 写入线程异常：{e}")
        finally:
            close_writer(writer, kind)
            st = self.stats()
            if writer is not None:
                cost = time.time() - t_start
                self._log(
                    f"🎞 写入完成：{st['frames']} 帧 / {st['duration']:.1f}s "
                    f"@{st['fps']:.1f}fps（补位 {st['duplicated']}，丢弃 队列{st['dropped']}"
                    f"/栅格{st['skipped']}，写失败 {st['write_failed']}），编码耗时 {cost:.1f}s")
                if st["error"]:
                    self._log(f"⚠️ 写入未正常结束（已保留 {st['frames']} 帧）：{st['error']}")
                if st["dropped"] or st["capped"]:
                    self._log("⚠️ 编码跟不上采集：已用重复帧保持时长准确，"
                              "建议降低 COMPOSE_FPS 或画布分辨率")
            self._done.set()
