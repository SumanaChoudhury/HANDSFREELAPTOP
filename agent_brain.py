from collections import deque
from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
import urllib.parse
import webbrowser

import requests

from file_ops import _is_protected, get_search_roots, resolve_known_folder
from gesture_engine import GestureEngine
from screen_vision import locate_screen_target
from voice_ai import (
    ALLOWED_APPS,
    ALLOWED_URLS,
    VoiceCommand,
    VoiceCommandRouter,
    VoiceSessionState,
    _launch_app_and_focus,
    execute_voice_command,
)
from win_input import WinInput


AGENT_MODELS = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-2.5-flash",
)

# Instant zero-RTT phrases handled locally without hitting Gemini API
FAST_REFLEX_PHRASES = {
    "scroll down",
    "scroll up",
    "page down",
    "page up",
    "scroll to top",
    "scroll to bottom",
    "zoom in",
    "zoom out",
    "reset zoom",
    "normal zoom",
    "refresh",
    "click refresh",
    "reload",
    "refresh desktop",
    "click",
    "left click",
    "double click",
    "right click",
    "enter",
    "press enter",
    "escape",
    "press escape",
    "cancel",
    "space",
    "backspace",
    "delete last word",
    "volume up",
    "volume down",
    "mute",
    "unmute",
    "play",
    "pause",
    "play pause",
    "open camera",
    "close camera",
    "take screenshot",
    "take a screenshot",
    "open screenshot",
    "open last screenshot",
    "open the last screenshot",
    "open the last taken screenshot",
    "open latest screenshot",
    "change background",
    "change wallpaper",
    "next wallpaper",
    "show desktop",
    "minimize",
    "maximize",
    "close tab",
    "close window",
    "new tab",
    "switch window",
    "go back",
    "go forward",
    "pause gestures",
    "stop detecting",
    "wake up",
    "resume gestures",
    "start detecting",
    "copy",
    "paste",
    "cut",
    "undo",
    "select all",
    "save",
    "find",
}

# Patterns that must NEVER run in PowerShell even if confirmed
PS_HARD_BLOCK_PATTERNS = (
    r"\bformat(?:-volume|\.com)?\b",
    r"\bdiskpart\b",
    r"\bbcdedit\b",
    r"\bbootrec\b",
    r"\bvssadmin\s+delete\b",
    r"\bwbadmin\b",
    r"\bcipher\s+/w\b",
    r"\breg\s+delete\b",
    r"\bremove-item\b.*\bc:\\(?:windows|program files|programdata)\b",
    r"\b(?:rm|del|rd|rmdir|erase)\b.*\bc:\\(?:windows|program files|programdata)\b",
    r"\b(?:rm|del|rd|rmdir|erase|remove-item)\s+['\"]?c:\\['\"]?(?:\s|$)",
    r"\bstop-computer\b",
    r"\brestart-computer\b",
    r"\bshutdown\s+/(?:s|r|p)\b",
)

PS_MUTATION_MARKERS = (
    ";",
    "&&",
    "||",
    ">",
    "$(",
    "`",
    "invoke-expression",
    "iex ",
    "iex(",
    "start-process",
    "stop-process",
    "remove-",
    "set-",
    "new-",
    "clear-",
    "disable-",
    "enable-",
    "install-",
    "uninstall-",
    "move-",
    "copy-",
    "rename-",
    "restart-",
    "stop-",
    "add-content",
    "set-content",
    "out-file",
    "invoke-webrequest",
    "invoke-restmethod",
    "curl ",
    "wget ",
    "rm ",
    "del ",
    "erase ",
    "rmdir ",
    "rd ",
    "mkdir ",
    "md ",
    "kill ",
    "taskkill",
    "reg ",
    "net ",
    "sc ",
    "pip ",
    "winget ",
    "npm ",
    "choco ",
    "python ",
    "python3 ",
    "powershell",
    "cmd ",
)

PS_SAFE_START_VERBS = (
    "get-date",
    "get-location",
    "get-childitem",
    "get-content",
    "get-process",
    "get-service",
    "get-item",
    "get-itemproperty",
    "get-volume",
    "get-disk",
    "get-netipaddress",
    "get-netadapter",
    "get-ciminstance",
    "get-computerinfo",
    "get-uptime",
    "get-psdrive",
    "dir",
    "ls",
    "whoami",
    "hostname",
    "ipconfig",
    "systeminfo",
    "tasklist",
    "where",
    "echo",
    "write-output",
    "test-path",
    "resolve-path",
)


def classify_powershell(command: str) -> str:
    """Return 'blocked', 'safe', or 'confirm' for a PowerShell command."""
    cmd = command.strip()
    if not cmd:
        return "blocked"
    low = cmd.lower()

    for pat in PS_HARD_BLOCK_PATTERNS:
        if re.search(pat, low):
            return "blocked"

    # Reject any write/exec/chaining marker for auto-run
    if any(tok in low for tok in PS_MUTATION_MARKERS):
        return "confirm"

    # Check every pipeline segment begins with a safe read-only verb/cmdlet
    segments = [seg.strip() for seg in cmd.split("|") if seg.strip()]
    if not segments:
        return "blocked"
    pipe_filters = (
        "select-object",
        "select",
        "where-object",
        "where",
        "sort-object",
        "sort",
        "measure-object",
        "measure",
        "format-table",
        "format-list",
        "ft",
        "fl",
        "out-string",
        "head",
        "group-object",
    )
    first_tok = segments[0].split()[0].lower()
    if first_tok not in PS_SAFE_START_VERBS:
        return "confirm"
    for seg in segments[1:]:
        seg_tok = seg.split()[0].lower()
        if seg_tok not in PS_SAFE_START_VERBS and seg_tok not in pipe_filters:
            return "confirm"
    return "safe"


