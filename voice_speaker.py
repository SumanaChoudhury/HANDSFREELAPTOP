import queue
import re
import subprocess
import threading
from typing import Callable, Optional


_PS_TTS_SCRIPT = r"""
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$synth.Rate = 1
while ($null -ne ($line = [Console]::In.ReadLine())) {
    if ($line -eq '__EXIT__') { break }
    $clean = $line.Trim()
    if ($clean.Length -gt 0) {
        $synth.Speak($clean)
        [Console]::Out.WriteLine('__DONE__')
        [Console]::Out.Flush()
    }
}
"""


class VoiceSpeaker:
    """Non-blocking Windows SAPI speaker with echo-gate callback for VoiceListener."""

    def __init__(self, on_speaking_changed: Optional[Callable[[bool], None]] = None) -> None:
        self.enabled = True
        self._on_speaking_changed = on_speaking_changed
        self._queue: queue.Queue[str] = queue.Queue(maxsize=4)
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen[str]] = None

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._proc is not None and self._proc.stdin is not None:
            try:
                self._proc.stdin.write("__EXIT__\n")
                self._proc.stdin.flush()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
        if self._proc is not None:
            try:
                self._proc.kill()
            except Exception:
                pass
            self._proc = None

    def speak(self, text: str) -> None:
        if not self.enabled or not text:
            return
        clean = re.sub(r"[\r\n]+", " ", text).strip()[:280]
        if not clean:
            return
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
        self._queue.put_nowait(clean)

    def _notify_speaking(self, active: bool) -> None:
        if self._on_speaking_changed is not None:
            try:
                self._on_speaking_changed(active)
            except Exception:
                pass

    def _ensure_proc(self) -> Optional[subprocess.Popen[str]]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", _PS_TTS_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            creationflags=flags,
        )
        return self._proc

    def _worker(self) -> None:
        while self._running:
            try:
                phrase = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue

            if not self.enabled:
                continue

            self._notify_speaking(True)
            try:
                proc = self._ensure_proc()
                if proc is not None and proc.stdin is not None and proc.stdout is not None:
                    proc.stdin.write(phrase + "\n")
                    proc.stdin.flush()
                    proc.stdout.readline()
            except Exception:
                self._proc = None
            finally:
                self._notify_speaking(False)
