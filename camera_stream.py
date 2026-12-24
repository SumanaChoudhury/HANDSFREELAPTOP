import threading
import time
from typing import Optional, Tuple
import cv2
import numpy as np
class CameraStream:
    """Producer-consumer webcam reader with a 1-frame overwrite slot.

    Keeping only the most recent frame prevents unbounded FIFO queue buildup
    when ML inference takes longer than the camera's 33 ms frame interval.
    """

    def __init__(self, camera_index: int = 0, width: int = 640, height: int = 480) -> None:
        self.camera_index = camera_index
        self.width = width
        self.height = height
        self._cap: Optional[cv2.VideoCapture] = None
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._latest_frame: Optional[np.ndarray] = None
        self._latest_ts_ms: int = 0
        self._frame_seq: int = 0
        self._running = False
        self.paused = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Open the webcam (DirectShow on Windows for fast startup) and start capture."""
        with self._lifecycle_lock:
            if self._running:
                return
            self._cap = cv2.VideoCapture(self.camera_index, cv2.CAP_DSHOW)
            if not self._cap.isOpened():
                self._cap = cv2.VideoCapture(self.camera_index)
            if not self._cap.isOpened():
                raise RuntimeError(f"Could not open webcam at index {self.camera_index}.")

            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

            self.paused = False
            self._running = True
            self._thread = threading.Thread(target=self._capture_loop, daemon=True)
            self._thread.start()

    def pause(self) -> None:
        """Release the OS camera handle temporarily so another app (Windows Camera) can use it."""
        with self._lifecycle_lock:
            if self.paused:
                return
            self.paused = True
            self._stop_locked()

    def resume(self) -> None:
        """Re-acquire the webcam after a temporary pause."""
        if not self.paused and self._running:
            return
        try:
            self.start()
        except Exception as exc:
            self.paused = True
            print(f"[CAMERA] Could not resume webcam yet: {exc}")

    def _capture_loop(self) -> None:
        while self._running and self._cap is not None:
            ok, frame = self._cap.read()
            if not ok:
                time.sleep(0.005)
                continue
            # Mirror horizontally so moving your hand right moves the cursor right.
            frame = cv2.flip(frame, 1)
            ts_ms = int(time.monotonic() * 1000)
            with self._lock:
                self._latest_frame = frame
                self._latest_ts_ms = ts_ms
                self._frame_seq += 1

    def read_latest(self, last_seq: int) -> Tuple[Optional[np.ndarray], int, int]:
        """Return (frame_copy, timestamp_ms, seq) only if a newer frame arrived."""
        with self._lock:
            if self._latest_frame is None or self._frame_seq == last_seq:
                return None, 0, last_seq
            return self._latest_frame.copy(), self._latest_ts_ms, self._frame_seq

    def _stop_locked(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._cap is not None:
            self._cap.release()
            self._cap = None

    def stop(self) -> None:
        """Stop the capture thread and release the OS camera handle."""
        with self._lifecycle_lock:
            self._stop_locked()