def run_powershell_cmd(command: str, timeout: float = 10.0) -> Dict[str, Any]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=flags,
        )
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        return {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "stdout": out[:1800],
            "stderr": err[:600],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Command timed out after {timeout:.0f}s."}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def get_system_info(topic: str = "all") -> Dict[str, Any]:
    t = (topic or "all").lower().strip()
    now = datetime.datetime.now()
    info: Dict[str, Any] = {"time": now.strftime("%I:%M %p"), "date": now.strftime("%A, %d %B %Y")}
    if t in ("time", "date"):
        return info

    queries: List[str] = []
    if t in ("all", "battery"):
        queries.append(
            "$b = Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue; "
            "if ($b) { 'Battery: ' + $b.EstimatedChargeRemaining + '% (Status ' + $b.BatteryStatus + ')' } else { 'Battery: Desktop/No battery' }"
        )
    if t in ("all", "memory", "ram"):
        queries.append(
            "$os = Get-CimInstance Win32_OperatingSystem; "
            "$used = [math]::Round(($os.TotalVisibleMemorySize - $os.FreePhysicalMemory)/1MB,1); "
            "$tot = [math]::Round($os.TotalVisibleMemorySize/1MB,1); "
            "'RAM: ' + $used + '/' + $tot + ' GB used'"
        )
    if t in ("all", "disk", "storage"):
        queries.append(
            "$d = Get-PSDrive C; 'Disk C: ' + [math]::Round($d.Free/1GB,1) + ' GB free of ' + [math]::Round(($d.Free+$d.Used)/1GB,1) + ' GB'"
        )
    if t in ("all", "cpu"):
        queries.append(
            "$c = (Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average; 'CPU: ' + $c + '%'"
        )
    if t == "processes":
        queries.append(
            "(Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 8 Name, @{N='MB';E={[math]::Round($_.WorkingSet64/1MB,0)}} | Out-String).Trim()"
        )
    if t in ("wifi", "network", "ip"):
        queries.append(
            "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {$_.InterfaceAlias -notlike '*Loopback*'} | Select-Object -First 3 InterfaceAlias, IPAddress | Out-String).Trim()"
        )
    if queries:
        res = run_powershell_cmd(" ; ".join(queries), timeout=6.0)
        info["details"] = res.get("stdout") or res.get("stderr") or res.get("error", "")
    return info


TOOL_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "name": "list_folder",
        "description": "List files and folders inside a user folder (e.g. desktop, downloads, documents, pictures, screenshots, videos, music, or an absolute path).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "folder": {"type": "STRING", "description": "Folder alias or full path."},
                "max_items": {"type": "INTEGER", "description": "Max entries to return (default 30)."},
            },
            "required": ["folder"],
        },
    },
    {
        "name": "find_files",
        "description": "Search user folders (desktop, downloads, documents, pictures, etc.) for files or folders matching a query.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Partial file or folder name."},
                "folder": {"type": "STRING", "description": "Optional folder alias/path to narrow search."},
                "kind": {"type": "STRING", "description": "any, file, or folder."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "open_path",
        "description": "Open a specific file or folder in its default Windows app or File Explorer.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target": {"type": "STRING", "description": "Full path, folder alias (e.g. downloads), or file/folder name."},
                "folder": {"type": "STRING", "description": "Optional folder alias to search in."},
            },
            "required": ["target"],
        },
    },
    {
        "name": "file_op",
        "description": "Perform copy, move (cut), rename, create folder (mkdir), or undo last file operation.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "op": {"type": "STRING", "description": "One of: copy, move, rename, mkdir, undo."},
                "source": {"type": "STRING", "description": "Source file/folder path or name (for copy/move/rename)."},
                "source_folder": {"type": "STRING", "description": "Optional source folder alias (e.g. desktop)."},
                "dest_folder": {"type": "STRING", "description": "Destination folder alias or path (for copy/move/mkdir parent)."},
                "new_name": {"type": "STRING", "description": "New name (for rename or mkdir)."},
            },
            "required": ["op"],
        },
    },
    {
        "name": "trash_item",
        "description": "Safely request deleting a file or folder to the Windows Recycle Bin. Always stages a voice confirmation prompt for the user unless already confirmed.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target": {"type": "STRING", "description": "Full path or name of file/folder."},
                "folder": {"type": "STRING", "description": "Optional source folder alias."},
            },
            "required": ["target"],
        },
    },
    {
        "name": "open_app_or_url",
        "description": "Open a Windows application (word, notepad, wordpad, chrome, edge, vs code, explorer, calculator, paint, terminal, powershell, settings, whatsapp, task manager, clock, store, antigravity) OR open a URL OR search Google/YouTube.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mode": {"type": "STRING", "description": "app, url, search_web, or search_youtube."},
                "target": {"type": "STRING", "description": "App name, https:// URL, or search query."},
            },
            "required": ["mode", "target"],
        },
    },
    {
        "name": "camera_control",
        "description": "Open or close the Windows Camera app (automatically pauses/resumes the hand-tracking webcam so there is no device conflict).",
        "parameters": {
            "type": "OBJECT",
            "properties": {"action": {"type": "STRING", "description": "open or close."}},
            "required": ["action"],
        },
    },
    {
        "name": "screenshot_action",
        "description": "Take a screenshot, open the latest screenshot, or open the Screenshots folder.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"action": {"type": "STRING", "description": "take, open_latest, or open_folder."}},
            "required": ["action"],
        },
    },
    {
        "name": "change_wallpaper",
        "description": "Change the desktop background wallpaper (cycles automatically or matches an optional keyword/theme).",
        "parameters": {
            "type": "OBJECT",
            "properties": {"query": {"type": "STRING", "description": "Optional theme/filename keyword."}},
        },
    },
    {
        "name": "gui_action",
        "description": "Send keyboard, mouse, scroll, zoom, window, refresh, or volume/media actions to the active window or Windows OS.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": (
                        "One of: refresh, refresh_desktop, scroll_up, scroll_down, scroll_top, scroll_bottom, "
                        "zoom_in, zoom_out, zoom_percent, zoom_delta_percent, click, double_click, right_click, "
                        "minimize, maximize, close_tab, close_window, switch_window, new_tab, go_back, go_forward, "
                        "press_start, show_desktop, press_enter, press_escape, press_space, backspace, delete_last_word, "
                        "copy, paste, cut, undo, select_all, save, find, volume_up, volume_down, volume_percent, "
                        "volume_mute, media_toggle, sleep_gestures, wake_gestures."
                    ),
                },
                "arg": {"type": "STRING", "description": "Optional number/argument (e.g. '150' for zoom_percent, '+20' for zoom_delta_percent, '50' for volume_percent, '10' for scroll steps)."},
                "target_window": {"type": "STRING", "description": "Optional window title hint (e.g. chrome, word, youtube, notepad)."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "click_on_screen",
        "description": "Use vision to look at the live laptop screen and click a visible button, icon, Chrome profile, tab, link, or UI element.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"description": {"type": "STRING", "description": "What visible UI element to click."}},
            "required": ["description"],
        },
    },
    {
        "name": "type_or_dictate",
        "description": "Type text directly into an active editor (optionally opening Word/Notepad first), or enter/exit continuous voice dictation mode.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mode": {"type": "STRING", "description": "type_once, start_dictation, or stop_dictation."},
                "text": {"type": "STRING", "description": "Text to type when mode is type_once."},
                "app": {"type": "STRING", "description": "Optional editor to open first: word, notepad, or wordpad."},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "system_info",
        "description": "Read laptop status: time, date, battery, RAM/memory, disk space, CPU usage, top processes, or Wi-Fi/IP.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING", "description": "all, battery, disk, memory, cpu, time, processes, or wifi."},
            },
        },
    },
    {
        "name": "run_powershell",
        "description": (
            "Power-mode tool: run a Windows PowerShell command for tasks not covered by the dedicated tools. "
            "Safe read-only commands run immediately; state-changing commands automatically pause to ask the user for voice confirmation; "
            "catastrophic system-destroying commands are blocked."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "command": {"type": "STRING", "description": "PowerShell command to run."},
                "reason": {"type": "STRING", "description": "Short 3-8 word explanation of what this command will do."},
            },
            "required": ["command", "reason"],
        },
    },
]

