@echo off
setlocal
chcp 65001 >nul
title Spotifree
set "ROOT=%~dp0"
if exist "%ROOT%.venv\Scripts\python.exe" (
    "%ROOT%.venv\Scripts\python.exe" "%ROOT%app.py" %*
) else (
    echo Virtual environment not found. Run:
    echo   python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    pause
)
