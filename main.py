import argparse
import os
import sys
import textwrap
import time
from typing import List, Tuple

import cv2
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision as mp_vision

from agent_brain import AsyncVoiceAgent, VoiceAgent
from camera_stream import CameraStream
from gesture_engine import GestureAction, GestureEngine
from trainer import CameraCalibrator, TeachingSession
from voice_ai import VoiceSessionState, load_gemini_key
from voice_listener import VoiceListener
from voice_speaker import VoiceSpeaker
from win_input import WinInput


# Standard 21-landmark hand bone connections for HUD rendering
HAND_CONNECTIONS: List[Tuple[int, int]] = [
    (0, 1), (1, 2), (2, 3), (3, 4),       # Thumb
    (0, 5), (5, 6), (6, 7), (7, 8),       # Index
    (0, 9), (9, 10), (10, 11), (11, 12),  # Middle
    (0, 13), (13, 14), (14, 15), (15, 16),# Ring
    (0, 17), (17, 18), (18, 19), (19, 20),# Pinky
    (5, 9), (9, 13), (13, 17),            # Palm knuckles
]


def draw_hud(
    frame,
    landmarks: List[Tuple[float, float, float]] | None,
    action: GestureAction,
    engine: GestureEngine,
    os_control_enabled: bool,
    overlay_active: bool,
    calibrating: bool,
    voice_status: str,
    voice_speaking: bool,
    mic_level: float,
    last_heard: str,
    voice_error: str,
    fps: float,
    latency_ms: float,
    flash_text: str,
) -> None:
    h, w, _ = frame.shape

    # Draw active cursor ROI rectangle
    x1 = int(engine.roi_left * w)
    y1 = int(engine.roi_top * h)
    x2 = int(engine.roi_right * w)
    y2 = int(engine.roi_bottom * h)
    cv2.rectangle(frame, (x1, y1), (x2, y2), (80, 180, 255), 1)

    # Draw hand skeleton
    if landmarks:
        pts_px = [(int(lm[0] * w), int(lm[1] * h)) for lm in landmarks]
        for a, b in HAND_CONNECTIONS:
            cv2.line(frame, pts_px[a], pts_px[b], (0, 220, 130), 2)
        for idx, (px, py) in enumerate(pts_px):
            if idx == 5:
                color, radius = (0, 255, 255), 7  # Aim anchor (Index MCP)
            elif idx in (4, 8, 12):
                color, radius = (0, 120, 255), 5
            else:
                color, radius = (255, 255, 255), 3
            cv2.circle(frame, (px, py), radius, color, -1)

    # Top status banner
    cv2.rectangle(frame, (0, 0), (w, 72), (20, 20, 25), -1)
    if calibrating:
        ctrl_color = (0, 220, 255)
        ctrl_label = "CAMERA CALIBRATION (OS Muted - Press C to Cancel)"
    elif overlay_active:
        ctrl_color = (0, 230, 255)
        ctrl_label = "TEACHING SESSION (OS Muted - Press T to Exit)"
    elif not os_control_enabled:
        ctrl_color = (0, 140, 255)
        ctrl_label = "CONTROL: PREVIEW ONLY (Press M)"
    elif engine.is_sleeping:
        ctrl_color = (0, 180, 255)
        ctrl_label = "PAUSED (Show Thumbs Down to Wake)"
    else:
        ctrl_color = (0, 220, 100)
        ctrl_label = "CONTROL: ON (C=Calibrate | T=Teach)"
    cv2.putText(frame, ctrl_label, (12, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.54, ctrl_color, 2)
    cv2.putText(
        frame,
        f"FPS: {fps:.1f} | {latency_ms:.0f} ms",
        (w - 195, 24),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (200, 200, 200),
        1,
    )
    cv2.putText(frame, action.status_label, (12, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 2)

    # Live finger-state pills (I, M, R, P) on top-right
    pill_labels = ("I", "M", "R", "P")
    for idx, (lbl, is_up) in enumerate(zip(pill_labels, action.fingers_up)):
        px = w - 122 + idx * 28
        py = 42
        bg = (0, 190, 100) if is_up else (55, 55, 65)
        cv2.rectangle(frame, (px, py), (px + 22, py + 22), bg, -1)
        cv2.putText(frame, lbl, (px + 6, py + 16), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (255, 255, 255), 1)

    # Sleep / Wake hold progress bar (Victory Sign / Thumbs Down)
    if 0.0 < action.sleep_progress < 1.0:
        bar_w = int((w - 24) * action.sleep_progress)
        cv2.rectangle(frame, (12, 80), (w - 12, 96), (50, 50, 60), -1)
        bar_col = (0, 200, 120) if engine.is_sleeping else (0, 180, 255)
        cv2.rectangle(frame, (12, 80), (12 + bar_w, 96), bar_col, -1)

    # 2.0-second Dwell Click progress bar when holding still in AIR_MOUSE
    if action.mode == "AIR_MOUSE" and action.dwell_progress >= 0.05:
        mx, my, mw, mh = 12, 82, 240, 16
        cv2.rectangle(frame, (mx, my), (mx + mw, my + mh), (50, 50, 60), -1)
        fill_w = int(mw * max(0.0, min(1.0, action.dwell_progress)))
        bar_col = (0, 230, 120) if action.dwell_progress >= 1.0 else (0, 200, 255)
        cv2.rectangle(frame, (mx, my), (mx + fill_w, my + mh), bar_col, -1)
        cv2.putText(
            frame,
            f"Dwell Click: {int(action.dwell_progress * 100)}%",
            (mx + mw + 10, my + 13),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.50,
            (235, 235, 240),
            1,
        )

    # Action / Gemini reply notification (word-wrapped card so full answers stay visible)
    if flash_text:
        wrapped = textwrap.wrap(flash_text, width=44)[:3]
        base_y = h - 156 if overlay_active else h - 68
        box_h = 16 + len(wrapped) * 20
        top_y = max(76, base_y - box_h + 14)
        cv2.rectangle(frame, (10, top_y), (w - 10, top_y + box_h), (18, 22, 30), -1)
        cv2.rectangle(frame, (10, top_y), (w - 10, top_y + box_h), (0, 200, 255), 1)
        for i, line in enumerate(wrapped):
            cv2.putText(
                frame,
                line,
                (18, top_y + 20 + i * 20),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 245, 255),
                1,
            )

    # Dedicated Voice Monitor Strip (live mic volume meter + state + last heard phrase)
    if voice_status and not overlay_active:
        vy0, vy1 = h - 56, h - 30
        cv2.rectangle(frame, (0, vy0), (w, vy1), (28, 32, 42), -1)
        # Live mic level bar
        bx, by, bw, bh = 10, vy0 + 7, 84, 12
        cv2.rectangle(frame, (bx, by), (bx + bw, by + bh), (55, 60, 75), -1)
        fill_w = int(bw * max(0.0, min(1.0, mic_level)))
        bar_col = (0, 230, 130) if voice_speaking else (80, 180, 255)
        cv2.rectangle(frame, (bx, by), (bx + fill_w, by + bh), bar_col, -1)

        if voice_error:
            st_col = (0, 100, 255)
            st_txt = voice_error[:32]
        elif voice_speaking:
            st_col = (0, 240, 140)
            st_txt = voice_status
        else:
            st_col = (210, 225, 240)
            st_txt = voice_status
        cv2.putText(frame, st_txt, (104, vy0 + 18), cv2.FONT_HERSHEY_SIMPLEX, 0.46, st_col, 1)

        if last_heard:
            cv2.putText(
                frame,
                f"Heard: \"{last_heard[:28]}\"",
                (w - 290, vy0 + 18),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.46,
                (140, 255, 190),
                1,
            )

    # Bottom cheat-sheet
    cv2.rectangle(frame, (0, h - 30), (w, h), (20, 20, 25), -1)
    if calibrating:
        footer = "CALIBRATION: Rest arm & hold 1 finger at corner (1.4s) | C=Cancel | Q=Quit"
    elif overlay_active:
        footer = "TEACH MODE: N=Next | P=Prev | R=Restart | C=Calibrate | T=Exit | Q=Quit"
    else:
        footer = "C=Cal | T=Teach | V=Mic | S=Speak | 1+2s=Click | 2=Scroll | SpreadV=Pause | 3=Zoom"
    cv2.putText(
        frame,
        footer,
        (8, h - 10),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.41,
        (190, 210, 220),
        1,
    )


def main() -> None:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="HandsFree Laptop Controller")
    parser.add_argument("--teach", action="store_true", help="Start directly in guided Teaching Session")
    parser.add_argument("--calibrate", action="store_true", help="Start directly in 2-corner Camera Calibration")
    parser.add_argument("--no-voice", action="store_true", help="Disable voice recognition")
    parser.add_argument("--no-tts", action="store_true", help="Disable spoken voice replies")
    parser.add_argument("--no-camera", action="store_true", help="Run as headless voice-only AI assistant")
    args = parser.parse_args()

    if getattr(sys, "frozen", False):
        # Running as a PyInstaller executable: keep writable/user files beside the .exe
        # and read-only bundled assets inside sys._MEIPASS.
        base_dir = os.path.dirname(sys.executable)
        resource_dir = getattr(sys, "_MEIPASS", base_dir)
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        resource_dir = base_dir
    win_input = WinInput()
    cal_path = os.path.join(base_dir, "calibration.json")
    engine = GestureEngine(screen_w=win_input.screen_w, screen_h=win_input.screen_h, calibration_path=cal_path)
    trainer = TeachingSession()
    calibrator = CameraCalibrator()
    voice_state = VoiceSessionState()

    # Headless Voice-Only Power Mode (voice_only.bat)
    if args.no_camera:
        gemini_key = load_gemini_key(base_dir)
        voice_agent = VoiceAgent(
            gemini_api_key=gemini_key,
            win_input=win_input,
            engine=engine,
            state=voice_state,
        )
        async_agent = AsyncVoiceAgent(voice_agent)
        async_agent.start()
        voice_listener = VoiceListener(language="en-IN")
        voice_speaker: VoiceSpeaker | None = None
        if not args.no_tts:
            voice_speaker = VoiceSpeaker(on_speaking_changed=voice_listener.set_tts_active)
            voice_speaker.start()
        voice_listener.start()

        mode_lbl = "Fluffy AI Power Mode" if voice_agent.ai_enabled else "Fluffy Local Only (add GEMINI_API_KEY)"
        print("=" * 60)
        print(f" {mode_lbl}")
        print(" Speak naturally! Say 'forget everything' to reset memory.")
        print(" Press Ctrl+C in this window to quit.")
        print("=" * 60)
        try:
            while True:
                spoken = voice_listener.poll_text()
                if spoken:
                    async_agent.submit_text(spoken)
                res = async_agent.poll_result()
                if res is not None:
                    if res.hud_status:
                        print(f"[ASSISTANT] {res.hud_status}")
                    if res.spoken_reply and voice_speaker is not None:
                        voice_speaker.speak(res.spoken_reply)
                time.sleep(0.05)
        except KeyboardInterrupt:
            print("\nShutting down Voice Assistant...")
        finally:
            if voice_speaker is not None:
                voice_speaker.stop()
            voice_listener.stop()
            async_agent.stop()
        return

    model_path = os.path.join(resource_dir, "models", "hand_landmarker.task")
    if not os.path.exists(model_path):
        raise FileNotFoundError(f"Missing model file: {model_path}")

    if args.calibrate:
        calibrator.start()
    elif args.teach:
        trainer.start(0)

    cam = CameraStream(camera_index=0, width=640, height=480)

    voice_listener = None
    voice_agent_async: AsyncVoiceAgent | None = None
    voice_speaker = None
    if not args.no_voice:
        gemini_key = load_gemini_key(base_dir)
        voice_agent = VoiceAgent(
            gemini_api_key=gemini_key,
            win_input=win_input,
            engine=engine,
            state=voice_state,
            on_pause_camera=cam.pause,
            on_resume_camera=cam.resume,
        )
        voice_agent_async = AsyncVoiceAgent(voice_agent)
        voice_agent_async.start()
        voice_listener = VoiceListener(language="en-IN")
        if not args.no_tts:
            voice_speaker = VoiceSpeaker(on_speaking_changed=voice_listener.set_tts_active)
            voice_speaker.start()
        voice_listener.start()

    options = mp_vision.HandLandmarkerOptions(
        base_options=mp_python.BaseOptions(model_asset_path=model_path),
        running_mode=mp_vision.RunningMode.VIDEO,
        num_hands=1,
        min_hand_detection_confidence=0.45,
        min_hand_presence_confidence=0.45,
        min_tracking_confidence=0.45,
    )
    print("Loading hand-tracking model...", flush=True)
    landmarker = mp_vision.HandLandmarker.create_from_options(options)

    print("Opening webcam...", flush=True)
    cam.start()
    cv2.namedWindow("HandsFree Laptop Controller", cv2.WINDOW_NORMAL)
    cv2.resizeWindow("HandsFree Laptop Controller", 480, 360)
    cv2.moveWindow(
        "HandsFree Laptop Controller",
        max(0, win_input.screen_w - 500),
        max(0, win_input.screen_h - 440),
    )
    try:
        cv2.setWindowProperty("HandsFree Laptop Controller", cv2.WND_PROP_TOPMOST, 1)
    except Exception:
        pass

    os_control_enabled = True
    last_seq = 0
    last_mp_ts = 0
    prev_loop_ts = time.monotonic()
    fps = 0.0
    flash_text = ""
    flash_until = 0.0

    print("HandsFree Laptop Controller started. Press 'Q' or 'ESC' in the camera window to quit.", flush=True)
    try:
        while True:
            t0 = time.monotonic()
            overlay_active = calibrator.active or trainer.active

            # Keep voice pipeline alive even when webcam is paused for the Windows Camera app
            if cam.paused:
                if voice_listener is not None and voice_agent_async is not None:
                    spoken_text = voice_listener.poll_text()
                    if spoken_text and os_control_enabled and not overlay_active:
                        voice_agent_async.submit_text(spoken_text)
                    res = voice_agent_async.poll_result()
                    if res is not None and os_control_enabled and not overlay_active:
                        if res.hud_status:
                            print(f"[VOICE] {res.hud_status}")
                        if res.spoken_reply and voice_speaker is not None:
                            voice_speaker.speak(res.spoken_reply)
                if cv2.waitKey(30) & 0xFF in (ord("q"), ord("Q"), 27):
                    break
                continue

            frame, frame_ts_ms, seq = cam.read_latest(last_seq)
            if frame is None:
                # Keep UI responsive while waiting for next camera frame
                if cv2.waitKey(1) & 0xFF in (ord("q"), ord("Q"), 27):
                    break
                continue

            last_seq = seq

            # MediaPipe VIDEO mode requires strictly increasing timestamps.
            mp_ts = max(frame_ts_ms, last_mp_ts + 1)
            last_mp_ts = mp_ts

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
            result = landmarker.detect_for_video(mp_img, mp_ts)

            landmarks: List[Tuple[float, float, float]] | None = None
            if result.hand_landmarks:
                landmarks = [(lm.x, lm.y, lm.z) for lm in result.hand_landmarks[0]]

            prev_sleeping = engine.is_sleeping
            action = engine.process(landmarks)
            if engine.is_sleeping and not prev_sleeping:
                flash_text = "PAUSED (Victory Sign)"
                flash_until = t0 + 1.0
            elif not engine.is_sleeping and prev_sleeping:
                flash_text = "ACTIVE! (Thumbs Down)"
                flash_until = t0 + 1.0

            overlay_active = calibrator.active or trainer.active
            if os_control_enabled and not overlay_active:
                if action.cursor_xy is not None:
                    win_input.move_cursor(*action.cursor_xy)
                if action.left_click:
                    win_input.left_click()
                    flash_text = "ACTION: DWELL CLICK!"
                    flash_until = t0 + 0.7
                if action.scroll_delta != 0:
                    win_input.ensure_target_window_focused(move_cursor_if_over_self=True)
                    win_input.scroll(action.scroll_delta, steps=2)
                    flash_text = "ACTION: SCROLL UP (^)" if action.scroll_delta > 0 else "ACTION: SCROLL DOWN (v)"
                    flash_until = t0 + 0.4
                if action.zoom_delta != 0:
                    win_input.ensure_target_window_focused(move_cursor_if_over_self=True)
                    win_input.zoom(action.zoom_delta, steps=1)
                    flash_text = "ACTION: ZOOM IN (+)" if action.zoom_delta > 0 else "ACTION: ZOOM OUT (-)"
                    flash_until = t0 + 0.6

            # Poll non-blocking Voice STT -> AsyncVoiceAI -> OS Action
            voice_status = ""
            voice_speaking = False
            mic_level = 0.0
            last_heard = ""
            voice_error = ""
            if voice_listener is not None and voice_agent_async is not None:
                voice_speaking = voice_listener.is_speaking
                mic_level = voice_listener.mic_level
                last_heard = voice_listener.last_heard
                voice_error = voice_listener.last_error or voice_agent_async.agent.last_error
                ai_tag = "AI Power" if voice_agent_async.agent.ai_enabled else "Local"
                mode_badge = voice_state.hud_badge()
                agent_busy = voice_agent_async.current_status
                if not voice_listener.enabled:
                    voice_status = "MIC: MUTED (V)"
                elif agent_busy:
                    voice_status = agent_busy[:32]
                elif mode_badge:
                    voice_status = mode_badge
                elif voice_listener.is_transcribing:
                    voice_status = "MIC: UNDERSTANDING..."
                elif voice_speaking:
                    voice_status = "MIC: HEARING YOU!"
                else:
                    voice_status = f"MIC: READY ({ai_tag})"

                spoken_text = voice_listener.poll_text()
                if spoken_text:
                    flash_text = f"HEARD: \"{spoken_text[:34]}\""
                    flash_until = t0 + 1.8
                    if os_control_enabled and not overlay_active:
                        voice_agent_async.submit_text(spoken_text)

                res = voice_agent_async.poll_result()
                if res is not None and os_control_enabled and not overlay_active:
                    if res.hud_status:
                        print(f"[VOICE] {res.hud_status}")
                        flash_text = res.hud_status
                        flash_until = t0 + (6.0 if res.tool_steps > 0 or len(res.spoken_reply) > 40 else 2.4)
                    if res.spoken_reply and voice_speaker is not None:
                        voice_speaker.speak(res.spoken_reply)

            if t0 > flash_until:
                flash_text = ""

            dt = max(1e-4, t0 - prev_loop_ts)
            prev_loop_ts = t0
            fps = 0.85 * fps + 0.15 * (1.0 / dt) if fps > 0 else (1.0 / dt)
            latency_ms = (time.monotonic() - t0) * 1000.0

            draw_hud(
                frame,
                landmarks,
                action,
                engine,
                os_control_enabled,
                overlay_active,
                calibrator.active,
                voice_status,
                voice_speaking,
                mic_level,
                last_heard,
                voice_error,
                fps,
                latency_ms,
                flash_text,
            )
            if calibrator.active:
                cal_state = calibrator.update(action, engine)
                trainer.draw_overlay(frame, cal_state)
                if not calibrator.active:
                    flash_text = "CAMERA ZONE SAVED!"
                    flash_until = t0 + 1.4
            elif trainer.active:
                lesson = trainer.update(action, engine.is_sleeping)
                trainer.draw_overlay(frame, lesson)

            cv2.imshow("HandsFree Laptop Controller", frame)

            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), ord("Q"), 27):
                break
            elif key in (ord("m"), ord("M")):
                os_control_enabled = not os_control_enabled
                engine.reset()
            elif key in (ord("c"), ord("C")):
                if calibrator.active:
                    calibrator.stop()
                else:
                    trainer.stop()
                    engine.is_sleeping = False
                    engine.reset()
                    calibrator.start()
            elif key in (ord("x"), ord("X")):
                engine.reset_calibration()
                flash_text = "CAMERA ZONE RESET TO DEFAULT"
                flash_until = t0 + 1.4
            elif key in (ord("t"), ord("T")):
                calibrator.stop()
                if trainer.active:
                    trainer.stop()
                else:
                    engine.is_sleeping = False
                    engine.reset()
                    trainer.start(0)
            elif trainer.active and key in (ord("n"), ord("N")):
                trainer.next_step()
            elif trainer.active and key in (ord("p"), ord("P")):
                trainer.prev_step()
            elif trainer.active and key in (ord("r"), ord("R")):
                engine.is_sleeping = False
                trainer.start(0)
            elif voice_listener is not None and key in (ord("v"), ord("V")):
                voice_listener.set_enabled(not voice_listener.enabled)
            elif voice_speaker is not None and key in (ord("s"), ord("S")):
                voice_speaker.set_enabled(not voice_speaker.enabled)
                flash_text = "VOICE REPLIES: ON" if voice_speaker.enabled else "VOICE REPLIES: MUTED"
                flash_until = t0 + 1.0
    finally:
        if voice_speaker is not None:
            voice_speaker.stop()
        if voice_listener is not None:
            voice_listener.stop()
        if voice_agent_async is not None:
            voice_agent_async.stop()
        cam.stop()
        landmarker.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:
        import traceback

        traceback.print_exc()
        if getattr(sys, "frozen", False):
            try:
                input("\n[ERROR] Press Enter to close this window...")
            except EOFError:
                pass
        sys.exit(1)
