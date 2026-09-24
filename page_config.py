# -*- coding: utf-8 -*-
"""参数配置页：读写 config.json（dashcam 高级参数）。

来源开关、画布尺寸、布局模式/打底/顺序与拖动矩形在「测试录像」页设置并保存，
此处仅采集/编码等高级参数。
"""
from PyQt6.QtWidgets import (QWidget, QHBoxLayout, QLineEdit, QCheckBox,
                             QComboBox, QFormLayout, QMessageBox)

from app_config import load_config, save_config
from ui_res import load_ui

# 各分区字段规格：(键, 标签, 类型)  类型：int/float/str/bool/combo
SECTIONS = [
    ("dashcam", "测试录像模式（多画面合成，高级参数）", [
        ("DASHCAM_INDEX", "摄像头序号 DASHCAM_INDEX", "int"),
        ("DASHCAM_FPS", "摄像头帧率 DASHCAM_FPS", "int"),
        ("COMPOSE_FPS", "合成/录制帧率 COMPOSE_FPS", "int"),
        ("CAM_WIDTH", "摄像头采集宽 CAM_WIDTH", "int"),
        ("CAM_HEIGHT", "摄像头采集高 CAM_HEIGHT", "int"),
        ("DASHCAM_BUFFER_SECONDS", "循环缓冲时长(秒) DASHCAM_BUFFER_SECONDS", "int"),
        ("MARK_PRE_SECONDS", "前置录像-回溯(秒) MARK_PRE_SECONDS", "int"),
        ("DASHCAM_JPEG_QUALITY", "缓冲 JPEG 质量 DASHCAM_JPEG_QUALITY", "int"),
        ("DESKTOP_MONITOR", "桌面显示器序号 DESKTOP_MONITOR", "int"),
        ("ADB_PATH", "adb 路径 ADB_PATH", "str"),
        ("ADB_MAX_LONG", "投屏长边上限 ADB_MAX_LONG", "int"),
        ("ADB_METHOD", "投屏方式 ADB_METHOD", "combo"),
    ]),
]

ADB_METHODS = [("自动(H.264优先)", "auto"), ("H.264流畅", "h264"), ("截图轮询", "screencap")]


class ConfigPage(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self._fields = {}       # "section.KEY" -> widget
        self._build()
        self.reload()

    # ------------------------------------------------------------------ #
    def _build(self):
        """分区骨架见 ui/page_config.ui；具体字段按 SECTIONS 规格动态生成。"""
        load_ui("page_config.ui", self)

        for section, title, specs in SECTIONS:
            getattr(self, f"box_{section}").setTitle(title)
            form = self.findChild(QFormLayout, f"form_{section}")
            checks = []
            for key, label, kind in specs:
                if kind == "bool":
                    w = QCheckBox()
                    checks.append((key, w))
                elif kind == "combo":
                    w = QComboBox()
                    for text, val in ADB_METHODS:
                        w.addItem(text, val)
                else:
                    w = QLineEdit()
                self._fields[f"{section}.{key}"] = w
                if kind != "bool":
                    form.addRow(label, w)
            # 布尔项单独一行排列
            if checks:
                crow = QHBoxLayout()
                for _key, w in checks:
                    label = next(l for (k, l, t) in specs if k == _key and t == "bool")
                    w.setText(label)
                    crow.addWidget(w)
                crow.addStretch(1)
                wrap = QWidget()
                wrap.setLayout(crow)
                form.addRow(wrap)

        self.btn_save.clicked.connect(self.save)
        self.btn_reload.clicked.connect(self.reload)

    # ------------------------------------------------------------------ #
    def reload(self):
        cfg = load_config()
        for section, _title, specs in SECTIONS:
            sec = cfg.get(section, {}) or {}
            for key, _label, kind in specs:
                w = self._fields.get(f"{section}.{key}")
                if w is None:
                    continue
                val = sec.get(key)
                if kind == "bool":
                    w.setChecked(bool(val))
                elif kind == "combo":
                    i = w.findData(val if val is not None else "auto")
                    w.setCurrentIndex(i if i >= 0 else 0)
                else:
                    w.setText("" if val is None else str(val))

    # ------------------------------------------------------------------ #
    def _collect(self):
        """收集控件值并做类型转换/校验，返回待写入的 config 分区字典。"""
        data = {}
        for section, _title, specs in SECTIONS:
            sec = {}
            for key, _label, kind in specs:
                w = self._fields.get(f"{section}.{key}")
                if w is None:
                    continue
                if kind == "bool":
                    sec[key] = w.isChecked()
                elif kind == "combo":
                    sec[key] = w.currentData()
                elif kind == "int":
                    try:
                        sec[key] = int(float(w.text().strip() or 0))
                    except ValueError:
                        raise ValueError(f"{section}.{key} 需为整数")
                elif kind == "float":
                    try:
                        sec[key] = float(w.text().strip() or 0)
                    except ValueError:
                        raise ValueError(f"{section}.{key} 需为数字")
                else:
                    sec[key] = w.text().strip()
            data[section] = sec
        return data

    def save(self):
        try:
            data = self._collect()
        except ValueError as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        try:
            save_config(data)
        except Exception as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        QMessageBox.information(self, "已保存", "配置已保存到 config.json（部分参数需重启相应功能后生效）")
