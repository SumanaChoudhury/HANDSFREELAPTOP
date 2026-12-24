@echo off
setlocal
echo Opening Google AI Studio so you can copy your free Gemini API key...
start "" "https://aistudio.google.com/apikey"
echo.
set /p "GKEY=Paste your GEMINI_API_KEY here and press Enter: "
if "%GKEY%"=="" (
    echo No key entered. Exiting.
    pause
    exit /b 1
)
> "%~dp0.env" echo GEMINI_API_KEY=%GKEY%
echo.
echo Saved to .env! Starting HandsFree Laptop Controller with Gemini AI...
call "%~dp0run.bat"
