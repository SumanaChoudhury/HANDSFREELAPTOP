from collections import deque
import io
import queue
import threading
import time
from typing import Deque, Optional
import wave

import numpy as np
import requests
import sounddevice as sd
import speech_recognition as sr
from speech_recognition.recognizers.google import ENDPOINT, OutputParser, create_request_builder


class VoiceListener:
    """Two-stage background voice pipeline:
    1) Audio capture + energy VAD ring-buffer thread (never blocks on STT).
    2) Speech-to-Text worker thread pushing recognized phrases to a bounded queue.
    """

    def __init__(self, sample_rate: int = 16000, language: str = "en-IN") -> None:
        self.sample_rate = sample_rate
        self.language = language
        self.block_samples = int(sample_rate * 0.10)  # 100 ms per chunk

        self.enabled = True
        self.is_speaking = False
        self.is_transcribing = False
        self.mic_level: float = 0.0  # 0.0 .. 1.0 live normalized volume for HUD meter
        self.last_heard: str = ""
        self.last_error: str = ""

        self._tts_active = False
        self._tts_cooldown_until = 0.0

        self._running = False
        self._audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=4)
        self._text_queue: queue.Queue[str] = queue.Queue(maxsize=8)
        self._capture_thread: Optional[threading.Thread] = None
        self._stt_thread: Optional[threading.Thread] = None
        self._request_builder = create_request_builder(
            endpoint=ENDPOINT, key=None, language=self.language, filter_level=0
        )
        self._output_parser = OutputParser(show_all=False, with_confidence=False)
        # Keep-alive HTTP session avoids new TCP+TLS handshake on every spoken phrase
        self._http = requests.Session()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self.is_speaking = False

    def set_tts_active(self, active: bool) -> None:
        """Gate mic capture while the app is speaking to prevent speaker echo loops."""
        self._tts_active = active
        if not active:
            self._tts_cooldown_until = time.monotonic() + 0.45

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._capture_thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._stt_thread = threading.Thread(target=self._stt_loop, daemon=True)
        self._capture_thread.start()
        self._stt_thread.start()

    def stop(self) -> None:
        self._running = False
        if self._capture_thread is not None:
            self._capture_thread.join(timeout=1.0)
        if self._stt_thread is not None:
            self._stt_thread.join(timeout=1.0)

    def poll_text(self) -> Optional[str]:
        """Non-blocking dequeue for the 30 FPS main loop."""
        try:
            return self._text_queue.get_nowait()
        except queue.Empty:
            return None

    @staticmethod
    def _normalize_pcm(pcm_bytes: bytes) -> bytes:
        """Boost quiet laptop mic audio safely toward target peak (~12000) for cleaner STT."""
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        if len(arr) == 0:
            return pcm_bytes
        peak = float(np.max(np.abs(arr)))
        if 5.0 <= peak < 10000.0:
            gain = min(25.0, 12000.0 / peak)
            arr = np.clip(arr * gain, -32767.0, 32767.0)
        return arr.astype(np.int16).tobytes()

    @staticmethod
    def _pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int) -> bytes:
        pcm_bytes = VoiceListener._normalize_pcm(pcm_bytes)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # int16
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)
        return buf.getvalue()

    def _capture_loop(self) -> None:
        pre_roll: Deque[bytes] = deque(maxlen=3)  # 300 ms pre-speech buffer
        speech_frames: list[bytes] = []
        in_speech = False
        silence_blocks = 0
        noise_floor = 8.0
        calib_samples: list[float] = []

        try:
            with sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=self.block_samples,
            ) as stream:
                while self._running:
                    chunk, _overflowed = stream.read(self.block_samples)
                    if not self.enabled or self._tts_active or time.monotonic() < self._tts_cooldown_until:
                        in_speech = False
                        self.is_speaking = False
                        self.mic_level = 0.0
                        speech_frames.clear()
                        pre_roll.clear()
                        time.sleep(0.05)
                        continue

                    samples = chunk.reshape(-1).astype(np.float32)
                    rms = float(np.sqrt(np.mean(samples * samples))) if len(samples) else 0.0
                    # Log-like compression so quiet Realtek mics (RMS 10..200) show clearly on meter
                    self.mic_level = max(0.0, min(1.0, (rms / max(40.0, noise_floor * 10.0)) ** 0.65))
                    raw_bytes = chunk.tobytes()

                    # Initial 0.6s ambient noise calibration
                    if len(calib_samples) < 6:
                        calib_samples.append(rms)
                        if len(calib_samples) == 6:
                            noise_floor = max(2.0, float(np.median(calib_samples)))
                        pre_roll.append(raw_bytes)
                        continue

                    speech_thresh = max(18.0, noise_floor * 3.0)
                    silence_thresh = max(10.0, noise_floor * 1.8)

                    if not in_speech:
                        # Slowly adapt noise floor when quiet
                        if rms < silence_thresh:
                            noise_floor = 0.96 * noise_floor + 0.04 * max(2.0, rms)
                        pre_roll.append(raw_bytes)
                        if rms >= speech_thresh:
                            in_speech = True
                            self.is_speaking = True
                            silence_blocks = 0
                            speech_frames = list(pre_roll)
                            speech_frames.append(raw_bytes)
                    else:
                        speech_frames.append(raw_bytes)
                        if rms < silence_thresh:
                            silence_blocks += 1
                        else:
                            silence_blocks = 0

                        # End utterance after 0.4s trailing silence or 6.0s max length
                        if silence_blocks >= 4 or len(speech_frames) >= 60:
                            in_speech = False
                            self.is_speaking = False
                            if len(speech_frames) >= 5:
                                pcm = self._normalize_pcm(b"".join(speech_frames))
                                if self._audio_queue.full():
                                    try:
                                        self._audio_queue.get_nowait()
                                    except queue.Empty:
                                        pass
                                self._audio_queue.put_nowait(pcm)
                            speech_frames.clear()
                            pre_roll.clear()
        except Exception as exc:
            self.last_error = f"Mic error: {exc}"
            self.is_speaking = False

    def _transcribe_pcm(self, pcm_bytes: bytes) -> str:
        """Send little-endian 16-bit PCM directly via persistent HTTP session."""
        resp = self._http.post(
            self._request_builder.build_url(),
            data=pcm_bytes,
            headers={"Content-Type": f"audio/l16; rate={self.sample_rate}"},
            timeout=6.0,
        )
        resp.raise_for_status()
        return str(self._output_parser.parse(resp.text)).strip()

    def _stt_loop(self) -> None:
        while self._running:
            try:
                pcm_bytes = self._audio_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            if not self.enabled:
                continue

            self.is_transcribing = True
            try:
                text = self._transcribe_pcm(pcm_bytes)
                if text:
                    self.last_heard = text
                    self.last_error = ""
                    print(f"[VOICE] Heard: {text}")
                    if self._text_queue.full():
                        try:
                            self._text_queue.get_nowait()
                        except queue.Empty:
                            pass
                    self._text_queue.put_nowait(text)
            except sr.UnknownValueError:
                self.last_error = ""
                print("[VOICE] Could not catch words (speak a little clearer)")
            except (sr.RequestError, requests.RequestException) as exc:
                self.last_error = f"STT net err: {exc}"
                print(f"[VOICE] {self.last_error}")
            except Exception as exc:
                self.last_error = f"STT err: {exc}"
                print(f"[VOICE] {self.last_error}")
            finally:
                self.is_transcribing = False
