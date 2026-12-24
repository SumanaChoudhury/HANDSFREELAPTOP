from dataclasses import dataclass
import time
from typing import Optional, Tuple

import cv2

from gesture_engine import GestureAction, GestureEngine


@dataclass
class LessonState:
    title: str
    instruction: str
    hint: str
    progress: float = 0.0
    substatus: str = ""


class CameraCalibrator:
    """2-corner resting-posture ROI trainer (saves custom camera box to calibration.json)."""

    def __init__(self) -> None:
        self.active = False
        self.stage = 0  # 0 = top-left, 1 = bottom-right
        self._tl: Optional[Tuple[float, float]] = None
        self._hold_start: Optional[float] = None
        self._samples: list[Tuple[float, float]] = []

    def start(self) -> None:
        self.active = True
        self.stage = 0
        self._tl = None
        self._hold_start = None
        self._samples.clear()

    def stop(self) -> None:
        self.active = False
        self._hold_start = None
        self._samples.clear()

    def update(self, action: GestureAction, engine: GestureEngine) -> LessonState:
        now = time.monotonic()
        corner_name = "TOP-LEFT" if self.stage == 0 else "BOTTOM-RIGHT"
        title = f"Camera Training ({self.stage + 1}/2): {corner_name}"
        instruction = (
            f"Rest your arm comfortably and point 1 finger at your {corner_name} corner."
        )

        if action.aim_norm_xy is None:
            self._hold_start = None
            self._samples.clear()
            return LessonState(
                title=title,
                instruction=instruction,
                hint="Show your hand in view of the laptop camera...",
                progress=0.0,
            )

        idx_up, mid_up, ring_up, pinky_up = action.fingers_up
        if not (idx_up and not mid_up and not ring_up and not pinky_up):
            self._hold_start = None
            self._samples.clear()
            return LessonState(
                title=title,
                instruction=instruction,
                hint="Hold ONLY Index finger UP while setting the corner.",
                progress=0.0,
            )

        if self._hold_start is None:
            self._hold_start = now
            self._samples.clear()
        self._samples.append(action.aim_norm_xy)

        hold_sec = 1.4
        prog = min(1.0, (now - self._hold_start) / hold_sec)
        if prog >= 1.0:
            avg_x = sum(p[0] for p in self._samples) / len(self._samples)
            avg_y = sum(p[1] for p in self._samples) / len(self._samples)
            if self.stage == 0:
                self._tl = (avg_x, avg_y)
                self.stage = 1
                self._hold_start = None
                self._samples.clear()
                return LessonState(
                    title="Camera Training (2/2): BOTTOM-RIGHT",
                    instruction="Great! Now point 1 finger at your comfortable BOTTOM-RIGHT corner.",
                    hint="Top-Left saved! Moving to Bottom-Right...",
                    progress=0.0,
                )
            else:
                assert self._tl is not None
                engine.set_roi(self._tl[0], avg_x, self._tl[1], avg_y, save=True)
                self.stop()
                return LessonState(
                    title="CALIBRATION SAVED!",
                    instruction="Your custom comfortable camera zone is active.",
                    hint="Saved to calibration.json!",
                    progress=1.0,
                )

        return LessonState(
            title=title,
            instruction=instruction,
            hint=f"Hold steady at {corner_name}... {int(prog * 100)}%",
            progress=prog,
        )


