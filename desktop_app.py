"""Taskwright 桌面启动器：PyWebView 窗口 + 后台线程运行 FastAPI。

Windows 打包用 PyInstaller；开发模式可直接 `python desktop_app.py`。
"""

import os
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path

from fastapi import Form
from fastapi.responses import HTMLResponse
import uvicorn
import webview

import taskwright.app as tw_app
import taskwright.models as tw_models
import taskwright.render as tw_render
import taskwright.task_store as tw_store

APP_STATE = {"quit": False, "tray_ok": False}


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


def patch_taskwright_statuses() -> None:
    """新增「测试中」(testing) 任务状态。

    TaskStatus 是 pydantic Literal，需要改写字段 annotation 并重建模型校验；
    STATUSES 列表与 taskwright.app 内的引用是同一对象，insert 后看板列、
    状态下拉等会同步包含新状态。
    """
    from typing import Literal

    new_literal = Literal["backlog", "working", "blocked", "testing", "done"]
    tw_models.TaskStatus = new_literal
    field = tw_models.Task.model_fields["status"]
    field.annotation = new_literal
    tw_models.Task.model_rebuild(force=True)

    tw_render.STATUSES.insert(3, "testing")
    tw_render.STATUS_ORDER["testing"] = 2.5


EXTRA_CSS_MARKER = "/* taskwright-zh: custom styles */"
EXTRA_CSS = """/* taskwright-zh: custom styles */
:root { --testing: #8b5cf6; }
.status-pill.testing { background: var(--testing); }
.cal-task.testing { background: var(--testing); }
.task-card.testing { border-left: 5px solid var(--testing); }
.timeline-bar.testing { background: var(--testing); }
.dep-status.testing { color: var(--testing); }
.achievement-note {
  width: 100%;
  margin: 4px 0 6px;
  border: 1px solid var(--border, #d0d7e2);
  border-radius: 6px;
  padding: 6px 8px;
  font-size: 12px;
  resize: vertical;
}
"""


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

    dst_css = dst_static / "app.css"
    if dst_css.exists() and EXTRA_CSS_MARKER not in dst_css.read_text(encoding="utf-8"):
        with dst_css.open("a", encoding="utf-8") as fh:
            fh.write(EXTRA_CSS)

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


def patch_calendar_spans() -> None:
    """日历按任务时间区间显示：开始日到截止日的每一天都出现任务色块。

    原版只把任务放在锚点日（截止日优先）。这里先调用原版拿到月网格骨架，
    再用区间覆盖关系重填每天的任务；设置了日期筛选时只在筛选范围内显示。
    """
    orig_build = tw_render.build_calendar
    parse_date = tw_render.parse_date

    def build_calendar_spans(tasks, date_from="", date_to="", focus_month=None, focus_year=None):
        result = orig_build(tasks, date_from, date_to, focus_month, focus_year)

        spans = []
        for task in tasks:
            start = parse_date(task.start_date)
            due = parse_date(task.due_date)
            if not start and not due:
                continue
            spans.append((start or due, due or start, task))

        # 原版 in_range 按锚点事件（截止日）min/max 计算，会把跨度前半段标为灰显日。
        # 未设置日期筛选时，按完整区间跨度扩展显示范围；有筛选时保持筛选范围。
        if date_from or date_to:
            lo, hi = result["start"], result["end"]
        elif spans:
            lo = min(result["start"], min(s for s, _, _ in spans)) if result["start"] else min(s for s, _, _ in spans)
            hi = max(result["end"], max(e for _, e, _ in spans)) if result["end"] else max(e for _, e, _ in spans)
            result["start"], result["end"] = lo, hi
        else:
            lo, hi = result["start"], result["end"]

        for week in result["weeks"]:
            for day in week:
                in_range = lo <= day["date"] <= hi
                day["in_range"] = in_range
                day["tasks"] = [
                    task for span_start, span_end, task in spans
                    if span_start <= day["date"] <= span_end and in_range
                ]
        return result

    tw_render.build_calendar = build_calendar_spans
    # taskwright.app 在模块导入时绑定了原函数，需要同步替换其命名空间引用
    tw_app.build_calendar = build_calendar_spans


def patch_json_export(workspace: Path) -> None:
    """JSON 导出补充 notes / checklist / 里程碑归属。

    原版导出只有标题、摘要、描述等字段，日常在备注里记录的进展、数据、
    结果带不出来；年终把导出 JSON 交给 AI 做总结时这些是核心素材。
    """
    orig_export = tw_render.tasks_to_jsonantt

    def export_with_details(tasks, **kwargs):
        result = orig_export(tasks, **kwargs)

        notes_by_id = {t.id: t.notes for t in tasks if t.notes}
        checklist_by_id = {t.id: t.checklist for t in tasks if t.checklist}
        milestone_by_task = {}
        for ms in tw_store.load_all_milestones(workspace):
            for task_id in ms.task_ids:
                milestone_by_task.setdefault(task_id, []).append(ms.title)

        for layer in result["tasks"]:
            for entry in layer["tasks"]:
                task_id = entry["id"]
                if task_id in notes_by_id:
                    entry["notes"] = [
                        {"created_at": n.created_at, "body": n.body} for n in notes_by_id[task_id]
                    ]
                if task_id in checklist_by_id:
                    entry["checklist"] = [
                        {"text": i.text, "done": i.done} for i in checklist_by_id[task_id]
                    ]
                if task_id in milestone_by_task:
                    entry["milestones"] = milestone_by_task[task_id]
        return result

    tw_render.tasks_to_jsonantt = export_with_details
    # taskwright.app 导入时绑定了原函数，需同步替换其命名空间引用
    tw_app.tasks_to_jsonantt = export_with_details


