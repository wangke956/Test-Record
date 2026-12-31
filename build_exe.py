# -*- coding: utf-8 -*-
"""单文件 exe 打包脚本（本地与 GitHub Actions 共用同一入口）。

用法：
    python build_exe.py              # 隔离 venv + pip wheel 构建，产出 dist/测试记录器.exe
    python build_exe.py --no-venv    # 用当前解释器环境构建（CI 已 pip 装好依赖时用）
    python build_exe.py --onedir     # 调试用目录模式
    python build_exe.py --upx        # 额外 UPX 压缩（更小但可能触发杀软误报，默认关）

体积优化要点（实测 302MB -> 约 117MB）：
- 隔离 venv 用 pip wheel 构建：conda 的 numpy 带 MKL（mkl_* 约 145MB），pip 版为
  OpenBLAS（约 10MB）；不污染用户 conda 环境，且本地产物与 CI 一致；
- 排除 av(PyAV)：仅安卓投屏 H264 解码用（界面已无投屏入口，sources 对 ImportError
  有回退 screencap），连带 av.libs 约 28MB 一并去掉；
- 过滤 Qt 无用组件：Qt6Pdf/Network/Svg/OpenGL 等 dll、tls/iconengines/generic 等
  插件目录、qdirect2d/qminimal 平台插件、除 qjpeg/qico 外的图像格式插件、翻译文件；
  保留 qwindows+qoffscreen 平台插件（后者供 --smoke 离屏自检）与 qjpeg（预览 JPEG）；
- 排除无关标准库/三方大件：tkinter/matplotlib/scipy/pandas/unittest/pydoc 等；
- ffmpeg 由 imageio-ffmpeg 自带（collect-all 带入二进制），无需构建机另装 ffmpeg；
- dxcam/winrt/comtypes 运行期动态导入，必须 collect 全量子模块；
- ui/*.ui 的 customwidget <header> 由 uic 运行期 import，自动扫描补 hidden-import；
- 冻结态路径：app_config.BASE_DIR=exe 目录（可写数据），ui_res 走 sys._MEIPASS（资源）。
"""
import argparse
import os
import re
import subprocess
import sys

# CI runner 的 stdout 默认 ANSI 代码页（cp1252 等），中文 print 会 UnicodeEncodeError；
# GitHub 日志按 UTF-8 解析，故统一重配置为 UTF-8（不可编码字符降级 replace）
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "测试记录器"
VENV_DIR = os.path.join(ROOT, ".buildvenv")

SPEC_TEMPLATE = '''# -*- mode: python ; coding: utf-8 -*-
# 由 build_exe.py 生成，勿手改
import re
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = r"{root}"
datas = [(ROOT + "/ui", "ui"), (ROOT + "/style.qss", ".")]
binaries = []
hiddenimports = {ui_mods!r}
for _pkg in ("dxcam", "winrt", "comtypes", "imageio_ffmpeg"):
    _d, _b, _h = collect_all(_pkg)
    datas += _d
    binaries += _b
    hiddenimports += _h
hiddenimports += collect_submodules("imageio")

a = Analysis(
    [ROOT + "/desktop_app.py"],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=[
        "tkinter", "matplotlib", "scipy", "pandas", "IPython", "pytest",
        "unittest", "pydoc", "lib2to3", "curses", "ensurepip", "venv",
        "idlelib", "turtledemo", "comtypes.test",
        # 安卓投屏 H264 解码专用；界面已无投屏入口，sources 缺 av 时回退 screencap
        "av", "imageio.plugins.pyav",
    ],
    noarchive=False,
)

# Qt 无用 dll / 插件 / 翻译 + MKL 残留 + openssl（仅被已剔除的 Qt6Network/tls 依赖）
_DROP = re.compile(
    r"Qt6[\\\\/](translations"
    r"|plugins[\\\\/](generic|iconengines|tls|networkinformation|position|sensors"
    r"|sqldrivers|multimedia|webview|designer|qmltooling|geometryloaders|renderplugins"
    r"|sceneparsers|playlistformats|texttospeech|virtualkeyboard|canbus|serialbus"
    r"|opcua|grpc|httpserver|pdf|quick3d|scxml|location|nfc|connectivity|bluetooth)"
    r"|plugins[\\\\/]platforms[\\\\/](qdirect2d|qminimal)"
    r"|plugins[\\\\/]imageformats[\\\\/](?!qjpeg|qico))"
    r"|Qt6(Pdf|Network|Svg|DBus|OpenGL|OpenGLWidgets|Xml|Concurrent|Test|PrintSupport"
    r"|Quick|Qml|ShaderTools|Designer|Help|UiTools|SerialPort|SerialBus|WebSockets"
    r"|WebChannel|WebEngine|Positioning|Sensors|Sql|Multimedia|Bluetooth|Nfc"
    r"|RemoteObjects|Scxml|StateMachine|TextToSpeech|VirtualKeyboard|Charts"
    r"|DataVisualization|HttpServer|Grpc|OpcUa|Quick3D|QuickControls2|QuickWidgets"
    r"|Location|Maps|Connectivity|Canvas3D)\\.dll"
    r"|libcrypto-3|libssl-3|avif\\.dll|mkl_",
    re.I,
)
a.binaries = [t for t in a.binaries if not _DROP.search(t[0])]
a.datas = [t for t in a.datas if not _DROP.search(t[0])]

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    {extra}
    name="{name}",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx={upx},
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
{collect}
'''


