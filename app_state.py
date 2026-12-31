# -*- coding: utf-8 -*-
"""
应用状态编排层（供 PyQt6 桌面控制台使用）

集中管理测试录像后端子系统，向 GUI 提供与传输无关的接口：
- 测试录像（多画面合成）：DashcamRecorder + SourceManager + Compositor

所有方法线程安全（内部持锁），GUI 在主线程用 QTimer 调用即可。
"""
import threading

from app_config import get_video_dir, get_dashcam_config, AUDIO_FIXED_SAMPLE_RATE, AUDIO_FIXED_CHANNELS
from dashcam import DashcamRecorder
from compositor import sanitize_layout, effective_rects


class AppState:
    """桌面控制台的后端编排器（单例式，由 MainWindow 持有并共享给各页）。"""

    def __init__(self, verbose=True):
        self.verbose = verbose

        self._dashcam_lock = threading.Lock()
        self._dashcam = None

    # ================================================================== #
    # 测试录像模式（多画面合成）
    # ================================================================== #
    def start_dashcam(self, index=None, sources=None, layout=None, source_params=None, audio_params=None):
        """启动测试录像模式（多画面合成）。

        :param index: 覆盖摄像头序号（可空）
        :param sources: 覆盖来源开关 {"camera":bool,"desktop":bool,"adb":bool}（不写盘）
        :param layout: 覆盖合成布局 dict（不写盘，交由 sanitize_layout 清洗）
        :param source_params: 覆盖来源参数（adb_serial/adb_method/desktop_monitor 等，不写盘）
        :param audio_params: 覆盖音频参数 {"enabled":bool,"device":str,"sample_rate":int,"channels":int}（不写盘）
        :return: (status: dict, msg: str)
        """
        with self._dashcam_lock:
            if self._dashcam is not None and self._dashcam.is_running:
                return self._dashcam.status(), "测试录像模式已在运行中"
            cfg = get_dashcam_config()
            sources_cfg = dict(cfg["sources_cfg"])
            sources_cfg["sources"] = dict(sources_cfg["sources"])
            lay = cfg["layout"]
            idx = int(index) if index is not None else cfg["index"]
            if index is not None:
                sources_cfg["camera_index"] = idx
            if isinstance(sources, dict):
                for k in ("camera", "desktop", "adb"):
                    if k in sources:
                        sources_cfg["sources"][k] = bool(sources[k])
            if isinstance(source_params, dict):
                for k in ("adb_serial", "adb_method", "adb_max_long", "adb_path",
                          "desktop_monitor", "camera_width", "camera_height",
                          "camera_adjust", "camera_hw"):
                    if source_params.get(k) is not None:
                        sources_cfg[k] = source_params[k]
            if isinstance(layout, dict):
                lay = layout
            if not any(sources_cfg["sources"].values()):
                raise RuntimeError("未启用任何画面来源（摄像头/桌面/安卓投屏至少选一个）")
            # 音频配置：默认取 cfg，UI 传参可覆盖
            audio_cfg = {
                "enabled": bool(sources_cfg.get("audio_enabled", False)),
                "device": (sources_cfg.get("audio_device") or "").strip(),
                "sample_rate": int(sources_cfg.get("audio_sample_rate", AUDIO_FIXED_SAMPLE_RATE)),
                "channels": int(sources_cfg.get("audio_channels", AUDIO_FIXED_CHANNELS)),
            }
            if isinstance(audio_params, dict):
                for k in ("enabled", "device", "sample_rate", "channels"):
                    if audio_params.get(k) is not None:
                        audio_cfg[k] = audio_params[k]
                audio_cfg["enabled"] = bool(audio_cfg["enabled"])
                audio_cfg["sample_rate"] = int(audio_cfg["sample_rate"])
                audio_cfg["channels"] = int(audio_cfg["channels"])
            self._dashcam = DashcamRecorder(
                camera_index=idx,
                save_dir=get_video_dir(),
                fps=cfg["fps"],
                buffer_seconds=cfg["buffer_seconds"],
                pre_seconds=cfg["pre_seconds"],
                jpeg_quality=cfg["jpeg_quality"],
                video_crf=cfg["video_crf"],
                video_preset=cfg["video_preset"],
                compose_fps=cfg["compose_fps"],
                sources_cfg=sources_cfg,
                layout=lay,
                audio_cfg=audio_cfg,
                verbose=self.verbose,
            )
            self._dashcam.start()
            return self._dashcam.status(), "测试录像模式已启动"

    def stop_dashcam(self):
        with self._dashcam_lock:
            rec = self._dashcam
            self._dashcam = None
        if rec is not None:
            rec.stop()  # 释锁后再 join，避免阻塞状态轮询

    def dashcam_recorder(self):
        with self._dashcam_lock:
            return self._dashcam

    def dashcam_status(self):
        cfg = get_dashcam_config()
        with self._dashcam_lock:
            if self._dashcam is not None:
                st = self._dashcam.status()
            else:
                st = {"running": False, "index": cfg["index"], "manual_recording": False,
                      "manual_frames": 0, "manual_mode": None,
                      "saved_count": 0,
                      "buffer_frames": 0, "buffer_seconds": 0.0,
                      "buffer_capacity_seconds": cfg["buffer_seconds"], "measured_fps": 0.0,
                      "pre_seconds": cfg["pre_seconds"],
                      "fps": cfg["fps"], "compose_fps": cfg["compose_fps"],
                      "canvas": cfg["layout"]["canvas"], "layout": cfg["layout"],
                      "effective_rects": effective_rects(cfg["layout"], cfg["enabled_sources"]),
                      "sources": [], "enabled_sources": cfg["enabled_sources"],
                      "has_frame": False, "last_error": ""}
        st["configured"] = cfg
        return st

    def dashcam_preroll(self, pre_seconds=None, recording=True):
        """前置录像：recording=True 时从『当前时刻前 pre_seconds 秒』开始录制并持续；
        recording=False 时停止并保存（与手动录制共用一个录制会话）。"""
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is None or not rec.is_running:
            return False, "测试录像模式未启动"
        if recording:
            return rec.start_manual(preroll_seconds=pre_seconds)
        return rec.stop_manual()

    def dashcam_manual(self, recording=True):
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is None or not rec.is_running:
            return False, "测试录像模式未启动"
        return (rec.start_manual() if recording else rec.stop_manual())

    def dashcam_jpeg(self, quality=70):
        with self._dashcam_lock:
            rec = self._dashcam
        return rec.get_jpeg(quality) if rec is not None else None

    def dashcam_set_layout(self, layout):
        """运行中实时应用布局。:return: applied_live(bool)"""
        clean = sanitize_layout(layout)
        with self._dashcam_lock:
            if self._dashcam is not None and self._dashcam.is_running:
                self._dashcam.set_layout(clean)
                return True
        return False

    def dashcam_set_camera_adjust(self, params):
        """运行中实时应用摄像头软件画面调整（亮度/旋转/裁切等）。

        未启动时返回 False（UI 会在下次启动时带上该参数）。
        """
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is not None and rec.is_running:
            return rec.set_camera_adjust(params)
        return False

    def dashcam_set_camera_hw(self, hw):
        """运行中实时应用摄像头硬件曝光（自动/手动 + 曝光值）。未启动返回 False。"""
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is not None and rec.is_running:
            return rec.set_camera_hw(hw)
        return False

    def dashcam_camera_raw_bgr(self):
        """返回运行中摄像头的原始（未裁切）帧，供可视化裁切对话框预览；未启动返回 None。"""
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is not None and rec.is_running:
            return rec.get_camera_raw_bgr()
        return None

    def dashcam_camera_bgr(self):
        """返回运行中摄像头的最新帧（已应用画面调整），供拍照；未启动返回 None。"""
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is not None and rec.is_running:
            return rec.get_camera_bgr()
        return None

    def dashcam_audio_level(self):
        """返回麦克风实时电平 (rms, peak)，均为 0..1；未启用/未运行返回 (0.0, 0.0)。"""
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is not None and rec.is_running:
            return rec.get_audio_level()
        return 0.0, 0.0

    def dashcam_audio_status(self):
        """返回麦克风采集状态 dict；未启用返回 None。"""
        with self._dashcam_lock:
            rec = self._dashcam
        if rec is not None and rec.is_running:
            return rec.get_audio_status()
        return None

    # ================================================================== #
    # 退出清理
    # ================================================================== #
    def shutdown(self):
        """关闭窗口时调用：停止 dashcam 录制。"""
        try:
            self.stop_dashcam()
        except Exception:
            pass
