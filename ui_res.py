# -*- coding: utf-8 -*-
"""UI 资源（.ui / .qss）路径与加载入口。

界面结构全部放在 ui/ 目录下的 Qt Designer 文件里，运行时用 uic.loadUi 加载到
对应的 QWidget/QMainWindow 实例；.ui 中的 objectName 会直接成为实例属性，
Python 侧只保留数据填充与信号接线。
"""
import os
import sys

from PyQt6 import uic

# 单文件 exe 运行时资源在 PyInstaller 临时解包目录 _MEIPASS；源码运行时为脚本目录
BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
UI_DIR = os.path.join(BASE_DIR, "ui")
STYLE_PATH = os.path.join(BASE_DIR, "style.qss")


def load_ui(name, base):
    """把 ui/<name> 加载到 base 实例上，返回 base（objectName 即属性名）。"""
    return uic.loadUi(os.path.join(UI_DIR, name), base)


def load_style():
    """读取全局样式表；文件缺失时返回空串（退化为系统默认外观）。

    QSS 中的 @UI_DIR@ 占位符替换为 ui/ 目录绝对路径（正斜杠），
    使 url(@UI_DIR@/assets/xxx.png) 不受工作目录/中文路径影响。
    """
    try:
        with open(STYLE_PATH, "r", encoding="utf-8") as f:
            qss = f.read()
        return qss.replace("@UI_DIR@", UI_DIR.replace("\\", "/"))
    except Exception:
        return ""