AGENT_SYSTEM_PROMPT = """You are Fluffy, a smart, snappy, friendly hands-free Windows laptop assistant running on the user's computer (username: sumana). Your name is Fluffy — never call yourself Antigravity or Gemini.
You have real tools to inspect the filesystem, manage files/folders, control apps/windows/camera/wallpaper/screenshots, see & click on screen, type/dictate text (including drafting letters/notes directly into Word or Notepad), read system info, and run PowerShell (safe read-only immediately; state-changing commands automatically ask user confirmation).

Rules:
1. Act directly and proactively using tools — do NOT make the user memorize exact phrasing.
2. When the user refers to a file/folder vaguely ("my hall ticket", "that PDF", "it", "the folder"), search with find_files/list_folder first instead of guessing.
3. For multi-step requests ("create folder Exams on desktop, copy my hall ticket there, and open it"), chain multiple tool calls in sequence until done.
4. For destructive file deletion, always use trash_item (never rm/Remove-Item via PowerShell).
5. If a tool returns status='needs_confirmation', STOP calling more tools and concisely ask the user to confirm ("yes" or "cancel") in your spoken reply.
6. Keep your final spoken reply ultra-short, natural, friendly, and 1 sentence max (it will be read aloud by TTS). Avoid markdown, bullet points, or long paths in spoken replies.
7. If asked a general knowledge question (no laptop action needed), just answer concisely in 1 sentence."""


