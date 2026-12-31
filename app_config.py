# -*- coding: utf-8 -*-
"""
统一配置模块

- 所有可配置参数集中在 config.json 中管理；
- 桌面控制台读写该文件；
- config.json 不存在时使用下方 DEFAULT_CONFIG 自动生成，保证向后兼容。
"""
import os
import sys
import json
import threading

# 打包成单文件 exe 后 __file__ 指向临时解包目录（只读、每次启动变化），
# 配置/录像/日志等可写数据必须落在 exe 所在目录；源码运行时仍为脚本目录。
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
VIDEO_DIR_NAME = "camera_records"
SNAPSHOT_DIR_NAME = "camera_snapshots"
LOG_DIR_NAME = "logs"

_lock = threading.RLock()

# 音频固定规格：16 bit（s16le）· 41000 Hz · 单声道。
# 界面不再暴露采样率/声道配置；样本级时间轴 + 固定规格保证音画同步。
AUDIO_FIXED_SAMPLE_RATE = 41000
AUDIO_FIXED_CHANNELS = 1

# 默认配置
DEFAULT_CONFIG = {
    # 测试录像模式（多画面合成）
    "dashcam": {
        "DASHCAM_INDEX": 0,          # 使用的摄像头序号
        "DASHCAM_FPS": 20,           # 摄像头采集帧率
        "DASHCAM_BUFFER_SECONDS": 60,  # 循环缓冲保留时长（前置录像可回溯的最大时长）
        "MARK_PRE_SECONDS": 30,      # 前置录像默认回溯时长（秒），可在页面实时调整
        "DASHCAM_JPEG_QUALITY": 95,  # 缓冲帧 JPEG 质量（越高越接近原始画质，95 已近乎无损）
        # —— 多画面合成（摄像头 / 桌面 / 安卓投屏）——
        "ENABLE_CAMERA": True,       # 启用摄像头来源
        "ENABLE_DESKTOP": False,     # 启用桌面来源
        "ENABLE_ADB": False,         # 启用安卓投屏来源
        "CAM_WIDTH": 1280,           # 摄像头采集宽
        "CAM_HEIGHT": 720,           # 摄像头采集高
        # 摄像头软件画面调整（亮度/对比度/饱和度/旋转/翻转/裁切），全默认=原样
        "CAM_ADJUST": {
            "brightness": 0,                 # 亮度偏移 -100..100
            "contrast": 100,                 # 对比度百分比 0..200
            "saturation": 100,               # 饱和度百分比 0..200
            "rotation": 0,                   # 旋转角度 0/90/180/270
            "flip": "none",                  # 翻转 none|h|v|both
            "crop": [0.0, 0.0, 1.0, 1.0],    # 归一化裁切 x,y,w,h（保留区域，旋转/翻转后）
        },
        # 摄像头硬件曝光（真实相机参数 CAP_PROP_EXPOSURE，非软件亮度模拟）
        "CAM_AUTO_EXPOSURE": True,           # True=自动曝光；False=手动（用 CAM_EXPOSURE）
        "CAM_EXPOSURE": -6,                  # 手动曝光值（log2 秒，设备相关，常见 -13..-1）
        "COMPOSE_FPS": 15,           # 合成/录制输出帧率
        # —— H.264 录制编码质量（CRF 恒定质量，比固定码率更省体积且观感一致）——
        "DASHCAM_VIDEO_CRF": 20,     # x264 CRF 0..51：越小画质越好、体积越大。18视觉无损/20近无损/23默认
        "DASHCAM_VIDEO_PRESET": "superfast",  # x264 预设：ultrafast(快,大)…medium(慢,小)；录制需编码≥采集帧率，4MP 建议 superfast+
        "CANVAS_WIDTH": 3840,        # 合成画布宽
        "CANVAS_HEIGHT": 1080,        # 合成画布高
        "LAYOUT_MODE": "hsplit",     # solo|hsplit(左右)|vsplit(上下)|pip(画中画)|custom
        "BASE_SOURCE": "camera",     # 打底来源（camera|desktop|adb）
        "SOURCE_ORDER": ["camera", "desktop", "adb"],  # 拼接顺序
        "RECTS": {},                 # 自定义/拖动微调后的归一化矩形（custom 模式用）
        "PRESERVE_NATIVE": True,     # 原始流保真：预设模式按来源原始分辨率自动定画布、1:1 贴入
        "DESKTOP_MONITOR": 1,        # 桌面显示器序号（0=所有屏拼接，1=主屏…）
        "DESKTOP_REGION": None,      # 桌面自定义区域 {left,top,width,height}，None=整屏
        # —— 麦克风音频（可选启用；启用后录制视频含声轨）——
        "ENABLE_AUDIO": False,       # 是否启用麦克风录音
        "AUDIO_DEVICE": "",          # DirectShow 友好名（如 "Microphone (Realtek Audio)"）；空=不录音
        "AUDIO_SAMPLE_RATE": AUDIO_FIXED_SAMPLE_RATE,  # 采样率 Hz（固定，见模块常量）
        "AUDIO_CHANNELS": AUDIO_FIXED_CHANNELS,         # 声道数（固定单声道）
        "ADB_SERIAL": "",            # 安卓设备序列号（空=自动选择第一个）
        "ADB_PATH": "adb",           # adb 可执行文件（默认走 PATH）
        "ADB_METHOD": "auto",        # auto|h264(流畅)|screencap(稳健低帧)
        "ADB_MAX_LONG": 1280,        # 投屏画面长边上限（降低解码压力）
    },
}


