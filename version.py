"""版本号与更新源（单一来源）。

- 源码运行 / 默认本地打包：__version__ = 1.0.0
- 云构建 / 指定版本打包：build_exe.py --app-version X.Y.Z 生成 build_version.py 覆盖
"""
import os

try:  # 构建期注入的版本（gitignore，不入库）
    from build_version import __version__ as _built
except ImportError:
    _built = None

__version__ = _built or "1.0.0"

GITHUB_OWNER = "wangke956"
GITHUB_REPO = "Test-Record"
RELEASES_PAGE = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases"
# TESTREC_UPDATE_API 仅供本地/自检指向模拟服务，正常启动走 GitHub
LATEST_API = os.environ.get(
    "TESTREC_UPDATE_API",
    f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest")
EXE_NAME = "测试记录器.exe"