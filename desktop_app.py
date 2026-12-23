"""Taskwright 桌面启动器：PyWebView 窗口 + 后台线程运行 FastAPI。

Windows 打包用 PyInstaller；开发模式可直接 `python desktop_app.py`。
"""

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn
import webview

import taskwright.app as tw_app


def patch_windows_no_console() -> None:
    """打包为 --windowed GUI 后，subprocess 调用 git 等控制台程序会闪黑窗。

    给所有子进程注入 CREATE_NO_WINDOW 标志（仅 Windows）。
    """
    if sys.platform != "win32":
        return
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    orig_init = subprocess.Popen.__init__

    def patched_init(self, *args, creationflags=0, **kwargs):
        orig_init(self, *args, creationflags=creationflags | no_window, **kwargs)

    subprocess.Popen.__init__ = patched_init


def prepare_localized_ui() -> Path | None:
    """使用仓库内置的中文模板 taskwright_zh/templates。

    static 目录从已安装的 taskwright 包复制，保证 htmx/样式与当前版本一致；
    然后让 taskwright.app.create_app 使用本地目录。
    """
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    else:
        base = Path(__file__).resolve().parent

    local_pkg = base / "taskwright_zh"
    if not (local_pkg / "templates" / "base.html").exists():
        return None

    src_static = Path(tw_app.__file__).resolve().parent / "static"
    dst_static = local_pkg / "static"
    if src_static.exists() and not dst_static.exists():
        shutil.copytree(src_static, dst_static)

    tw_app.PACKAGE_DIR = local_pkg
    return local_pkg


def get_default_workspace() -> Path:
    """工作区放用户目录，避免 PyInstaller 临时目录被清理导致数据丢失。"""
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "Taskwright" / "workspace"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_server(host: str, port: int, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def check_git() -> str | None:
    """检测系统 Git 是否可用，返回版本号；不可用返回 None。"""
    git_path = shutil.which("git")
    if not git_path:
        return None
    try:
        result = subprocess.run(
            [git_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None


def main():
    patch_windows_no_console()
    prepare_localized_ui()

    workspace = get_default_workspace()
    workspace.mkdir(parents=True, exist_ok=True)

    git_version = check_git()

    host = "127.0.0.1"
    port = find_free_port()

    # create_app 直接返回 FastAPI 实例；传对象而非模块字符串，
    # 避免 PyInstaller 打包后字符串导入失败。
    app = tw_app.create_app(workspace)

    server_thread = threading.Thread(
        target=uvicorn.run,
        args=(app,),
        kwargs={"host": host, "port": port, "log_level": "warning", "access_log": False},
        daemon=True,
    )
    server_thread.start()

    if not wait_for_server(host, port):
        webview.create_window(
            "Taskwright",
            html="<h2>服务启动失败</h2><p>请检查端口占用或查看日志。</p>",
            width=900,
            height=600,
        )
        webview.start()
        return

    url = f"http://{host}:{port}"
    title = "Taskwright"
    if git_version:
        title += f"  ({git_version})"
    else:
        title += "  (Git 未检测到：本地功能可用，pull/push 不可用)"

    webview.create_window(
        title,
        url,
        width=1440,
        height=900,
        min_size=(1000, 650),
        text_select=True,
    )

    webview.start()


if __name__ == "__main__":
    main()
