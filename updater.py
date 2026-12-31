"""启动更新检查：GitHub Releases latest → 仅在有新版时提醒 → 下载 exe → 替换重启。

- 检查/下载均在后台 QThread，不阻塞 UI；无新版或网络失败 => 静默（仅日志）
- 手动检查（侧边栏按钮）任何结果都给反馈
- 源码运行（非冻结）：发现新版只打开 Releases 页（源码用 git pull 更新）
- --smoke-update：自检入口，跳过对话框直走 下载→替换→重启 链路
"""
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser

from PyQt6.QtCore import QObject, QThread, pyqtSignal, Qt
from PyQt6.QtWidgets import QApplication, QMessageBox, QProgressDialog

from app_config import BASE_DIR
from version import __version__, LATEST_API, RELEASES_PAGE, EXE_NAME

_SELF_TEST = "--smoke-update" in sys.argv
_UA = {"User-Agent": f"TestRecorder/{__version__}",
       "Accept": "application/vnd.github+json"}


def parse_version(text):
    """v1.2.3 / 1.2.3-beta.1 -> (1, 2, 3)；预发布/构建后缀截断；无法解析返回 None。"""
    if not text:
        return None
    s = re.split(r"[-+~]", str(text).strip().lstrip("vV"), 1)[0]
    parts = s.split(".")
    if not 1 <= len(parts) <= 4 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def is_newer(remote, current):
    a, b = parse_version(remote), parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


class _CheckThread(QThread):
    ok = pyqtSignal(object)
    fail = pyqtSignal(str)

    def run(self):
        try:
            req = urllib.request.Request(LATEST_API, headers=_UA)
            with urllib.request.urlopen(req, timeout=10) as r:
                rel = json.loads(r.read().decode("utf-8"))
            self.ok.emit(rel if isinstance(rel, dict) else None)
        except urllib.error.HTTPError as e:
            if e.code == 404:  # 仓库尚无任何 Release：等同无新版
                self.ok.emit(None)
            else:
                self.fail.emit(f"HTTP {e.code}")
        except Exception as e:
            self.fail.emit(str(e))


