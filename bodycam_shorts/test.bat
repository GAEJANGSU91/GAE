@echo off
cd /d "%~dp0"
rem Drag one or more video files onto this file. Nothing is uploaded.
.venv\Scripts\python.exe shorts.py test %*
pause