class TeachingSession:
    """Guided 5-step interactive trainer rendered inside the webcam HUD."""

    TOTAL_LESSONS = 5

    def __init__(self) -> None:
        self.active = False
        self.step_idx = 0
        self._hold_start: Optional[float] = None
        self._pass_until = 0.0
        self._passed_banner = ""
        self._scroll_up_ok = False
        self._scroll_down_ok = False
        self._zoom_in_ok = False
        self._zoom_out_ok = False
        self._slept_ok = False

    def start(self, step_idx: int = 0) -> None:
        self.active = True
        self.step_idx = max(0, min(self.TOTAL_LESSONS, step_idx))
        self._reset_step_state()

    def stop(self) -> None:
        self.active = False
        self._reset_step_state()

    def next_step(self) -> None:
        self.step_idx = min(self.TOTAL_LESSONS, self.step_idx + 1)
        self._reset_step_state()

    def prev_step(self) -> None:
        self.step_idx = max(0, self.step_idx - 1)
        self._reset_step_state()

    def _reset_step_state(self) -> None:
        self._hold_start = None
        self._pass_until = 0.0
        self._passed_banner = ""
        self._scroll_up_ok = False
        self._scroll_down_ok = False
        self._zoom_in_ok = False
        self._zoom_out_ok = False
        self._slept_ok = False

    def _complete_step(self, banner: str, now: float) -> LessonState:
        self._passed_banner = banner
        self._pass_until = now + 1.3
        return LessonState(
            title=f"Lesson {self.step_idx + 1}/{self.TOTAL_LESSONS} - PASSED!",
            instruction=banner,
            hint="Moving to next lesson...",
            progress=1.0,
        )

    def update(self, action: GestureAction, is_sleeping: bool) -> LessonState:
        now = time.monotonic()

        if self._pass_until > 0.0:
            if now < self._pass_until:
                return LessonState(
                    title=f"Lesson {self.step_idx + 1}/{self.TOTAL_LESSONS} - PASSED!",
                    instruction=self._passed_banner,
                    hint="Moving to next lesson...",
                    progress=1.0,
                )
            self._pass_until = 0.0
            self.next_step()

        idx_up, mid_up, ring_up, pinky_up = action.fingers_up

        if self.step_idx == 0:
            title = "Lesson 1/5: Aim Cursor (1 Finger)"
            instruction = "Hold ONLY your Index finger up inside the blue box."
            if action.mode == "NO_HAND":
                self._hold_start = None
                hint = "Place your hand inside the blue rectangle (or press C to calibrate!)."
                prog = 0.0
            elif is_sleeping:
                self._hold_start = None
                hint = "Currently SLEEPING - show Thumbs Down first!"
                prog = 0.0
            elif idx_up and not mid_up and not ring_up and not pinky_up:
                if self._hold_start is None:
                    self._hold_start = now
                prog = min(1.0, (now - self._hold_start) / 1.2)
                hint = "Perfect! Hold steady..."
                if prog >= 1.0:
                    return self._complete_step("Nice! Yellow knuckle dot steers the cursor.", now)
            else:
                self._hold_start = None
                prog = 0.0
                if not idx_up:
                    hint = "Raise your INDEX finger up."
                else:
                    hint = "Curl Middle/Ring/Pinky down (check I M R P pills)."
            return LessonState(title=title, instruction=instruction, hint=hint, progress=prog)

        if self.step_idx == 1:
            title = "Lesson 2/5: 2-Second Dwell Click"
            instruction = "Point with 1 finger and hold cursor STILL for 2.0s to click."
            if action.left_click:
                return self._complete_step("Awesome! 2-second Dwell Click triggered!", now)
            prog = action.dwell_progress
            if action.mode != "AIR_MOUSE":
                hint = "Show 1 Finger (ONLY Index up, M/R/P curled)."
            elif prog >= 0.15:
                hint = f"Keep holding still... {2.0 * (1.0 - prog):.1f}s left!"
            else:
                hint = "Hold your hand still in one spot for 2 seconds."
            return LessonState(title=title, instruction=instruction, hint=hint, progress=prog)

        if self.step_idx == 2:
            title = "Lesson 3/5: Scroll Up & Down (2 Together)"
            instruction = "Hold Index + Middle TOGETHER, move Up to scroll up & Down to scroll down."
            if action.scroll_delta > 0:
                self._scroll_up_ok = True
            elif action.scroll_delta < 0:
                self._scroll_down_ok = True

            prog = (0.5 if self._scroll_up_ok else 0.0) + (0.5 if self._scroll_down_ok else 0.0)
            sub = f"Up: {'OK' if self._scroll_up_ok else '...'} | Dn: {'OK' if self._scroll_down_ok else '...'}"
            if self._scroll_up_ok and self._scroll_down_ok:
                return self._complete_step("2-Finger Scrolling mastered!", now)
            if action.mode != "SCROLL":
                hint = "Keep Index + Middle UP and TOUCHING together (curl Ring & Pinky)."
            elif not self._scroll_up_ok:
                hint = "Move both fingers UPWARD to Scroll Up (^)."
            else:
                hint = "Great! Now move both fingers DOWNWARD to Scroll Down (v)."
            return LessonState(title=title, instruction=instruction, hint=hint, progress=prog, substatus=sub)

        if self.step_idx == 3:
            title = "Lesson 4/5: Zoom In & Zoom Out (3 Fingers)"
            instruction = "Hold 3 fingers (I+M+R up, Pinky down), spread & pinch Thumb+Index."
            if action.zoom_delta > 0:
                self._zoom_in_ok = True
            elif action.zoom_delta < 0:
                self._zoom_out_ok = True

            prog = (0.5 if self._zoom_in_ok else 0.0) + (0.5 if self._zoom_out_ok else 0.0)
            sub = f"In: {'OK' if self._zoom_in_ok else '...'} | Out: {'OK' if self._zoom_out_ok else '...'}"
            if self._zoom_in_ok and self._zoom_out_ok:
                return self._complete_step("Zoom In & Zoom Out mastered!", now)
            if action.mode != "ZOOM":
                hint = "Hold Index + Middle + Ring UP, Pinky DOWN."
            elif not self._zoom_in_ok:
                hint = "Spread Thumb & Index APART to Zoom In (+)."
            else:
                hint = "Great! Now pinch Thumb & Index TOGETHER to Zoom Out (-)."
            return LessonState(title=title, instruction=instruction, hint=hint, progress=prog, substatus=sub)

        if self.step_idx == 4:
            title = "Lesson 5/5: Victory Pause & Thumbs Down Wake"
            instruction = "Spread V-sign (Index+Middle apart) to Pause, Thumbs Down to Wake."
            if is_sleeping:
                self._slept_ok = True
            elif self._slept_ok and not is_sleeping:
                return self._complete_step("Victory Pause & Thumbs Down Wake mastered!", now)

            prog = 0.5 if self._slept_ok else 0.0
            if not self._slept_ok:
                hint = "Spread Index + Middle into a wide V (hold still 0.45s) to Pause."
                sub = "Step 1: Spread V to Pause"
            else:
                hint = "Paused! Now point Thumb straight DOWN (4 fingers curled) for 0.45s."
                sub = "Step 2: Thumbs Down to Wake"
            return LessonState(title=title, instruction=instruction, hint=hint, progress=prog, substatus=sub)

        return LessonState(
            title="TRAINING COMPLETE!",
            instruction="You mastered all 5 hands-free gestures!",
            hint="Press 'T' to control your laptop, or 'C' to calibrate camera zone.",
            progress=1.0,
        )

    @staticmethod
    def draw_overlay(frame, lesson: LessonState) -> None:
        h, w, _ = frame.shape
        overlay = frame.copy()
        y0 = h - 135
        cv2.rectangle(overlay, (10, y0), (w - 10, h - 34), (22, 26, 36), -1)
        cv2.addWeighted(overlay, 0.84, frame, 0.16, 0, frame)
        cv2.rectangle(frame, (10, y0), (w - 10, h - 34), (0, 210, 255), 1)

        cv2.putText(frame, lesson.title, (20, y0 + 24), cv2.FONT_HERSHEY_SIMPLEX, 0.60, (0, 230, 255), 2)
        cv2.putText(frame, lesson.instruction, (20, y0 + 48), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (235, 235, 240), 1)
        cv2.putText(frame, f"Tip: {lesson.hint}", (20, y0 + 70), cv2.FONT_HERSHEY_SIMPLEX, 0.46, (120, 255, 160), 1)

        if lesson.substatus:
            cv2.putText(frame, lesson.substatus, (w - 225, y0 + 24), cv2.FONT_HERSHEY_SIMPLEX, 0.44, (255, 220, 120), 1)

        bx, by, bw, bh = 20, y0 + 80, w - 40, 12
        cv2.rectangle(frame, (bx, by), (bx + bw, by + bh), (55, 60, 75), -1)
        fill = int(bw * max(0.0, min(1.0, lesson.progress)))
        cv2.rectangle(frame, (bx, by), (bx + fill, by + bh), (0, 220, 130), -1)
