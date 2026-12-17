@echo off
setlocal
set "PLUGIN_DIR=%~dp0.."
if exist "%PLUGIN_DIR%\.venv\Scripts\python.exe" (
    "%PLUGIN_DIR%\.venv\Scripts\python.exe" "%~dp0pre_tool_use.py"
    exit /b %errorlevel%
)
python "%~dp0pre_tool_use.py"
exit /b %errorlevel%
