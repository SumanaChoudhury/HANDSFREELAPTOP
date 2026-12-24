import ctypes
from ctypes import wintypes
import time

# Win32 SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_HOME = 0x24
VK_END = 0x23
VK_LEFT = 0x25
VK_RIGHT = 0x27
VK_SNAPSHOT = 0x2C  # PrintScreen
VK_0 = 0x30
VK_A = 0x41
VK_C = 0x43
VK_D = 0x44
VK_F = 0x46
VK_S = 0x53
VK_T = 0x54
VK_V = 0x56
VK_W = 0x57
VK_X = 0x58
VK_Z = 0x5A
VK_LWIN = 0x5B
VK_F4 = 0x73
VK_F5 = 0x74
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_OEM_PLUS = 0xBB
VK_OEM_MINUS = 0xBD

SPI_SETDESKWALLPAPER = 0x0014
SPIF_UPDATEINIFILE = 0x01
SPIF_SENDWININICHANGE = 0x02

SW_MAXIMIZE = 3
SW_MINIMIZE = 6

WHEEL_DELTA = 120


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


class WinInput:
    """Low-latency Windows OS input injector using User32 SendInput."""

    CONTROLLER_TITLE = "HandsFree Laptop Controller"

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT
        self._user32.SystemParametersInfoW.argtypes = [
            wintypes.UINT,
            wintypes.UINT,
            wintypes.LPWSTR,
            wintypes.UINT,
        ]
        self._user32.SystemParametersInfoW.restype = wintypes.BOOL
        # Opt into DPI awareness so cursor coordinates match physical laptop pixels.
        try:
            self._user32.SetProcessDPIAware()
        except Exception:
            pass
        self.screen_w = self._user32.GetSystemMetrics(0)
        self.screen_h = self._user32.GetSystemMetrics(1)
        self._last_zoom_pct = 100
        self._wallpaper_idx = -1

    def _get_window_title(self, hwnd: int) -> str:
        if not hwnd:
            return ""
        length = self._user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value

    def _activate_window(self, hwnd: int) -> None:
        """Reliably bring hwnd to foreground even when called from another thread/window."""
        if not hwnd:
            return
        if self._user32.IsIconic(hwnd):
            self._user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = self._user32.GetForegroundWindow()
        if fg == hwnd:
            return
        fg_tid = self._user32.GetWindowThreadProcessId(fg, None) if fg else 0
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(self._user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            self._user32.BringWindowToTop(hwnd)
            self._user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                self._user32.AttachThreadInput(cur_tid, fg_tid, False)
        time.sleep(0.03)

    def _find_visible_windows(self) -> list[tuple[int, str]]:
        GW_HWNDNEXT = 2
        hwnd = self._user32.GetTopWindow(None)
        skip_titles = {
            self.CONTROLLER_TITLE,
            "Program Manager",
            "Windows Input Experience",
            "Default IME",
            "MSCTFIME UI",
        }
        results: list[tuple[int, str]] = []
        while hwnd:
            if self._user32.IsWindowVisible(hwnd) and not self._user32.IsIconic(hwnd):
                title = self._get_window_title(hwnd)
                if title and title not in skip_titles:
                    results.append((hwnd, title))
            hwnd = self._user32.GetWindow(hwnd, GW_HWNDNEXT)
        return results

    def get_visible_hwnd_set(self) -> set[int]:
        return {hwnd for hwnd, _ in self._find_visible_windows()}

    def focus_launched_window(self, prev_hwnds: set[int], hint_keywords: tuple[str, ...] = ()) -> None:
        """Poll briefly off-thread for a newly opened (or matching) window and bring it on top."""
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            visible = self._find_visible_windows()
            for hwnd, _title in visible:
                if hwnd not in prev_hwnds:
                    self._activate_window(hwnd)
                    return
            for hwnd, title in visible:
                low = title.lower()
                if any(k in low for k in hint_keywords):
                    self._activate_window(hwnd)
                    return
            time.sleep(0.15)

    def ensure_target_window_focused(
        self, move_cursor_if_over_self: bool = False, target_hint: str = ""
    ) -> None:
        """Focus a named window (e.g. 'youtube') or the app behind our preview/console."""
        fg = self._user32.GetForegroundWindow()
        fg_title = self._get_window_title(fg)
        visible = self._find_visible_windows()

        target = fg
        hint = target_hint.strip().lower()
        if hint:
            for hwnd, title in visible:
                low = title.lower()
                if hint in low and "run.bat" not in low:
                    target = hwnd
                    break
            else:
                for hwnd, title in visible:
                    if hint in title.lower():
                        target = hwnd
                        break
        else:
            launcher_markers = ("run.bat", "command prompt", "cmd.exe", "powershell", "handsfree")
            fg_low = fg_title.lower()
            is_self_or_console = (
                fg_title == self.CONTROLLER_TITLE
                or not fg
                or any(m in fg_low for m in launcher_markers)
            )
            if is_self_or_console:
                for hwnd, title in visible:
                    t_low = title.lower()
                    if not any(m in t_low for m in launcher_markers):
                        target = hwnd
                        break
                else:
                    if visible:
                        target = visible[0][0]

        if target and target != fg:
            self._activate_window(target)

        if move_cursor_if_over_self and target:
            pt = wintypes.POINT()
            self._user32.GetCursorPos(ctypes.byref(pt))
            under_cursor = self._user32.WindowFromPoint(pt)
            root_under = self._user32.GetAncestor(under_cursor, 2) if under_cursor else 0  # GA_ROOT = 2
            if root_under != target:
                rect = wintypes.RECT()
                if self._user32.GetWindowRect(target, ctypes.byref(rect)):
                    cx = (rect.left + rect.right) // 2
                    cy = (rect.top + rect.bottom) // 2
                    self.move_cursor(cx, cy)
                    time.sleep(0.015)

    def _send(self, *inputs: INPUT) -> int:
        arr = (INPUT * len(inputs))(*inputs)
        return int(self._user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))

    @staticmethod
    def _key_input(vk: int, key_up: bool = False) -> INPUT:
        flags = KEYEVENTF_KEYUP if key_up else 0
        return INPUT(
            type=INPUT_KEYBOARD,
            union=_INPUT_UNION(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)),
        )

    @staticmethod
    def _mouse_input(dx: int = 0, dy: int = 0, mouse_data: int = 0, flags: int = 0) -> INPUT:
        return INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(
                mi=MOUSEINPUT(
                    dx=dx,
                    dy=dy,
                    mouseData=wintypes.DWORD(mouse_data & 0xFFFFFFFF),
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=None,
                )
            ),
        )

    def move_cursor(self, x: int, y: int) -> None:
        """Move cursor to exact screen pixel (x, y) via normalized [0..65535] coordinates."""
        x = max(0, min(self.screen_w - 1, int(x)))
        y = max(0, min(self.screen_h - 1, int(y)))
        abs_x = int(x * 65535 / max(1, self.screen_w - 1))
        abs_y = int(y * 65535 / max(1, self.screen_h - 1))
        self._send(self._mouse_input(dx=abs_x, dy=abs_y, flags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE))

    def left_click(self) -> None:
        """Synthesize a crisp left mouse click at the current cursor location."""
        self._send(
            self._mouse_input(flags=MOUSEEVENTF_LEFTDOWN),
            self._mouse_input(flags=MOUSEEVENTF_LEFTUP),
        )

    def double_click(self) -> None:
        self.left_click()
        time.sleep(0.05)
        self.left_click()

    def right_click(self) -> None:
        self._send(
            self._mouse_input(flags=MOUSEEVENTF_RIGHTDOWN),
            self._mouse_input(flags=MOUSEEVENTF_RIGHTUP),
        )

    def press_start(self) -> None:
        self.tap_vk(VK_LWIN)

    def show_desktop(self) -> None:
        self.hotkey(VK_LWIN, VK_D)

    def press_escape(self) -> None:
        self.tap_vk(VK_ESCAPE)

    def press_space(self) -> None:
        self.tap_vk(VK_SPACE)

    def copy(self) -> None:
        self.hotkey(VK_CONTROL, VK_C)

    def paste(self) -> None:
        self.hotkey(VK_CONTROL, VK_V)

    def cut(self) -> None:
        self.hotkey(VK_CONTROL, VK_X)

    def undo(self) -> None:
        self.hotkey(VK_CONTROL, VK_Z)

    def select_all(self) -> None:
        self.hotkey(VK_CONTROL, VK_A)

    def save(self) -> None:
        self.hotkey(VK_CONTROL, VK_S)

    def find(self) -> None:
        self.hotkey(VK_CONTROL, VK_F)

    def zoom(self, direction: int, steps: int = 1) -> None:
        """Zoom in (direction > 0) or out (direction < 0) via Ctrl + Mouse Wheel."""
        delta = WHEEL_DELTA * steps * (1 if direction > 0 else -1)
        self._send(self._key_input(VK_CONTROL, key_up=False))
        try:
            time.sleep(0.005)
            self._send(self._mouse_input(mouse_data=delta, flags=MOUSEEVENTF_WHEEL))
            time.sleep(0.005)
        finally:
            self._send(self._key_input(VK_CONTROL, key_up=True))

    def press_backspace(self, count: int = 1) -> None:
        for _ in range(max(1, count)):
            self.tap_vk(VK_BACK)

    def delete_last_word(self) -> None:
        self.hotkey(VK_CONTROL, VK_BACK)

    def scroll_to_top(self) -> None:
        self.hotkey(VK_CONTROL, VK_HOME)

    def scroll_to_bottom(self) -> None:
        self.hotkey(VK_CONTROL, VK_END)

    def zoom_to_percent(self, percent: int) -> int:
        """Reset browser/app zoom to 100% (Ctrl+0), then step to closest target %."""
        # Standard Chromium / Edge / VS Code zoom table relative to 100%
        zoom_table = {
            25: -7,
            33: -6,
            50: -5,
            67: -4,
            75: -3,
            80: -2,
            90: -1,
            100: 0,
            110: 1,
            125: 2,
            150: 3,
            175: 4,
            200: 5,
            250: 6,
            300: 7,
        }
        closest_pct = min(zoom_table.keys(), key=lambda p: abs(p - percent))
        steps = zoom_table[closest_pct]

        self.hotkey(VK_CONTROL, VK_0)
        time.sleep(0.05)
        if steps != 0:
            key = VK_OEM_PLUS if steps > 0 else VK_OEM_MINUS
            for _ in range(abs(steps)):
                self.hotkey(VK_CONTROL, key)
                time.sleep(0.025)
        self._last_zoom_pct = closest_pct
        return closest_pct

    def zoom_by_percent(self, delta_percent: int) -> int:
        target = max(25, min(300, self._last_zoom_pct + delta_percent))
        return self.zoom_to_percent(target)

    def scroll(self, direction: int, steps: int = 1) -> None:
        """Scroll vertically (direction > 0 up, < 0 down) in crisp individual ticks."""
        tick = WHEEL_DELTA * (1 if direction > 0 else -1)
        count = max(1, abs(int(steps)))
        for idx in range(count):
            self._send(self._mouse_input(mouse_data=tick, flags=MOUSEEVENTF_WHEEL))
            if idx + 1 < count:
                time.sleep(0.01)

    def tap_vk(self, vk: int) -> None:
        """Press and release a single virtual key."""
        self._send(self._key_input(vk, key_up=False), self._key_input(vk, key_up=True))

    def hotkey(self, *vks: int) -> None:
        """Press modifier/target keys down in order, then release in reverse order."""
        for vk in vks:
            self._send(self._key_input(vk, key_up=False))
        try:
            time.sleep(0.01)
        finally:
            for vk in reversed(vks):
                self._send(self._key_input(vk, key_up=True))

    def type_text(self, text: str) -> None:
        """Inject Unicode characters in batched SendInput calls, mapping \\n/\\t to real keys."""
        batch: list[INPUT] = []
        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                batch.append(self._key_input(VK_RETURN, key_up=False))
                batch.append(self._key_input(VK_RETURN, key_up=True))
            elif ch == "\t":
                batch.append(self._key_input(VK_TAB, key_up=False))
                batch.append(self._key_input(VK_TAB, key_up=True))
            else:
                code = ord(ch)
                # Handle BMP characters directly; encode astral chars as UTF-16 surrogate pairs
                if code <= 0xFFFF:
                    units = (code,)
                else:
                    utf16 = ch.encode("utf-16-le")
                    units = tuple(
                        int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)
                    )
                for u in units:
                    batch.append(
                        INPUT(
                            type=INPUT_KEYBOARD,
                            union=_INPUT_UNION(
                                ki=KEYBDINPUT(
                                    wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=None
                                )
                            ),
                        )
                    )
                    batch.append(
                        INPUT(
                            type=INPUT_KEYBOARD,
                            union=_INPUT_UNION(
                                ki=KEYBDINPUT(
                                    wVk=0,
                                    wScan=u,
                                    dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                                    time=0,
                                    dwExtraInfo=None,
                                )
                            ),
                        )
                    )
            if len(batch) >= 64:
                self._send(*batch)
                batch.clear()
        if batch:
            self._send(*batch)

    def minimize_window(self) -> None:
        """Minimize the currently focused foreground window."""
        hwnd = self._user32.GetForegroundWindow()
        if hwnd:
            self._user32.ShowWindow(hwnd, SW_MINIMIZE)

    def maximize_window(self) -> None:
        """Maximize the currently focused foreground window."""
        hwnd = self._user32.GetForegroundWindow()
        if hwnd:
            self._user32.ShowWindow(hwnd, SW_MAXIMIZE)

    def switch_window(self) -> None:
        self.hotkey(VK_MENU, VK_TAB)

    def new_tab(self) -> None:
        self.hotkey(VK_CONTROL, VK_T)

    def refresh_page(self) -> None:
        self.tap_vk(VK_F5)

    def refresh_desktop(self) -> None:
        """Focus the Windows Desktop shell (Progman/WorkerW) and press F5 to refresh icons."""
        progman = self._user32.FindWindowW("Progman", None)
        if progman:
            self._activate_window(progman)
        self.tap_vk(VK_F5)

    def is_desktop_active(self) -> bool:
        fg = self._user32.GetForegroundWindow()
        if not fg:
            return True
        cls_buf = ctypes.create_unicode_buffer(64)
        self._user32.GetClassNameW(fg, cls_buf, 64)
        return cls_buf.value in ("Progman", "WorkerW")

    def change_wallpaper(self, query: str = "") -> tuple[bool, str]:
        """Set the desktop background via SystemParametersInfoW, cycling user/Windows wallpapers."""
        import os

        candidates: list[str] = []
        search_dirs = [
            os.path.join(os.path.expanduser("~"), "Pictures", "Wallpapers"),
            os.path.join(os.path.expanduser("~"), "OneDrive", "Pictures", "Wallpapers"),
            r"C:\Windows\Web\Wallpaper",
        ]
        exts = (".jpg", ".jpeg", ".png", ".bmp")
        for base in search_dirs:
            if not os.path.isdir(base):
                continue
            for root, _dirs, files in os.walk(base):
                for fname in sorted(files):
                    if fname.lower().endswith(exts):
                        candidates.append(os.path.join(root, fname))

        if not candidates:
            return False, "No wallpaper images found on this laptop."

        # If the user asked for a specific wallpaper name/theme, try matching it first
        chosen = ""
        if query:
            q_low = query.lower().strip()
            for path in candidates:
                if q_low in os.path.basename(path).lower() or q_low in os.path.dirname(path).lower():
                    chosen = path
                    break
        if not chosen:
            self._wallpaper_idx = (self._wallpaper_idx + 1) % len(candidates)
            chosen = candidates[self._wallpaper_idx]

        ok = bool(
            self._user32.SystemParametersInfoW(
                SPI_SETDESKWALLPAPER,
                0,
                chosen,
                SPIF_UPDATEINIFILE | SPIF_SENDWININICHANGE,
            )
        )
        if not ok:
            return False, "Windows rejected the wallpaper change."
        return True, os.path.basename(chosen)

    def close_camera_app(self) -> bool:
        """Close the UWP Windows Camera app reliably even if it is not focused."""
        import subprocess

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            res = subprocess.run(
                ["taskkill", "/F", "/IM", "WindowsCamera.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                timeout=4.0,
            )
            return res.returncode == 0
        except Exception:
            return False

    def go_back(self) -> None:
        self.hotkey(VK_MENU, VK_LEFT)

    def go_forward(self) -> None:
        self.hotkey(VK_MENU, VK_RIGHT)

    def press_enter(self) -> None:
        self.tap_vk(VK_RETURN)

    def volume_up(self) -> None:
        self.tap_vk(VK_VOLUME_UP)

    def volume_down(self) -> None:
        self.tap_vk(VK_VOLUME_DOWN)

    def set_volume_percent(self, percent: int) -> int:
        """Set Windows master volume to target percent (0..100) via 2%-per-step hardware keys."""
        pct = max(0, min(100, int(percent)))
        down_inputs = []
        for _ in range(50):
            down_inputs.append(self._key_input(VK_VOLUME_DOWN, key_up=False))
            down_inputs.append(self._key_input(VK_VOLUME_DOWN, key_up=True))
        self._send(*down_inputs)
        time.sleep(0.03)
        up_steps = round(pct / 2)
        if up_steps > 0:
            up_inputs = []
            for _ in range(up_steps):
                up_inputs.append(self._key_input(VK_VOLUME_UP, key_up=False))
                up_inputs.append(self._key_input(VK_VOLUME_UP, key_up=True))
            self._send(*up_inputs)
        return up_steps * 2

    def take_screenshot(self) -> str:
        """Capture desktop screenshot into Pictures\\Screenshots and return saved path (or '')."""
        import os
        try:
            from PIL import ImageGrab
            out_dir = os.path.join(os.path.expanduser("~"), "Pictures", "Screenshots")
            os.makedirs(out_dir, exist_ok=True)
            filename = time.strftime("HandsFree_%Y%m%d_%H%M%S.png")
            out_path = os.path.join(out_dir, filename)
            ImageGrab.grab(all_screens=False).save(out_path)
            return out_path
        except Exception:
            self.hotkey(VK_LWIN, VK_SNAPSHOT)
            return ""

    def volume_mute(self) -> None:
        self.tap_vk(VK_VOLUME_MUTE)

    def media_play_pause(self) -> None:
        self.tap_vk(VK_MEDIA_PLAY_PAUSE)

    def close_tab(self) -> None:
        """Send Ctrl+W to close the active browser/editor tab."""
        self.hotkey(VK_CONTROL, VK_W)

    def close_window(self) -> None:
        """Send Alt+F4 to close the active window."""
        self.hotkey(VK_MENU, VK_F4)
