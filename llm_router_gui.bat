@echo off
setlocal
set "BASE=http://127.0.0.1:11510"
curl -s -o nul "%BASE%/api/version" 2>nul
if errorlevel 1 (
  start "" /min pythonw -X utf8 "%~dp0llm_router.py"
  timeout /t 6 /nobreak >nul
)
start "" "%BASE%/"
