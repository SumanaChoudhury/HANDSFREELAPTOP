from collections import deque
from dataclasses import dataclass
import json
import math
import os
import time
from typing import Deque, List, Optional, Sequence, Tuple


# MediaPipe 21-landmark indices
WRIST = 0
THUMB_MCP = 2
THUMB_TIP = 4
INDEX_MCP = 5
INDEX_PIP = 6
INDEX_TIP = 8
MIDDLE_MCP = 9
MIDDLE_PIP = 10
MIDDLE_TIP = 12
RING_MCP = 13
RING_PIP = 14
RING_TIP = 16
PINKY_MCP = 17
PINKY_PIP = 18
PINKY_TIP = 20

Point = Sequence[float]  # Supports (x, y) or (x, y, z)


@dataclass
class GestureAction:
    """Output emitted by GestureEngine for a single processed frame."""

    mode: str  # "NO_HAND", "SLEEPING", "SLEEP_ARMING", "PAUSE", "AIR_MOUSE", "SCROLL", "ZOOM", "IDLE"
    cursor_xy: Optional[Tuple[int, int]] = None
    left_click: bool = False
    dwell_progress: float = 0.0  # 0.0 .. 1.0 (2.0s hover-to-click)
    sleep_progress: float = 0.0  # 0.0 .. 1.0 when holding Victory Sign / Thumbs Down
    scroll_delta: int = 0  # +1 = scroll up, -1 = scroll down, 0 = none
    zoom_delta: int = 0  # +1 = zoom in, -1 = zoom out, 0 = none
    pinch_norm: float = 0.0
    fingers_up: Tuple[bool, bool, bool, bool] = (False, False, False, False)
    aim_norm_xy: Optional[Tuple[float, float]] = None
    status_label: str = "Show hand to start"


def _dist2d(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _dist3d(a: Point, b: Point) -> float:
    az = a[2] if len(a) > 2 else 0.0
    bz = b[2] if len(b) > 2 else 0.0
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (az - bz) ** 2)


def _pip_straightness_cos(mcp: Point, pip: Point, tip: Point) -> float:
    """Cosine of angle between (MCP->PIP) and (PIP->TIP) in 3D (1.0=straight, <=0.5=bent)."""
    mz = mcp[2] if len(mcp) > 2 else 0.0
    pz = pip[2] if len(pip) > 2 else 0.0
    tz = tip[2] if len(tip) > 2 else 0.0
    v1 = (pip[0] - mcp[0], pip[1] - mcp[1], pz - mz)
    v2 = (tip[0] - pip[0], tip[1] - pip[1], tz - pz)
    n1 = math.sqrt(v1[0] ** 2 + v1[1] ** 2 + v1[2] ** 2)
    n2 = math.sqrt(v2[0] ** 2 + v2[1] ** 2 + v2[2] ** 2)
    if n1 < 1e-6 or n2 < 1e-6:
        return 1.0
    return (v1[0] * v2[0] + v1[1] * v2[1] + v1[2] * v2[2]) / (n1 * n2)


