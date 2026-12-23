@echo off
rem Taskwright Windows 打包脚本：在 Windows 机器上、仓库根目录执行。
rem 前置条件：已安装 Python 3.11 或 3.12（打包机需要，用户机器不需要 Python）。

setlocal
cd /d "%~dp0"

rem 优先用 py 启动器（Windows 官方安装包默认注册），其次 python
set "PY=python"
where python >nul 2>nul || set "PY=py -3"
where py >nul 2>nul || (
  if "%PY%"=="py -3" (
    echo 未找到 Python。请安装 Python 3.11 或 3.12 并勾选 "Add python.exe to PATH"。
    exit /b 1
  )
)

if not exist .venv (
  echo [1/3] 创建虚拟环境...
  %PY% -m venv .venv || goto :error
)

call .venv\Scripts\activate.bat

echo [2/3] 安装依赖...
python -m pip install -U pip || goto :error
python -m pip install -r requirements-desktop.txt || goto :error

echo [3/3] PyInstaller 打包（onedir 模式）...
pyinstaller ^
  --name Taskwright ^
  --windowed ^
  --onedir ^
  --add-data "taskwright_zh;taskwright_zh" ^
  --collect-all taskwright ^
  --collect-all webview ^
  --collect-all uvicorn ^
  --collect-all fastapi ^
  --collect-all pydantic ^
  desktop_app.py || goto :error

echo.
echo 打包完成：dist\Taskwright\Taskwright.exe
echo 请运行并验证：窗口打开、页面加载、任务保存、Git 功能。
goto :eof

:error
echo 打包失败，请检查上方错误信息。
exit /b 1
