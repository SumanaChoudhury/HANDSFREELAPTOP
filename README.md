# HandsFree Laptop Controller

Control your Windows laptop hands-free using **webcam hand gestures** and **voice commands** (with optional Gemini AI natural-language support).

## Features
- **Air Mouse & Hand Gestures** powered by OpenCV and MediaPipe (`models/hand_landmarker.task`).
- **Voice Commands** via microphone (local rules work out of the box, no API key required).
- **Optional Gemini AI Mode** by adding your own `GEMINI_API_KEY` to a `.env` file.
- **Calibration & Teaching Modes** (`--calibrate`, `--teach`) saving ROI bounds to `calibration.json`.
- **Voice-Only Mode** (`--no-camera`) when you want to run without the webcam.

## Option 1: Run the Windows App (`.exe`)
1. Download the latest zip from the **Releases** page of this repository.
2. Extract the entire folder (do **not** move only the `.exe` out of its folder).
3. *(Optional)* Copy `.env.example` to `.env` in the same folder as `HandsFreeLaptop.exe` and add your `GEMINI_API_KEY`.
4. Double-click `HandsFreeLaptop.exe`.

## Option 2: Run from Source (Python on Windows)
1. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
2. *(Optional)* Copy `.env.example` to `.env` and set your `GEMINI_API_KEY`:
   ```powershell
   copy .env.example .env
   ```
3. Run the controller:
   ```powershell
   python main.py
   ```

### Useful Flags
| Flag | Description |
| --- | --- |
| `--no-camera` | Run as a voice-only assistant |
| `--no-voice` | Disable voice recognition |
| `--no-tts` | Disable spoken voice replies |
| `--calibrate` | Start camera ROI calibration |
| `--teach` | Start teaching session |

## Build the `.exe` Yourself (PyInstaller)
```powershell
pip install pyinstaller
python -m PyInstaller --noconfirm --clean --onedir --console --name HandsFreeLaptop `
  --add-data "models/hand_landmarker.task;models" `
  --collect-all mediapipe --hidden-import mediapipe.tasks.c `
  --collect-submodules urllib3 --collect-data certifi `
  --hidden-import urllib3.util.url --hidden-import urllib3.fields `
  --exclude-module torch --exclude-module torchvision --exclude-module pyarrow `
  --exclude-module scipy --exclude-module pandas --exclude-module lxml `
  --exclude-module zmq --exclude-module IPython --exclude-module jupyter `
  --exclude-module notebook --exclude-module ipykernel --exclude-module traitlets `
  --exclude-module sympy --exclude-module pytest --exclude-module tkinter `
  main.py
```
The compiled application will be created at `dist\HandsFreeLaptop\HandsFreeLaptop.exe`. Copy `calibration.json` and `.env.example` next to the `.exe`, then zip the entire `dist\HandsFreeLaptop` folder to share or upload as a GitHub Release.

## Security Note
Never commit your `.env` file or share your `GEMINI_API_KEY`. The `.gitignore` file already excludes `.env`, `build/`, and `dist/`.
