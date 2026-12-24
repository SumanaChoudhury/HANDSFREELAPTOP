@echo off
title Fluffy - Voice Assistant (No Camera)
"C:\Users\sumana\AppData\Local\Python\bin\python3.exe" "%~dp0main.py" --no-camera
if errorlevel 1 (
    echo.
    echo [ERROR] Fluffy exited with an error.
    pause
)
