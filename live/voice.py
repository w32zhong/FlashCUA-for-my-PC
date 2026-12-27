#!/usr/bin/env python3
import ctypes
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 320  # 20 ms at 16 kHz
CHUNK_BYTES = CHUNK_SAMPLES * 2
PRE_ROLL_MS = 350
SILENCE_MS = 550
MIN_SPEECH_MS = 220
MAX_UTTERANCE_MS = 18000

_STOP_PHRASES = {
    "stop",
    "cancel",
    "abort",
    "never mind",
    "nevermind",
    "停",
    "停止",
    "停下",
    "取消",
    "算了",
    "别动",
}
_HALLUCINATIONS = {
    "thank you",
    "thanks for watching",
    "you",
    "bye",
    "mbc",
    "谢谢",
    "谢谢观看",
    "感谢观看",
    "感谢收看",
    "请不吝点赞",
    "请不吝点赞订阅转发打赏支持明镜与点点栏目",
    "字幕由amara.org社区提供",
}


def _has_cjk(text):
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _preload_cuda_libs():
    site = Path(sys.prefix) / "lib"
    # Load dependency libraries first so dlopen("libcublas.so.12") / cudnn resolve cleanly.
    order = ("libnvrtc*.so*", "libcublasLt.so.12", "libcublas.so.12", "libcudnn*.so*")
    for pattern in order:
        for so in sorted(site.glob(f"python*/site-packages/nvidia/*/lib/{pattern}")):
            if so.is_file():
                try:
                    ctypes.CDLL(str(so), mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def default_mic_name():
    try:
        src = subprocess.check_output(["pactl", "get-default-source"], text=True, timeout=2).strip()
        if not src:
            return "default microphone"
        desc = subprocess.check_output(["pactl", "list", "sources"], text=True, timeout=2)
        found = False
        for line in desc.splitlines():
            s = line.strip()
            if s.startswith("Name:"):
                found = s.split(":", 1)[1].strip() == src
            elif found and s.startswith("Description:"):
                return s.split(":", 1)[1].strip()
        return src
    except Exception:
        return "default microphone"


class VoiceListener:
    def __init__(self, on_status, on_level, on_sentence, model_name="turbo", device_index=1):
        self.on_status = on_status
        self.on_level = on_level
        self.on_sentence = on_sentence
        self.model_name = model_name
        self.device_index = device_index
        self.language = None
        self._model = None
        self._model_lock = threading.Lock()
        self._running = threading.Event()
        self._proc = None

    @property
    def active(self):
        return self._running.is_set()

    def _ensure_model(self):
        with self._model_lock:
            if self._model is not None:
                return self._model
            self.on_status("loading", "Loading speech model on RTX 3060…")
            _preload_cuda_libs()
            from faster_whisper import WhisperModel
            try:
                self._model = WhisperModel(
                    self.model_name,
                    device="cuda",
                    device_index=self.device_index,
                    compute_type="float16",
                    local_files_only=True,
                )
            except Exception:
                self._model = WhisperModel(
                    self.model_name,
                    device="cuda",
                    device_index=self.device_index,
                    compute_type="float16",
                )
            # Warm up once on brief silence so first real utterance is fast.
            list(self._model.transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.float32), beam_size=1)[0])
            return self._model

    def start(self):
        if self._running.is_set():
            return
        self._running = threading.Event()  # (one for each start: a listener that was turned off stays off)
        self._running.set()
        threading.Thread(target=self._loop, args=(self._running,), daemon=True).start()

    def stop(self):
        self._running.clear()
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        self.on_level(0.0, False)

    def _transcribe(self, model, audio_f32):
        t0 = time.perf_counter()
        kwargs = {
            "beam_size": 1,
            "best_of": 1,
            "condition_on_previous_text": False,
            "vad_filter": True,
            "vad_parameters": {"min_silence_duration_ms": 300, "speech_pad_ms": 150},
            "no_speech_threshold": 0.6,
            "hotwords": "停 stop",  # (short words are easily misheard, and these have to work)
        }
        if self.language:
            kwargs["language"] = self.language
        segments, info = model.transcribe(audio_f32, **kwargs)
        if not self.language and info.language not in ("zh", "yue", "en"):  # noise: Whisper makes it a sentence in some other language
            return "", 0.0
        pieces = []
        for seg in segments:
            if seg.no_speech_prob < 0.65:
                pieces.append(seg.text.strip())
        text = re.sub(r"\s+", " ", " ".join(pieces)).strip()
        ms = (time.perf_counter() - t0) * 1e3
        return text, ms

    def _loop(self, running):
        try:
            model = self._ensure_model()
        except Exception as exc:
            running.clear()
            self.on_status("error", f"Voice unavailable: {exc}")
            return

        if not running.is_set():
            return

        try:
            proc = subprocess.Popen(
                [
                    "parec",
                    "--format=s16le",
                    f"--rate={SAMPLE_RATE}",
                    "--channels=1",
                    "--latency-msec=20",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._proc = proc
        except Exception as exc:
            running.clear()
            self.on_status("error", f"Mic failed: {exc}")
            return

        self.on_status("listening", f"Listening ({default_mic_name()})")

        floor = -60.0
        loud = 0
        talking = False
        speech_ms = 0.0
        silence_ms = 0.0
        pre_chunks = max(1, PRE_ROLL_MS // 20)
        ring = []
        buf = []
        emit_tick = 0
        problem = "Microphone stopped. Click Mic to start it again."

        try:
            while running.is_set():
                raw = proc.stdout.read(CHUNK_BYTES)
                if not raw or len(raw) < CHUNK_BYTES:
                    break
                x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                rms = float(np.sqrt(np.mean(x * x) + 1e-10))
                db = 20.0 * np.log10(rms + 1e-10)
                floor = db * 0.3 + floor * 0.7 if db < floor else min(floor + 0.04, -32.0)
                on = db > max(floor + 11.0, -48.0)

                emit_tick += 1
                if emit_tick % 3 == 0:
                    lvl = max(0.0, min(1.0, (db + 55.0) / 40.0))
                    self.on_level(lvl, talking)

                if not talking:
                    ring.append(x)
                    if len(ring) > pre_chunks:
                        ring.pop(0)
                    loud = loud + 1 if on else 0
                    if loud >= 3:
                        talking = True
                        speech_ms = 60.0
                        silence_ms = 0.0
                        buf = list(ring)
                        ring.clear()
                        self.on_status("hearing", "Hearing speech…")
                else:
                    buf.append(x)
                    if on:
                        speech_ms += 20.0
                        silence_ms = 0.0
                    else:
                        silence_ms += 20.0
                    total_ms = len(buf) * 20.0
                    if silence_ms >= SILENCE_MS or total_ms >= MAX_UTTERANCE_MS:
                        talking = False
                        loud = 0
                        audio = np.concatenate(buf)
                        buf.clear()
                        if speech_ms >= MIN_SPEECH_MS:
                            self.on_status("transcribing", "Transcribing…")
                            text, ms = self._transcribe(model, audio)
                            cleaned = text.strip().lower().strip(" .!?。！？，,")
                            if text and running.is_set() and cleaned not in _HALLUCINATIONS and (len(cleaned) >= 2 or _has_cjk(cleaned)):
                                is_stop = cleaned in _STOP_PHRASES
                                self.on_sentence(text, ms, is_stop)
                        if running.is_set():
                            self.on_status("listening", f"Listening ({default_mic_name()})")
        except Exception as exc:
            problem = f"Voice error: {exc}"
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                pass
            if self._proc is proc:
                self._proc = None
            self.on_level(0.0, False)
            if running.is_set():  # nobody turned it off
                running.clear()
                self.on_status("error", problem)
