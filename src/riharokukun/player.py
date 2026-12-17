#!/usr/bin/env python3
"""Low-overhead streaming segment audio player using ffmpeg + Windows winmm waveOut."""
from __future__ import annotations

import ctypes
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WAVE_MAPPER = 0xFFFFFFFF
WHDR_DONE = 0x00000001
CHUNK_BYTES = 19200  # 100 ms of 48kHz stereo 16-bit PCM (48000 * 2 * 2 * 0.1)
MAX_IN_FLIGHT = 4

HWAVEOUT = ctypes.c_void_p
MMRESULT = ctypes.c_uint32


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", ctypes.c_uint32),
        ("dwBytesRecorded", ctypes.c_uint32),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", ctypes.c_uint32),
        ("dwLoops", ctypes.c_uint32),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


def _load_winmm() -> ctypes.WinDLL | None:
    if sys.platform != "win32":
        return None
    winmm = ctypes.WinDLL("winmm")
    winmm.waveOutOpen.argtypes = [
        ctypes.POINTER(HWAVEOUT),
        ctypes.c_uint32,
        ctypes.POINTER(WAVEFORMATEX),
        ctypes.c_size_t,
        ctypes.c_size_t,
        ctypes.c_uint32,
    ]
    winmm.waveOutOpen.restype = MMRESULT
    winmm.waveOutPrepareHeader.argtypes = [HWAVEOUT, ctypes.POINTER(WAVEHDR), ctypes.c_uint32]
    winmm.waveOutPrepareHeader.restype = MMRESULT
    winmm.waveOutWrite.argtypes = [HWAVEOUT, ctypes.POINTER(WAVEHDR), ctypes.c_uint32]
    winmm.waveOutWrite.restype = MMRESULT
    winmm.waveOutUnprepareHeader.argtypes = [HWAVEOUT, ctypes.POINTER(WAVEHDR), ctypes.c_uint32]
    winmm.waveOutUnprepareHeader.restype = MMRESULT
    winmm.waveOutReset.argtypes = [HWAVEOUT]
    winmm.waveOutReset.restype = MMRESULT
    winmm.waveOutClose.argtypes = [HWAVEOUT]
    winmm.waveOutClose.restype = MMRESULT
    return winmm