class _DownloadThread(QThread):
    progress = pyqtSignal(int, int)  # 已下载字节, 总字节(-1 未知)
    ok = pyqtSignal(str)
    fail = pyqtSignal(str)

    def __init__(self, url, dest, parent=None):
        super().__init__(parent)
        self._url, self._dest = url, dest
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        tmp = self._dest + ".part"
        try:
            req = urllib.request.Request(self._url, headers=_UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                total = int(r.headers.get("Content-Length") or -1)
                done = 0
                with open(tmp, "wb") as f:
                    while True:
                        if self._cancel:
                            raise InterruptedError("用户取消")
                        chunk = r.read(512 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        self.progress.emit(done, total)
            os.replace(tmp, self._dest)
            self.ok.emit(self._dest)
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            self.fail.emit(str(e))


class Updater(QObject):
    """挂在主窗上的更新编排器：检查 → 提醒 → 下载 → 替换重启。"""

    def __init__(self, window):
        super().__init__(window)
        self._win = window
        self._check = None
        self._dl = None
        self._prog = None

    # ---------------- 检查 ---------------- #
    def check_startup(self):
        self._start_check(manual=False)

    def check_manual(self):
        self._start_check(manual=True)

    def _start_check(self, manual):
        if self._check is not None and self._check.isRunning():
            return
        self._check = _CheckThread(self)
        self._check.ok.connect(lambda rel: self._on_release(rel, manual))
        self._check.fail.connect(lambda msg: self._on_check_fail(msg, manual))
        self._check.start()

    def _on_check_fail(self, msg, manual):
        print(f"[update] 检查失败：{msg}", flush=True)
        if manual:
            QMessageBox.warning(self._win, "检查更新", f"无法连接更新服务器：\n{msg}")

    def _on_release(self, rel, manual):
        if rel is None:
            print("[update] 仓库尚未发布 Release", flush=True)
            if manual:
                QMessageBox.information(self._win, "检查更新", "尚未发布任何 Release，暂无可用更新。")
            return
        tag = rel.get("tag_name") or ""
        if not is_newer(tag, __version__):
            print(f"[update] 已是最新（当前 v{__version__}，远端 {tag or '未知'}）", flush=True)
            if manual:
                QMessageBox.information(self._win, "检查更新", f"已是最新版本 v{__version__}。")
            return
        asset = next((a for a in rel.get("assets") or []
                      if str(a.get("name", "")).lower().endswith(".exe")), None)
        if asset is None:
            print(f"[update] 新版 {tag} 无 exe 资产", flush=True)
            if manual:
                QMessageBox.information(self._win, "检查更新",
                                        f"新版本 {tag} 没有可安装的 exe 资产，请到 Releases 页查看。")
            return
        print(f"[update] 发现新版本 {tag}（当前 v{__version__}）", flush=True)
        if _SELF_TEST:
            self._begin_download(asset)
            return
        if not getattr(sys, "frozen", False):
            box = QMessageBox.question(
                self._win, "发现新版本",
                f"发现新版本 {tag}（当前 v{__version__}）。\n源码运行请用 git pull 更新。\n是否打开 Releases 页？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if box == QMessageBox.StandardButton.Yes:
                webbrowser.open(RELEASES_PAGE)
            return
        size_mb = (asset.get("size") or 0) / 1048576
        notes = (rel.get("body") or "").strip()
        box = QMessageBox(self._win)
        box.setWindowTitle("发现新版本")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(f"发现新版本 {tag}（当前 v{__version__}，约 {size_mb:.1f} MB）。")
        box.setInformativeText(notes[:600] + ("…" if len(notes) > 600 else "")
                               if notes else "更新内容见 Releases 页。")
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.button(QMessageBox.StandardButton.Yes).setText("下载并更新")
        box.button(QMessageBox.StandardButton.No).setText("暂不")
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() == QMessageBox.StandardButton.Yes:
            self._begin_download(asset)

    # ---------------- 下载 ---------------- #
    def _begin_download(self, asset):
        if self._dl is not None and self._dl.isRunning():
            return
        url = asset.get("browser_download_url")
        if not url:
            return
        dest = os.path.join(BASE_DIR, "_update_new.exe")
        self._dl = _DownloadThread(url, dest, self)
        if not _SELF_TEST:
            self._prog = QProgressDialog("下载新版本…", "取消", 0, 100, self._win)
            self._prog.setWindowTitle("下载更新")
            self._prog.setWindowModality(Qt.WindowModality.WindowModal)
            self._prog.setMinimumDuration(0)
            self._prog.setAutoClose(False)
            self._prog.setAutoReset(False)
            self._prog.canceled.connect(self._dl.cancel)
            self._dl.progress.connect(self._on_progress)
        self._dl.ok.connect(self._on_downloaded)
        self._dl.fail.connect(self._on_download_fail)
        self._dl.start()

    def _on_progress(self, done, total):
        if self._prog is None:
            return
        if total > 0:
            self._prog.setRange(0, 100)
            self._prog.setValue(int(done * 100 / total))
        else:
            self._prog.setRange(0, 0)
        self._prog.setLabelText(f"下载新版本… {done / 1048576:.1f} MB")

    def _close_prog(self):
        if self._prog is not None:
            self._prog.close()
            self._prog = None

    def _on_download_fail(self, msg):
        self._close_prog()
        print(f"[update] 下载失败：{msg}", flush=True)
        if _SELF_TEST:
            print("SMOKE_UPDATE_FAIL download", flush=True)
            QApplication.exit(1)
        else:
            QMessageBox.warning(self._win, "下载更新", f"下载失败：\n{msg}")

    def _on_downloaded(self, path):
        self._close_prog()
        try:
            with open(path, "rb") as f:
                magic = f.read(2)
            size = os.path.getsize(path)
        except OSError as e:
            self._on_download_fail(str(e))
            return
        if magic != b"MZ" or size < 1048576:
            try:
                os.remove(path)
            except OSError:
                pass
            self._on_download_fail("下载内容不是有效的 exe 安装包")
            return
        if _SELF_TEST:
            print(f"SMOKE_UPDATE_OK downloaded {size / 1048576:.1f} MB", flush=True)
            self._apply_update(path)
            return
        box = QMessageBox.question(
            self._win, "下载完成",
            f"新版本已下载（{size / 1048576:.1f} MB）。\n立即重启完成更新？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if box == QMessageBox.StandardButton.Yes:
            self._apply_update(path)
        else:
            try:
                os.remove(path)
            except OSError:
                pass

    # ---------------- 替换重启 ---------------- #
    def _apply_update(self, new_path):
        """单文件 exe 无法覆盖自身：交脱离 bat 等本进程退出后替换并重启。

        bat 内容纯 ASCII：中文 exe 名经 Unicode 参数 %2 传入（cmd 参数走
        CreateProcessW，不受代码页影响）；bat 若写中文需 GBK 代码页匹配，易错。
        """
        bat = os.path.join(BASE_DIR, "_apply_update.bat")
        script = (
            "@echo off\r\n"
            ":wait\r\n"
            "tasklist /fi \"PID eq %1\" /nh 2>nul | find \"%1\" >nul\r\n"
            "if not errorlevel 1 (\r\n"
            "  ping -n 2 127.0.0.1 >nul\r\n"
            "  goto wait\r\n"
            ")\r\n"
            "move /y \"%~dp0_update_new.exe\" \"%~dp0%~2\" >nul\r\n"
            "if errorlevel 1 (\r\n"
            "  echo UPDATE FAILED: cannot replace exe, permission? Replace manually.\r\n"
            "  pause\r\n"
            "  exit /b 1\r\n"
            ")\r\n"
            "start \"\" \"%~dp0%~2\"\r\n"
            "(goto) 2>nul & del \"%~f0\"\r\n"
        )
        try:
            with open(bat, "w", encoding="ascii", newline="") as f:
                f.write(script)
            # CREATE_NO_WINDOW：隐藏控制台。cmd 批处理在无控制台（DETACHED_PROCESS）
            # 下不执行；隐藏控制台既不闪黑框又能跑 bat，且不随本进程退出而死
            subprocess.Popen(["cmd.exe", "/c", bat, str(os.getpid()), EXE_NAME],
                             creationflags=0x08000000,
                             close_fds=True, cwd=BASE_DIR)
        except Exception as e:
            print(f"[update] 启动替换脚本失败：{e}", flush=True)
            if _SELF_TEST:
                print("SMOKE_UPDATE_FAIL apply", flush=True)
                QApplication.exit(1)
            return
        # 等后台线程收尾，避免退出时 QThread 仍在跑被析构导致 qFatal
        for t in (self._dl, self._check):
            if t is not None:
                t.wait(3000)
        print("[update] 重启以完成更新…", flush=True)
        self._win.close()