def patch_filter_notes() -> None:
    """全局搜索覆盖备注和清单内容。

    原版关键词只匹配标题/摘要/描述/标签；这里补充备注正文和清单项，
    让平时记在备注里的成果也能被搜到。
    """
    orig_filter = tw_render.filter_tasks

    def filter_with_notes(tasks, projects=None, date_from="", date_to="", q=""):
        base_result = orig_filter(tasks, projects, date_from, date_to, q)
        needle = (q or "").strip().lower()
        if not needle:
            return base_result

        # 项目/日期筛选不变（q 置空复用原版逻辑得到候选集），
        # 在候选集中追加备注/清单命中的任务，保持原有排序。
        superset = orig_filter(tasks, projects, date_from, date_to, "")
        base_ids = {t.id for t in base_result}
        return [
            t for t in superset
            if t.id in base_ids
            or needle in " ".join(
                [n.body for n in t.notes] + [i.text for i in t.checklist]
            ).lower()
        ]

    tw_render.filter_tasks = filter_with_notes
    tw_app.filter_tasks = filter_with_notes


def add_custom_routes(app, workspace: Path) -> None:
    """完成任务前提醒记录成果：带备注字段的新完成端点。"""

    @app.post("/zh/complete/{task_id}")
    async def complete_with_achievement(task_id: str, achievement_note: str = Form("")):
        task = tw_store.load_task(workspace, task_id)
        note_text = achievement_note.strip()
        if note_text:
            task.notes.append(tw_models.Note(body="✅ 成果：" + note_text))
        if task.status != "done":
            task.status = "done"
            task.percent_complete = 100
            if not task.completed_date:
                task.completed_date = date.today().isoformat()
        tw_store.save_task(workspace, task)
        return HTMLResponse("", headers={"HX-Redirect": "/"})


def get_app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "Taskwright"


def load_window_state() -> dict:
    try:
        return json.loads((get_app_data_dir() / "window_state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_window_state(**values) -> None:
    state = load_window_state()
    state.update(values)
    try:
        get_app_data_dir().mkdir(parents=True, exist_ok=True)
        (get_app_data_dir() / "window_state.json").write_text(
            json.dumps(state), encoding="utf-8"
        )
    except OSError:
        pass


def make_tray_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 60, 60), fill=(46, 111, 216, 255))
    draw.line((18, 34, 28, 44), fill="white", width=6)
    draw.line((28, 44, 46, 22), fill="white", width=6)
    return image


def start_tray(window) -> None:
    """系统托盘：关闭窗口时最小化到托盘，托盘菜单可恢复或退出。"""
    import pystray

    def show_window(icon, item):
        window.show()

    def quit_app(icon, item):
        APP_STATE["quit"] = True
        icon.stop()
        window.destroy()

    menu = pystray.Menu(
        pystray.MenuItem("显示窗口", show_window, default=True),
        pystray.MenuItem("退出", quit_app),
    )
    icon = pystray.Icon("Taskwright", make_tray_image(), "Taskwright", menu)
    threading.Thread(target=icon.run, daemon=True).start()
    APP_STATE["tray_ok"] = True


def main():
    patch_windows_no_console()
    patch_taskwright_statuses()
    patch_calendar_spans()
    patch_filter_notes()
    prepare_localized_ui()

    # pywebview 默认拦截下载（导出 CSV/JSON 无反应），开启后弹系统"另存为"对话框
    webview.settings["ALLOW_DOWNLOADS"] = True

    workspace = get_default_workspace()
    workspace.mkdir(parents=True, exist_ok=True)
    patch_json_export(workspace)

    git_version = check_git()

    host = "127.0.0.1"
    port = find_free_port()

    # create_app 直接返回 FastAPI 实例；传对象而非模块字符串，
    # 避免 PyInstaller 打包后字符串导入失败。
    app = tw_app.create_app(workspace)
    add_custom_routes(app, workspace)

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

    state = load_window_state()
    # 恢复的位置可能因显示器变更跑到屏幕外，钳制到主屏范围内
    try:
        screen = webview.screens[0]
        if state.get("x") is not None:
            state["x"] = max(0, min(state["x"], screen.width - 200))
        if state.get("y") is not None:
            state["y"] = max(0, min(state["y"], screen.height - 100))
    except Exception:
        state.pop("x", None)
        state.pop("y", None)

    window = webview.create_window(
        title,
        url,
        width=state.get("width", 1440),
        height=state.get("height", 900),
        x=state.get("x"),
        y=state.get("y"),
        min_size=(1000, 650),
        text_select=True,
    )

    # 记录窗口位置和大小，下次启动恢复
    window.events.resized += lambda w, h: save_window_state(width=w, height=h)
    window.events.moved += lambda x, y: save_window_state(x=x, y=y)

    # 关闭窗口 → 最小化到托盘；托盘"退出"才真正退出
    def on_closing(win):
        if APP_STATE["quit"] or not APP_STATE["tray_ok"]:
            return None
        win.hide()
        return False

    window.events.closing += on_closing

    try:
        start_tray(window)
    except Exception:
        APP_STATE["tray_ok"] = False  # 托盘不可用时保持原有关闭即退出行为

    webview.start()


if __name__ == "__main__":
    main()