class SegmentPlayer:
    """Streams a time range of an audio file via ffmpeg -> winmm waveOut."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._playing = False
        self._start_sec = 0.0
        self._play_wall_start: float | None = None
        self._last_pos_sec = 0.0
        self._winmm = _load_winmm()

    @property
    def is_playing(self) -> bool:
        with self._lock:
            return self._playing

    @property
    def position_sec(self) -> float:
        with self._lock:
            if self._playing and self._play_wall_start is not None:
                return self._start_sec + max(0.0, time.monotonic() - self._play_wall_start)
            return self._last_pos_sec

    def stop(self) -> None:
        with self._lock:
            if self._playing and self._play_wall_start is not None:
                self._last_pos_sec = self._start_sec + max(0.0, time.monotonic() - self._play_wall_start)
            self._play_wall_start = None
            self._token += 1
            self._stop_event.set()
            proc = self._proc
            thread = self._thread
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            self._playing = False
            self._thread = None
            self._proc = None

    def play(
        self,
        path: pathlib.Path,
        start_sec: float,
        end_sec: float | None = None,
        *,
        env: dict[str, str] | None = None,
        on_finish: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self.stop()
        if self._winmm is None:
            if on_error:
                on_error("音声再生は Windows 環境でのみ利用できます")
            return
        if end_sec is not None and end_sec <= start_sec:
            if on_error:
                on_error("再生区間が不正です")
            return

        stop_event = threading.Event()
        with self._lock:
            self._token += 1
            my_token = self._token
            self._stop_event = stop_event
            self._playing = True
            self._start_sec = max(0.0, float(start_sec))
            self._last_pos_sec = self._start_sec
            self._play_wall_start = None
            t = threading.Thread(
                target=self._run_stream,
                args=(my_token, stop_event, pathlib.Path(path), start_sec, end_sec, env, on_finish, on_error),
                daemon=True,
            )
            self._thread = t
            t.start()

    def _run_stream(
        self,
        token: int,
        stop_event: threading.Event,
        path: pathlib.Path,
        start_sec: float,
        end_sec: float | None,
        env: dict[str, str] | None,
        on_finish: Callable[[], None] | None,
        on_error: Callable[[str], None] | None,
    ) -> None:
        assert self._winmm is not None
        winmm = self._winmm
        hwo = HWAVEOUT()
        opened = False
        proc: subprocess.Popen[bytes] | None = None
        in_flight: list[tuple[WAVEHDR, ctypes.Array[ctypes.c_char]]] = []
        finished_naturally = False

        try:
            wfx = WAVEFORMATEX(
                wFormatTag=1,
                nChannels=2,
                nSamplesPerSec=48000,
                nAvgBytesPerSec=192000,
                nBlockAlign=4,
                wBitsPerSample=16,
                cbSize=0,
            )
            res = winmm.waveOutOpen(
                ctypes.byref(hwo),
                WAVE_MAPPER,
                ctypes.byref(wfx),
                0,
                0,
                0,
            )
            if res != 0:
                if on_error:
                    on_error(f"オーディオ出力を開けませんでした (code={res})")
                return
            opened = True

            ffmpeg_exe = shutil.which("ffmpeg", path=(env or os.environ).get("PATH"))
            if not ffmpeg_exe:
                if on_error:
                    on_error("ffmpegが見つかりません")
                return
            cmd = [
                ffmpeg_exe,
                "-v",
                "error",
                "-ss",
                f"{max(0.0, start_sec):.3f}",
            ]
            if end_sec is not None:
                cmd += ["-to", f"{max(0.0, end_sec):.3f}"]
            cmd += [
                "-i",
                str(path),
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "48000",
                "-ac",
                "2",
                "pipe:1",
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=NO_WINDOW,
            )
            with self._lock:
                if self._token != token or stop_event.is_set():
                    proc.terminate()
                    return
                self._proc = proc

            assert proc.stdout is not None
            hdr_size = ctypes.sizeof(WAVEHDR)

            def _reclaim(force: bool = False) -> None:
                remaining: list[tuple[WAVEHDR, ctypes.Array[ctypes.c_char]]] = []
                for hdr, buf in in_flight:
                    if force or (hdr.dwFlags & WHDR_DONE):
                        winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), hdr_size)
                    else:
                        remaining.append((hdr, buf))
                in_flight[:] = remaining

            first_chunk_written = False
            while not stop_event.is_set():
                chunk = proc.stdout.read(CHUNK_BYTES)
                if not chunk:
                    break
                while not stop_event.is_set() and len(in_flight) >= MAX_IN_FLIGHT:
                    _reclaim()
                    if len(in_flight) >= MAX_IN_FLIGHT:
                        time.sleep(0.01)
                if stop_event.is_set():
                    break

                buf = ctypes.create_string_buffer(chunk, len(chunk))
                hdr = WAVEHDR()
                hdr.lpData = ctypes.addressof(buf)
                hdr.dwBufferLength = len(chunk)
                if winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), hdr_size) != 0:
                    continue
                if winmm.waveOutWrite(hwo, ctypes.byref(hdr), hdr_size) != 0:
                    winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), hdr_size)
                    continue
                if not first_chunk_written:
                    first_chunk_written = True
                    with self._lock:
                        if self._token == token:
                            self._play_wall_start = time.monotonic()
                in_flight.append((hdr, buf))
                _reclaim()

            if stop_event.is_set():
                winmm.waveOutReset(hwo)
                _reclaim(force=True)
            else:
                while in_flight and not stop_event.is_set():
                    _reclaim()
                    if in_flight:
                        time.sleep(0.02)
                if stop_event.is_set():
                    winmm.waveOutReset(hwo)
                    _reclaim(force=True)
                else:
                    finished_naturally = True

            rc = proc.wait()
            if rc != 0 and not stop_event.is_set() and proc.stderr is not None:
                err_msg = proc.stderr.read().decode("utf-8", errors="replace").strip()
                if err_msg and on_error:
                    on_error(err_msg[-300:])
                    finished_naturally = False
        except Exception as exc:
            if not stop_event.is_set() and on_error:
                on_error(str(exc))
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if opened:
                try:
                    winmm.waveOutReset(hwo)
                    hdr_size = ctypes.sizeof(WAVEHDR)
                    for hdr, _buf in in_flight:
                        winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), hdr_size)
                    in_flight.clear()
                    winmm.waveOutClose(hwo)
                except Exception:
                    pass
            notify_finish = False
            with self._lock:
                if self._token == token:
                    if self._play_wall_start is not None:
                        self._last_pos_sec = self._start_sec + max(
                            0.0, time.monotonic() - self._play_wall_start
                        )
                    self._play_wall_start = None
                    self._playing = False
                    self._proc = None
                    notify_finish = finished_naturally and not stop_event.is_set()
            if notify_finish and on_finish:
                on_finish()
