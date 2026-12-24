from dataclasses import dataclass
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Dict, Optional, Tuple
import urllib.parse
import webbrowser
import winreg

import requests

from file_ops import FileManager, resolve_known_folder
from gesture_engine import GestureEngine
from screen_vision import locate_screen_target
from win_input import WinInput


ALLOWED_APPS: Dict[str, str] = {
    "word": "WINWORD.EXE",
    "microsoft word": "WINWORD.EXE",
    "ms word": "WINWORD.EXE",
    "wordpad": "write.exe",
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "file explorer": "explorer.exe",
    "explorer": "explorer.exe",
    "files": "explorer.exe",
    "google chrome": "chrome.exe",
    "chrome": "chrome.exe",
    "microsoft edge": "msedge.exe",
    "edge": "msedge.exe",
    "vscode": "code.cmd",
    "vs code": "code.cmd",
    "code": "code.cmd",
    "antigravity": r"%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe",
    "anti gravity": r"%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe",
    "camera": "microsoft.windows.camera:",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "powershell": "powershell.exe",
    "command prompt": "cmd.exe",
    "cmd": "cmd.exe",
    "task manager": "taskmgr.exe",
    "clock": "ms-clock:",
    "microsoft store": "ms-windows-store:",
    "store": "ms-windows-store:",
    "whatsapp": "whatsapp:",
    "settings": "ms-settings:",
}

ALLOWED_URLS: Dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "github": "https://github.com",
    "chatgpt": "https://chatgpt.com",
}

DICTATION_APPS = ("microsoft word", "ms word", "word", "wordpad", "notepad")

GEMINI_SYSTEM_PROMPT = """You are a friendly hands-free laptop voice assistant & command router.
Convert the user's spoken request into ONE JSON object with keys:
- "action": one of [
  "zoom_in", "zoom_out", "zoom_percent", "zoom_delta_percent", "scroll_up", "scroll_down", "scroll_top", "scroll_bottom",
  "click", "double_click", "right_click", "click_on_screen",
  "press_start", "show_desktop", "take_screenshot", "open_screenshot", "change_wallpaper",
  "open_camera", "close_camera", "minimize", "maximize", "close_tab", "close_window",
  "switch_window", "new_tab", "refresh", "refresh_desktop", "go_back", "go_forward",
  "volume_up", "volume_down", "volume_percent", "volume_mute", "media_toggle",
  "sleep_gestures", "wake_gestures", "type_text", "start_dictation", "stop_dictation",
  "press_enter", "press_escape", "press_space", "backspace", "delete_last_word",
  "copy", "paste", "cut", "undo", "select_all", "save", "find",
  "open_folder", "open_file", "rename_item", "delete_item", "file_copy_paste", "file_stage", "file_paste", "create_folder", "undo_file_op",
  "open_app", "open_url", "search_web", "search_youtube", "chat_reply", "cannot_do"
]
- "arg": string payload (for file ops use JSON-encoded or pipe-separated fields as described:
  rename_item: "old|new|src_folder";
  file_copy_paste: "op|name|src_folder|dest_folder" where op is copy or cut;
  file_stage: "op|name|src_folder";
  file_paste: "dest_folder";
  delete_item: "name|src_folder";
  open_file: "name|src_folder";
  open_folder: "folder_name";
  create_folder: "folder_name|parent_folder";
  start_dictation: app name like "word" or "notepad" or "";
  zoom_percent: "150"; zoom_delta_percent: "+20" or "-20";
  open_app in [word,notepad,wordpad,calculator,paint,file explorer,google chrome,microsoft edge,vs code,antigravity,camera,terminal,powershell,task manager,clock,microsoft store,whatsapp,settings];
  else simple string or "")
- "note": very short 2-5 word summary
- "reply": natural 1-sentence spoken response.

Use "click_on_screen" whenever the user asks to select/click/press/choose a visible UI element, Chrome profile, button, icon, or link on screen.
Use "chat_reply" when the user asks a general knowledge question.
Use "cannot_do" whenever the request is impossible, unsafe, or unsupported on this laptop, and explain briefly in "reply".
Return ONLY raw JSON, no markdown."""


GEMINI_MODELS = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.5-flash-lite",
)

WINDOW_HINT_ALIASES: Dict[str, str] = {
    "youtube": "youtube",
    "google chrome": "chrome",
    "google": "google",
    "gmail": "gmail",
    "github": "github",
    "chrome": "chrome",
    "microsoft edge": "edge",
    "edge": "edge",
    "microsoft word": "word",
    "ms word": "word",
    "wordpad": "wordpad",
    "word": "word",
    "notepad": "notepad",
    "calculator": "calculator",
    "calc": "calculator",
    "paint": "paint",
    "file explorer": "explorer",
    "explorer": "explorer",
    "whatsapp": "whatsapp",
    "vs code": "visual studio code",
    "vscode": "visual studio code",
    "antigravity": "antigravity",
    "anti gravity": "antigravity",
    "camera": "camera",
    "terminal": "terminal",
    "powershell": "powershell",
    "command prompt": "command prompt",
    "cmd": "cmd",
    "task manager": "task manager",
    "clock": "clock",
}

DICTATION_PUNCTUATION: Dict[str, str] = {
    "full stop": ".",
    "period": ".",
    "dot": ".",
    "comma": ",",
    "question mark": "?",
    "exclamation mark": "!",
    "exclamation point": "!",
    "colon": ":",
    "semicolon": ";",
    "semi colon": ";",
}


@dataclass
class VoiceCommand:
    action: str
    arg: str = ""
    note: str = ""
    reply: str = ""
    target_hint: str = ""
    source: str = "local"  # "local" or "gemini"
    raw_text: str = ""