class GestureEngine:
    """Low-fatigue 3D kinematics + 2s Dwell-Click + Victory-Pause FSM."""

    def __init__(self, screen_w: int, screen_h: int, calibration_path: Optional[str] = None) -> None:
        self.screen_w = screen_w
        self.screen_h = screen_h
        self.calibration_path = calibration_path

        # Lower default ROI so your arm can rest comfortably near desk/lap level.
        self.roi_left = 0.20
        self.roi_right = 0.80
        self.roi_top = 0.28
        self.roi_bottom = 0.88
        if calibration_path and os.path.exists(calibration_path):
            self.load_calibration(calibration_path)

        self._smooth_x: Optional[float] = None
        self._smooth_y: Optional[float] = None

        # 2.0-second Dwell-Click FSM state
        self.dwell_seconds = 2.0
        self.dwell_radius_px = 28.0
        self._dwell_anchor_xy: Optional[Tuple[int, int]] = None
        self._dwell_start_ts: Optional[float] = None
        self._dwell_armed = True
        self._last_click_ts = 0.0

        # 2-finger (together) vertical scroll FSM state
        self._scroll_entered_ts: Optional[float] = None
        self._scroll_anchor_y: Optional[float] = None
        self._smooth_scroll_y: Optional[float] = None
        self._last_scroll_ts = 0.0
        self.scroll_step_threshold = 0.09

        # 3-finger Pinch-Spread Zoom FSM state
        self._zoom_entered_ts: Optional[float] = None
        self._zoom_anchor: Optional[float] = None
        self._smooth_pinch: Optional[float] = None
        self._last_zoom_ts = 0.0
        self.zoom_step_threshold = 0.10

        # Victory Sign (Sleep) / Thumbs Down (Wake) toggle state
        self.is_sleeping = False
        self.toggle_hold_seconds = 0.45
        self._sleep_arm_ts: Optional[float] = None
        self._v_anchor_y: Optional[float] = None
        self._wake_arm_ts: Optional[float] = None
        self._last_sleep_toggle_ts = 0.0

    def set_roi(self, left: float, right: float, top: float, bottom: float, save: bool = True) -> None:
        """Update and optionally persist the calibrated active camera zone."""
        l_val, r_val = min(left, right), max(left, right)
        t_val, b_val = min(top, bottom), max(top, bottom)
        # Ensure at least a comfortable 30% x 25% span so tiny boxes don't pin cursor to edges.
        if (r_val - l_val) < 0.30:
            cx = 0.5 * (l_val + r_val)
            l_val, r_val = cx - 0.15, cx + 0.15
        if (b_val - t_val) < 0.25:
            cy = 0.5 * (t_val + b_val)
            t_val, b_val = cy - 0.125, cy + 0.125

        self.roi_left = max(0.05, min(0.65, l_val))
        self.roi_right = max(self.roi_left + 0.30, min(0.95, r_val))
        self.roi_top = max(0.05, min(0.70, t_val))
        self.roi_bottom = max(self.roi_top + 0.25, min(0.95, b_val))
        if save and self.calibration_path:
            with open(self.calibration_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "roi_left": round(self.roi_left, 4),
                        "roi_right": round(self.roi_right, 4),
                        "roi_top": round(self.roi_top, 4),
                        "roi_bottom": round(self.roi_bottom, 4),
                    },
                    fh,
                    indent=2,
                )

    def reset_calibration(self) -> None:
        """Restore comfortable full-range camera ROI."""
        self.set_roi(0.18, 0.82, 0.24, 0.84, save=True)

    def load_calibration(self, path: str) -> None:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.set_roi(
                float(data["roi_left"]),
                float(data["roi_right"]),
                float(data["roi_top"]),
                float(data["roi_bottom"]),
                save=False,
            )
        except Exception:
            pass

    def _reset_dwell(self) -> None:
        self._dwell_anchor_xy = None
        self._dwell_start_ts = None
        self._dwell_armed = True

    def _reset_scroll(self) -> None:
        self._scroll_entered_ts = None
        self._scroll_anchor_y = None
        self._smooth_scroll_y = None

    def reset(self) -> None:
        self._smooth_x = None
        self._smooth_y = None
        self._reset_dwell()
        self._reset_scroll()
        self._zoom_entered_ts = None
        self._zoom_anchor = None
        self._smooth_pinch = None
        self._sleep_arm_ts = None
        self._v_anchor_y = None
        self._wake_arm_ts = None

    def _map_to_screen(self, nx: float, ny: float) -> Tuple[int, int]:
        """Map normalized camera coordinates inside calibrated ROI to screen pixels."""
        x_norm = (nx - self.roi_left) / max(1e-4, self.roi_right - self.roi_left)
        y_norm = (ny - self.roi_top) / max(1e-4, self.roi_bottom - self.roi_top)
        x_norm = max(0.0, min(1.0, x_norm))
        y_norm = max(0.0, min(1.0, y_norm))
        return int(x_norm * (self.screen_w - 1)), int(y_norm * (self.screen_h - 1))

    def _smooth_cursor(self, raw_x: int, raw_y: int) -> Tuple[int, int]:
        """Adaptive EMA with deadzone for steady hovering during 2s dwell."""
        if self._smooth_x is None or self._smooth_y is None:
            self._smooth_x = float(raw_x)
            self._smooth_y = float(raw_y)
            return raw_x, raw_y

        delta = math.hypot(raw_x - self._smooth_x, raw_y - self._smooth_y)
        if delta < 6.0:
            return int(self._smooth_x), int(self._smooth_y)

        alpha = min(0.50, max(0.14, delta / 220.0))
        self._smooth_x += alpha * (raw_x - self._smooth_x)
        self._smooth_y += alpha * (raw_y - self._smooth_y)
        return int(self._smooth_x), int(self._smooth_y)

    @staticmethod
    def _is_finger_up(pts: List[Point], tip: int, pip: int, mcp: int, palm_size: float) -> bool:
        cos_straight = _pip_straightness_cos(pts[mcp], pts[pip], pts[tip])
        tip_wrist = _dist2d(pts[tip], pts[WRIST])
        pip_wrist = _dist2d(pts[pip], pts[WRIST])
        tip_mcp_3d = _dist3d(pts[tip], pts[mcp])
        return (
            (tip_wrist > pip_wrist * 1.12 or cos_straight > 0.72)
            and (tip_mcp_3d / palm_size) > 0.45
        )

    @staticmethod
    def _is_thumbs_down(
        pts: List[Point],
        palm_size: float,
        index_up: bool,
        middle_up: bool,
        ring_up: bool,
        pinky_up: bool,
    ) -> bool:
        """Detect clear vertical Thumbs Down with all 4 other fingers curled."""
        if index_up or middle_up or ring_up or pinky_up:
            return False
        dy_down = (pts[THUMB_TIP][1] - pts[THUMB_MCP][1]) / palm_size
        dx = abs(pts[THUMB_TIP][0] - pts[THUMB_MCP][0]) / palm_size
        thumb_out = _dist3d(pts[THUMB_TIP], pts[INDEX_MCP]) / palm_size
        return dy_down > 0.35 and dy_down > dx * 1.1 and thumb_out > 0.40

    def _process_air_mouse(
        self, aim_norm: Tuple[float, float], pinch_norm: float, now: float
    ) -> GestureAction:
        raw_x, raw_y = self._map_to_screen(aim_norm[0], aim_norm[1])
        cursor_xy = self._smooth_cursor(raw_x, raw_y)

        # If we recently clicked, wait until cursor moves outside dwell zone or 1.2s cooldown
        if not self._dwell_armed:
            moved_away = (
                self._dwell_anchor_xy is not None
                and _dist2d(cursor_xy, self._dwell_anchor_xy) > self.dwell_radius_px * 1.2
            )
            if moved_away or (now - self._last_click_ts) >= 2.5:
                self._dwell_armed = True
                self._dwell_anchor_xy = cursor_xy
                self._dwell_start_ts = now
            return GestureAction(
                mode="AIR_MOUSE",
                cursor_xy=cursor_xy,
                pinch_norm=pinch_norm,
                aim_norm_xy=aim_norm,
                status_label="CLICKED! Move away to click again",
            )

        if self._dwell_anchor_xy is None:
            self._dwell_anchor_xy = cursor_xy
            self._dwell_start_ts = now

        dist_from_anchor = _dist2d(cursor_xy, self._dwell_anchor_xy)
        if dist_from_anchor > self.dwell_radius_px:
            # Cursor is moving -> reset dwell timer to new location
            self._dwell_anchor_xy = cursor_xy
            self._dwell_start_ts = now
            progress = 0.0
        else:
            assert self._dwell_start_ts is not None
            elapsed = now - self._dwell_start_ts
            progress = min(1.0, elapsed / self.dwell_seconds)

        # Lock cursor gently during final half-second of dwell so micro-tremors don't miss tiny icons
        if progress >= 0.70 and self._dwell_anchor_xy is not None:
            cursor_xy = self._dwell_anchor_xy

        clicked = False
        if progress >= 1.0 and (now - self._last_click_ts) >= 0.8:
            clicked = True
            self._last_click_ts = now
            self._dwell_armed = False
            self._dwell_start_ts = None
            label = "DWELL CLICK! (2.0s)"
        elif progress >= 0.15:
            remaining = max(0.0, self.dwell_seconds * (1.0 - progress))
            label = f"Hold steady to click... {remaining:.1f}s"
        else:
            label = "AIR MOUSE (Hold still 2s on a button to click)"

        return GestureAction(
            mode="AIR_MOUSE",
            cursor_xy=cursor_xy,
            left_click=clicked,
            dwell_progress=1.0 if clicked else progress,
            pinch_norm=pinch_norm,
            aim_norm_xy=aim_norm,
            status_label=label,
        )

    def process(self, landmarks: Optional[List[Point]]) -> GestureAction:
        now = time.monotonic()
        if not landmarks or len(landmarks) < 21:
            self.reset()
            if self.is_sleeping:
                return GestureAction(
                    mode="SLEEPING",
                    status_label="PAUSED / SLEEPING (Show Thumbs Down to wake)",
                )
            return GestureAction(mode="NO_HAND", status_label="No hand detected")

        palm_size = max(1e-4, _dist3d(landmarks[WRIST], landmarks[MIDDLE_MCP]))

        index_up = self._is_finger_up(landmarks, INDEX_TIP, INDEX_PIP, INDEX_MCP, palm_size)
        middle_up = self._is_finger_up(landmarks, MIDDLE_TIP, MIDDLE_PIP, MIDDLE_MCP, palm_size)
        ring_up = self._is_finger_up(landmarks, RING_TIP, RING_PIP, RING_MCP, palm_size)
        pinky_up = self._is_finger_up(landmarks, PINKY_TIP, PINKY_PIP, PINKY_MCP, palm_size)
        fingers = (index_up, middle_up, ring_up, pinky_up)

        aim_norm = (
            0.75 * landmarks[INDEX_MCP][0] + 0.25 * landmarks[INDEX_PIP][0],
            0.75 * landmarks[INDEX_MCP][1] + 0.25 * landmarks[INDEX_PIP][1],
        )
        pinch_norm = _dist2d(landmarks[THUMB_TIP], landmarks[INDEX_TIP]) / palm_size
        v_spread = _dist2d(landmarks[INDEX_TIP], landmarks[MIDDLE_TIP]) / palm_size
        scroll_y = 0.5 * (landmarks[INDEX_TIP][1] + landmarks[MIDDLE_TIP][1])
        thumbs_down = self._is_thumbs_down(landmarks, palm_size, index_up, middle_up, ring_up, pinky_up)
        two_fingers_up = index_up and middle_up and (not ring_up) and (not pinky_up)
        victory_sign = two_fingers_up and v_spread >= 0.40
        scroll_fingers_together = two_fingers_up and v_spread < 0.36
        toggle_ready = (now - self._last_sleep_toggle_ts) >= 0.8

        def attach(act: GestureAction) -> GestureAction:
            act.fingers_up = fingers
            act.aim_norm_xy = aim_norm
            return act

        # 1) SLEEP / WAKE GATE: Victory Sign (spread V) = Stop/Pause, Thumbs Down = Restart
        if self.is_sleeping:
            self._sleep_arm_ts = None
            self._v_anchor_y = None
            if thumbs_down and toggle_ready:
                if self._wake_arm_ts is None:
                    self._wake_arm_ts = now
                progress = min(1.0, (now - self._wake_arm_ts) / self.toggle_hold_seconds)
                if progress >= 1.0:
                    self.is_sleeping = False
                    self._wake_arm_ts = None
                    self._last_sleep_toggle_ts = now
                    return attach(
                        GestureAction(
                            mode="IDLE",
                            sleep_progress=1.0,
                            pinch_norm=pinch_norm,
                            status_label="ACTIVE! (Detection restarted)",
                        )
                    )
                return attach(
                    GestureAction(
                        mode="SLEEPING",
                        sleep_progress=progress,
                        pinch_norm=pinch_norm,
                        status_label=f"Hold Thumbs Down to restart ({int(progress * 100)}%)",
                    )
                )
            self._wake_arm_ts = None
            return attach(
                GestureAction(
                    mode="SLEEPING",
                    pinch_norm=pinch_norm,
                    status_label="PAUSED / SLEEPING (Show Thumbs Down to wake)",
                )
            )

        if victory_sign and toggle_ready:
            self._reset_dwell()
            self._reset_scroll()
            self._zoom_entered_ts = None
            self._zoom_anchor = None
            if self._sleep_arm_ts is None or self._v_anchor_y is None:
                self._sleep_arm_ts = now
                self._v_anchor_y = scroll_y
            elif abs(scroll_y - self._v_anchor_y) / palm_size > 0.18:
                # Hand moved vertically -> reset hold timer so moving V never sleeps accidentally
                self._sleep_arm_ts = now
                self._v_anchor_y = scroll_y

            progress = min(1.0, (now - self._sleep_arm_ts) / self.toggle_hold_seconds)
            if progress >= 1.0:
                self.is_sleeping = True
                self.reset()
                self._last_sleep_toggle_ts = now
                return attach(
                    GestureAction(
                        mode="SLEEPING",
                        sleep_progress=1.0,
                        pinch_norm=pinch_norm,
                        status_label="PAUSED / SLEEPING (Show Thumbs Down to wake)",
                    )
                )
            return attach(
                GestureAction(
                    mode="SLEEP_ARMING",
                    sleep_progress=progress,
                    pinch_norm=pinch_norm,
                    status_label=f"Hold Victory (spread V) to pause ({int(progress * 100)}%)",
                )
            )
        self._sleep_arm_ts = None
        self._v_anchor_y = None

        # 2) 2 FINGERS TOGETHER (Index + Middle together, R/P down): Scroll Up / Down
        if scroll_fingers_together:
            self._reset_dwell()
            self._zoom_entered_ts = None
            self._zoom_anchor = None
            if self._smooth_scroll_y is None:
                self._smooth_scroll_y = scroll_y
            else:
                self._smooth_scroll_y += 0.45 * (scroll_y - self._smooth_scroll_y)

            if self._scroll_entered_ts is None:
                self._scroll_entered_ts = now
                self._scroll_anchor_y = self._smooth_scroll_y
                return attach(
                    GestureAction(
                        mode="SCROLL",
                        pinch_norm=pinch_norm,
                        status_label="SCROLL MODE (Move 2 fingers Up / Down)",
                    )
                )

            if now - self._scroll_entered_ts < 0.10:
                self._scroll_anchor_y = self._smooth_scroll_y
                return attach(
                    GestureAction(
                        mode="SCROLL",
                        pinch_norm=pinch_norm,
                        status_label="SCROLL MODE (Move 2 fingers Up / Down)",
                    )
                )

            assert self._scroll_anchor_y is not None
            # Y decreases upward in image space -> (anchor - curr) > 0 means fingers moved UP
            delta_up = (self._scroll_anchor_y - self._smooth_scroll_y) / palm_size
            scroll_dir = 0
            label = "SCROLL MODE (Move 2 fingers Up / Down)"
            if now - self._last_scroll_ts >= 0.055:
                if delta_up >= self.scroll_step_threshold:
                    scroll_dir = 1
                    self._scroll_anchor_y = self._smooth_scroll_y
                    self._last_scroll_ts = now
                    label = "SCROLL UP (^)"
                elif delta_up <= -self.scroll_step_threshold:
                    scroll_dir = -1
                    self._scroll_anchor_y = self._smooth_scroll_y
                    self._last_scroll_ts = now
                    label = "SCROLL DOWN (v)"

            return attach(
                GestureAction(
                    mode="SCROLL",
                    scroll_delta=scroll_dir,
                    pinch_norm=pinch_norm,
                    status_label=label,
                )
            )
        else:
            self._reset_scroll()

        # 3) 1 FINGER (Index up, M/R/P down): Air Mouse + 2.0s Dwell Click
        if index_up and (not middle_up) and (not ring_up) and (not pinky_up):
            self._zoom_entered_ts = None
            self._zoom_anchor = None
            self._smooth_pinch = None
            return attach(self._process_air_mouse(aim_norm, pinch_norm, now))

        self._reset_dwell()

        # 3) 3 FINGERS UP (Index + Middle + Ring, Pinky down): Pinch-Spread Zoom Mode
        if index_up and middle_up and ring_up and (not pinky_up):
            if self._smooth_pinch is None:
                self._smooth_pinch = pinch_norm
            else:
                self._smooth_pinch += 0.42 * (pinch_norm - self._smooth_pinch)

            if self._zoom_entered_ts is None:
                self._zoom_entered_ts = now
                self._zoom_anchor = self._smooth_pinch
                return attach(
                    GestureAction(
                        mode="ZOOM",
                        pinch_norm=self._smooth_pinch,
                        status_label="ZOOM READY (Spread=In, Pinch=Out)",
                    )
                )

            if now - self._zoom_entered_ts < 0.12:
                self._zoom_anchor = self._smooth_pinch
                return attach(
                    GestureAction(
                        mode="ZOOM",
                        pinch_norm=self._smooth_pinch,
                        status_label="ZOOM READY (Spread=In, Pinch=Out)",
                    )
                )

            assert self._zoom_anchor is not None
            delta = self._smooth_pinch - self._zoom_anchor
            zoom_dir = 0
            label = "ZOOM MODE (Spread=In, Pinch=Out)"
            if now - self._last_zoom_ts >= 0.08:
                if delta >= self.zoom_step_threshold:
                    zoom_dir = 1
                    self._zoom_anchor = self._smooth_pinch
                    self._last_zoom_ts = now
                    label = "ZOOM IN (+)"
                elif delta <= -self.zoom_step_threshold:
                    zoom_dir = -1
                    self._zoom_anchor = self._smooth_pinch
                    self._last_zoom_ts = now
                    label = "ZOOM OUT (-)"

            return attach(
                GestureAction(
                    mode="ZOOM",
                    zoom_delta=zoom_dir,
                    pinch_norm=self._smooth_pinch,
                    status_label=label,
                )
            )
        else:
            self._zoom_entered_ts = None
            self._zoom_anchor = None
            self._smooth_pinch = None

        # 4) OPEN PALM (all 4 fingers up): Quick hold / neutral pose
        if index_up and middle_up and ring_up and pinky_up:
            return attach(GestureAction(mode="PAUSE", pinch_norm=pinch_norm, status_label="NEUTRAL (Open Hand)"))

        return attach(
            GestureAction(
                mode="IDLE",
                pinch_norm=pinch_norm,
                status_label="Ready (1=Point+2s | 2-Together=Scroll | V=Pause | 3=Zoom)",
            )
        )