@dataclass
class AgentResult:
    hud_status: str
    spoken_reply: str
    tool_steps: int = 0


class VoiceAgent:
    """Hybrid assistant: fast local reflexes + dictation/confirm FSM + multi-step Gemini tool loop."""

    def __init__(
        self,
        gemini_api_key: str,
        win_input: WinInput,
        engine: GestureEngine,
        state: Optional[VoiceSessionState] = None,
        on_pause_camera: Optional[Callable[[], None]] = None,
        on_resume_camera: Optional[Callable[[], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        max_steps: int = 6,
    ) -> None:
        self.gemini_api_key = gemini_api_key.strip()
        self.win_input = win_input
        self.engine = engine
        self.state = state if state is not None else VoiceSessionState()
        self.local_router = VoiceCommandRouter(gemini_api_key=self.gemini_api_key, state=self.state)
        self.on_pause_camera = on_pause_camera
        self.on_resume_camera = on_resume_camera
        self.on_status = on_status
        self.max_steps = max_steps

        self.last_error = ""
        self._history: Deque[Dict[str, str]] = deque(maxlen=10)
        self._last_path: str = ""
        # Reuse HTTPS connection (TCP + TLS keep-alive cuts ~200-400ms per Gemini turn)
        self._http = requests.Session()
        self._http.headers.update({"x-goog-api-key": self.gemini_api_key})

    @property
    def ai_enabled(self) -> bool:
        return bool(self.gemini_api_key)

    def _emit_status(self, msg: str) -> None:
        if self.on_status is not None:
            try:
                self.on_status(msg)
            except Exception:
                pass

    def _exec_local(self, cmd: VoiceCommand) -> AgentResult:
        hud, reply = execute_voice_command(
            cmd,
            self.win_input,
            self.engine,
            state=self.state,
            on_pause_camera=self.on_pause_camera,
            on_resume_camera=self.on_resume_camera,
        )
        return AgentResult(hud_status=hud, spoken_reply=reply, tool_steps=0)

    def _execute_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        fm = self.state.file_manager
        self._emit_status(f"AGENT: {name}...")
        print(f"[TOOL] {name}({json.dumps(args, ensure_ascii=False)[:140]})")

        try:
            if name == "list_folder":
                folder_q = str(args.get("folder", "desktop"))
                max_items = max(1, min(60, int(args.get("max_items", 30))))
                folder = fm.resolve_folder(folder_q)
                if folder is None or not folder.exists():
                    return {"ok": False, "error": f"Folder not found: {folder_q}"}
                entries = []
                for p in sorted(folder.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    if p.name.startswith("~$"):
                        continue
                    entries.append({"name": p.name, "type": "folder" if p.is_dir() else "file", "path": str(p)})
                    if len(entries) >= max_items:
                        break
                self._last_path = str(folder)
                return {"ok": True, "folder": str(folder), "count": len(entries), "items": entries}

            if name == "find_files":
                query = str(args.get("query", "")).strip()
                folder_q = str(args.get("folder", "")).strip()
                kind = str(args.get("kind", "any")).strip().lower() or "any"
                roots = [fm.resolve_folder(folder_q)] if folder_q else get_search_roots()
                matches = []
                for root in roots:
                    if root is None or not root.exists():
                        continue
                    for cand, _depth in fm._iter_candidates(root, kind=kind):
                        if query.lower().replace(" ", "") in cand.name.lower().replace(" ", "").replace("_", "").replace("-", ""):
                            matches.append({"name": cand.name, "type": "folder" if cand.is_dir() else "file", "path": str(cand)})
                        if len(matches) >= 12:
                            break
                    if len(matches) >= 12:
                        break
                if not matches:
                    fuzzy = fm.find_item(query, source_folder=folder_q, kind=kind)
                    if fuzzy is not None:
                        matches.append({"name": fuzzy.name, "type": "folder" if fuzzy.is_dir() else "file", "path": str(fuzzy)})
                if matches:
                    self._last_path = matches[0]["path"]
                return {"ok": bool(matches), "matches": matches}

            if name == "open_path":
                target = str(args.get("target", "")).strip()
                folder_q = str(args.get("folder", "")).strip()
                if re.match(r"^[a-z]:[\\/]", target, flags=re.IGNORECASE) and Path(target).exists():
                    os.startfile(target)
                    self._last_path = target
                    return {"ok": True, "opened": target}
                known = resolve_known_folder(target)
                if known is not None and known.exists():
                    os.startfile(str(known))
                    self._last_path = str(known)
                    return {"ok": True, "opened": str(known)}
                ok, item, msg = fm.open_file(target, source_folder=folder_q)
                if ok and item is not None:
                    self._last_path = str(item)
                return {"ok": ok, "message": msg, "path": str(item) if item else ""}

            if name == "file_op":
                op = str(args.get("op", "")).strip().lower()
                src_raw = str(args.get("source", "")).strip()
                src_folder = str(args.get("source_folder", "")).strip()
                dst_folder = str(args.get("dest_folder", "")).strip()
                new_name = str(args.get("new_name", "")).strip()

                if op == "undo":
                    ok, msg = fm.undo_last()
                    return {"ok": ok, "message": msg}
                if op == "mkdir":
                    ok, p, msg = fm.create_folder(new_name or src_raw, dst_folder or "desktop")
                    if ok and p:
                        self._last_path = str(p)
                    return {"ok": ok, "path": str(p) if p else "", "message": msg}

                # Resolve source item (direct path, last_path, or fuzzy lookup)
                src_path: Optional[Path] = None
                if re.match(r"^[a-z]:[\\/]", src_raw, flags=re.IGNORECASE) and Path(src_raw).exists():
                    src_path = Path(src_raw)
                elif src_raw:
                    src_path = fm.find_item(src_raw, source_folder=src_folder)
                elif self._last_path and Path(self._last_path).exists():
                    src_path = Path(self._last_path)

                if src_path is None:
                    return {"ok": False, "error": f"Could not find '{src_raw}'."}

                if op == "rename":
                    ok, msg = fm.rename_item(src_path.name, new_name, source_folder=str(src_path.parent))
                    if ok:
                        target_ext = src_path.suffix if src_path.is_file() and not Path(new_name).suffix else ""
                        self._last_path = str(src_path.parent / (new_name + target_ext))
                    return {"ok": ok, "message": msg}
                if op in ("copy", "move", "cut"):
                    norm_op = "copy" if op == "copy" else "cut"
                    ok, dst, msg = fm.copy_or_move(norm_op, src_path, dst_folder)
                    if ok and dst is not None:
                        self._last_path = str(dst)
                    return {"ok": ok, "dest": str(dst) if dst else "", "message": msg}
                return {"ok": False, "error": f"Unknown file_op: {op}"}

            if name == "trash_item":
                target_raw = str(args.get("target", "")).strip()
                folder_q = str(args.get("folder", "")).strip()
                target_path: Optional[Path] = None
                if re.match(r"^[a-z]:[\\/]", target_raw, flags=re.IGNORECASE) and Path(target_raw).exists():
                    target_path = Path(target_raw)
                elif target_raw:
                    target_path = fm.find_item(target_raw, source_folder=folder_q)
                if target_path is None:
                    return {"ok": False, "error": f"Could not find '{target_raw}'."}
                if _is_protected(target_path):
                    return {"ok": False, "error": "Refused: protected system path."}
                self.state.set_pending_delete(target_path)
                self._last_path = str(target_path)
                return {
                    "ok": True,
                    "status": "needs_confirmation",
                    "prompt": f"Delete {target_path.name} from {target_path.parent.name}? It will go to the Recycle Bin. Say yes delete or cancel.",
                }

            if name == "open_app_or_url":
                mode = str(args.get("mode", "app")).strip().lower()
                target = str(args.get("target", "")).strip()
                if mode == "url":
                    if not target.startswith(("https://", "http://")):
                        target = ALLOWED_URLS.get(target.lower(), "https://" + target)
                    prev = self.win_input.get_visible_hwnd_set()
                    webbrowser.open(target)
                    threading.Thread(
                        target=self.win_input.focus_launched_window, args=(prev, ("chrome", "edge")), daemon=True
                    ).start()
                    return {"ok": True, "opened_url": target}
                if mode == "search_web":
                    prev = self.win_input.get_visible_hwnd_set()
                    webbrowser.open(f"https://www.google.com/search?q={urllib.parse.quote_plus(target)}")
                    threading.Thread(
                        target=self.win_input.focus_launched_window, args=(prev, ("google", "chrome", "edge")), daemon=True
                    ).start()
                    return {"ok": True, "searched": target}
                if mode == "search_youtube":
                    prev = self.win_input.get_visible_hwnd_set()
                    webbrowser.open(f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(target)}")
                    threading.Thread(
                        target=self.win_input.focus_launched_window, args=(prev, ("youtube", "chrome", "edge")), daemon=True
                    ).start()
                    return {"ok": True, "searched_youtube": target}
                # mode == "app"
                app_low = target.lower()
                if app_low == "camera":
                    return self._execute_tool("camera_control", {"action": "open"})
                if app_low in ALLOWED_URLS:
                    return self._execute_tool("open_app_or_url", {"mode": "url", "target": ALLOWED_URLS[app_low]})
                if app_low in ALLOWED_APPS:
                    ok = _launch_app_and_focus(app_low, self.win_input, wait_sync=True)
                    return {"ok": ok, "app": app_low}
                # Fallback: try opening as a Windows app/path via os.startfile
                try:
                    os.startfile(target)
                    return {"ok": True, "opened": target}
                except Exception as exc:
                    return {"ok": False, "error": f"Could not open app '{target}': {exc}"}

            if name == "camera_control":
                act = "close_camera" if str(args.get("action", "open")).lower() == "close" else "open_camera"
                res = self._exec_local(VoiceCommand(act))
                return {"ok": True, "message": res.spoken_reply or res.hud_status}

            if name == "screenshot_action":
                sub = str(args.get("action", "take")).lower()
                if sub == "take":
                    res = self._exec_local(VoiceCommand("take_screenshot"))
                elif sub == "open_folder":
                    res = self._exec_local(VoiceCommand("open_screenshot", arg="folder"))
                else:
                    res = self._exec_local(VoiceCommand("open_screenshot", arg="latest"))
                return {"ok": True, "message": res.spoken_reply or res.hud_status}

            if name == "change_wallpaper":
                ok, info = self.win_input.change_wallpaper(str(args.get("query", "")))
                return {"ok": ok, "wallpaper": info}

            if name == "gui_action":
                act = str(args.get("action", "")).strip()
                arg = str(args.get("arg", "")).strip()
                hint = str(args.get("target_window", "")).strip().lower()
                res = self._exec_local(VoiceCommand(act, arg=arg, target_hint=hint))
                return {"ok": True, "message": res.hud_status}

            if name == "click_on_screen":
                desc = str(args.get("description", "")).strip()
                found, px, py, msg = locate_screen_target(
                    desc, self.gemini_api_key, self.win_input.screen_w, self.win_input.screen_h
                )
                if found:
                    self.win_input.move_cursor(px, py)
                    time.sleep(0.04)
                    self.win_input.left_click()
                return {"ok": found, "message": msg}

            if name == "type_or_dictate":
                mode = str(args.get("mode", "type_once")).strip().lower()
                text = str(args.get("text", ""))
                app = str(args.get("app", "")).strip().lower()
                if mode == "stop_dictation":
                    self.state.set_dictation(False)
                    return {"ok": True, "message": "Stopped dictation."}
                if mode == "start_dictation":
                    if app and app in ALLOWED_APPS:
                        _launch_app_and_focus(app, self.win_input, wait_sync=True)
                    self.state.set_dictation(True, target_app=app)
                    return {"ok": True, "message": f"Dictation mode started{f' in {app}' if app else ''}."}
                # type_once
                if app and app in ALLOWED_APPS:
                    _launch_app_and_focus(app, self.win_input, wait_sync=True)
                    time.sleep(0.6 if "word" in app else 0.25)
                else:
                    self.win_input.ensure_target_window_focused(target_hint=app)
                if text:
                    self.win_input.type_text(text)
                return {"ok": True, "typed_chars": len(text)}

            if name == "system_info":
                return get_system_info(str(args.get("topic", "all")))

            if name == "run_powershell":
                ps_cmd = str(args.get("command", "")).strip()
                reason = str(args.get("reason", "run a PowerShell command")).strip()
                verdict = classify_powershell(ps_cmd)
                if verdict == "blocked":
                    return {"ok": False, "error": "Blocked: this command looks dangerous and cannot run."}
                if verdict == "confirm":
                    self.state.set_pending_shell(ps_cmd, reason)
                    return {
                        "ok": True,
                        "status": "needs_confirmation",
                        "prompt": f"I want to run a PowerShell command to {reason}. Say yes run or cancel.",
                    }
                return run_powershell_cmd(ps_cmd)

            return {"ok": False, "error": f"Unknown tool: {name}"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _call_gemini(self, contents: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
        payload = {
            "contents": contents,
            "systemInstruction": {"parts": [{"text": AGENT_SYSTEM_PROMPT}]},
            "tools": [{"functionDeclarations": TOOL_DECLARATIONS}],
            "generationConfig": {"temperature": 0.15},
        }
        last_err = ""
        for model in AGENT_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                resp = self._http.post(url, json=payload, timeout=10.0)
                if resp.status_code in (404, 429, 503):
                    last_err = f"Gemini HTTP {resp.status_code}"
                    continue
                resp.raise_for_status()
                return resp.json(), ""
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else "HTTP"
                last_err = f"Gemini HTTP {code}"
            except Exception as exc:
                last_err = f"Gemini error: {type(exc).__name__}"
        return None, last_err

    @staticmethod
    def _is_fast_local_command(low: str) -> bool:
        # Compound requests ("close chrome and open word") must go to the multi-step agent loop
        if " and " in low or " then " in low:
            return False
        if low in FAST_REFLEX_PHRASES:
            return True
        if re.match(r"^zoom(?:\s+(?:in|out))?(?:\s+to|\s+by|\s+at)?\s+\d{1,3}\s*(?:%|percent)?$", low):
            return True
        if re.match(r"^(?:minimi[sz]e|maximi[sz]e)\s+(?:all|every)(?:\s+(?:the\s+)?(?:open\s+)?windows?)?$", low):
            return True
        if re.match(r"^(?:minimi[sz]e|maximi[sz]e|close|quit|exit)\s+(?:the\s+|my\s+)?[a-z0-9 ]{2,24}$", low):
            return True
        if re.match(r"^(?:open|launch|start)\s+(?:the\s+|my\s+)?(?:camera|word|microsoft word|notepad|calculator|calc|chrome|google chrome|edge|vs code|vscode|file explorer|explorer|settings|paint|terminal|powershell|task manager|whatsapp|youtube|google|gmail|github|downloads|desktop|documents|pictures|screenshots)(?:\s+(?:app|application|folder))?$", low):
            return True
        return False

    @staticmethod
    def _fast_tool_reply(fn_name: str, result: Dict[str, Any]) -> str:
        msg = str(result.get("message") or "").strip()
        if msg:
            return re.sub(r"^(?:VOICE|ASSISTANT|AI):\s*", "", msg).strip()
        if fn_name == "change_wallpaper":
            return "Background changed."
        if fn_name == "open_app_or_url":
            target = result.get("app") or result.get("opened") or result.get("searched") or result.get("searched_youtube") or "that"
            return f"Opening {target}."
        if fn_name == "open_path":
            return "Opened it."
        return "Done."

    def _record_turn(self, user_text: str, reply: str) -> None:
        if user_text:
            self._history.append({"role": "user", "text": user_text[:200]})
        if reply:
            self._history.append({"role": "assistant", "text": reply[:240]})

    def handle_utterance(self, text: str) -> AgentResult:
        t_start = time.monotonic()
        raw = text.strip()
        if not raw:
            return AgentResult("", "")
        low = re.sub(r"[-.,!?]+", " ", raw.lower())
        low = re.sub(r"\s+", " ", low).strip()

        # Strip optional wake/polite prefix ("hey fluffy", "fluffy", "ok fluffy")
        low = re.sub(r"^(?:hey|hi|hello|ok|okay)?\s*fluffy\s+", "", low).strip() or low

        # 0) Identity, greeting & memory reset (0ms local!)
        if low in ("what is your name", "whats your name", "what s your name", "who are you", "your name"):
            return AgentResult("FLUFFY: Ready", "I'm Fluffy, your hands-free laptop assistant!")
        if low in ("fluffy", "hey fluffy", "hi fluffy", "hello fluffy", "can you hear me", "are you there", "you there"):
            return AgentResult("FLUFFY: Listening", "Loud and clear! How can I help you?")
        if low in ("forget everything", "reset memory", "clear memory", "new conversation"):
            self._history.clear()
            self._last_path = ""
            return AgentResult("FLUFFY: Memory cleared", "Memory cleared. What next?")

        # 1) Pending PowerShell confirmation FSM
        if self.state.peek_pending_shell() is not None:
            if low in ("yes", "yes run", "yes run it", "run it", "confirm", "confirm run", "proceed", "ok", "okay"):
                ps_cmd, reason = self.state.pop_pending_shell()  # type: ignore[misc]
                self._emit_status("RUNNING POWERSHELL...")
                res = run_powershell_cmd(ps_cmd)
                if res.get("ok"):
                    out = res.get("stdout", "")
                    reply = f"Done: {out[:120]}" if out else f"Done. Completed {reason}."
                    self._record_turn(raw, reply)
                    return AgentResult("POWERSHELL: Done", reply, 1)
                err = res.get("stderr") or res.get("error") or "Command failed."
                reply = f"That command failed: {err[:120]}"
                self._record_turn(raw, reply)
                return AgentResult("POWERSHELL: Failed", reply, 1)
            if low in ("no", "cancel", "stop", "don t run", "dont run", "abort", "never mind", "nevermind"):
                _cmd, reason = self.state.pop_pending_shell()  # type: ignore[misc]
                reply = f"Cancelled {reason}."
                self._record_turn(raw, reply)
                return AgentResult("POWERSHELL: Cancelled", reply, 0)

        # 2) Pending Delete confirmation FSM
        if self.state.peek_pending_delete() is not None:
            if low in ("yes", "yes delete", "yes delete it", "confirm", "confirm delete", "delete it", "proceed", "ok", "okay"):
                res = self._exec_local(VoiceCommand("confirm_delete", raw_text=raw))
                self._record_turn(raw, res.spoken_reply)
                return res
            if low in ("no", "cancel", "stop", "don t delete", "dont delete", "never mind", "nevermind", "abort"):
                res = self._exec_local(VoiceCommand("cancel_delete", raw_text=raw))
                self._record_turn(raw, res.spoken_reply)
                return res

        # 3) Dictation Mode FSM (zero LLM RTT per sentence)
        if self.state.mode == "dictation":
            cmd = self.local_router._parse_dictation_mode(raw, low)
            return self._exec_local(cmd)

        # 4) Fast zero-RTT local reflexes (handles minimize/maximize/close/open/scroll/zoom/refresh/etc. in <5ms!)
        # Handle "minimize all (the) open windows" directly
        if re.search(r"minimi[sz]e\s+all", low):
            res = self._exec_local(VoiceCommand("show_desktop", raw_text=raw))
            self._record_turn(raw, res.spoken_reply)
            return res

        if self._is_fast_local_command(low):
            # Strip trailing "application"/"app" noise for cleaner local matching
            cleaned_for_local = re.sub(r"^(?:blue|please|just|can you|could you)\s+", "", low).strip()
            local_cmd = self.local_router.parse_local(cleaned_for_local) or self.local_router.parse_local(low)
            if local_cmd is not None:
                res = self._exec_local(local_cmd)
                self._record_turn(raw, res.spoken_reply or res.hud_status)
                ms = int((time.monotonic() - t_start) * 1000)
                return AgentResult(f"{res.hud_status} ({ms}ms)", res.spoken_reply, 0)

        # 5) Gemini Function-Calling Agent Loop (multi-step + memory!)
        if not self.gemini_api_key:
            fallback = self.local_router.resolve(raw)
            return self._exec_local(fallback)

        memory_lines = [f"{m['role'].upper()}: {m['text']}" for m in list(self._history)[-8:]]
        context_block = ""
        if memory_lines:
            context_block += "Recent conversation:\n" + "\n".join(memory_lines) + "\n"
        if self._last_path:
            context_block += f"Last referenced file/folder: {self._last_path}\n"
        user_prompt = f"{context_block}User request: {raw}" if context_block else raw

        contents: List[Dict[str, Any]] = [{"role": "user", "parts": [{"text": user_prompt}]}]
        steps_taken = 0
        final_text = ""

        # Simple one-shot tools can skip the redundant 2nd Gemini round-trip to cut latency in half!
        single_shot_tools = {
            "gui_action",
            "camera_control",
            "screenshot_action",
            "change_wallpaper",
            "open_app_or_url",
            "open_path",
            "type_or_dictate",
            "click_on_screen",
        }

        for step_idx in range(self.max_steps):
            self._emit_status("FLUFFY: Thinking...")
            data, err = self._call_gemini(contents)
            if data is None:
                self.last_error = err
                # Graceful offline fallback to local regex router!
                local_cmd = self.local_router.parse_local(raw)
                if local_cmd is not None:
                    res = self._exec_local(local_cmd)
                    self._record_turn(raw, res.spoken_reply)
                    return res
                return AgentResult(f"FLUFFY ERR: {err}", f"I could not reach Gemini right now ({err}).")

            self.last_error = ""
            candidates = data.get("candidates") or []
            if not candidates:
                break
            model_content = candidates[0].get("content") or {}
            parts = model_content.get("parts") or []
            contents.append(model_content)

            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            text_parts = [p.get("text", "").strip() for p in parts if "text" in p and p.get("text", "").strip()]

            if not fn_calls:
                final_text = " ".join(text_parts).strip()
                break

            fn_responses = []
            stop_for_confirm = False
            confirm_prompt = ""
            last_single_reply = ""
            all_single_shot = True

            for fc in fn_calls:
                steps_taken += 1
                fn_name = str(fc.get("name", ""))
                fn_args = fc.get("args") or {}
                result = self._execute_tool(fn_name, fn_args)
                fn_responses.append(
                    {"functionResponse": {"name": fn_name, "response": {"result": result}}}
                )
                if result.get("status") == "needs_confirmation":
                    stop_for_confirm = True
                    confirm_prompt = str(result.get("prompt", "Please say yes to confirm or cancel."))
                elif fn_name not in single_shot_tools or not result.get("ok"):
                    all_single_shot = False
                else:
                    last_single_reply = self._fast_tool_reply(fn_name, result)

            contents.append({"role": "user", "parts": fn_responses})
            if stop_for_confirm:
                final_text = confirm_prompt
                break
            # Fast return for single-step direct actions (no extra "Done!" LLM call!)
            if step_idx == 0 and all_single_shot and len(fn_calls) == 1 and last_single_reply:
                final_text = last_single_reply
                break

        reply = re.sub(r"[*_`#]+", "", final_text).strip() or "Done."
        self._record_turn(raw, reply)
        ms = int((time.monotonic() - t_start) * 1000)
        tag = f"FLUFFY ({steps_taken} step{'s' if steps_taken != 1 else ''}, {ms}ms)" if steps_taken else f"FLUFFY ({ms}ms)"
        return AgentResult(hud_status=f"{tag}: {reply[:42]}", spoken_reply=reply, tool_steps=steps_taken)


class AsyncVoiceAgent:
    """Runs VoiceAgent off the main UI/camera loop, dropping stale queued commands."""

    def __init__(self, agent: VoiceAgent) -> None:
        self.agent = agent
        self.current_status = ""
        self._in_q: queue.Queue[str] = queue.Queue(maxsize=8)
        self._out_q: queue.Queue[AgentResult] = queue.Queue(maxsize=8)
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_submitted: str = ""
        self._last_submitted_ts: float = 0.0
        agent.on_status = self._set_status

    def _set_status(self, text: str) -> None:
        self.current_status = text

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
        now = time.monotonic()
        norm = re.sub(r"\s+", " ", text.lower()).strip()
        # Ignore duplicate echoes/repeats inside 2.5s while not dictating
        if self.agent.state.mode != "dictation":
            if norm == self._last_submitted and (now - self._last_submitted_ts) < 2.5:
                print(f"[FLUFFY] Skipped duplicate: {text}")
                return
            # Flush stale queued commands so we only act on the user's latest request!
            while not self._in_q.empty():
                try:
                    dropped = self._in_q.get_nowait()
                    print(f"[FLUFFY] Dropped stale command: {dropped}")
                except queue.Empty:
                    break
        elif self._in_q.full():
            try:
                self._in_q.get_nowait()
            except queue.Empty:
                pass
        self._last_submitted = norm
        self._last_submitted_ts = now
        self._in_q.put_nowait(text)

    def poll_result(self) -> Optional[AgentResult]:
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
            try:
                result = self.agent.handle_utterance(text)
            except Exception as exc:
                print(f"[AGENT] Error: {exc}")
                result = AgentResult(f"AGENT ERR: {type(exc).__name__}", "Something went wrong while doing that.")
            finally:
                self.current_status = ""
            if self._out_q.full():
                try:
                    self._out_q.get_nowait()
                except queue.Empty:
                    pass
            self._out_q.put_nowait(result)