class VoiceSessionState:
    """Thread-safe FSM state shared between VoiceCommandRouter and executor."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mode: str = "command"  # "command" | "dictation"
        self._dictation_target: str = ""
        self._pending_delete: Optional[Path] = None
        self._pending_shell: Optional[Tuple[str, str]] = None  # (command, reason)
        self._pending_clip: Optional[Tuple[str, Path]] = None  # ("copy"|"cut", path)
        self.file_manager = FileManager(max_depth=3)

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def dictation_target(self) -> str:
        with self._lock:
            return self._dictation_target

    def set_dictation(self, active: bool, target_app: str = "") -> None:
        with self._lock:
            if active:
                self._mode = "dictation"
                if target_app:
                    self._dictation_target = target_app
            else:
                self._mode = "command"
                self._dictation_target = ""

    def set_pending_delete(self, path: Optional[Path]) -> None:
        with self._lock:
            self._pending_delete = path

    def pop_pending_delete(self) -> Optional[Path]:
        with self._lock:
            p = self._pending_delete
            self._pending_delete = None
            return p

    def peek_pending_delete(self) -> Optional[Path]:
        with self._lock:
            return self._pending_delete

    def set_pending_shell(self, command: str, reason: str) -> None:
        with self._lock:
            self._pending_shell = (command, reason)

    def pop_pending_shell(self) -> Optional[Tuple[str, str]]:
        with self._lock:
            val = self._pending_shell
            self._pending_shell = None
            return val

    def peek_pending_shell(self) -> Optional[Tuple[str, str]]:
        with self._lock:
            return self._pending_shell

    def set_pending_clip(self, op: str, path: Path) -> None:
        with self._lock:
            self._pending_clip = (op, path)

    def get_pending_clip(self) -> Optional[Tuple[str, Path]]:
        with self._lock:
            return self._pending_clip

    def clear_pending_clip(self) -> None:
        with self._lock:
            self._pending_clip = None

    def hud_badge(self) -> str:
        with self._lock:
            if self._pending_delete is not None:
                return f"CONFIRM DELETE: {self._pending_delete.name[:16]}"
            if self._pending_shell is not None:
                return f"CONFIRM PS: {self._pending_shell[1][:18]}"
            if self._mode == "dictation":
                app = self._dictation_target.upper() if self._dictation_target else "EDITOR"
                return f"DICTATION -> {app}"
            if self._pending_clip is not None:
                op, p = self._pending_clip
                return f"{op.upper()} READY: {p.name[:16]}"
            return ""


def _extract_target_hint(low: str) -> str:
    for spoken, win_substr in WINDOW_HINT_ALIASES.items():
        if re.search(rf"\b{re.escape(spoken)}\b", low):
            return win_substr
    return ""


def _clean_phrase(s: str) -> str:
    s = s.strip().strip('"').strip("'")
    s = re.sub(r"^(?:the|my|a|an)\s+", "", s, flags=re.IGNORECASE)
    return s.strip()


def _strip_item_wrappers(s: str) -> str:
    s = _clean_phrase(s)
    s = re.sub(
        r"^(?:file|folder|directory|document|image|photo|pdf)\s+(?:named|called)?\s*",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"^(?:named|called)\s+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+(?:file|folder|directory)$", "", s, flags=re.IGNORECASE)
    return s.strip()


def _strip_folder_wrappers(s: str) -> str:
    s = _clean_phrase(s)
    s = re.sub(r"^(?:folder|directory)\s+(?:named|called)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+(?:folder|directory|dir)$", "", s, flags=re.IGNORECASE)
    return s.strip()


def _detect_kind(raw: str) -> str:
    low = raw.lower()
    if re.search(r"\b(?:folder|directory)\b", low):
        return "folder"
    if re.search(r"\b(?:file|document|pdf|image|photo)\b", low):
        return "file"
    return "any"


def load_gemini_key(base_dir: str) -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    env_path = os.path.join(base_dir, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("GEMINI_API_KEY="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return ""


class VoiceCommandRouter:
    """Routes spoken English phrases to safe laptop actions (local rules + optional Gemini AI)."""

    def __init__(self, gemini_api_key: str = "", state: Optional[VoiceSessionState] = None) -> None:
        self.gemini_api_key = gemini_api_key.strip()
        self.state = state if state is not None else VoiceSessionState()
        self.last_error = ""

    @property
    def ai_enabled(self) -> bool:
        return bool(self.gemini_api_key)

    def _parse_dictation_mode(self, raw_text: str, low: str) -> VoiceCommand:
        hint = self.state.dictation_target
        if any(
            p in low
            for p in (
                "stop typing",
                "stop dictation",
                "exit dictation",
                "end dictation",
                "stop writing",
                "command mode",
                "exit typing",
                "quit dictation",
            )
        ):
            return VoiceCommand("stop_dictation", note="Stop dictation", raw_text=raw_text)

        if low in ("new line", "next line", "enter", "press enter", "line break"):
            return VoiceCommand("press_enter", note="New line", target_hint=hint, raw_text=raw_text)
        if low in ("new paragraph", "next paragraph"):
            return VoiceCommand("type_text", arg="\n\n", note="New paragraph", target_hint=hint, raw_text=raw_text)
        if low in ("backspace", "delete character", "erase"):
            return VoiceCommand("backspace", arg="1", note="Backspace", target_hint=hint, raw_text=raw_text)
        if low in ("delete last word", "erase last word", "remove last word", "clear last word"):
            return VoiceCommand("delete_last_word", note="Delete word", target_hint=hint, raw_text=raw_text)
        if low in ("undo", "undo that"):
            return VoiceCommand("undo", note="Undo", target_hint=hint, raw_text=raw_text)
        if low in ("save", "save file", "save document", "save this"):
            return VoiceCommand("save", note="Save", target_hint=hint, raw_text=raw_text)
        if low in ("select all", "highlight all"):
            return VoiceCommand("select_all", note="Select all", target_hint=hint, raw_text=raw_text)
        if low in DICTATION_PUNCTUATION:
            return VoiceCommand(
                "type_text",
                arg=DICTATION_PUNCTUATION[low] + " ",
                note="Punctuation",
                target_hint=hint,
                raw_text=raw_text,
            )

        # Inline trailing punctuation replacement for natural dictation
        text = raw_text.strip()
        text = re.sub(r"\s+(?:full stop|period)\b", ".", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+comma\b", ",", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+question mark\b", "?", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+exclamation (?:mark|point)\b", "!", text, flags=re.IGNORECASE)
        return VoiceCommand(
            "type_text",
            arg=text + " ",
            note="Dictate",
            reply="",
            target_hint=hint,
            raw_text=raw_text,
        )

    def parse_local(self, text: str) -> Optional[VoiceCommand]:
        t = text.strip()
        low = re.sub(r"[-.,!?]+", " ", t.lower())
        low = re.sub(r"\s+", " ", low).strip()
        if not low:
            return None

        # 0) Pending destructive action confirmation (delete -> Recycle Bin)
        if self.state.peek_pending_delete() is not None:
            if low in ("yes", "yes delete", "yes delete it", "confirm", "confirm delete", "delete it", "proceed", "ok", "okay"):
                return VoiceCommand("confirm_delete", note="Confirm delete", raw_text=t)
            if low in ("no", "cancel", "stop", "don t delete", "dont delete", "never mind", "nevermind", "abort"):
                return VoiceCommand("cancel_delete", note="Cancel delete", raw_text=t)

        # 1) Active Dictation Mode intercepts speech straight to editor
        if self.state.mode == "dictation":
            return self._parse_dictation_mode(t, low)

        # Gesture sleep / wake
        if any(p in low for p in ("stop detecting", "pause hand", "pause gesture", "sleep gesture", "go to sleep")):
            return VoiceCommand("sleep_gestures", note="Pause gestures", raw_text=t)
        if any(p in low for p in ("start detecting", "resume hand", "resume gesture", "wake up", "wake gesture")):
            return VoiceCommand("wake_gestures", note="Wake gestures", raw_text=t)

        hint = _extract_target_hint(low)

        # 2) Open editor & dictate / start dictation mode
        m_dict_open = re.match(
            r"^(?:open|launch|start)\s+(microsoft word|ms word|wordpad|word|notepad)\s+(?:and\s+)?(?:start\s+typing|start\s+writing|type\s+what(?:ever)?\s+i\s+say|write\s+what(?:ever)?\s+i\s+say|dictate|start\s+dictation|dictation\s+mode)\b(.*)$",
            t,
            flags=re.IGNORECASE,
        )
        if m_dict_open:
            app_name = m_dict_open.group(1).lower().strip()
            return VoiceCommand(
                "start_dictation",
                arg=app_name,
                note=f"Dictate in {app_name}",
                target_hint=app_name,
                raw_text=t,
            )

        m_open_type = re.match(
            r"^(?:open|launch|start)\s+(microsoft word|ms word|wordpad|word|notepad)\s+and\s+(?:type|write)\s+(.+)$",
            t,
            flags=re.IGNORECASE,
        )
        if m_open_type:
            app_name = m_open_type.group(1).lower().strip()
            initial_txt = m_open_type.group(2).strip()
            return VoiceCommand(
                "open_and_type",
                arg=f"{app_name}|{initial_txt}",
                note=f"Type in {app_name}",
                target_hint=app_name,
                raw_text=t,
            )

        if any(
            p in low
            for p in (
                "start dictation",
                "dictation mode",
                "type what i say",
                "type whatever i say",
                "start typing mode",
                "start typing",
                "write what i say",
                "write whatever i say",
            )
        ):
            return VoiceCommand("start_dictation", arg="", note="Start dictation", target_hint=hint, raw_text=t)

        # 3) Camera Open / Close (coordinates with CameraStream pause/resume in main.py)
        if re.match(r"^(?:open|launch|start)\s+(?:the\s+|my\s+)?camera(?:\s+app)?$", low):
            return VoiceCommand("open_camera", note="Open Camera", raw_text=t)
        if re.match(r"^(?:close|quit|exit|stop|turn off)\s+(?:the\s+|my\s+)?camera(?:\s+app)?$", low):
            return VoiceCommand("close_camera", note="Close Camera", raw_text=t)

        # 4) Wallpaper / Background
        m_wall = re.search(
            r"(?:change|next|switch|update)\s+(?:the\s+)?(?:desktop\s+)?(?:background|wallpaper)(?:\s+to\s+(.+))?$",
            low,
        )
        if m_wall:
            q = (m_wall.group(1) or "").strip()
            return VoiceCommand("change_wallpaper", arg=q, note="Change wallpaper", raw_text=t)

        # 5) Refresh (handle desktop refresh explicitly too)
        if "refresh desktop" in low or "click refresh on desktop" in low:
            return VoiceCommand("refresh_desktop", note="Refresh desktop", raw_text=t)
        if low in ("refresh", "click refresh", "reload", "reload page", "refresh page", "press refresh", "hit refresh"):
            return VoiceCommand("refresh", note="Refresh", target_hint=hint, raw_text=t)
        if "refresh" in low or "reload" in low:
            return VoiceCommand("refresh", note="Refresh", target_hint=hint, raw_text=t)

        # 6) Screenshot (placed BEFORE click_on_screen so "select the latest screenshot" works)
        if "screenshot" in low or "screen shot" in low or "capture screen" in low:
            if any(k in low for k in ("open", "show", "view", "see", "last", "latest", "recent", "folder")):
                mode = "folder" if "folder" in low or "screenshots" in low else "latest"
                return VoiceCommand("open_screenshot", arg=mode, note="Open screenshot", raw_text=t)
            return VoiceCommand("take_screenshot", note="Screenshot", raw_text=t)

        # 7) Zoom (exact %, relative +/- %, and incremental)
        if "reset zoom" in low or "normal zoom" in low or "default zoom" in low:
            return VoiceCommand("zoom_percent", arg="100", note="Zoom 100%", target_hint=hint, raw_text=t)
        m_zdelta = re.search(r"zoom\s+(in|out)\s+by\s+(\d{1,3})\s*(?:%|percent)?\b", low)
        if m_zdelta:
            sign = 1 if m_zdelta.group(1) == "in" else -1
            delta = sign * int(m_zdelta.group(2))
            return VoiceCommand("zoom_delta_percent", arg=str(delta), note=f"Zoom {delta:+d}%", target_hint=hint, raw_text=t)
        m_zpct = re.search(r"zoom(?:\s+(?:in|out))?(?:\s+to|\s+at)?\s+(\d{2,3})\s*(?:%|percent)?\b", low)
        if m_zpct:
            pct = max(25, min(300, int(m_zpct.group(1))))
            return VoiceCommand("zoom_percent", arg=str(pct), note=f"Zoom {pct}%", target_hint=hint, raw_text=t)
        if "zoom in" in low or "make it bigger" in low or "zoom up" in low:
            return VoiceCommand("zoom_in", note="Zoom In", target_hint=hint, raw_text=t)
        if "zoom out" in low or "make it smaller" in low or "zoom down" in low:
            return VoiceCommand("zoom_out", note="Zoom Out", target_hint=hint, raw_text=t)

        # 8) Scroll (up/down/more/top/bottom)
        if any(p in low for p in ("scroll to top", "go to top", "back to top")):
            return VoiceCommand("scroll_top", note="Scroll Top", target_hint=hint, raw_text=t)
        if any(p in low for p in ("scroll to bottom", "go to bottom", "jump to bottom")):
            return VoiceCommand("scroll_bottom", note="Scroll Bottom", target_hint=hint, raw_text=t)
        if any(p in low for p in ("scroll down", "page down", "move down", "go down")):
            steps = 10 if any(w in low for w in ("more", "lot", "faster", "far")) else 5
            return VoiceCommand("scroll_down", arg=str(steps), note="Scroll Down", target_hint=hint, raw_text=t)
        if any(p in low for p in ("scroll up", "page up", "move up", "go up")):
            steps = 10 if any(w in low for w in ("more", "lot", "faster", "far")) else 5
            return VoiceCommand("scroll_up", arg=str(steps), note="Scroll Up", target_hint=hint, raw_text=t)

        # 9) FILE / FOLDER OPERATIONS (evaluated BEFORE generic hotkeys copy/cut/paste!)
        # 9a) Undo last file operation
        if any(p in low for p in ("undo last file", "undo file", "undo rename", "undo move", "undo copy")):
            return VoiceCommand("undo_file_op", note="Undo file op", raw_text=t)

        # 9b) Single-shot Copy / Cut / Move + Paste destination
        m_cp_shot = re.match(
            r"^(copy|cut|move)\s+(.+?)\s+(?:and\s+paste(?:\s+it)?\s+(?:in|into|to)|paste(?:\s+it)?\s+(?:in|into|to)|into|to)\s+(.+)$",
            low,
        )
        if m_cp_shot:
            raw_op = m_cp_shot.group(1)
            op = "copy" if raw_op == "copy" else "cut"
            src_part = m_cp_shot.group(2).strip()
            dst_part = _strip_folder_wrappers(m_cp_shot.group(3))
            kind = _detect_kind(src_part)
            src_folder = ""
            m_from = re.match(r"^(.+?)\s+(?:from|in|on)\s+(.+)$", src_part)
            if m_from:
                item_name = _strip_item_wrappers(m_from.group(1))
                src_folder = _strip_folder_wrappers(m_from.group(2))
            else:
                item_name = _strip_item_wrappers(src_part)
            if item_name and dst_part:
                return VoiceCommand(
                    "file_copy_paste",
                    arg=json.dumps({"op": op, "name": item_name, "src_folder": src_folder, "dst_folder": dst_part, "kind": kind}),
                    note=f"{raw_op.title()} {item_name[:14]}",
                    raw_text=t,
                )

        # 9c) Two-step Stage Copy / Cut ("copy hall ticket from desktop")
        m_stage = re.match(r"^(copy|cut)\s+(.+)$", low)
        if m_stage:
            op = m_stage.group(1)
            rest = m_stage.group(2).strip()
            if rest not in ("this", "it", "text", "that", "selection"):
                kind = _detect_kind(rest)
                src_folder = ""
                m_from = re.match(r"^(.+?)\s+(?:from|in|on)\s+(.+)$", rest)
                if m_from:
                    item_name = _strip_item_wrappers(m_from.group(1))
                    src_folder = _strip_folder_wrappers(m_from.group(2))
                else:
                    item_name = _strip_item_wrappers(rest)
                if item_name:
                    return VoiceCommand(
                        "file_stage",
                        arg=json.dumps({"op": op, "name": item_name, "src_folder": src_folder, "kind": kind}),
                        note=f"Stage {op}: {item_name[:14]}",
                        raw_text=t,
                    )

        # 9d) Two-step Paste into folder ("paste it in downloads folder")
        m_paste_dir = re.match(r"^paste(?:\s+it|\s+that|\s+the\s+(?:file|folder))?\s+(?:in|into|to|on)\s+(.+)$", low)
        if m_paste_dir:
            dst_folder = _strip_folder_wrappers(m_paste_dir.group(1))
            if dst_folder:
                return VoiceCommand(
                    "file_paste",
                    arg=dst_folder,
                    note=f"Paste -> {dst_folder[:14]}",
                    raw_text=t,
                )

        # 9e) Rename file or folder
        m_ren = re.match(r"^rename\s+(.+?)\s+(?:to|as)\s+(.+)$", low)
        if m_ren:
            src_part = m_ren.group(1).strip()
            new_name = _strip_item_wrappers(m_ren.group(2))
            kind = _detect_kind(src_part)
            src_folder = ""
            m_loc = re.match(r"^(.+?)\s+(?:from|in|on)\s+(.+)$", src_part)
            if m_loc:
                old_name = _strip_item_wrappers(m_loc.group(1))
                src_folder = _strip_folder_wrappers(m_loc.group(2))
            else:
                old_name = _strip_item_wrappers(src_part)
            if old_name and new_name:
                return VoiceCommand(
                    "rename_item",
                    arg=json.dumps({"old": old_name, "new": new_name, "src_folder": src_folder, "kind": kind}),
                    note=f"Rename -> {new_name[:14]}",
                    raw_text=t,
                )

        # 9f) Delete file or folder (routes to safe confirmation + Recycle Bin)
        m_del = re.match(r"^(?:delete|remove|trash)\s+(.+)$", low)
        if m_del:
            rest = m_del.group(1).strip()
            if rest not in ("last word", "word", "character", "that", "it", "this"):
                kind = _detect_kind(rest)
                src_folder = ""
                m_loc = re.match(r"^(.+?)\s+(?:from|in|on)\s+(.+)$", rest)
                if m_loc:
                    item_name = _strip_item_wrappers(m_loc.group(1))
                    src_folder = _strip_folder_wrappers(m_loc.group(2))
                else:
                    item_name = _strip_item_wrappers(rest)
                if item_name:
                    return VoiceCommand(
                        "delete_item",
                        arg=json.dumps({"name": item_name, "src_folder": src_folder, "kind": kind}),
                        note=f"Delete {item_name[:14]}",
                        raw_text=t,
                    )

        # 9g) Create new folder
        m_mkdir = re.match(r"^(?:create|make)\s+(?:a\s+)?(?:new\s+)?folder\s+(?:named\s+|called\s+)?(.+)$", low)
        if m_mkdir:
            rest = m_mkdir.group(1).strip()
            parent = "desktop"
            m_loc = re.match(r"^(.+?)\s+(?:in|on|inside)\s+(.+)$", rest)
            if m_loc:
                fname = _strip_folder_wrappers(m_loc.group(1))
                parent = _strip_folder_wrappers(m_loc.group(2))
            else:
                fname = _strip_folder_wrappers(rest)
            if fname:
                return VoiceCommand(
                    "create_folder",
                    arg=json.dumps({"name": fname, "parent": parent}),
                    note=f"New folder {fname[:12]}",
                    raw_text=t,
                )

        # 10) Windows Start button, Desktop & System Shortcuts
        if any(
            p in low
            for p in (
                "start button",
                "start menu",
                "windows button",
                "windows key",
                "press start",
                "open start",
                "click start",
            )
        ):
            return VoiceCommand("press_start", note="Start menu", raw_text=t)
        if "show desktop" in low or "minimize all" in low:
            return VoiceCommand("show_desktop", note="Show desktop", raw_text=t)

        # Window & Tab actions
        if "minimize" in low or "minimise" in low:
            return VoiceCommand("minimize", note="Minimize window", target_hint=hint, raw_text=t)
        if "maximize" in low or "maximise" in low or "full screen" in low:
            return VoiceCommand("maximize", note="Maximize window", target_hint=hint, raw_text=t)
        if "close tab" in low or "close this tab" in low:
            return VoiceCommand("close_tab", note="Close tab", target_hint=hint, raw_text=t)
        m_close = re.match(r"^(?:close|quit|exit)\s+(.+)$", low)
        if m_close:
            target = re.sub(r"^(?:the|my)\s+", "", m_close.group(1).strip())
            target = re.sub(r"\s+(?:application|app|window)$", "", target).strip()
            if target in ALLOWED_URLS:
                return VoiceCommand("close_tab", note=f"Close {target}", target_hint=target, raw_text=t)
            if target in ("this", "it", "window", "app", "page", ""):
                return VoiceCommand("close_window", note="Close window", raw_text=t)
            if target in ALLOWED_APPS or hint:
                return VoiceCommand(
                    "close_window",
                    note=f"Close {target}",
                    target_hint=hint or target,
                    raw_text=t,
                )
        if "close window" in low or "close app" in low or low == "close":
            return VoiceCommand("close_window", note="Close window", raw_text=t)
        if "switch window" in low or "next window" in low or "alt tab" in low:
            return VoiceCommand("switch_window", note="Switch window", raw_text=t)
        if "new tab" in low or "open tab" in low:
            return VoiceCommand("new_tab", note="New tab", raw_text=t)
        if low in ("back", "go back", "previous page"):
            return VoiceCommand("go_back", note="Go back", raw_text=t)
        if low in ("forward", "go forward", "next page"):
            return VoiceCommand("go_forward", note="Go forward", raw_text=t)
        if low in ("double click", "double-click"):
            return VoiceCommand("double_click", note="Double click", raw_text=t)
        if low in ("right click", "right-click"):
            return VoiceCommand("right_click", note="Right click", raw_text=t)
        if low in ("click", "left click", "select", "press"):
            return VoiceCommand("click", note="Left click", raw_text=t)
        if low in ("enter", "press enter"):
            return VoiceCommand("press_enter", note="Press Enter", raw_text=t)
        if low in ("escape", "press escape", "cancel"):
            return VoiceCommand("press_escape", note="Escape", raw_text=t)
        if low in ("space", "press space", "spacebar"):
            return VoiceCommand("press_space", note="Space", raw_text=t)
        if low in ("backspace", "erase"):
            return VoiceCommand("backspace", arg="1", note="Backspace", raw_text=t)
        if low in ("delete last word", "erase last word"):
            return VoiceCommand("delete_last_word", note="Delete word", raw_text=t)
        if low in ("copy", "copy this", "copy text"):
            return VoiceCommand("copy", note="Copy", raw_text=t)
        if low in ("paste", "paste it", "paste here"):
            # If user previously staged a file copy/cut and didn't name a folder, notify nicely
            if self.state.get_pending_clip() is not None:
                return VoiceCommand("cannot_do", reply="Tell me which folder to paste it into, like paste in downloads.", raw_text=t)
            return VoiceCommand("paste", note="Paste", raw_text=t)
        if low in ("cut", "cut this"):
            return VoiceCommand("cut", note="Cut", raw_text=t)
        if low in ("undo", "undo that"):
            return VoiceCommand("undo", note="Undo", raw_text=t)
        if low in ("select all", "highlight all"):
            return VoiceCommand("select_all", note="Select all", raw_text=t)
        if low in ("save", "save file", "save this", "save document"):
            return VoiceCommand("save", note="Save", raw_text=t)
        if low in ("find", "search page"):
            return VoiceCommand("find", note="Find", raw_text=t)

        # Named on-screen click / select (e.g. "select Sumana profile", "click Skip Ad")
        m_vis = re.match(r"^(?:click on|click|select|press|choose|tap on|tap)\s+(.+)$", low)
        if m_vis:
            vis_target = m_vis.group(1).strip()
            if vis_target:
                return VoiceCommand("click_on_screen", arg=vis_target, note=f"Select {vis_target}", raw_text=t)

        # Volume & Media
        m_vpct = re.search(r"(?:set\s+)?volume(?:\s+to)?\s+(\d{1,3})\s*(?:%|percent)?\b", low)
        if m_vpct:
            pct = max(0, min(100, int(m_vpct.group(1))))
            return VoiceCommand("volume_percent", arg=str(pct), note=f"Volume {pct}%", raw_text=t)
        if "volume up" in low or "increase volume" in low or "increase the volume" in low or "louder" in low:
            return VoiceCommand("volume_up", note="Volume Up", raw_text=t)
        if "volume down" in low or "decrease volume" in low or "decrease the volume" in low or "quieter" in low:
            return VoiceCommand("volume_down", note="Volume Down", raw_text=t)
        if "mute" in low or "unmute" in low:
            return VoiceCommand("volume_mute", note="Mute toggle", raw_text=t)
        if low in ("play", "pause", "play pause", "pause video", "play video", "resume video"):
            return VoiceCommand("media_toggle", note="Play/Pause media", raw_text=t)

        # Single-phrase dictation typing
        m_type = re.match(r"^(?:type|write)\s+(.+)$", t, flags=re.IGNORECASE)
        if m_type:
            return VoiceCommand("type_text", arg=m_type.group(1).strip(), note="Type text", raw_text=t)

        # YouTube search
        m_yt = re.match(r"^(?:search youtube for|youtube|play)\s+(.+?)(?:\s+on youtube)?$", low)
        if m_yt and ("youtube" in low or low.startswith("play ")):
            query = m_yt.group(1).strip()
            if query and query not in ("video", "pause"):
                return VoiceCommand("search_youtube", arg=query, note=f"YouTube: {query}", raw_text=t)

        # Web search
        m_search = re.match(r"^(?:search google for|search for|search|google)\s+(.+)$", low)
        if m_search:
            query = m_search.group(1).strip()
            if query:
                return VoiceCommand("search_web", arg=query, note=f"Search: {query}", raw_text=t)

        # 11) Open apps, URLs, specific folders, or specific files
        m_open = re.match(r"^(?:open|launch|start)\s+(.+)$", low)
        if m_open:
            raw_target = m_open.group(1).strip()
            cleaned = re.sub(r"^(?:the|my|a)\s+", "", raw_target)
            cleaned_app = re.sub(r"\s+(?:application|app)$", "", cleaned).strip()
            cleaned_no_exp = re.sub(r"\s+in\s+file\s+explorer$", "", cleaned_app).strip()

            if cleaned_no_exp in ALLOWED_URLS:
                return VoiceCommand("open_url", arg=ALLOWED_URLS[cleaned_no_exp], note=f"Open {cleaned_no_exp}", raw_text=t)
            if cleaned_no_exp in ALLOWED_APPS:
                if cleaned_no_exp == "camera":
                    return VoiceCommand("open_camera", note="Open Camera", raw_text=t)
                return VoiceCommand("open_app", arg=cleaned_no_exp, note=f"Open {cleaned_no_exp}", raw_text=t)

            # Explicit folder open ("open downloads folder", "open folder notes", "open desktop in file explorer")
            if "folder" in raw_target or "directory" in raw_target or "file explorer" in raw_target or resolve_known_folder(cleaned_no_exp) is not None:
                folder_q = _strip_folder_wrappers(cleaned_no_exp)
                return VoiceCommand("open_folder", arg=folder_q, note=f"Open {folder_q[:16]}", raw_text=t)

            # Explicit file open ("open file hall ticket from desktop")
            if any(w in raw_target for w in ("file ", "document ", "pdf ", "image ", "photo ", "named ", "called ")):
                src_folder = ""
                m_loc = re.match(r"^(.+?)\s+(?:from|in|on)\s+(.+)$", cleaned_no_exp)
                if m_loc:
                    fname = _strip_item_wrappers(m_loc.group(1))
                    src_folder = _strip_folder_wrappers(m_loc.group(2))
                else:
                    fname = _strip_item_wrappers(cleaned_no_exp)
                return VoiceCommand(
                    "open_file",
                    arg=json.dumps({"name": fname, "src_folder": src_folder}),
                    note=f"Open {fname[:16]}",
                    raw_text=t,
                )

            # Implicit file/folder match (e.g. "open hall ticket" without saying "file")
            src_folder = ""
            m_loc = re.match(r"^(.+?)\s+(?:from|in|on)\s+(.+)$", cleaned_no_exp)
            if m_loc:
                cand_name = _strip_item_wrappers(m_loc.group(1))
                src_folder = _strip_folder_wrappers(m_loc.group(2))
            else:
                cand_name = _strip_item_wrappers(cleaned_no_exp)
            match = self.state.file_manager.find_item(cand_name, source_folder=src_folder, min_score=0.78)
            if match is not None:
                action_name = "open_folder" if match.is_dir() else "open_file"
                arg_val = str(match) if action_name == "open_folder" else json.dumps({"name": cand_name, "src_folder": src_folder})
                return VoiceCommand(action_name, arg=arg_val, note=f"Open {match.name[:16]}", raw_text=t)

        return None

    def parse_with_gemini(self, text: str) -> Optional[VoiceCommand]:
        if not self.gemini_api_key:
            return None
        headers = {"x-goog-api-key": self.gemini_api_key}
        payload = {
            "contents": [{"parts": [{"text": f"User said: {text}"}]}],
            "systemInstruction": {"parts": [{"text": GEMINI_SYSTEM_PROMPT}]},
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        last_err = ""
        for model in GEMINI_MODELS:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent"
            )
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=8.0)
                if resp.status_code in (404, 429, 503):
                    last_err = f"Gemini HTTP {resp.status_code}"
                    continue
                resp.raise_for_status()
                data = resp.json()
                raw_json = data["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(raw_json)
                action = str(parsed.get("action", "unknown")).strip()
                arg = str(parsed.get("arg", "")).strip()
                note = str(parsed.get("note", action)).strip()
                reply = str(parsed.get("reply", "")).strip()
                self.last_error = ""
                if action == "unknown":
                    return VoiceCommand(
                        action="cannot_do",
                        reply=reply or "Sorry, I am not sure how to do that.",
                        source="gemini",
                        raw_text=text,
                    )
                return VoiceCommand(
                    action=action, arg=arg, note=note, reply=reply, source="gemini", raw_text=text
                )
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else "HTTP"
                last_err = f"Gemini HTTP {code}"
            except Exception as exc:
                last_err = f"Gemini error: {type(exc).__name__}"
        self.last_error = last_err
        if last_err:
            print(f"[VOICE AI] {last_err}")
        return None

    def resolve(self, text: str) -> VoiceCommand:
        cmd = self.parse_local(text)
        if cmd is not None:
            return cmd
        ai_cmd = self.parse_with_gemini(text)
        if ai_cmd is not None:
            return ai_cmd
        if self.last_error:
            return VoiceCommand(
                action="cannot_do",
                reply=f"I could not reach Gemini right now ({self.last_error}).",
                raw_text=text,
            )
        return VoiceCommand(
            action="cannot_do",
            reply=f"Sorry, I cannot do '{text[:30]}' yet.",
            raw_text=text,
        )


class AsyncVoiceAI:
    """Runs VoiceCommandRouter + Vision targeting off the main camera thread."""

    def __init__(self, router: VoiceCommandRouter, screen_w: int = 1920, screen_h: int = 1080) -> None:
        self.router = router
        self.screen_w = screen_w
        self.screen_h = screen_h
        self._in_q: queue.Queue[str] = queue.Queue(maxsize=8)
        self._out_q: queue.Queue[VoiceCommand] = queue.Queue(maxsize=8)
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def submit_text(self, text: str) -> None:
        if not text:
            return
        if self._in_q.full():
            try:
                self._in_q.get_nowait()
            except queue.Empty:
                pass
        self._in_q.put_nowait(text)

    def poll_command(self) -> Optional[VoiceCommand]:
        try:
            return self._out_q.get_nowait()
        except queue.Empty:
            return None

    def _worker(self) -> None:
        while self._running:
            try:
                text = self._in_q.get(timeout=0.2)
            except queue.Empty:
                continue
            cmd = self.router.resolve(text)
            if cmd.action == "click_on_screen":
                desc = cmd.arg or cmd.raw_text
                found, px, py, msg = locate_screen_target(
                    desc, self.router.gemini_api_key, self.screen_w, self.screen_h
                )
                if found:
                    cmd = VoiceCommand(
                        action="click_at",
                        arg=f"{px},{py}",
                        note=desc,
                        reply=msg,
                        source="gemini",
                        raw_text=cmd.raw_text,
                    )
                else:
                    cmd = VoiceCommand(
                        action="cannot_do",
                        reply=msg,
                        source="gemini",
                        raw_text=cmd.raw_text,
                    )
            if self._out_q.full():
                try:
                    self._out_q.get_nowait()
                except queue.Empty:
                    pass
            self._out_q.put_nowait(cmd)


def _resolve_windows_exe(exe_name: str) -> Optional[str]:
    """Find an executable via expanded absolute path, PATH, or Windows Registry App Paths."""
    expanded = os.path.expandvars(exe_name)
    if os.path.isabs(expanded) and os.path.exists(expanded):
        return expanded
    found = shutil.which(expanded)
    if found:
        return found
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(
                root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
            ) as key:
                val, _ = winreg.QueryValueEx(key, "")
                if val and os.path.exists(val):
                    return val
        except OSError:
            continue
    return None


def _launch_app_and_focus(app_key: str, win_input: WinInput, wait_sync: bool = False) -> bool:
    target = ALLOWED_APPS.get(app_key.lower())
    if not target:
        return False
    prev_hwnds = win_input.get_visible_hwnd_set()
    hint_words = tuple(w for w in app_key.lower().split() if len(w) > 2)
    if "explorer" in app_key.lower() or "files" in app_key.lower():
        hint_words = ("file explorer", "home", "this pc", "explorer")
    elif "word" in app_key.lower():
        hint_words = ("word", "document")

    try:
        if target.endswith(":"):
            os.startfile(target)  # URI protocol e.g. whatsapp:, ms-settings:
        else:
            exe_path = _resolve_windows_exe(target)
            if exe_path:
                subprocess.Popen([exe_path], shell=False)
            else:
                os.startfile(target)
    except Exception as exc:
        print(f"[VOICE] Failed to open {app_key}: {exc}")
        return False

    if wait_sync:
        win_input.focus_launched_window(prev_hwnds, hint_words)
    else:
        threading.Thread(
            target=win_input.focus_launched_window,
            args=(prev_hwnds, hint_words),
            daemon=True,
        ).start()
    return True


def _parse_json_or_pipe(arg: str, keys: Tuple[str, ...]) -> Dict[str, str]:
    arg = arg.strip()
    if arg.startswith("{"):
        try:
            data = json.loads(arg)
            if isinstance(data, dict):
                return {k: str(data.get(k, "")).strip() for k in keys}
        except json.JSONDecodeError:
            pass
    parts = [p.strip() for p in arg.split("|")]
    return {k: (parts[i] if i < len(parts) else "") for i, k in enumerate(keys)}


def execute_voice_command(
    cmd: VoiceCommand,
    win_input: WinInput,
    engine: GestureEngine,
    state: Optional[VoiceSessionState] = None,
    on_pause_camera: Optional[Callable[[], None]] = None,
    on_resume_camera: Optional[Callable[[], None]] = None,
) -> Tuple[str, str]:
    """Safely execute an allowlisted VoiceCommand and return (hud_status, spoken_reply)."""
    act = cmd.action
    custom_reply = cmd.reply.strip()
    st = state if state is not None else VoiceSessionState()
    fm = st.file_manager

    if act in (
        "zoom_in",
        "zoom_out",
        "zoom_percent",
        "zoom_delta_percent",
        "scroll_up",
        "scroll_down",
        "scroll_top",
        "scroll_bottom",
        "minimize",
        "maximize",
        "close_tab",
        "close_window",
        "new_tab",
        "go_back",
        "go_forward",
        "press_enter",
        "press_escape",
        "press_space",
        "backspace",
        "delete_last_word",
        "copy",
        "paste",
        "cut",
        "undo",
        "select_all",
        "save",
        "find",
        "type_text",
    ):
        win_input.ensure_target_window_focused(
            move_cursor_if_over_self=(
                act in ("zoom_in", "zoom_out", "zoom_percent", "zoom_delta_percent", "scroll_up", "scroll_down")
            ),
            target_hint=cmd.target_hint,
        )

    if act == "cannot_do":
        msg = custom_reply or f"Sorry, I cannot do {cmd.raw_text[:28]}."
        return f"CANNOT DO: {msg}", msg
    if act == "chat_reply" and custom_reply:
        return f"GEMINI: {custom_reply}", custom_reply

    # Camera Open/Close with webcam handle handoff
    if act == "open_camera":
        if on_pause_camera is not None:
            on_pause_camera()
            time.sleep(0.25)  # allow DirectShow driver handle to release cleanly
        ok = _launch_app_and_focus("camera", win_input)
        if ok:
            return "VOICE: Opened Camera (Hand cam paused)", custom_reply or "Opening camera. Say close camera when done."
        if on_resume_camera is not None:
            on_resume_camera()
        return "VOICE: Could not open Camera", "I could not open the camera app."
    if act == "close_camera":
        closed = win_input.close_camera_app()
        if not closed:
            win_input.ensure_target_window_focused(target_hint="camera")
            win_input.close_window()
        time.sleep(0.35)
        if on_resume_camera is not None:
            on_resume_camera()
        return "VOICE: Closed Camera", custom_reply or "Closed camera."

    # Wallpaper / Desktop Refresh
    if act == "change_wallpaper":
        ok, info = win_input.change_wallpaper(cmd.arg)
        if ok:
            return f"VOICE: Wallpaper -> {info[:22]}", custom_reply or "Background changed."
        return f"VOICE: {info}", info
    if act == "refresh_desktop":
        win_input.refresh_desktop()
        return "VOICE: Refreshed Desktop", custom_reply or "Desktop refreshed."
    if act == "refresh":
        if not cmd.target_hint and win_input.is_desktop_active():
            win_input.refresh_desktop()
            return "VOICE: Refreshed Desktop", custom_reply or "Desktop refreshed."
        win_input.ensure_target_window_focused(target_hint=cmd.target_hint)
        win_input.refresh_page()
        return "VOICE: Refreshed", custom_reply or "Refreshing."

    # Dictation Mode FSM
    if act == "start_dictation":
        app = cmd.arg.strip().lower()
        if app and app in ALLOWED_APPS:
            _launch_app_and_focus(app, win_input, wait_sync=True)
            st.set_dictation(True, target_app=app)
            return f"DICTATION ON ({app})", custom_reply or f"Opened {app}. Start speaking, say stop dictation when done."
        st.set_dictation(True, target_app=cmd.target_hint)
        return "DICTATION ON", custom_reply or "Dictation mode on. Say stop dictation when done."
    if act == "stop_dictation":
        st.set_dictation(False)
        return "DICTATION OFF", custom_reply or "Stopped dictation. Back to command mode."
    if act == "open_and_type":
        fields = _parse_json_or_pipe(cmd.arg, ("app", "text"))
        app = fields["app"].lower()
        txt = fields["text"]
        if app in ALLOWED_APPS:
            _launch_app_and_focus(app, win_input, wait_sync=True)
            time.sleep(0.6 if "word" in app else 0.25)
            # In Word, press Enter if start screen might need a blank doc; otherwise type straight
            if txt:
                win_input.type_text(txt)
            return f"VOICE: Typed in {app}", custom_reply or f"Opened {app} and typed your text."
        return "VOICE: Editor not supported", "I could not open that editor."

    # File / Folder Operations
    if act == "open_folder":
        ok, folder, msg = fm.open_folder(cmd.arg)
        if ok and folder is not None:
            prev_hwnds = win_input.get_visible_hwnd_set()
            threading.Thread(
                target=win_input.focus_launched_window,
                args=(prev_hwnds, (folder.name.lower(), "explorer")),
                daemon=True,
            ).start()
            return f"VOICE: Opened {folder.name}", custom_reply or msg
        return f"VOICE: {msg}", msg
    if act == "open_file":
        fields = _parse_json_or_pipe(cmd.arg, ("name", "src_folder"))
        ok, item, msg = fm.open_file(fields["name"], source_folder=fields["src_folder"])
        if ok and item is not None:
            prev_hwnds = win_input.get_visible_hwnd_set()
            threading.Thread(
                target=win_input.focus_launched_window,
                args=(prev_hwnds, (item.stem.lower()[:12],)),
                daemon=True,
            ).start()
            return f"VOICE: Opened {item.name[:24]}", custom_reply or msg
        return f"VOICE: {msg}", msg
    if act == "rename_item":
        fields = _parse_json_or_pipe(cmd.arg, ("old", "new", "src_folder", "kind"))
        ok, msg = fm.rename_item(
            fields["old"],
            fields["new"],
            source_folder=fields["src_folder"],
            kind=fields["kind"] or "any",
        )
        return f"VOICE: {msg[:36]}", msg
    if act == "delete_item":
        fields = _parse_json_or_pipe(cmd.arg, ("name", "src_folder", "kind"))
        target = fm.find_item(
            fields["name"],
            source_folder=fields["src_folder"],
            kind=fields["kind"] or "any",
        )
        if target is None:
            where = f" in {fields['src_folder']}" if fields["src_folder"] else ""
            msg = f"I could not find {fields['name']}{where}."
            return f"VOICE: {msg}", msg
        st.set_pending_delete(target)
        msg = f"Delete {target.name} from {target.parent.name}? Say yes delete or cancel."
        return f"CONFIRM DELETE: {target.name[:22]}", msg
    if act == "confirm_delete":
        target = st.pop_pending_delete()
        if target is None:
            return "VOICE: Nothing pending", "Nothing is waiting to be deleted."
        ok, msg = fm.delete_item(target)
        return f"VOICE: {msg[:36]}", msg
    if act == "cancel_delete":
        target = st.pop_pending_delete()
        if target is None:
            return "VOICE: Cancelled", "Cancelled."
        return f"VOICE: Kept {target.name[:22]}", f"Cancelled. Kept {target.name}."
    if act == "file_copy_paste":
        fields = _parse_json_or_pipe(cmd.arg, ("op", "name", "src_folder", "dst_folder", "kind"))
        op = "cut" if fields["op"].lower() in ("cut", "move") else "copy"
        src = fm.find_item(
            fields["name"],
            source_folder=fields["src_folder"],
            kind=fields["kind"] or "any",
        )
        if src is None:
            where = f" in {fields['src_folder']}" if fields["src_folder"] else ""
            msg = f"I could not find {fields['name']}{where}."
            return f"VOICE: {msg}", msg
        ok, _dst, msg = fm.copy_or_move(op, src, fields["dst_folder"])
        return f"VOICE: {msg[:36]}", msg
    if act == "file_stage":
        fields = _parse_json_or_pipe(cmd.arg, ("op", "name", "src_folder", "kind"))
        op = "cut" if fields["op"].lower() == "cut" else "copy"
        src = fm.find_item(
            fields["name"],
            source_folder=fields["src_folder"],
            kind=fields["kind"] or "any",
        )
        if src is None:
            where = f" in {fields['src_folder']}" if fields["src_folder"] else ""
            msg = f"I could not find {fields['name']}{where}."
            return f"VOICE: {msg}", msg
        st.set_pending_clip(op, src)
        verb = "Ready to move" if op == "cut" else "Ready to copy"
        msg = f"{verb} {src.name}. Say paste in followed by the destination folder."
        return f"{op.upper()} STAGED: {src.name[:20]}", msg
    if act == "file_paste":
        clip = st.get_pending_clip()
        if clip is None:
            msg = "No file is staged yet. Say copy file name from folder first."
            return "VOICE: Nothing staged", msg
        op, src = clip
        ok, _dst, msg = fm.copy_or_move(op, src, cmd.arg)
        if ok:
            st.clear_pending_clip()
        return f"VOICE: {msg[:36]}", msg
    if act == "create_folder":
        fields = _parse_json_or_pipe(cmd.arg, ("name", "parent"))
        ok, _path, msg = fm.create_folder(fields["name"], fields["parent"] or "desktop")
        return f"VOICE: {msg[:36]}", msg
    if act == "undo_file_op":
        ok, msg = fm.undo_last()
        return f"VOICE: {msg[:36]}", msg

    # System / Window / Input actions
    if act == "press_start":
        win_input.press_start()
        return "VOICE: Start Menu", custom_reply or "Opening Start menu."
    if act == "show_desktop":
        win_input.show_desktop()
        return "VOICE: Show Desktop", custom_reply or "Showing desktop."
    if act == "take_screenshot":
        saved = win_input.take_screenshot()
        if saved:
            return f"VOICE: Saved {os.path.basename(saved)}", custom_reply or "Screenshot saved."
        return "VOICE: Screenshot Taken", custom_reply or "Screenshot taken."
    if act == "open_screenshot":
        shots_dir = os.path.join(os.path.expanduser("~"), "Pictures", "Screenshots")
        os.makedirs(shots_dir, exist_ok=True)
        prev_hwnds = win_input.get_visible_hwnd_set()
        files = [
            os.path.join(shots_dir, f)
            for f in os.listdir(shots_dir)
            if f.lower().endswith((".png", ".jpg", ".jpeg"))
        ]
        if cmd.arg != "folder" and files:
            latest = max(files, key=os.path.getmtime)
            os.startfile(latest)
            threading.Thread(
                target=win_input.focus_launched_window,
                args=(prev_hwnds, ("photos", "png", "handsfree")),
                daemon=True,
            ).start()
            return f"VOICE: Opened {os.path.basename(latest)}", custom_reply or "Opening your latest screenshot."
        os.startfile(shots_dir)
        threading.Thread(
            target=win_input.focus_launched_window, args=(prev_hwnds, ("screenshots", "explorer")), daemon=True
        ).start()
        if not files:
            return "VOICE: Opened Screenshots folder", "You have no saved screenshots yet, opening the folder."
        return "VOICE: Opened Screenshots folder", custom_reply or "Opening your screenshots folder."
    if act == "click_at" and "," in cmd.arg:
        xs, ys = cmd.arg.split(",", 1)
        win_input.move_cursor(int(xs), int(ys))
        time.sleep(0.04)
        win_input.left_click()
        return f"VISION CLICK: {cmd.note[:26]}", custom_reply or f"Selected {cmd.note}."
    if act == "double_click":
        win_input.double_click()
        return "VOICE: Double Click", custom_reply or "Double clicked."
    if act == "right_click":
        win_input.right_click()
        return "VOICE: Right Click", custom_reply or "Right clicked."
    if act == "press_escape":
        win_input.press_escape()
        return "VOICE: Escape", custom_reply or "Pressed escape."
    if act == "press_space":
        win_input.press_space()
        return "VOICE: Space", custom_reply or ""
    if act == "backspace":
        cnt = int(re.sub(r"\D", "", cmd.arg) or "1")
        win_input.press_backspace(cnt)
        return "VOICE: Backspace", ""
    if act == "delete_last_word":
        win_input.delete_last_word()
        return "VOICE: Deleted Word", ""
    if act == "copy":
        win_input.copy()
        return "VOICE: Copied", custom_reply or "Copied."
    if act == "paste":
        win_input.paste()
        return "VOICE: Pasted", custom_reply or "Pasted."
    if act == "cut":
        win_input.cut()
        return "VOICE: Cut", custom_reply or "Cut."
    if act == "undo":
        win_input.undo()
        return "VOICE: Undo", custom_reply or "Undone."
    if act == "select_all":
        win_input.select_all()
        return "VOICE: Select All", custom_reply or "Selected all."
    if act == "save":
        win_input.save()
        return "VOICE: Saved", custom_reply or "Saved."
    if act == "find":
        win_input.find()
        return "VOICE: Find", custom_reply or "Opening find."
    if act == "sleep_gestures":
        engine.is_sleeping = True
        engine.reset()
        return "VOICE: Gestures Paused", custom_reply or "Gestures paused."
    if act == "wake_gestures":
        engine.is_sleeping = False
        engine.reset()
        return "VOICE: Gestures Resumed", custom_reply or "Gestures resumed."
    if act == "zoom_percent":
        try:
            pct = int(re.sub(r"\D", "", cmd.arg) or "100")
        except ValueError:
            pct = 100
        actual_pct = win_input.zoom_to_percent(pct)
        return f"VOICE: Zoom -> {actual_pct}%", custom_reply or f"Zoomed to {actual_pct} percent."
    if act == "zoom_delta_percent":
        try:
            delta = int(cmd.arg)
        except ValueError:
            delta = 0
        actual_pct = win_input.zoom_by_percent(delta)
        return f"VOICE: Zoom -> {actual_pct}%", custom_reply or f"Zoomed to {actual_pct} percent."
    if act == "zoom_in":
        win_input.zoom(1, steps=2)
        return "VOICE: Zoom In (+)", custom_reply or "Zooming in."
    if act == "zoom_out":
        win_input.zoom(-1, steps=2)
        return "VOICE: Zoom Out (-)", custom_reply or "Zooming out."
    if act == "scroll_top":
        win_input.scroll_to_top()
        return "VOICE: Scrolled to Top", custom_reply or "Scrolled to top."
    if act == "scroll_bottom":
        win_input.scroll_to_bottom()
        return "VOICE: Scrolled to Bottom", custom_reply or "Scrolled to bottom."
    if act == "scroll_up":
        steps = max(1, int(re.sub(r"\D", "", cmd.arg) or "5"))
        win_input.scroll(1, steps=steps)
        return "VOICE: Scroll Up", custom_reply or "Scrolling up."
    if act == "scroll_down":
        steps = max(1, int(re.sub(r"\D", "", cmd.arg) or "5"))
        win_input.scroll(-1, steps=steps)
        return "VOICE: Scroll Down", custom_reply or "Scrolling down."
    if act == "click":
        win_input.left_click()
        return "VOICE: Left Click", custom_reply or "Clicked."
    if act == "minimize":
        win_input.minimize_window()
        return "VOICE: Minimized Window", custom_reply or "Minimized."
    if act == "maximize":
        win_input.maximize_window()
        return "VOICE: Maximized Window", custom_reply or "Maximized."
    if act == "close_tab":
        win_input.close_tab()
        return "VOICE: Closed Tab", custom_reply or "Closed tab."
    if act == "close_window":
        win_input.close_window()
        return "VOICE: Closed Window", custom_reply or "Closed window."
    if act == "switch_window":
        win_input.switch_window()
        return "VOICE: Switched Window", custom_reply or "Switched window."
    if act == "new_tab":
        win_input.new_tab()
        return "VOICE: New Tab", custom_reply or "Opened new tab."
    if act == "go_back":
        win_input.go_back()
        return "VOICE: Back", custom_reply or "Going back."
    if act == "go_forward":
        win_input.go_forward()
        return "VOICE: Forward", custom_reply or "Going forward."
    if act == "press_enter":
        win_input.press_enter()
        return "VOICE: Enter", custom_reply or ""
    if act == "volume_percent":
        try:
            pct = int(re.sub(r"\D", "", cmd.arg) or "50")
        except ValueError:
            pct = 50
        actual = win_input.set_volume_percent(pct)
        return f"VOICE: Volume -> {actual}%", custom_reply or f"Volume set to {actual} percent."
    if act == "volume_up":
        for _ in range(3):
            win_input.volume_up()
        return "VOICE: Volume Up", custom_reply or "Volume up."
    if act == "volume_down":
        for _ in range(3):
            win_input.volume_down()
        return "VOICE: Volume Down", custom_reply or "Volume down."
    if act == "volume_mute":
        win_input.volume_mute()
        return "VOICE: Mute Toggle", custom_reply or ""
    if act == "media_toggle":
        win_input.media_play_pause()
        return "VOICE: Play/Pause", custom_reply or ""
    if act == "type_text" and cmd.arg:
        win_input.type_text(cmd.arg)
        return f"VOICE: Typed '{cmd.arg[:24]}'", "" if st.mode == "dictation" else (custom_reply or "Typed.")
    if act == "search_web" and cmd.arg:
        prev_hwnds = win_input.get_visible_hwnd_set()
        webbrowser.open(f"https://www.google.com/search?q={urllib.parse.quote_plus(cmd.arg)}")
        threading.Thread(
            target=win_input.focus_launched_window, args=(prev_hwnds, ("google", "chrome", "edge")), daemon=True
        ).start()
        return f"VOICE: Google '{cmd.arg[:24]}'", custom_reply or f"Searching Google for {cmd.arg}."
    if act == "search_youtube" and cmd.arg:
        prev_hwnds = win_input.get_visible_hwnd_set()
        webbrowser.open(f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(cmd.arg)}")
        threading.Thread(
            target=win_input.focus_launched_window, args=(prev_hwnds, ("youtube", "chrome", "edge")), daemon=True
        ).start()
        return f"VOICE: YouTube '{cmd.arg[:22]}'", custom_reply or f"Searching YouTube for {cmd.arg}."
    if act == "open_url" and cmd.arg.startswith("https://"):
        prev_hwnds = win_input.get_visible_hwnd_set()
        webbrowser.open(cmd.arg)
        threading.Thread(
            target=win_input.focus_launched_window, args=(prev_hwnds, ("chrome", "edge")), daemon=True
        ).start()
        return f"VOICE: {cmd.note}", custom_reply or f"Opening {cmd.note}."
    if act == "open_app":
        if _launch_app_and_focus(cmd.arg, win_input):
            return f"VOICE: Opened {cmd.arg}", custom_reply or f"Opening {cmd.arg}."
        return f"VOICE: Could not open {cmd.arg}", f"Could not open {cmd.arg}."
    return f"HEARD: '{cmd.raw_text[:28]}' (No match)", ""
