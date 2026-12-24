@echo off
"C:\Users\sumana\AppData\Local\Python\bin\python3.exe" "%~dp0main.py"
if errorlevel 1 (
    echo.
    echo [ERROR] HandsFree Laptop Controller exited with an error.
    pause
)
