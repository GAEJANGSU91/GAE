@echo off
cd /d "%~dp0"
rem Drag a video file onto this file. Nothing is uploaded.
.venv\Scripts\python.exe shorts.py test "%~1"
pause