def _ui_custom_widget_modules():
    """扫描 ui/*.ui 的 customwidget <header>：uic 运行期动态 import，静态分析扫不到。"""
    mods = []
    ui_dir = os.path.join(ROOT, "ui")
    for fn in sorted(os.listdir(ui_dir)):
        if not fn.endswith(".ui"):
            continue
        with open(os.path.join(ui_dir, fn), "r", encoding="utf-8") as f:
            text = f.read()
        for h in re.findall(r"<header>([^<]+)</header>", text):
            m = h.strip().replace(".h", "").replace("/", ".")
            if m and m not in mods:
                mods.append(m)
    return mods


def _build_python(no_venv):
    """默认在 .buildvenv 隔离环境用 pip wheel 构建（避开 conda MKL，产物与 CI 一致）。"""
    if no_venv:
        return sys.executable
    py = os.path.join(VENV_DIR, "Scripts", "python.exe")
    if not os.path.exists(py):
        print("创建隔离构建环境 .buildvenv …")
        subprocess.run([sys.executable, "-m", "venv", VENV_DIR], check=True)
        subprocess.run([py, "-m", "pip", "install", "--upgrade", "pip", "--quiet",
                        "--disable-pip-version-check"], check=True)
    print("安装/校验构建依赖（pip wheel，含 OpenBLAS 版 numpy）…")
    subprocess.run([py, "-m", "pip", "install", "-r", os.path.join(ROOT, "requirements.txt"),
                    "--quiet", "--disable-pip-version-check"], check=True)
    return py


def _check_qss_assets():
    """style.qss 引用的图标必须存在：未入库时 CI checkout 会缺文件，
    导致云构建产物静默丢图标（本地有磁盘文件却正常），故构建期硬校验。"""
    qss = os.path.join(ROOT, "style.qss")
    with open(qss, "r", encoding="utf-8") as f:
        text = f.read()
    missing = []
    for rel in re.findall(r"url\(@UI_DIR@/([^)]+)\)", text):
        p = os.path.join(ROOT, "ui", rel.replace("/", os.sep))
        if not os.path.isfile(p):
            missing.append("ui/" + rel)
    if missing:
        raise SystemExit("BUILD_FAILED：style.qss 引用的资源缺失（请 git add 提交）：\n  "
                         + "\n  ".join(sorted(set(missing))))


def main():
    ap = argparse.ArgumentParser(description="打包测试记录器为 Windows 可执行文件")
    ap.add_argument("--onedir", action="store_true", help="目录模式（调试用，默认单文件）")
    ap.add_argument("--no-venv", action="store_true", help="用当前解释器环境构建（CI 用）")
    ap.add_argument("--upx", action="store_true", help="启用 UPX 压缩（可能触发杀软误报）")
    ap.add_argument("--name", default=APP_NAME, help="产物名称（默认：测试记录器）")
    ap.add_argument("--app-version", default="",
                    help="注入版本号 X.Y.Z（生成 build_version.py；云构建手动输入用）")
    args = ap.parse_args()

    # 版本注入：云构建/指定版本打包写 build_version.py；本地默认构建清除残留，
    # 保证 exe 内版本与源码 version.py 一致
    ver = args.app_version.strip().lstrip("vV")
    gen = os.path.join(ROOT, "build_version.py")
    if ver:
        if not re.fullmatch(r"\d+\.\d+\.\d+", ver):
            print(f"BUILD_FAILED：版本号须为 X.Y.Z，收到 {ver!r}", file=sys.stderr)
            return 1
        with open(gen, "w", encoding="utf-8") as f:
            f.write(f'__version__ = "{ver}"\n')
        print(f"注入版本号：{ver}")
    elif os.path.exists(gen):
        os.remove(gen)

    py = _build_python(args.no_venv)
    _check_qss_assets()
    ui_mods = _ui_custom_widget_modules()
    for m in ui_mods:
        print(f"hidden-import(ui customwidget): {m}")

    if args.onedir:
        extra = ""
        collect = ("coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=%s, name=%r)"
                   % (str(args.upx), args.name))
    else:
        extra = "a.binaries,\n    a.datas,\n    [],"
        collect = ""
    spec = SPEC_TEMPLATE.format(root=ROOT, ui_mods=ui_mods, name=args.name,
                                upx=str(args.upx), extra=extra, collect=collect)
    spec_path = os.path.join(ROOT, args.name + ".spec")
    with open(spec_path, "w", encoding="utf-8") as f:
        f.write(spec)

    r = subprocess.run([py, "-m", "PyInstaller", "--noconfirm", "--clean",
                        f"--distpath={os.path.join(ROOT, 'dist')}",
                        f"--workpath={os.path.join(ROOT, 'build')}",
                        spec_path])
    if r.returncode != 0:
        print("\nBUILD_FAILED：PyInstaller 退出码", r.returncode, file=sys.stderr)
        return 1

    exe = os.path.join(ROOT, "dist", args.name + (".exe" if os.name == "nt" else ""))
    if not args.onedir and os.path.exists(exe):
        print(f"\nBUILD_OK {exe} ({os.path.getsize(exe) / 1024 / 1024:.1f} MB)")
    elif args.onedir and os.path.isdir(os.path.join(ROOT, "dist", args.name)):
        print(f"\nBUILD_OK {os.path.join(ROOT, 'dist', args.name)}")
    else:
        print("\nBUILD_FAILED：未找到产物", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())