def _deep_merge(base, override):
    """递归合并 override 到 base 的副本上。"""
    result = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def load_config():
    """读取配置；文件缺失或损坏时回退到默认配置（并尝试写回一份）。"""
    with _lock:
        if not os.path.exists(CONFIG_PATH):
            save_config(DEFAULT_CONFIG)
            return json.loads(json.dumps(DEFAULT_CONFIG))
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
        except Exception:
            return json.loads(json.dumps(DEFAULT_CONFIG))
        return _deep_merge(DEFAULT_CONFIG, user_cfg)


def save_config(cfg):
    """写入配置文件。

    合并顺序：默认配置 <- 当前文件配置 <- 本次提交的 cfg。
    基于当前文件合并可保留本次未提交的字段（如由布局 API 写入的
    LAYOUT_MODE/RECTS 等），避免配置页保存时将其抹掉。
    """
    with _lock:
        base = json.loads(json.dumps(DEFAULT_CONFIG))
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    base = _deep_merge(base, json.load(f))
            except Exception:
                pass
        merged = _deep_merge(base, cfg or {})
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
    return merged


def get_video_dir():
    path = os.path.join(BASE_DIR, VIDEO_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def get_snapshot_dir():
    path = os.path.join(BASE_DIR, SNAPSHOT_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def get_log_dir():
    path = os.path.join(BASE_DIR, LOG_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def get_dashcam_config(cfg=None):
    """返回测试录像模式的配置字典（含默认值、多来源配置与合成布局）。"""
    cfg = cfg or load_config()
    d = cfg.get("dashcam", {}) or {}
    index = int(d.get("DASHCAM_INDEX", 0))
    fps = int(d.get("DASHCAM_FPS", 20))
    compose_fps = int(d.get("COMPOSE_FPS", 15))
    sources_cfg = {
        "sources": {
            "camera": bool(d.get("ENABLE_CAMERA", True)),
            "desktop": bool(d.get("ENABLE_DESKTOP", False)),
            "adb": bool(d.get("ENABLE_ADB", False)),
        },
        "camera_index": index,
        "camera_width": int(d.get("CAM_WIDTH", 1280)),
        "camera_height": int(d.get("CAM_HEIGHT", 720)),
        "camera_fps": fps,
        "camera_adjust": dict(d.get("CAM_ADJUST") or {}),
        "camera_hw": {
            "auto_exposure": bool(d.get("CAM_AUTO_EXPOSURE", True)),
            "exposure": float(d.get("CAM_EXPOSURE", -6)),
        },
        "desktop_monitor": int(d.get("DESKTOP_MONITOR", 1)),
        "desktop_region": d.get("DESKTOP_REGION"),
        "adb_serial": (d.get("ADB_SERIAL") or "").strip(),
        "adb_path": (d.get("ADB_PATH") or "adb"),
        "adb_method": (d.get("ADB_METHOD") or "auto"),
        "adb_max_long": int(d.get("ADB_MAX_LONG", 1280)),
        "compose_fps": compose_fps,
        # 音频（麦克风）配置：启用开关、设备名、采样率、声道
        "audio_enabled": bool(d.get("ENABLE_AUDIO", False)),
        "audio_device": (d.get("AUDIO_DEVICE") or "").strip(),
        # 音频规格固定（16bit/41kHz/单声道），忽略历史配置中的采样率/声道
        "audio_sample_rate": AUDIO_FIXED_SAMPLE_RATE,
        "audio_channels": AUDIO_FIXED_CHANNELS,
    }
    order = d.get("SOURCE_ORDER") or ["camera", "desktop", "adb"]
    layout = {
        "canvas": {"w": int(d.get("CANVAS_WIDTH", 3840)), "h": int(d.get("CANVAS_HEIGHT", 1080))},
        "mode": d.get("LAYOUT_MODE", "hsplit"),
        "base": d.get("BASE_SOURCE", "camera"),
        "order": list(order),
        "rects": dict(d.get("RECTS") or {}),
        "fit": dict(d.get("FIT_MAP") or {}),
        "vis": dict(d.get("VIS_MAP") or {}),
        "native": bool(d.get("PRESERVE_NATIVE", True)),
        "native_rects": {},
    }
    return {
        "index": index,
        "fps": fps,
        "buffer_seconds": int(d.get("DASHCAM_BUFFER_SECONDS", 60)),
        "pre_seconds": int(d.get("MARK_PRE_SECONDS", 30)),
        "jpeg_quality": int(d.get("DASHCAM_JPEG_QUALITY", 95)),
        "video_crf": int(d.get("DASHCAM_VIDEO_CRF", 20)),
        "video_preset": str(d.get("DASHCAM_VIDEO_PRESET", "superfast") or "superfast"),
        "compose_fps": compose_fps,
        "sources_cfg": sources_cfg,
        "layout": layout,
        "enabled_sources": [k for k, v in sources_cfg["sources"].items() if v],
    }
