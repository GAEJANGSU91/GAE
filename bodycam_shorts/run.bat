@echo off
cd /d "%~dp0"
title Bodycam Shorts
.venv\Scripts\python.exe shorts.py watch
pause
