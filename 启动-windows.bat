@echo off
REM 双击启动「企业知识库平台」(Windows)。
REM  - 用本地 kb-workspace(不被 .env 里 KB_WORKSPACE=/srv/... 覆盖)
REM  - 自动挑装了依赖的 Python(项目 .venv -> py -3 -> python)
setlocal
cd /d "%~dp0"
if not defined KB_WORKSPACE set "KB_WORKSPACE=%CD%\kb-workspace"

set "PY="
if exist ".venv\Scripts\python.exe" ( ".venv\Scripts\python.exe" -c "import fastapi" >nul 2>&1 && set "PY=.venv\Scripts\python.exe" )
if not defined PY ( py -3 -c "import fastapi" >nul 2>&1 && set "PY=py -3" )
if not defined PY ( python -c "import fastapi" >nul 2>&1 && set "PY=python" )
if not defined PY (
  echo [X] 没找到装了依赖的 Python。先建环境:
  echo     py -3 -m venv .venv ^&^& .venv\Scripts\activate ^&^& pip install -r requirements.txt ^&^& pip install -e .
  pause
  exit /b 1
)

echo ^> 启动知识库平台   Python: %PY%
echo   工作区: %KB_WORKSPACE%
echo   打开 http://127.0.0.1:8000    (停止: Ctrl+C)
start "" "http://127.0.0.1:8000"
%PY% -m kb.cli serve --host 127.0.0.1 --port 8000
pause
