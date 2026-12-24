import base64
import io
import json
from typing import Tuple

from PIL import ImageGrab
import requests


VISION_MODELS = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
)


def locate_screen_target(
    target_desc: str,
    gemini_api_key: str,
    screen_w: int,
    screen_h: int,
) -> Tuple[bool, int, int, str]:
    """Capture a desktop screenshot and ask Gemini Vision for (x, y) of target_desc.

    Returns (found, pixel_x, pixel_y, spoken_message).
    """
    if not gemini_api_key:
        return False, 0, 0, "I need a Gemini API key in dot env to see items on your screen."

    try:
        shot = ImageGrab.grab(all_screens=False)
        resized = shot.resize((960, 540))
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=75)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as exc:
        return False, 0, 0, f"Could not capture the screen: {type(exc).__name__}."

    prompt = (
        f"The user wants to click or select: '{target_desc}'.\n"
        "Look at this desktop screenshot. Ignore the small 'HandsFree Laptop Controller' webcam "
        "preview window in the bottom-right corner.\n"
        "Return ONLY JSON with keys:\n"
        "- found: boolean (true ONLY if you clearly see that button, profile, icon, tab, or text)\n"
        "- x: integer 0..1000 (horizontal center of target, 0=left, 1000=right)\n"
        "- y: integer 0..1000 (vertical center of target, 0=top, 1000=bottom)\n"
        "- reply: concise 1-sentence confirmation if found, or why you cannot find it if false."
    )

    headers = {"x-goog-api-key": gemini_api_key}
    payload = {
        "contents": [
            {
                "parts": [
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                    {"text": prompt},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
    }

    last_err = "Vision service unavailable."
    for model in VISION_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=12.0)
            if resp.status_code in (404, 429, 503):
                last_err = f"Vision HTTP {resp.status_code}."
                continue
            resp.raise_for_status()
            raw_json = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            data = json.loads(raw_json)
            found = bool(data.get("found", False))
            reply = str(data.get("reply", "")).strip()
            if not found:
                return False, 0, 0, reply or f"I could not find {target_desc} on the screen."
            nx = max(0, min(1000, int(data.get("x", 500))))
            ny = max(0, min(1000, int(data.get("y", 500))))
            px = int((nx / 1000.0) * max(1, screen_w - 1))
            py = int((ny / 1000.0) * max(1, screen_h - 1))
            return True, px, py, reply or f"Clicking {target_desc}."
        except Exception as exc:
            last_err = f"Vision error: {type(exc).__name__}."
    return False, 0, 0, f"I could not find {target_desc} right now ({last_err})."
