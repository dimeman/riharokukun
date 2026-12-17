#!/usr/bin/env python3
"""りはろく君 GUI (Tkinter + tkinterdnd2, ダークモード & 並列処理対応)."""
from __future__ import annotations

import ctypes
import json
import math
import os
import pathlib
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from riharokukun import APP_NAME, audio_cut, video_export
from riharokukun.audio_cut import fmt, probe_duration
from riharokukun.player import SegmentPlayer

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    Root = TkinterDnD.Tk
    HAS_DND = True
except ImportError:
    Root = tk.Tk
    HAS_DND = False

WORKERS: dict[str, Callable[[list[str] | None], None]] = {
    "audio_cut": audio_cut.main,
    "video_export": video_export.main,
}

# Dark theme palette
BG = "#181a20"
SURFACE = "#22252e"
SURFACE_ALT = "#2a2e39"
INPUT_BG = "#13151a"
BORDER = "#343947"
FG = "#edf0f5"
MUTED = "#9aa3b2"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
SUCCESS = "#10b981"
SUCCESS_HOVER = "#059669"

UI_FONT = ("Yu Gothic UI", 9)
UI_FONT_BOLD = ("Yu Gothic UI", 9, "bold")
TITLE_FONT = ("Yu Gothic UI", 13, "bold")
MONO_FONT = ("Consolas", 9)

WINDOW_INIT_WIDTH = 860
WINDOW_INIT_HEIGHT = 1260
WINDOW_MIN_WIDTH = 760
WINDOW_MIN_HEIGHT = 900
LOG_INIT_HEIGHT = 150
LOG_MIN_HEIGHT = 60
CHAP_CANVAS_MIN_HEIGHT = 60


def base_dir() -> pathlib.Path:
    if hasattr(sys, "_MEIPASS"):
        return pathlib.Path(sys._MEIPASS)
    # src/riharokukun/app.py -> project root
    return pathlib.Path(__file__).resolve().parents[2]


def ffmpeg_dir() -> pathlib.Path | None:
    base = base_dir()
    for cand in (base / "ffmpeg", base / "bin" / "ffmpeg"):
        if cand.exists():
            return cand
    return None


def asset_path(name: str) -> pathlib.Path | None:
    p = base_dir() / "assets" / name
    return p if p.is_file() else None


def prepend_ffmpeg_to_path(env: dict[str, str]) -> None:
    ff = ffmpeg_dir()
    if ff is not None:
        parts = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
        if str(ff) not in parts:
            env["PATH"] = str(ff) + os.pathsep + env.get("PATH", "")


def worker_env() -> dict[str, str]:
    env = dict(os.environ)
    prepend_ffmpeg_to_path(env)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if not getattr(sys, "frozen", False):
        src_dir = str(base_dir() / "src")
        existing = env.get("PYTHONPATH", "")
        parts = existing.split(os.pathsep) if existing else []
        if src_dir not in parts:
            env["PYTHONPATH"] = src_dir + (os.pathsep + existing if existing else "")
    return env


def run_worker(
    worker_name: str,
    args: list[str],
    log: Callable[[str], None],
    on_progress: Callable[[int, str], None],
    register_proc: Callable[[subprocess.Popen[str] | None], None],
) -> int:
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--worker", worker_name] + args
    else:
        cmd = [sys.executable, "-m", "riharokukun.app", "--worker", worker_name] + args
    log("$ " + " ".join(cmd))
    p = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=worker_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    register_proc(p)
    try:
        assert p.stdout is not None
        for line in p.stdout:
            s = line.rstrip("\r\n")
            if s.startswith("@@PROGRESS "):
                parts = s.split(" ", 2)
                if len(parts) >= 2:
                    try:
                        pct = int(parts[1])
                    except ValueError:
                        pct = 0
                    msg = parts[2] if len(parts) > 2 else ""
                    on_progress(pct, msg)
            else:
                log(s)
        p.wait()
        return p.returncode
    finally:
        register_proc(None)


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass


class DarkSlider(tk.Canvas):
    """High-contrast custom slider for dark mode UI."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        from_: float,
        to: float,
        resolution: float,
        variable: tk.DoubleVar,
        command: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__(
            parent,
            height=26,
            bg=SURFACE,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._lo = float(from_)
        self._hi = float(to)
        self._step = float(resolution)
        self._var = variable
        self._command = command
        self._hover = False
        self._pad = 10

        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Button-1>", self._on_pointer)
        self.bind("<B1-Motion>", self._on_pointer)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self._var.trace_add("write", lambda *_args: self._redraw())

    def _set_hover(self, on: bool) -> None:
        self._hover = on
        self._redraw()

    def _snap(self, val: float) -> float:
        clamped = max(self._lo, min(self._hi, val))
        if self._step > 0:
            steps = round((clamped - self._lo) / self._step)
            snapped = self._lo + steps * self._step
            clamped = max(self._lo, min(self._hi, round(snapped, 6)))
        return clamped

    def _on_pointer(self, event: tk.Event) -> None:
        w = max(1, self.winfo_width())
        usable = max(1, w - 2 * self._pad)
        ratio = max(0.0, min(1.0, (event.x - self._pad) / usable))
        val = self._snap(self._lo + ratio * (self._hi - self._lo))
        if val != self._var.get():
            self._var.set(val)
        if self._command is not None:
            self._command(val)
        self._redraw()

    def _redraw(self) -> None:
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 2 * self._pad or h <= 4:
            return
        cy = h / 2
        x0 = self._pad
        x1 = w - self._pad
        span = max(1e-9, self._hi - self._lo)
        try:
            cur = float(self._var.get())
        except (tk.TclError, ValueError):
            cur = self._lo
        ratio = max(0.0, min(1.0, (cur - self._lo) / span))
        kx = x0 + ratio * (x1 - x0)

        # Inactive track
        self.create_rectangle(x0, cy - 3, x1, cy + 3, fill="#111318", outline="#343947", width=1)
        # Active filled track
        if kx > x0 + 1:
            self.create_rectangle(x0, cy - 3, kx, cy + 3, fill=ACCENT, outline="")
        # High-contrast thumb
        r = 7
        fill_c = "#ffffff" if self._hover else "#f8fafc"
        ring_c = "#60a5fa" if self._hover else ACCENT
        self.create_oval(kx - r, cy - r, kx + r, cy + r, fill=fill_c, outline=ring_c, width=2)


class DarkScrollbar(tk.Canvas):
    """Minimal dark-themed scrollbar replacing gray ttk.Scrollbar."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        orient: str = "vertical",
        command: Callable[..., object] | None = None,
        thickness: int = 10,
    ) -> None:
        is_vert = orient == "vertical"
        super().__init__(
            parent,
            width=thickness if is_vert else 0,
            height=0 if is_vert else thickness,
            bg="#111318",
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._vert = is_vert
        self._command = command
        self._first = 0.0
        self._last = 1.0
        self._hover = False
        self._dragging = False
        self._drag_offset = 0.0

        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))

    def set(self, first: str | float, last: str | float) -> None:
        try:
            f = max(0.0, min(1.0, float(first)))
            l = max(f, min(1.0, float(last)))
        except (TypeError, ValueError):
            f, l = 0.0, 1.0
        self._first = f
        self._last = l
        self._redraw()

    def _set_hover(self, on: bool) -> None:
        self._hover = on
        self._redraw()

    def _metrics(self) -> tuple[float, float, float, float]:
        length = float(max(1, self.winfo_height() if self._vert else self.winfo_width()))
        span = max(0.0, self._last - self._first)
        if span >= 0.999 or length <= 4:
            return length, span, 0.0, length
        thumb_px = max(20.0, min(length, span * length))
        avail = max(1.0, length - thumb_px)
        t0 = (self._first / max(1e-9, 1.0 - span)) * avail
        return length, span, t0, thumb_px

    def _move_to_px(self, target_t0: float, length: float, span: float, thumb_px: float) -> None:
        if self._command is None or span >= 0.999:
            return
        avail = max(1.0, length - thumb_px)
        clamped_t0 = max(0.0, min(avail, target_t0))
        frac = (clamped_t0 / avail) * max(0.0, 1.0 - span)
        self._command("moveto", str(frac))

    def _on_press(self, event: tk.Event) -> None:
        length, span, t0, thumb_px = self._metrics()
        if span >= 0.999:
            return
        pos = float(event.y if self._vert else event.x)
        self._dragging = True
        if t0 <= pos <= t0 + thumb_px:
            self._drag_offset = pos - t0
        else:
            self._drag_offset = thumb_px * 0.5
            self._move_to_px(pos - self._drag_offset, length, span, thumb_px)
        self._redraw()

    def _on_drag(self, event: tk.Event) -> None:
        if not self._dragging:
            return
        length, span, _t0, thumb_px = self._metrics()
        pos = float(event.y if self._vert else event.x)
        self._move_to_px(pos - self._drag_offset, length, span, thumb_px)

    def _on_release(self, _event: tk.Event) -> None:
        self._dragging = False
        self._redraw()

    def _redraw(self) -> None:
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 2 or h <= 2:
            return
        length, span, t0, thumb_px = self._metrics()
        if span >= 0.999:
            if self._vert:
                self.create_rectangle(2, 2, max(3, w - 2), max(3, h - 2), fill="#1b1f29", outline="")
            else:
                self.create_rectangle(2, 2, max(3, w - 2), max(3, h - 2), fill="#1b1f29", outline="")
            return
        color = "#60a5fa" if self._dragging else ("#475569" if self._hover else "#334155")
        if self._vert:
            self.create_rectangle(2, t0 + 1, max(3, w - 2), t0 + thumb_px - 1, fill=color, outline="")
        else:
            self.create_rectangle(t0 + 1, 2, t0 + thumb_px - 1, max(3, h - 2), fill=color, outline="")


class DarkWaveformSeekBar(tk.Frame):
    """Lightweight 0.1s-resolution waveform preview with zoom, scroll, and 1s edge dragging."""

    ZOOM_LEVELS = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0)

    def __init__(
        self,
        parent: tk.Misc,
        *,
        on_seek: Callable[[float], None] | None = None,
        on_zoom_change: Callable[[float], None] | None = None,
        on_band_preview: Callable[[int, float, float], None] | None = None,
        on_band_commit: Callable[[int, float, float], None] | None = None,
    ) -> None:
        super().__init__(parent, bg=SURFACE)
        self._duration = 0.0
        self._position = 0.0
        self._bands: list[tuple[float, float]] = []
        self._wf_peaks: bytes = b""
        self._wf_rms: bytes = b""
        self._wf_hz: float = 10.0
        self._zoom: float = 1.0
        self._view_start: float = 0.0
        self._on_seek = on_seek
        self._on_zoom_change = on_zoom_change
        self._on_band_preview = on_band_preview
        self._on_band_commit = on_band_commit
        self._dragging = False
        self._drag_edge: tuple[int, str] | None = None
        self._hover_edge: tuple[int, str] | None = None
        self._pad = 6

        self._canvas = tk.Canvas(
            self,
            height=78,
            bg="#111318",
            highlightthickness=1,
            highlightbackground=BORDER,
            bd=0,
            cursor="hand2",
        )
        self._canvas.pack(fill="x", expand=True)
        self._hbar = DarkScrollbar(
            self,
            orient="horizontal",
            command=self._on_hbar,
            thickness=10,
        )
        self._hbar.pack(fill="x", pady=(2, 0))

        self._canvas.bind("<Configure>", lambda _e: self._redraw_waveform())
        self._canvas.bind("<Motion>", self._on_motion)
        self._canvas.bind("<Leave>", self._on_leave)
        self._canvas.bind("<Button-1>", self._on_press)
        self._canvas.bind("<B1-Motion>", self._on_drag)
        self._canvas.bind("<ButtonRelease-1>", self._on_release)
        self._canvas.bind("<Control-MouseWheel>", self._on_ctrl_wheel)
        self._canvas.bind("<Shift-MouseWheel>", self._on_shift_wheel)

    def find_all(self) -> tuple[int, ...]:
        return self._canvas.find_all()

    @property
    def zoom(self) -> float:
        return self._zoom

    def _view_dur(self) -> float:
        if self._duration <= 0:
            return 0.0
        return self._duration / max(1.0, self._zoom)

    def _clamp_view_start(self, vs: float) -> float:
        if self._duration <= 0:
            return 0.0
        vd = self._view_dur()
        return max(0.0, min(max(0.0, self._duration - vd), vs))

    def set_state(
        self,
        *,
        duration: float,
        bands: list[tuple[float, float]],
        wf_peaks: bytes | None = None,
        wf_rms: bytes | None = None,
        wf_hz: float = 10.0,
    ) -> None:
        self._duration = max(0.0, float(duration))
        self._bands = list(bands)
        if wf_peaks is not None:
            self._wf_peaks = wf_peaks
        if wf_rms is not None:
            self._wf_rms = wf_rms
        self._wf_hz = max(1.0, float(wf_hz))
        if self._position > self._duration:
            self._position = self._duration
        self._view_start = self._clamp_view_start(self._view_start)
        self._redraw_waveform()

    def set_position(self, pos: float) -> None:
        if self._dragging:
            return
        self._position = max(0.0, min(self._duration, float(pos))) if self._duration > 0 else 0.0
        if self._zoom > 1.0 and self._duration > 0:
            vd = self._view_dur()
            if self._position < self._view_start or self._position > self._view_start + vd:
                self._view_start = self._clamp_view_start(self._position - vd * 0.15)
                self._redraw_waveform()
                return
        self._draw_playhead()

    def ensure_visible(self, sec: float) -> None:
        if self._zoom <= 1.0 or self._duration <= 0:
            return
        vd = self._view_dur()
        if sec < self._view_start or sec > self._view_start + vd:
            self._view_start = self._clamp_view_start(sec - vd * 0.2)
            self._redraw_waveform()

    def set_zoom(self, new_zoom: float, anchor_sec: float | None = None) -> None:
        new_z = max(self.ZOOM_LEVELS[0], min(self.ZOOM_LEVELS[-1], float(new_zoom)))
        if abs(new_z - self._zoom) < 1e-6:
            return
        old_vd = self._view_dur()
        if anchor_sec is None:
            anchor_sec = self._position
        anchor_ratio = 0.5
        if old_vd > 0 and self._view_start <= anchor_sec <= self._view_start + old_vd:
            anchor_ratio = (anchor_sec - self._view_start) / old_vd
        self._zoom = new_z
        new_vd = self._view_dur()
        self._view_start = self._clamp_view_start(anchor_sec - anchor_ratio * new_vd)
        self._redraw_waveform()
        if self._on_zoom_change is not None:
            self._on_zoom_change(self._zoom)

    def zoom_step(self, direction: int, anchor_sec: float | None = None) -> None:
        try:
            idx = self.ZOOM_LEVELS.index(self._zoom)
        except ValueError:
            idx = min(range(len(self.ZOOM_LEVELS)), key=lambda i: abs(self.ZOOM_LEVELS[i] - self._zoom))
        nxt = max(0, min(len(self.ZOOM_LEVELS) - 1, idx + (1 if direction > 0 else -1)))
        self.set_zoom(self.ZOOM_LEVELS[nxt], anchor_sec=anchor_sec)

    def reset_zoom(self) -> None:
        self.set_zoom(1.0)

    def _on_hbar(self, *args: str) -> None:
        if self._duration <= 0 or self._zoom <= 1.0:
            return
        op = args[0]
        vd = self._view_dur()
        if op == "moveto":
            frac = float(args[1])
            self._view_start = self._clamp_view_start(frac * self._duration)
        elif op == "scroll":
            n = float(args[1])
            unit = args[2] if len(args) > 2 else "units"
            step = vd * (0.8 if unit == "pages" else 0.1)
            self._view_start = self._clamp_view_start(self._view_start + n * step)
        self._redraw_waveform()

    def _on_ctrl_wheel(self, event: tk.Event) -> str:
        if self._duration <= 0:
            return "break"
        anchor = self._x_to_pos(event.x)
        self.zoom_step(1 if event.delta > 0 else -1, anchor_sec=anchor)
        return "break"

    def _on_shift_wheel(self, event: tk.Event) -> str:
        if self._duration <= 0 or self._zoom <= 1.0:
            return "break"
        vd = self._view_dur()
        direction = -1 if event.delta > 0 else 1
        self._view_start = self._clamp_view_start(self._view_start + direction * vd * 0.15)
        self._redraw_waveform()
        return "break"

    def _x_to_pos(self, x: float) -> float:
        w = max(1, self._canvas.winfo_width())
        usable = max(1, w - 2 * self._pad)
        ratio = max(0.0, min(1.0, (x - self._pad) / usable))
        vd = self._view_dur()
        return max(0.0, min(self._duration, self._view_start + ratio * vd))

    def _hit_test_edge(self, x: float) -> tuple[int, str] | None:
        w = self._canvas.winfo_width()
        vd = self._view_dur()
        if w <= 2 * self._pad or self._duration <= 0 or vd <= 0:
            return None
        x0 = self._pad
        x1 = w - self._pad
        span = max(1, x1 - x0)
        ve = self._view_start + vd
        best: tuple[float, int, str] | None = None
        for idx, (bs, be) in enumerate(self._bands):
            if self._view_start <= bs <= ve:
                bx0 = x0 + ((bs - self._view_start) / vd) * span
                d0 = abs(x - bx0)
                if d0 <= 5.0 and (best is None or d0 < best[0]):
                    best = (d0, idx, "start")
            if self._view_start <= be <= ve:
                bx1 = x0 + ((be - self._view_start) / vd) * span
                d1 = abs(x - bx1)
                if d1 <= 5.0 and (best is None or d1 < best[0]):
                    best = (d1, idx, "end")
        return (best[1], best[2]) if best is not None else None

    def _on_motion(self, event: tk.Event) -> None:
        if self._dragging or self._drag_edge is not None:
            return
        hit = self._hit_test_edge(event.x)
        self._canvas.config(cursor="sb_h_double_arrow" if hit is not None else "hand2")
        if hit != self._hover_edge:
            self._hover_edge = hit
            self._redraw_waveform()

    def _on_leave(self, _event: tk.Event) -> None:
        if self._drag_edge is None and self._hover_edge is not None:
            self._hover_edge = None
            self._canvas.config(cursor="hand2")
            self._redraw_waveform()

    def _on_press(self, event: tk.Event) -> None:
        if self._duration <= 0:
            return
        hit = self._hit_test_edge(event.x)
        if hit is not None:
            self._drag_edge = hit
            self._hover_edge = hit
            self._canvas.config(cursor="sb_h_double_arrow")
            self._redraw_waveform()
            return
        self._dragging = True
        self._position = self._x_to_pos(event.x)
        self._draw_playhead()

    def _on_drag(self, event: tk.Event) -> None:
        if self._duration <= 0:
            return
        if self._drag_edge is not None:
            idx, side = self._drag_edge
            bs, be = self._bands[idx]
            sec = float(round(self._x_to_pos(event.x)))
            max_sec = float(max(1, int(round(self._duration)))) if self._duration >= 1.0 else self._duration
            if side == "start":
                new_s = max(0.0, min(be - 1.0, sec))
                new_e = be
            else:
                new_s = bs
                new_e = max(bs + 1.0, min(max_sec, sec))
            if new_e > new_s:
                self._bands[idx] = (new_s, new_e)
                self._redraw_waveform()
                if self._on_band_preview is not None:
                    self._on_band_preview(idx, new_s, new_e)
            return
        if not self._dragging:
            return
        self._position = self._x_to_pos(event.x)
        self._draw_playhead()

    def _on_release(self, event: tk.Event) -> None:
        if self._drag_edge is not None:
            idx, _side = self._drag_edge
            new_s, new_e = self._bands[idx]
            self._drag_edge = None
            hit = self._hit_test_edge(event.x)
            self._hover_edge = hit
            self._canvas.config(cursor="sb_h_double_arrow" if hit is not None else "hand2")
            self._redraw_waveform()
            if self._on_band_commit is not None:
                self._on_band_commit(idx, new_s, new_e)
            return
        if self._duration <= 0:
            self._dragging = False
            return
        pos = self._x_to_pos(event.x)
        self._position = pos
        self._dragging = False
        self._draw_playhead()
        if self._on_seek is not None:
            self._on_seek(pos)

    def _in_kept_band(self, sec: float) -> bool:
        for bs, be in self._bands:
            if bs <= sec <= be:
                return True
        return False

    def _redraw_waveform(self) -> None:
        c = self._canvas
        c.delete("wf")
        w = c.winfo_width()
        h = c.winfo_height()
        if w <= 2 * self._pad or h <= 16:
            return

        x0 = self._pad
        x1 = w - self._pad
        span = max(1, x1 - x0)
        wave_top = 4
        wave_bot = h - 16
        cy = (wave_top + wave_bot) / 2.0
        half_h = max(4.0, (wave_bot - wave_top) / 2.0 - 2.0)

        # Center baseline
        c.create_line(x0, cy, x1, cy, fill="#232836", tags=("wf",))

        vd = self._view_dur()
        if self._duration > 0 and vd > 0:
            ve = self._view_start + vd
            # Kept segment highlight bands + draggable edge handles
            for idx, (bs, be) in enumerate(self._bands):
                if be < self._view_start or bs > ve:
                    continue
                bx0 = x0 + max(0.0, (bs - self._view_start) / vd) * span
                bx1 = x0 + min(1.0, (be - self._view_start) / vd) * span
                if bx1 < bx0 + 2:
                    bx1 = min(x1, bx0 + 2)
                c.create_rectangle(
                    bx0, wave_top, bx1, wave_bot, fill="#1e3a8a", outline="", tags=("wf",)
                )
                if self._view_start <= bs <= ve:
                    active_s = (self._drag_edge == (idx, "start")) or (self._hover_edge == (idx, "start"))
                    c.create_line(
                        bx0,
                        wave_top,
                        bx0,
                        wave_bot,
                        fill="#fbbf24" if active_s else "#93c5fd",
                        width=2 if active_s else 1,
                        tags=("wf",),
                    )
                if self._view_start <= be <= ve:
                    active_e = (self._drag_edge == (idx, "end")) or (self._hover_edge == (idx, "end"))
                    c.create_line(
                        bx1,
                        wave_top,
                        bx1,
                        wave_bot,
                        fill="#fbbf24" if active_e else "#93c5fd",
                        width=2 if active_e else 1,
                        tags=("wf",),
                    )

            # Waveform columns (downsampled to pixel width)
            n_pts = min(len(self._wf_peaks), len(self._wf_rms))
            if n_pts > 0:
                step_px = 1 if span <= 900 else 2
                for px in range(0, int(span), step_px):
                    t0 = self._view_start + (px / span) * vd
                    t1 = self._view_start + ((px + step_px) / span) * vd
                    i0 = max(0, min(n_pts - 1, int(t0 * self._wf_hz)))
                    i1 = max(i0 + 1, min(n_pts, int(math.ceil(t1 * self._wf_hz))))
                    pk_u8 = max(self._wf_peaks[i0:i1])
                    rms_u8 = max(self._wf_rms[i0:i1])
                    in_band = self._in_kept_band((t0 + t1) * 0.5)
                    cx = x0 + px
                    pk_h = max(1.0, (pk_u8 / 255.0) * half_h)
                    c.create_line(
                        cx,
                        cy - pk_h,
                        cx,
                        cy + pk_h,
                        fill="#60a5fa" if in_band else "#64748b",
                        tags=("wf",),
                    )
                    if rms_u8 > 2:
                        rms_h = max(1.0, (rms_u8 / 255.0) * half_h)
                        c.create_line(
                            cx,
                            cy - rms_h,
                            cx,
                            cy + rms_h,
                            fill="#93c5fd" if in_band else "#475569",
                            tags=("wf",),
                        )

            # Timestamp ruler
            ticks = 6
            for k in range(ticks + 1):
                frac = k / ticks
                tx = x0 + frac * span
                t_sec = self._view_start + frac * vd
                c.create_line(tx, wave_bot, tx, wave_bot + 3, fill="#475569", tags=("wf",))
                anchor = "w" if k == 0 else ("e" if k == ticks else "n")
                c.create_text(
                    tx,
                    wave_bot + 3,
                    text=fmt(t_sec),
                    fill="#94a3b8",
                    font=("Consolas", 8),
                    anchor="nw" if k == 0 else ("ne" if k == ticks else "n"),
                    tags=("wf",),
                )

            self._hbar.set(self._view_start / self._duration, min(1.0, ve / self._duration))
        else:
            self._hbar.set(0.0, 1.0)

        self._draw_playhead()

    def _draw_playhead(self) -> None:
        c = self._canvas
        c.delete("playhead")
        w = c.winfo_width()
        h = c.winfo_height()
        vd = self._view_dur()
        if w <= 2 * self._pad or h <= 16 or self._duration <= 0 or vd <= 0:
            return
        if self._position < self._view_start or self._position > self._view_start + vd:
            return
        x0 = self._pad
        x1 = w - self._pad
        span = max(1, x1 - x0)
        kx = x0 + ((self._position - self._view_start) / vd) * span
        wave_bot = h - 16
        c.create_line(kx, 2, kx, wave_bot, fill="#f8fafc", width=2, tags=("playhead",))
        c.create_polygon(
            kx - 5, 1, kx + 5, 1, kx, 7, fill="#f8fafc", outline=ACCENT, tags=("playhead",)
        )


def parse_time_str(text: str) -> float | None:
    s = text.strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 1:
            val = float(parts[0])
            return val if math.isfinite(val) and val >= 0.0 else None
        if len(parts) == 2:
            m = int(parts[0])
            sec = float(parts[1])
            if m < 0 or not math.isfinite(sec) or sec < 0.0 or sec >= 60.0:
                return None
            return m * 60.0 + sec
        if len(parts) == 3:
            h = int(parts[0])
            m = int(parts[1])
            sec = float(parts[2])
            if h < 0 or m < 0 or m >= 60 or not math.isfinite(sec) or sec < 0.0 or sec >= 60.0:
                return None
            return h * 3600.0 + m * 60.0 + sec
    except ValueError:
        return None
    return None


def format_time_edit(sec: float) -> str:
    val = max(0.0, float(sec))
    if abs(val - round(val)) < 1e-3:
        return fmt(int(round(val)))
    tenths = int(round(val * 10.0))
    whole = tenths // 10
    frac = tenths % 10
    if frac == 0:
        return fmt(whole)
    return f"{fmt(whole)}.{frac}"


class App(Root):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_NAME)
        self._icon_photo: tk.PhotoImage | None = None
        self._apply_window_icon()
        screen_h = self.winfo_screenheight()
        init_h = min(WINDOW_INIT_HEIGHT, max(WINDOW_MIN_HEIGHT, screen_h - 80))
        self.geometry(f"{WINDOW_INIT_WIDTH}x{init_h}")
        self.minsize(WINDOW_MIN_WIDTH, min(WINDOW_MIN_HEIGHT, init_h))
        self.configure(bg=BG)

        prepend_ffmpeg_to_path(os.environ)
        self._setup_styles()

        self.input_path = tk.StringVar()
        self.out_dir = tk.StringVar()
        self.title_text = tk.StringVar(value="練習")
        self.export_mp3 = tk.BooleanVar(value=True)
        self.split_parts = tk.BooleanVar(value=False)
        self.cleanup_on_exit = tk.BooleanVar(value=True)

        self.intermediate_files: set[pathlib.Path] = set()
        self.chapter_rows: list[dict[str, object]] = []
        self._chapter_entry_vars: list[tk.StringVar] = []
        self._chapter_entries: list[tk.Entry] = []
        self._chapter_play_btns: list[tk.Button] = []
        self._chapter_del_btns: list[tk.Button] = []
        self._syncing_rows = False
        self._last_src_path: pathlib.Path | None = None
        self._norm_path: pathlib.Path | None = None
        self._last_seg_path: pathlib.Path | None = None
        self._last_chap_path: pathlib.Path | None = None
        self._last_chapters_text: str = ""
        self._norm_duration: float = 0.0
        self._current_pos: float = 0.0
        self._playing_row_idx: int | None = None
        self._seek_tick_job: str | None = None
        self._log_visible = False
        self._log_height: int = LOG_INIT_HEIGHT
        self._sash_hover: bool = False
        self._sash_dragging: bool = False
        self._sash_drag_start_y: int = 0
        self._sash_drag_start_h: int = LOG_INIT_HEIGHT
        self.player = SegmentPlayer()
        self._active_proc: subprocess.Popen[str] | None = None
        self._proc_lock = threading.Lock()
        self._is_busy = False

        self.protocol("WM_DELETE_WINDOW", self.on_close)

        container = tk.Frame(self, bg=BG)
        container.pack(fill="both", expand=True, padx=14, pady=12)
        self.container = container
        container.bind("<Configure>", self._on_container_configure)

        # Header
        hdr = tk.Frame(container, bg=BG)
        hdr.pack(fill="x", pady=(0, 8))
        tk.Label(
            hdr,
            text=APP_NAME,
            font=TITLE_FONT,
            bg=BG,
            fg=FG,
            anchor="w",
        ).pack(side="left")
        tk.Label(
            hdr,
            text="演奏区間カット＆動画化ツール",
            font=UI_FONT,
            bg=BG,
            fg=MUTED,
            anchor="w",
        ).pack(side="left", padx=(10, 0), pady=(3, 0))

        # File IO card
        io_card = self._card(container)
        drop = tk.Label(
            io_card,
            text=(
                "WAV / MP3 ファイルをここにドラッグ＆ドロップ"
                if HAS_DND
                else "（ドラッグ＆ドロップ無効: tkinterdnd2未導入）"
            ),
            bg=SURFACE_ALT,
            fg=FG,
            font=UI_FONT_BOLD,
            relief="flat",
            highlightbackground=BORDER,
            highlightthickness=1,
            height=2,
        )
        drop.pack(fill="x", padx=10, pady=(10, 6))
        if HAS_DND:
            drop.drop_target_register(DND_FILES)
            drop.dnd_bind("<<Drop>>", self._on_drop)

        self._path_row(io_card, "入力ファイル", self.input_path, self.browse_input)
        self._path_row(io_card, "出力フォルダ（空欄 = 入力と同じ）", self.out_dir, self.browse_out)

        # Parameters card
        param_card = self._card(container)
        self.sliders: dict[str, tk.DoubleVar] = {}
        specs = [
            ("peak", "ピークしきい値", -10, 0, 0.5, -4.5, "dB"),
            ("rms", "RMSしきい値", -35, -10, 1, -22, "dB"),
            ("minlen", "最小継続", 5, 60, 5, 20, "秒"),
            ("pre", "前マージン", 0, 15, 1, 5, "秒"),
            ("post", "後マージン", 0, 15, 1, 1, "秒"),
            ("lufs", "目標ラウドネス", -20, -8, 1, -14, "LUFS"),
        ]
        for key, label, lo, hi, step, val, unit in specs:
            row = tk.Frame(param_card, bg=SURFACE)
            row.pack(fill="x", padx=10, pady=2)
            tk.Label(row, text=label, width=16, anchor="w", bg=SURFACE, fg=FG, font=UI_FONT).pack(
                side="left"
            )
            var = tk.DoubleVar(value=val)
            disp = tk.Label(
                row,
                width=9,
                anchor="e",
                bg=SURFACE,
                fg="#93c5fd",
                font=UI_FONT_BOLD,
            )

            def upd(
                v: str | float,
                d: tk.Label = disp,
                u: str = unit,
                k: str = key,
            ) -> None:
                d.config(text=f"{float(v):g} {u}")
                if self.chapter_rows:
                    if k == "lufs":
                        self.play_status.config(
                            text="目標ラウドネス変更あり — 「① 解析」を再実行してください",
                            fg="#fbbf24",
                        )
                    else:
                        self.play_status.config(
                            text="パラメータ変更あり — 「再解析のみ」で即反映できます",
                            fg="#fbbf24",
                        )

            DarkSlider(
                row,
                from_=lo,
                to=hi,
                resolution=step,
                variable=var,
                command=upd,
            ).pack(side="left", fill="x", expand=True, padx=6)
            disp.pack(side="left")
            disp.config(text=f"{float(val):g} {unit}")
            self.sliders[key] = var

        # Options row + Reanalyze-only button
        opts = tk.Frame(param_card, bg=SURFACE)
        opts.pack(fill="x", padx=10, pady=(6, 8))
        self._check(opts, "MP3 も出力", self.export_mp3).pack(side="left", padx=(0, 10))
        self._check(opts, "パート別も作成 (parts_wav / parts_mp3)", self.split_parts).pack(
            side="left", padx=(0, 10)
        )
        self._check(opts, "終了時に中間ファイル削除", self.cleanup_on_exit).pack(side="left")
        self.btn_reanalyze = tk.Button(
            opts,
            text="再解析のみ",
            command=self.do_reanalyze,
            bg=SURFACE_ALT,
            fg="#93c5fd",
            activebackground=BORDER,
            activeforeground="#ffffff",
            disabledforeground="#64748b",
            relief="flat",
            padx=10,
            pady=2,
            font=UI_FONT_BOLD,
            cursor="hand2",
        )
        self.btn_reanalyze.pack(side="right")

        # Action buttons (3-stage workflow)
        btns = tk.Frame(container, bg=BG)
        btns.pack(fill="x", pady=(2, 6))
        self.btn_analyze = tk.Button(
            btns,
            text="① 解析",
            height=2,
            bg=ACCENT,
            fg="#ffffff",
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            disabledforeground="#a5b4fc",
            font=UI_FONT_BOLD,
            relief="flat",
            cursor="hand2",
            command=self.do_analyze,
        )
        self.btn_analyze.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_cut = tk.Button(
            btns,
            text="② 音声カット",
            height=2,
            bg="#6366f1",
            fg="#ffffff",
            activebackground="#4f46e5",
            activeforeground="#ffffff",
            disabledforeground="#c7d2fe",
            font=UI_FONT_BOLD,
            relief="flat",
            cursor="hand2",
            command=self.do_cut,
        )
        self.btn_cut.pack(side="left", fill="x", expand=True, padx=4)
        self.btn_mov = tk.Button(
            btns,
            text="③ 動画生成",
            height=2,
            bg=SUCCESS,
            fg="#ffffff",
            activebackground=SUCCESS_HOVER,
            activeforeground="#ffffff",
            disabledforeground="#a7f3d0",
            font=UI_FONT_BOLD,
            relief="flat",
            cursor="hand2",
            command=self.do_mov,
        )
        self.btn_mov.pack(side="left", fill="x", expand=True, padx=(4, 0))

        # Progress card
        prog_card = self._card(container)
        prog_top = tk.Frame(prog_card, bg=SURFACE)
        prog_top.pack(fill="x", padx=10, pady=(8, 4))
        self.status = tk.Label(
            prog_top, text="待機中", anchor="w", bg=SURFACE, fg=FG, font=UI_FONT_BOLD
        )
        self.status.pack(side="left", fill="x", expand=True)
        self.progress_pct = tk.Label(
            prog_top, text="0%", width=5, anchor="e", bg=SURFACE, fg=MUTED, font=UI_FONT_BOLD
        )
        self.progress_pct.pack(side="right")
        self.progress_var = tk.DoubleVar(value=0.0)
        self.progressbar = ttk.Progressbar(
            prog_card,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            variable=self.progress_var,
            style="Dark.Horizontal.TProgressbar",
        )
        self.progressbar.pack(fill="x", padx=10, pady=(0, 8))

        # Still image card (title top-left + chapter bottom-left)
        img_card = self._card(container)
        title_row = tk.Frame(img_card, bg=SURFACE)
        title_row.pack(fill="x", padx=10, pady=(8, 2))
        tk.Label(title_row, text="タイトル文字", width=12, anchor="w", bg=SURFACE, fg=FG, font=UI_FONT_BOLD).pack(
            side="left"
        )
        self._entry(title_row, self.title_text).pack(side="left", fill="x", expand=True)
        tk.Label(
            img_card,
            text="動画の左上にタイトル文字、左下に各チャプター名を表示します",
            anchor="w",
            bg=SURFACE,
            fg=MUTED,
            font=UI_FONT,
        ).pack(fill="x", padx=10, pady=(0, 8))

        # Bottom collapsible Log drawer (packed side="bottom" first so it is never clipped)
        self.log_section = tk.Frame(container, bg=BG)
        self.log_section.pack(side="bottom", fill="x")

        # Chapters card (expanded)
        self.chap_card = tk.Frame(
            container,
            bg=SURFACE,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        self.chap_card.pack(fill="both", expand=True, pady=(0, 6))
        chap_card = self.chap_card

        chap_hdr = tk.Frame(chap_card, bg=SURFACE)
        chap_hdr.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(
            chap_hdr,
            text="チャプター（▶で正規化音声を再生 / 名称クリックで編集）",
            bg=SURFACE,
            fg=FG,
            font=UI_FONT_BOLD,
        ).pack(side="left")

        self.btn_copy_chap = tk.Button(
            chap_hdr,
            text="YouTube用コピー",
            command=self.copy_chapters,
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=8,
            font=UI_FONT,
            cursor="hand2",
        )
        self.btn_copy_chap.pack(side="right")

        self.btn_add_chap = tk.Button(
            chap_hdr,
            text="+ 新規追加",
            command=self.add_chapter,
            bg=SURFACE_ALT,
            fg="#93c5fd",
            activebackground=BORDER,
            activeforeground="#ffffff",
            disabledforeground="#64748b",
            relief="flat",
            padx=8,
            font=UI_FONT_BOLD,
            cursor="hand2",
        )
        self.btn_add_chap.pack(side="right", padx=(0, 6))

        # Always-visible transport + zoom row + 0.1s waveform preview
        seek_row = tk.Frame(chap_card, bg=SURFACE)
        seek_row.pack(fill="x", padx=10, pady=(0, 4))
        tk.Button(
            seek_row,
            text="-10s",
            command=lambda: self.seek_relative(-10),
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=7,
            pady=2,
            font=UI_FONT,
            cursor="hand2",
        ).pack(side="left", padx=(0, 4))
        self.btn_play_toggle = tk.Button(
            seek_row,
            text="▶ 再生",
            width=7,
            command=self.toggle_playback,
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=7,
            pady=2,
            font=UI_FONT_BOLD,
            cursor="hand2",
        )
        self.btn_play_toggle.pack(side="left", padx=(0, 4))
        tk.Button(
            seek_row,
            text="+10s",
            command=lambda: self.seek_relative(10),
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=7,
            pady=2,
            font=UI_FONT,
            cursor="hand2",
        ).pack(side="left", padx=(0, 4))

        tk.Label(seek_row, text="ズーム:", bg=SURFACE, fg=MUTED, font=UI_FONT).pack(
            side="left", padx=(8, 2)
        )
        tk.Button(
            seek_row,
            text="-",
            width=2,
            command=lambda: self.seekbar.zoom_step(-1),
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            pady=1,
            font=UI_FONT_BOLD,
            cursor="hand2",
        ).pack(side="left", padx=1)
        self.zoom_label = tk.Label(
            seek_row, text="1x", width=4, anchor="center", bg=SURFACE, fg="#93c5fd", font=MONO_FONT
        )
        self.zoom_label.pack(side="left", padx=2)
        tk.Button(
            seek_row,
            text="+",
            width=2,
            command=lambda: self.seekbar.zoom_step(1),
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            pady=1,
            font=UI_FONT_BOLD,
            cursor="hand2",
        ).pack(side="left", padx=1)
        tk.Button(
            seek_row,
            text="全体",
            command=lambda: self.seekbar.reset_zoom(),
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=6,
            pady=2,
            font=UI_FONT,
            cursor="hand2",
        ).pack(side="left", padx=(3, 0))

        self.time_label = tk.Label(
            seek_row,
            text="0:00 / 0:00",
            width=17,
            anchor="e",
            bg=SURFACE,
            fg=MUTED,
            font=MONO_FONT,
        )
        self.time_label.pack(side="right")

        self.seekbar = DarkWaveformSeekBar(
            chap_card,
            on_seek=self._seek_and_play,
            on_zoom_change=self._on_zoom_change,
            on_band_preview=self._on_waveform_band_preview,
            on_band_commit=self._on_waveform_band_commit,
        )
        self.seekbar.pack(fill="x", padx=10, pady=(0, 4))

        self.play_status = tk.Label(
            chap_card,
            text="①解析を実行すると、波形プレビューと開始・終了時刻の微調整ができます",
            anchor="w",
            bg=SURFACE,
            fg=MUTED,
            font=UI_FONT,
        )
        self.play_status.pack(fill="x", padx=10, pady=(0, 4))

        # Editable scrollable chapter table (▶ | チャプター名 | 開始 | 終了 | カット後 | 長さ)
        table_box = tk.Frame(chap_card, bg=INPUT_BG, highlightbackground=BORDER, highlightthickness=1)
        table_box.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        tbl_hdr = tk.Frame(table_box, bg=SURFACE_ALT)
        tbl_hdr.pack(fill="x")
        tk.Label(tbl_hdr, text="", width=4, bg=SURFACE_ALT, fg=MUTED, font=UI_FONT_BOLD).pack(
            side="left", padx=(4, 2), pady=4
        )
        tk.Label(
            tbl_hdr,
            text="チャプター名（クリックで編集）",
            anchor="w",
            bg=SURFACE_ALT,
            fg=FG,
            font=UI_FONT_BOLD,
        ).pack(side="left", fill="x", expand=True, padx=4, pady=4)
        tk.Label(
            tbl_hdr, text="開始(カット前)", width=11, anchor="w", bg=SURFACE_ALT, fg="#93c5fd", font=UI_FONT_BOLD
        ).pack(side="left", padx=3, pady=4)
        tk.Label(
            tbl_hdr, text="終了(カット前)", width=11, anchor="w", bg=SURFACE_ALT, fg="#93c5fd", font=UI_FONT_BOLD
        ).pack(side="left", padx=3, pady=4)
        tk.Label(
            tbl_hdr, text="カット後", width=14, anchor="w", bg=SURFACE_ALT, fg=FG, font=UI_FONT_BOLD
        ).pack(side="left", padx=4, pady=4)
        tk.Label(
            tbl_hdr, text="長さ", width=7, anchor="e", bg=SURFACE_ALT, fg=FG, font=UI_FONT_BOLD
        ).pack(side="left", padx=4, pady=4)
        tk.Label(
            tbl_hdr, text="", width=3, bg=SURFACE_ALT, fg=MUTED, font=UI_FONT_BOLD
        ).pack(side="left", padx=(4, 16), pady=4)

        body_wrap = tk.Frame(table_box, bg=INPUT_BG)
        body_wrap.pack(fill="both", expand=True)
        self.chap_canvas = tk.Canvas(
            body_wrap,
            height=120,
            bg=INPUT_BG,
            highlightthickness=0,
            bd=0,
        )
        self.chapter_list_frame = tk.Frame(self.chap_canvas, bg=INPUT_BG)
        self._chap_window_id = self.chap_canvas.create_window(
            (0, 0), window=self.chapter_list_frame, anchor="nw"
        )
        chap_scroll = DarkScrollbar(
            body_wrap,
            orient="vertical",
            command=self.chap_canvas.yview,
            thickness=10,
        )
        self.chap_canvas.configure(yscrollcommand=chap_scroll.set)
        self.chap_canvas.pack(side="left", fill="both", expand=True)
        chap_scroll.pack(side="right", fill="y")

        self.chapter_list_frame.bind(
            "<Configure>",
            lambda _e: self.chap_canvas.configure(scrollregion=self.chap_canvas.bbox("all")),
        )
        self.chap_canvas.bind(
            "<Configure>",
            lambda e: self.chap_canvas.itemconfigure(self._chap_window_id, width=e.width),
        )
        table_box.bind("<Enter>", lambda _e: self._bind_chapter_wheel(True))
        table_box.bind("<Leave>", lambda _e: self._bind_chapter_wheel(False))

        # Collapsible Log drawer contents & draggable splitter sash
        self.log_sash = tk.Canvas(
            self.log_section,
            height=10,
            bg=BG,
            highlightthickness=0,
            bd=0,
            cursor="sb_v_double_arrow",
        )
        self.log_sash.bind("<Configure>", lambda _e: self._draw_log_sash())
        self.log_sash.bind("<Enter>", self._on_sash_enter)
        self.log_sash.bind("<Leave>", self._on_sash_leave)
        self.log_sash.bind("<ButtonPress-1>", self._on_sash_press)
        self.log_sash.bind("<B1-Motion>", self._on_sash_drag)
        self.log_sash.bind("<ButtonRelease-1>", self._on_sash_release)

        self.log_bar = tk.Frame(self.log_section, bg=BG)
        self.log_bar.pack(fill="x")
        self.btn_log_toggle = tk.Button(
            self.log_bar,
            text="▶ ログを開く",
            command=self.toggle_log,
            bg=SURFACE_ALT,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=10,
            pady=3,
            font=UI_FONT_BOLD,
            cursor="hand2",
            anchor="w",
        )
        self.btn_log_toggle.pack(side="left")

        self.log_frame = tk.Frame(
            self.log_section,
            height=self._log_height,
            bg=INPUT_BG,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        self.log_frame.pack_propagate(False)
        self.logbox = tk.Text(
            self.log_frame,
            height=1,
            bg=INPUT_BG,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            highlightthickness=0,
            font=MONO_FONT,
            padx=8,
            pady=6,
        )
        log_scroll = DarkScrollbar(
            self.log_frame,
            orient="vertical",
            command=self.logbox.yview,
            thickness=10,
        )
        self.logbox.configure(yscrollcommand=log_scroll.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

    def _apply_window_icon(self) -> None:
        if sys.platform == "win32":
            try:
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("riharokukun.app")
            except Exception:
                pass
        applied_ico = False
        ico = asset_path("riharokukun.ico")
        if ico is not None:
            try:
                self.iconbitmap(default=str(ico))
                applied_ico = True
            except tk.TclError:
                applied_ico = False
        if not applied_ico:
            png = asset_path("riharokukun.png")
            if png is not None:
                try:
                    from PIL import Image, ImageTk

                    with Image.open(png) as img:
                        photo = ImageTk.PhotoImage(img)
                    self.iconphoto(True, photo)
                    self._icon_photo = photo
                except Exception:
                    try:
                        photo_tk = tk.PhotoImage(file=str(png))
                        self.iconphoto(True, photo_tk)
                        self._icon_photo = photo_tk
                    except tk.TclError:
                        pass

    def _setup_styles(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Dark.Horizontal.TProgressbar",
            troughcolor=INPUT_BG,
            background=ACCENT,
            bordercolor=BORDER,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=12,
        )
        style.configure(
            "Dark.Treeview",
            background=INPUT_BG,
            fieldbackground=INPUT_BG,
            foreground=FG,
            bordercolor=BORDER,
            rowheight=26,
            font=MONO_FONT,
        )
        style.map(
            "Dark.Treeview",
            background=[("selected", "#2563eb")],
            foreground=[("selected", "#ffffff")],
        )
        style.configure(
            "Dark.Treeview.Heading",
            background=SURFACE_ALT,
            foreground=FG,
            relief="flat",
            bordercolor=BORDER,
            font=UI_FONT_BOLD,
        )
        style.map(
            "Dark.Treeview.Heading",
            background=[("active", BORDER)],
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            background=SURFACE_ALT,
            troughcolor=INPUT_BG,
            bordercolor=BORDER,
            arrowcolor=MUTED,
        )
        style.configure(
            "Dark.Horizontal.TScrollbar",
            background=SURFACE_ALT,
            troughcolor=INPUT_BG,
            bordercolor=BORDER,
            arrowcolor=MUTED,
        )

    def _card(self, parent: tk.Misc) -> tk.Frame:
        f = tk.Frame(
            parent,
            bg=SURFACE,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        f.pack(fill="x", pady=(0, 8))
        return f

    def _entry(self, parent: tk.Misc, var: tk.StringVar) -> tk.Entry:
        return tk.Entry(
            parent,
            textvariable=var,
            bg=INPUT_BG,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            highlightbackground=BORDER,
            highlightthickness=1,
            font=UI_FONT,
        )

    def _textbox(self, parent: tk.Misc, height: int) -> tk.Text:
        return tk.Text(
            parent,
            height=height,
            bg=INPUT_BG,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            highlightbackground=BORDER,
            highlightthickness=1,
            font=MONO_FONT,
            padx=8,
            pady=6,
        )

    def _check(self, parent: tk.Misc, text: str, var: tk.BooleanVar) -> tk.Checkbutton:
        return tk.Checkbutton(
            parent,
            text=text,
            variable=var,
            bg=SURFACE,
            fg=FG,
            activebackground=SURFACE,
            activeforeground=FG,
            selectcolor=INPUT_BG,
            highlightthickness=0,
            font=UI_FONT,
        )

    def _path_row(
        self, parent: tk.Misc, label: str, var: tk.StringVar, cmd: Callable[[], None]
    ) -> None:
        tk.Label(parent, text=label, anchor="w", bg=SURFACE, fg=MUTED, font=UI_FONT).pack(
            fill="x", padx=10, pady=(2, 0)
        )
        row = tk.Frame(parent, bg=SURFACE)
        row.pack(fill="x", padx=10, pady=(2, 8))
        self._entry(row, var).pack(side="left", fill="x", expand=True)
        tk.Button(
            row,
            text="参照",
            command=cmd,
            bg=SURFACE_ALT,
            fg=FG,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=10,
            font=UI_FONT,
            cursor="hand2",
        ).pack(side="left", padx=(6, 0))

    def _on_drop(self, event: tk.Event) -> None:
        files = self.tk.splitlist(event.data)
        if files:
            self.set_input(files[0])

    def browse_input(self) -> None:
        p = filedialog.askopenfilename(filetypes=[("音声", "*.wav *.WAV *.mp3")])
        if p:
            self.set_input(p)

    def browse_out(self) -> None:
        p = filedialog.askdirectory()
        if p:
            self.out_dir.set(p)

    def set_input(self, p: str) -> None:
        self.input_path.set(p)
        src = pathlib.Path(p)
        self._last_src_path = src
        if src.stem:
            self.title_text.set(src.stem)
        self.log(f"入力: {p}")

    def log(self, s: str) -> None:
        try:
            self.after(
                0,
                lambda: (self.logbox.insert("end", s + "\n"), self.logbox.see("end")),
            )
        except (tk.TclError, RuntimeError):
            pass

    def set_progress(self, pct: int, msg: str = "") -> None:
        def _upd() -> None:
            val = max(0, min(100, int(pct)))
            self.progress_var.set(val)
            self.progress_pct.config(text=f"{val}%")
            if msg:
                self.status.config(text=msg)

        self.after(0, _upd)

    def out_path(self) -> tuple[pathlib.Path, pathlib.Path]:
        src = pathlib.Path(self.input_path.get())
        d = pathlib.Path(self.out_dir.get()) if self.out_dir.get() else src.parent
        return src, d

    def busy(self, on: bool, msg: str = "") -> None:
        self._is_busy = on
        state = "disabled" if on else "normal"
        self.btn_analyze.config(state=state)
        self.btn_reanalyze.config(state=state)
        self.btn_cut.config(state=state)
        self.btn_mov.config(state=state)
        self.btn_add_chap.config(state=state)
        for btn in self._chapter_del_btns:
            try:
                btn.config(state=state)
            except tk.TclError:
                pass
        self.status.config(text=msg or ("処理中…" if on else "待機中"))

    def _register_proc(self, proc: subprocess.Popen[str] | None) -> None:
        with self._proc_lock:
            self._active_proc = proc

    def _draw_log_sash(self) -> None:
        c = self.log_sash
        c.delete("all")
        w = c.winfo_width()
        h = c.winfo_height()
        if w <= 4 or h <= 2:
            return
        cy = h / 2
        cx = w / 2
        if self._sash_dragging:
            line_col = ACCENT
            grip_col = ACCENT
        elif self._sash_hover:
            line_col = BORDER
            grip_col = "#93c5fd"
        else:
            line_col = SURFACE_ALT
            grip_col = "#475569"
        c.create_line(0, cy, w, cy, fill=line_col, width=1)
        c.create_rectangle(cx - 24, cy - 1.5, cx + 24, cy + 1.5, fill=grip_col, outline="")

    def _max_log_height(self) -> int:
        chap_h = self.chap_card.winfo_height()
        canvas_h = self.chap_canvas.winfo_height()
        log_h = self.log_frame.winfo_height() if self._log_visible else 0
        if chap_h <= 1:
            return self._log_height
        chap_overhead = max(0, chap_h - canvas_h)
        avail = chap_h + log_h
        return max(LOG_MIN_HEIGHT, avail - (chap_overhead + CHAP_CANVAS_MIN_HEIGHT))

    def _clamp_log_height(self) -> None:
        if not self._log_visible or self._sash_dragging:
            return
        if self.chap_card.winfo_height() <= 1 or self.log_frame.winfo_height() <= 1:
            return
        max_h = self._max_log_height()
        target_h = max(LOG_MIN_HEIGHT, min(self._log_height, max_h))
        if int(self.log_frame.cget("height")) != target_h:
            self.log_frame.configure(height=target_h)

    def _on_container_configure(self, _event: tk.Event) -> None:
        self._clamp_log_height()

    def _on_sash_enter(self, _event: tk.Event) -> None:
        self._sash_hover = True
        self._draw_log_sash()

    def _on_sash_leave(self, _event: tk.Event) -> None:
        self._sash_hover = False
        self._draw_log_sash()

    def _on_sash_press(self, event: tk.Event) -> None:
        self._sash_dragging = True
        self._sash_drag_start_y = event.y_root
        self._sash_drag_start_h = max(LOG_MIN_HEIGHT, self.log_frame.winfo_height())
        self._draw_log_sash()

    def _on_sash_drag(self, event: tk.Event) -> None:
        if not self._sash_dragging or not self._log_visible:
            return
        dy = self._sash_drag_start_y - event.y_root
        max_h = self._max_log_height()
        new_h = max(LOG_MIN_HEIGHT, min(max_h, int(self._sash_drag_start_h + dy)))
        self._log_height = new_h
        if int(self.log_frame.cget("height")) != new_h:
            self.log_frame.configure(height=new_h)

    def _on_sash_release(self, _event: tk.Event) -> None:
        self._sash_dragging = False
        self._draw_log_sash()

    def set_log_visible(self, visible: bool) -> None:
        if visible == self._log_visible:
            return
        self._log_visible = visible
        if visible:
            self.chap_card.pack_configure(pady=(0, 0))
            self.log_sash.pack(side="top", fill="x", before=self.log_bar, pady=(2, 2))
            self.log_frame.configure(height=self._log_height)
            self.log_frame.pack(side="top", fill="x", pady=(4, 0))
            self.btn_log_toggle.config(text="▼ ログを閉じる")
            self.logbox.see("end")
            self.after_idle(self._clamp_log_height)
            self.after_idle(self._draw_log_sash)
        else:
            self._sash_dragging = False
            self.log_sash.pack_forget()
            self.log_frame.pack_forget()
            self.chap_card.pack_configure(pady=(0, 6))
            self.btn_log_toggle.config(text="▶ ログを開く")

    def toggle_log(self) -> None:
        self.set_log_visible(not self._log_visible)

    def _bind_chapter_wheel(self, on: bool) -> None:
        if on:
            self.chap_canvas.bind_all("<MouseWheel>", self._on_chapter_wheel)
        else:
            self.chap_canvas.unbind_all("<MouseWheel>")

    def _on_chapter_wheel(self, event: tk.Event) -> None:
        if event.delta:
            self.chap_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _active_duration(self) -> float:
        return self._norm_duration

    def _update_time_label(self, pos: float, dur: float) -> None:
        self.time_label.config(text=f"{fmt(int(pos))} / {fmt(int(dur))}")

    def _on_zoom_change(self, zoom: float) -> None:
        self.zoom_label.config(text=f"{int(zoom) if zoom >= 1 else zoom:g}x")

    def _refresh_seekbar_config(
        self,
        wf_peaks: bytes | None = None,
        wf_rms: bytes | None = None,
    ) -> None:
        dur = self._norm_duration
        bands = [(float(r["orig_start"]), float(r["orig_end"])) for r in self.chapter_rows]
        self.seekbar.set_state(
            duration=dur,
            bands=bands,
            wf_peaks=wf_peaks,
            wf_rms=wf_rms,
            wf_hz=10.0,
        )
        self._current_pos = max(0.0, min(dur, self._current_pos)) if dur > 0 else 0.0
        self.seekbar.set_position(self._current_pos)
        self._update_time_label(self._current_pos, dur)

    def _highlight_active_row(self, active_idx: int | None) -> None:
        for idx, btn in enumerate(self._chapter_play_btns):
            if idx == active_idx:
                btn.config(bg=ACCENT, fg="#ffffff")
            else:
                btn.config(bg=SURFACE_ALT, fg=FG)

    def _current_titles(self) -> list[str]:
        return [
            str(r["title"]).strip() or f"part{int(r['idx']):02d}"
            for r in self.chapter_rows
        ]

    def _sync_chapters_text(self, save_file: bool = True) -> None:
        lines = []
        for r in self.chapter_rows:
            title = str(r["title"]).strip() or f"part{int(r['idx']):02d}"
            lines.append(f"{fmt(float(r['cut_start']))} {title}")
        text = "\n".join(lines) + ("\n" if lines else "")
        self._last_chapters_text = text
        if save_file and self._last_chap_path is not None:
            try:
                self._last_chap_path.write_text(text, encoding="utf-8")
            except OSError:
                pass

    def _recalculate_row_timings(self) -> None:
        pos = 0.0
        for r in self.chapter_rows:
            orig_a = float(r["orig_start"])
            orig_b = float(r["orig_end"])
            dur = max(0.0, orig_b - orig_a)
            cut_a = pos
            cut_b = pos + dur
            pos = cut_b
            r["cut_start"] = cut_a
            r["cut_end"] = cut_b
            r["dur"] = dur
            cut_lbl = r.get("cut_label")
            dur_lbl = r.get("dur_label")
            if isinstance(cut_lbl, tk.Label):
                cut_lbl.config(text=f"{fmt(cut_a)} - {fmt(cut_b)}")
            if isinstance(dur_lbl, tk.Label):
                dur_s = int(round(dur))
                dur_lbl.config(text=f"{dur_s // 60}m{dur_s % 60:02d}s")

    def _save_segments_json(self) -> None:
        if self._last_seg_path is None:
            return
        payload = [
            [round(float(r["orig_start"]), 3), round(float(r["orig_end"]), 3)]
            for r in self.chapter_rows
        ]
        try:
            self._last_seg_path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def _commit_row_times(self, idx: int) -> bool:
        if idx < 0 or idx >= len(self.chapter_rows):
            return False
        r = self.chapter_rows[idx]
        s_var = r["start_var"]
        e_var = r["end_var"]
        assert isinstance(s_var, tk.StringVar) and isinstance(e_var, tk.StringVar)
        parsed_a = parse_time_str(s_var.get())
        parsed_b = parse_time_str(e_var.get())
        if parsed_a is None or parsed_b is None:
            s_var.set(format_time_edit(float(r["orig_start"])))
            e_var.set(format_time_edit(float(r["orig_end"])))
            self.play_status.config(
                text="時刻形式エラー（例: 13:28 / 13:28.5 / 1:02:10）— 元に戻しました",
                fg="#fbbf24",
            )
            return False
        if self._norm_duration > 0:
            parsed_a = max(0.0, min(self._norm_duration, parsed_a))
            parsed_b = max(0.0, min(self._norm_duration, parsed_b))
        if parsed_b <= parsed_a:
            s_var.set(format_time_edit(float(r["orig_start"])))
            e_var.set(format_time_edit(float(r["orig_end"])))
            self.play_status.config(
                text="終了時刻は開始時刻より後にしてください — 元に戻しました",
                fg="#fbbf24",
            )
            return False
        changed = (
            abs(parsed_a - float(r["orig_start"])) > 1e-4
            or abs(parsed_b - float(r["orig_end"])) > 1e-4
        )
        r["orig_start"] = parsed_a
        r["orig_end"] = parsed_b
        s_var.set(format_time_edit(parsed_a))
        e_var.set(format_time_edit(parsed_b))
        if changed:
            self._recalculate_row_timings()
            self._save_segments_json()
            self._sync_chapters_text(save_file=(self._last_chap_path is not None))
            self._refresh_seekbar_config()
            self.play_status.config(
                text=f"{r['title']} の区間を {format_time_edit(parsed_a)} - {format_time_edit(parsed_b)} に更新しました",
                fg="#93c5fd",
            )
        return True

    def _commit_all_time_entries(self) -> None:
        for idx in range(len(self.chapter_rows)):
            self._commit_row_times(idx)

    def _on_waveform_band_preview(self, idx: int, start_s: float, end_s: float) -> None:
        if idx < 0 or idx >= len(self.chapter_rows):
            return
        r = self.chapter_rows[idx]
        s_var = r["start_var"]
        e_var = r["end_var"]
        assert isinstance(s_var, tk.StringVar) and isinstance(e_var, tk.StringVar)
        s_var.set(format_time_edit(start_s))
        e_var.set(format_time_edit(end_s))
        self.play_status.config(
            text=f"{r['title']} 境界調整中: {format_time_edit(start_s)} - {format_time_edit(end_s)}",
            fg="#fbbf24",
        )

    def _on_waveform_band_commit(self, idx: int, start_s: float, end_s: float) -> None:
        if idx < 0 or idx >= len(self.chapter_rows):
            return
        r = self.chapter_rows[idx]
        r["orig_start"] = float(start_s)
        r["orig_end"] = float(end_s)
        s_var = r["start_var"]
        e_var = r["end_var"]
        assert isinstance(s_var, tk.StringVar) and isinstance(e_var, tk.StringVar)
        s_var.set(format_time_edit(start_s))
        e_var.set(format_time_edit(end_s))
        self._recalculate_row_timings()
        self._save_segments_json()
        self._sync_chapters_text(save_file=(self._last_chap_path is not None))
        self._refresh_seekbar_config()
        self.play_status.config(
            text=f"{r['title']} の区間を {format_time_edit(start_s)} - {format_time_edit(end_s)} に更新しました",
            fg="#93c5fd",
        )

    def _rebuild_chapter_table(self, rows_data: list[tuple[float, float, str]]) -> None:
        self.chapter_rows.clear()
        self._chapter_entry_vars.clear()
        self._chapter_entries.clear()
        self._chapter_play_btns.clear()
        self._chapter_del_btns.clear()
        for w in self.chapter_list_frame.winfo_children():
            w.destroy()

        self._syncing_rows = True
        pos = 0.0
        try:
            for idx, (orig_a, orig_b, raw_title) in enumerate(rows_data):
                fa = float(orig_a)
                fb = float(orig_b)
                dur = max(0.0, fb - fa)
                cut_a = pos
                cut_b = pos + dur
                pos = cut_b
                title = raw_title.strip() or f"part{idx:02d}"

                row_bg = "#13151a" if idx % 2 == 0 else "#181b22"
                rf = tk.Frame(self.chapter_list_frame, bg=row_bg)
                rf.pack(fill="x")

                play_btn = tk.Button(
                    rf,
                    text="▶",
                    width=3,
                    command=lambda i=idx: self._play_row(i),
                    bg=SURFACE_ALT,
                    fg=FG,
                    activebackground=ACCENT,
                    activeforeground="#ffffff",
                    relief="flat",
                    pady=2,
                    font=UI_FONT_BOLD,
                    cursor="hand2",
                )
                play_btn.pack(side="left", padx=(6, 4), pady=2)
                self._chapter_play_btns.append(play_btn)

                tvar = tk.StringVar(value=title)
                self._chapter_entry_vars.append(tvar)
                entry = tk.Entry(
                    rf,
                    textvariable=tvar,
                    bg=row_bg,
                    fg=FG,
                    insertbackground=FG,
                    relief="flat",
                    highlightbackground=row_bg,
                    highlightcolor=ACCENT,
                    highlightthickness=1,
                    font=UI_FONT,
                )
                entry.pack(side="left", fill="x", expand=True, padx=4, pady=2)
                self._chapter_entries.append(entry)

                start_var = tk.StringVar(value=format_time_edit(fa))
                end_var = tk.StringVar(value=format_time_edit(fb))
                start_ent = tk.Entry(
                    rf,
                    textvariable=start_var,
                    width=11,
                    bg="#0f1116",
                    fg="#e2e8f0",
                    insertbackground=FG,
                    relief="flat",
                    highlightbackground="#2b303c",
                    highlightcolor=ACCENT,
                    highlightthickness=1,
                    font=MONO_FONT,
                )
                start_ent.pack(side="left", padx=3, pady=2)
                end_ent = tk.Entry(
                    rf,
                    textvariable=end_var,
                    width=11,
                    bg="#0f1116",
                    fg="#e2e8f0",
                    insertbackground=FG,
                    relief="flat",
                    highlightbackground="#2b303c",
                    highlightcolor=ACCENT,
                    highlightthickness=1,
                    font=MONO_FONT,
                )
                end_ent.pack(side="left", padx=3, pady=2)

                cut_lbl = tk.Label(
                    rf,
                    text=f"{fmt(cut_a)} - {fmt(cut_b)}",
                    width=14,
                    anchor="w",
                    bg=row_bg,
                    fg=MUTED,
                    font=MONO_FONT,
                    cursor="hand2",
                )
                cut_lbl.pack(side="left", padx=4, pady=2)
                cut_lbl.bind("<Button-1>", lambda _e, i=idx: self._play_row(i))

                dur_s = int(round(dur))
                dur_lbl = tk.Label(
                    rf,
                    text=f"{dur_s // 60}m{dur_s % 60:02d}s",
                    width=7,
                    anchor="e",
                    bg=row_bg,
                    fg=MUTED,
                    font=MONO_FONT,
                    cursor="hand2",
                )
                dur_lbl.pack(side="left", padx=4, pady=2)
                dur_lbl.bind("<Button-1>", lambda _e, i=idx: self._play_row(i))

                del_btn = tk.Button(
                    rf,
                    text="✕",
                    width=3,
                    command=lambda i=idx: self.delete_chapter(i),
                    bg=SURFACE_ALT,
                    fg="#f87171",
                    activebackground="#7f1d1d",
                    activeforeground="#ffffff",
                    disabledforeground="#64748b",
                    relief="flat",
                    pady=2,
                    font=UI_FONT_BOLD,
                    cursor="hand2",
                )
                del_btn.pack(side="left", padx=(4, 6), pady=2)
                if self._is_busy:
                    del_btn.config(state="disabled")
                self._chapter_del_btns.append(del_btn)

                row: dict[str, object] = {
                    "idx": idx,
                    "title": title,
                    "cut_start": cut_a,
                    "cut_end": cut_b,
                    "orig_start": fa,
                    "orig_end": fb,
                    "dur": dur,
                    "start_var": start_var,
                    "end_var": end_var,
                    "cut_label": cut_lbl,
                    "dur_label": dur_lbl,
                    "row_frame": rf,
                    "start_entry": start_ent,
                }
                self.chapter_rows.append(row)

                def _on_edit(_a: str, _b: str, _c: str, i: int = idx, v: tk.StringVar = tvar) -> None:
                    if self._syncing_rows:
                        return
                    self.chapter_rows[i]["title"] = v.get()
                    self._sync_chapters_text(save_file=(self._last_chap_path is not None))

                def _on_focus_out(_e: tk.Event, i: int = idx, v: tk.StringVar = tvar) -> None:
                    if not v.get().strip():
                        v.set(f"part{i:02d}")

                def _on_return(_e: tk.Event, i: int = idx) -> str:
                    nxt = i + 1
                    if nxt < len(self._chapter_entries):
                        self._chapter_entries[nxt].focus_set()
                        self._chapter_entries[nxt].icursor("end")
                    else:
                        self.focus_set()
                    return "break"

                def _on_time_commit(_e: tk.Event, i: int = idx) -> None:
                    self._commit_row_times(i)

                def _on_time_return(_e: tk.Event, i: int = idx) -> str:
                    self._commit_row_times(i)
                    return "break"

                tvar.trace_add("write", _on_edit)
                entry.bind("<FocusOut>", _on_focus_out)
                entry.bind("<Return>", _on_return)
                start_ent.bind("<FocusOut>", _on_time_commit)
                start_ent.bind("<Return>", _on_time_return)
                end_ent.bind("<FocusOut>", _on_time_commit)
                end_ent.bind("<Return>", _on_time_return)
        finally:
            self._syncing_rows = False

    def add_chapter(self) -> None:
        if self._is_busy:
            return
        if self._norm_path is None or not self._norm_path.is_file():
            self.play_status.config(text="先に①解析を実行してください", fg="#fbbf24")
            return
        self._commit_all_time_entries()

        dur = self._norm_duration
        if dur <= 0:
            dur = probe_duration(self._norm_path)
            self._norm_duration = dur
        if dur <= 0:
            dur = max((float(r["orig_end"]) for r in self.chapter_rows), default=30.0) + 30.0

        in_existing = any(
            float(r["orig_start"]) <= self._current_pos <= float(r["orig_end"])
            for r in self.chapter_rows
        )
        if self._current_pos > 0.5 and not in_existing:
            new_start = float(int(round(min(max(0.0, dur - 1.0), self._current_pos))))
            next_starts = [
                float(r["orig_start"])
                for r in self.chapter_rows
                if float(r["orig_start"]) > new_start + 1.0
            ]
            span = min(30.0, min(next_starts) - new_start) if next_starts else 30.0
            new_end = float(int(round(min(dur, new_start + max(1.0, span)))))
        elif self.chapter_rows:
            last_end = max(float(r["orig_end"]) for r in self.chapter_rows)
            if last_end + 2.0 < dur:
                new_start = float(int(round(min(dur - 1.0, last_end + 1.0))))
                new_end = float(int(round(min(dur, new_start + 30.0))))
            else:
                new_start = float(int(round(min(max(0.0, dur - 10.0), self._current_pos))))
                new_end = float(int(round(min(dur, new_start + 10.0))))
        else:
            new_start = float(int(round(min(max(0.0, dur - 1.0), self._current_pos))))
            new_end = float(int(round(min(dur, new_start + 30.0))))

        if new_end <= new_start:
            new_start = max(0.0, dur - 1.0)
            new_end = dur

        existing_names = {str(r["title"]).strip() for r in self.chapter_rows}
        n = len(self.chapter_rows)
        while f"part{n:02d}" in existing_names:
            n += 1
        new_title = f"part{n:02d}"

        items = [
            (
                float(r["orig_start"]),
                float(r["orig_end"]),
                str(r["title"]).strip() or f"part{int(r['idx']):02d}",
            )
            for r in self.chapter_rows
        ]
        insert_idx = len(items)
        for i, (sa, _sb, _t) in enumerate(items):
            if sa > new_start:
                insert_idx = i
                break
        items.insert(insert_idx, (new_start, new_end, new_title))

        if self._playing_row_idx is not None and self._playing_row_idx >= insert_idx:
            self._playing_row_idx += 1

        self._rebuild_chapter_table(items)
        self._highlight_active_row(self._playing_row_idx)
        self._save_segments_json()
        self._sync_chapters_text(save_file=(self._last_chap_path is not None))
        self._refresh_seekbar_config()
        self.seekbar.ensure_visible(new_start)

        self.update_idletasks()
        if len(items) > 1:
            frac = insert_idx / max(1, len(items))
            self.chap_canvas.yview_moveto(min(1.0, frac))
        if insert_idx < len(self._chapter_entries):
            ent = self._chapter_entries[insert_idx]
            ent.focus_set()
            ent.select_range(0, "end")

        self.play_status.config(
            text=f"{new_title} ({format_time_edit(new_start)} - {format_time_edit(new_end)}) を追加しました",
            fg="#93c5fd",
        )

    def delete_chapter(self, idx: int) -> None:
        if self._is_busy or idx < 0 or idx >= len(self.chapter_rows):
            return
        for i in range(len(self.chapter_rows)):
            if i != idx:
                self._commit_row_times(i)

        deleted_title = str(self.chapter_rows[idx]["title"]).strip() or f"part{idx:02d}"
        items = [
            (
                float(r["orig_start"]),
                float(r["orig_end"]),
                str(r["title"]).strip() or f"part{int(r['idx']):02d}",
            )
            for i, r in enumerate(self.chapter_rows)
            if i != idx
        ]

        if self._playing_row_idx is not None:
            if self._playing_row_idx == idx:
                self._playing_row_idx = None
            elif self._playing_row_idx > idx:
                self._playing_row_idx -= 1

        self._rebuild_chapter_table(items)
        self._highlight_active_row(self._playing_row_idx)
        self._save_segments_json()
        self._sync_chapters_text(save_file=(self._last_chap_path is not None))
        self._refresh_seekbar_config()

        self.play_status.config(
            text=f"{deleted_title} を削除しました（残り {len(self.chapter_rows)} パート）",
            fg="#93c5fd",
        )

    def _load_chapters(
        self,
        segs: list[list[float]],
        src_path: pathlib.Path,
        norm_path: pathlib.Path,
        seg_path: pathlib.Path | None = None,
        chap_path: pathlib.Path | None = None,
        existing_titles: list[str] | None = None,
    ) -> None:
        self._playing_row_idx = None
        self._last_src_path = src_path
        self._norm_path = norm_path
        self._last_seg_path = seg_path
        self._last_chap_path = chap_path

        rows_data: list[tuple[float, float, str]] = []
        for idx, (orig_a, orig_b) in enumerate(segs):
            default_title = f"part{idx:02d}"
            title = (
                existing_titles[idx]
                if existing_titles and idx < len(existing_titles) and existing_titles[idx].strip()
                else default_title
            )
            rows_data.append((float(orig_a), float(orig_b), title))

        self._rebuild_chapter_table(rows_data)

        self._norm_duration = probe_duration(norm_path) if norm_path.is_file() else 0.0
        self._current_pos = 0.0
        wf_peaks = b""
        wf_rms = b""
        wf_file = norm_path.with_name(f".{src_path.stem}_waveform.bin")
        if wf_file.is_file():
            try:
                raw = wf_file.read_bytes()
                wf_peaks = raw[0::2]
                wf_rms = raw[1::2]
            except OSError:
                wf_peaks = b""
                wf_rms = b""
        self._sync_chapters_text(save_file=False)
        self._refresh_seekbar_config(wf_peaks=wf_peaks, wf_rms=wf_rms)

        if self.chapter_rows:
            self.play_status.config(
                text=f"{len(self.chapter_rows)} パート検出 — 波形クリックで再生 / 名称・開始・終了時刻を直接編集できます",
                fg=MUTED,
            )
        else:
            self.play_status.config(text="演奏区間が検知されませんでした（しきい値を下げて「再解析のみ」）", fg="#fbbf24")

    def _tick_seekbar(self) -> None:
        self._seek_tick_job = None
        if not self.player.is_playing:
            return
        dur = self._norm_duration
        pos = min(dur, self.player.position_sec) if dur > 0 else self.player.position_sec
        self._current_pos = pos
        self.seekbar.set_position(pos)
        self._update_time_label(pos, dur)
        try:
            self._seek_tick_job = self.after(100, self._tick_seekbar)
        except (tk.TclError, RuntimeError):
            self._seek_tick_job = None

    def _set_play_toggle_state(self, playing: bool) -> None:
        if playing:
            self.btn_play_toggle.config(
                text="■ 停止",
                bg=ACCENT,
                fg="#ffffff",
                activebackground=ACCENT_HOVER,
                activeforeground="#ffffff",
            )
        else:
            self.btn_play_toggle.config(
                text="▶ 再生",
                bg=SURFACE_ALT,
                fg=FG,
                activebackground=BORDER,
                activeforeground=FG,
            )

    def toggle_playback(self) -> None:
        if self.player.is_playing:
            self.stop_playback()
        else:
            self._play_from(self._current_pos, row_idx=None)

    def _play_from(
        self, pos_sec: float, *, row_idx: int | None = None, label_prefix: str | None = None
    ) -> None:
        target = self._norm_path
        if target is None or not target.is_file():
            self.play_status.config(
                text="先に①解析を実行してください",
                fg="#f87171",
            )
            return

        if self._norm_duration <= 0:
            self._norm_duration = probe_duration(target)
            self._refresh_seekbar_config()
        dur = self._norm_duration

        clamped = max(0.0, min(pos_sec, max(0.0, dur - 0.1))) if dur > 0 else max(0.0, pos_sec)
        self._playing_row_idx = row_idx
        self._current_pos = clamped
        self.seekbar.set_position(clamped)
        self._update_time_label(clamped, dur)
        self._highlight_active_row(row_idx)
        self._set_play_toggle_state(True)

        status_text = (
            f"▶ {label_prefix} ({fmt(int(clamped))}〜) 連続再生中"
            if label_prefix
            else f"▶ {fmt(int(clamped))}〜 連続再生中"
        )
        self.play_status.config(text=status_text, fg="#93c5fd")

        def _on_finish() -> None:
            def _done() -> None:
                self._highlight_active_row(None)
                self._set_play_toggle_state(False)
                self.play_status.config(text="再生完了", fg=MUTED)
                self.seekbar.set_position(dur)
                self._update_time_label(dur, dur)

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        def _on_error(msg: str) -> None:
            self.log(f"再生エラー: {msg}")
            try:
                self.after(
                    0,
                    lambda: (
                        self._highlight_active_row(None),
                        self._set_play_toggle_state(False),
                        self.play_status.config(text=f"再生エラー: {msg}", fg="#f87171"),
                    ),
                )
            except (tk.TclError, RuntimeError):
                pass

        if self._seek_tick_job is not None:
            try:
                self.after_cancel(self._seek_tick_job)
            except Exception:
                pass
            self._seek_tick_job = None

        self.player.play(
            target,
            clamped,
            end_sec=None,
            env=worker_env(),
            on_finish=_on_finish,
            on_error=_on_error,
        )
        self._tick_seekbar()

    def _play_row(self, idx: int) -> None:
        if idx < 0 or idx >= len(self.chapter_rows):
            return
        self._commit_row_times(idx)
        row = self.chapter_rows[idx]
        start = float(row["orig_start"])
        title = str(row["title"]).strip() or f"part{int(row['idx']):02d}"
        self.seekbar.ensure_visible(start)
        self._play_from(start, row_idx=idx, label_prefix=title)

    def _seek_and_play(self, pos: float) -> None:
        self._play_from(pos, row_idx=None)

    def seek_relative(self, delta_sec: float) -> None:
        dur = self._norm_duration
        if dur <= 0:
            return
        base = self.player.position_sec if self.player.is_playing else self._current_pos
        new_pos = max(0.0, min(dur, base + delta_sec))
        self._play_from(new_pos, row_idx=None)

    def stop_playback(self) -> None:
        was_playing = self.player.is_playing
        if self._seek_tick_job is not None:
            try:
                self.after_cancel(self._seek_tick_job)
            except Exception:
                pass
            self._seek_tick_job = None
        pos = self.player.position_sec if was_playing else self._current_pos
        self.player.stop()
        self._current_pos = pos
        self._highlight_active_row(None)
        self._set_play_toggle_state(False)
        dur = self._norm_duration
        self.seekbar.set_position(pos)
        self._update_time_label(pos, dur)
        if was_playing:
            self.play_status.config(text="再生を停止しました", fg=MUTED)

    def copy_chapters(self) -> None:
        self._commit_all_time_entries()
        self._sync_chapters_text(save_file=False)
        if not self._last_chapters_text:
            messagebox.showinfo("チャプターなし", "先に①解析を実行してください")
            return
        self.clipboard_clear()
        self.clipboard_append(self._last_chapters_text)
        self.update()
        self.play_status.config(text="YouTube用チャプターをクリップボードにコピーしました", fg="#93c5fd")

    def _base_audio_args(self, src: pathlib.Path, d: pathlib.Path) -> list[str]:
        s = self.sliders
        return [
            str(src),
            "--out-dir",
            str(d),
            "--peak-threshold",
            str(s["peak"].get()),
            "--threshold",
            str(s["rms"].get()),
            "--min-len",
            str(int(s["minlen"].get())),
            "--pre",
            str(int(s["pre"].get())),
            "--post",
            str(int(s["post"].get())),
            "--target-lufs",
            str(s["lufs"].get()),
        ]

    def _register_analysis_intermediates(self, src: pathlib.Path, d: pathlib.Path) -> None:
        self.intermediate_files.update(
            {
                d / f"{src.stem}_norm.wav",
                d / f".{src.stem}_norm.meta.json",
                d / f".{src.stem}_levels.json",
                d / f".{src.stem}_waveform.bin",
                d / f"{src.stem}_segments.json",
                d / f".{src.stem}_titles.json",
            }
        )

    def do_analyze(self) -> None:
        if not self.input_path.get():
            messagebox.showwarning("入力なし", "WAV / MP3 ファイルを指定してください")
            return
        self.stop_playback()
        src, d = self.out_path()
        self._register_analysis_intermediates(src, d)
        args = self._base_audio_args(src, d) + ["--analyze"]

        def work() -> None:
            self.after(0, lambda: (self.busy(True, "解析中…"), self.set_progress(0, "解析開始…")))
            rc = run_worker("audio_cut", args, self.log, self.set_progress, self._register_proc)
            norm = d / f"{src.stem}_norm.wav"
            seg_file = d / f"{src.stem}_segments.json"
            if rc == 0 and seg_file.exists():
                try:
                    segs = json.loads(seg_file.read_text(encoding="utf-8"))
                except Exception:
                    segs = []
                self.after(0, lambda: self._load_chapters(segs, src, norm, seg_path=seg_file, chap_path=None))
            elif rc != 0:
                self.after(0, lambda: self.set_log_visible(True))
            self.after(
                0,
                lambda: (
                    self.set_progress(100 if rc == 0 else 0),
                    self.busy(False, "解析完了" if rc == 0 else "エラー"),
                ),
            )

        threading.Thread(target=work, daemon=True).start()

    def do_reanalyze(self) -> None:
        if not self.input_path.get():
            messagebox.showwarning("入力なし", "WAV / MP3 ファイルを指定してください")
            return
        src, d = self.out_path()
        norm = d / f"{src.stem}_norm.wav"
        if not norm.is_file():
            messagebox.showwarning("正規化音声なし", "先に①解析を実行してください")
            return
        self.stop_playback()
        self._register_analysis_intermediates(src, d)
        args = self._base_audio_args(src, d) + ["--reanalyze-only"]

        def work() -> None:
            self.after(0, lambda: (self.busy(True, "再解析中…"), self.set_progress(66, "再解析開始…")))
            rc = run_worker("audio_cut", args, self.log, self.set_progress, self._register_proc)
            seg_file = d / f"{src.stem}_segments.json"
            if rc == 0 and seg_file.exists():
                try:
                    segs = json.loads(seg_file.read_text(encoding="utf-8"))
                except Exception:
                    segs = []
                self.after(0, lambda: self._load_chapters(segs, src, norm, seg_path=seg_file, chap_path=None))
            elif rc != 0:
                self.after(0, lambda: self.set_log_visible(True))
            self.after(
                0,
                lambda: (
                    self.set_progress(100 if rc == 0 else 0),
                    self.busy(False, "再解析完了" if rc == 0 else "エラー"),
                ),
            )

        threading.Thread(target=work, daemon=True).start()

    def do_cut(self) -> None:
        if not self.input_path.get():
            messagebox.showwarning("入力なし", "WAV / MP3 ファイルを指定してください")
            return
        src, d = self.out_path()
        norm = d / f"{src.stem}_norm.wav"
        seg_file = d / f"{src.stem}_segments.json"
        if not norm.is_file() or not seg_file.is_file():
            messagebox.showwarning("解析結果なし", "先に①解析を実行してください")
            return
        self.stop_playback()
        self._commit_all_time_entries()
        if not self.chapter_rows:
            messagebox.showwarning(
                "チャプターなし",
                "カット対象のチャプターがありません。チャプターを追加するか再解析してください。",
            )
            return
        self._save_segments_json()
        self._register_analysis_intermediates(src, d)

        titles_file = d / f".{src.stem}_titles.json"
        titles = self._current_titles()
        try:
            titles_file.write_text(json.dumps(titles, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

        args = self._base_audio_args(src, d) + ["--cut-only"]
        if titles_file.is_file():
            args += ["--titles-json", str(titles_file)]
        if not self.export_mp3.get():
            args.append("--no-mp3")
        if self.split_parts.get():
            args.append("--split-parts")

        def work() -> None:
            self.after(0, lambda: (self.busy(True, "音声カット中…"), self.set_progress(0, "音声カット開始…")))
            rc = run_worker("audio_cut", args, self.log, self.set_progress, self._register_proc)
            try:
                if titles_file.is_file():
                    titles_file.unlink()
            except OSError:
                pass
            chap = d / f"{src.stem}_chapters.txt"
            if rc == 0:
                self.after(
                    0,
                    lambda: (
                        setattr(self, "_last_chap_path", chap),
                        self.play_status.config(
                            text=f"音声カット完了 — {chap.name} を書き出しました（③動画生成へ進めます）",
                            fg="#93c5fd",
                        ),
                    ),
                )
            else:
                self.after(0, lambda: self.set_log_visible(True))
            self.after(
                0,
                lambda: (
                    self.set_progress(100 if rc == 0 else 0),
                    self.busy(False, "カット完了" if rc == 0 else "エラー"),
                ),
            )

        threading.Thread(target=work, daemon=True).start()

    def do_mov(self) -> None:
        if not self.input_path.get():
            messagebox.showwarning("入力なし", "WAV / MP3 ファイルを指定してください")
            return
        src, d = self.out_path()
        cut = d / f"{src.stem}_cut.wav"
        if not cut.exists():
            messagebox.showwarning("カット音声なし", "先に②音声カットを実行してください")
            return
        chap = d / f"{src.stem}_chapters.txt"
        if self.chapter_rows:
            self._last_chap_path = chap
            self._sync_chapters_text(save_file=True)

        out_mp4 = d / f"{src.stem}_cut.mp4"
        args = [str(cut), "--out", str(out_mp4), "--text", self.title_text.get()]
        if chap.exists():
            args += ["--chapters", str(chap)]

        def work() -> None:
            self.after(0, lambda: (self.busy(True, "動画化中…"), self.set_progress(0, "動画化開始…")))
            rc = run_worker("video_export", args, self.log, self.set_progress, self._register_proc)
            if rc != 0:
                self.after(0, lambda: self.set_log_visible(True))
            self.after(
                0,
                lambda: (
                    self.set_progress(100 if rc == 0 else 0),
                    self.busy(False, "動画化完了" if rc == 0 else "エラー"),
                ),
            )

        threading.Thread(target=work, daemon=True).start()

    def cleanup_intermediates(self) -> list[pathlib.Path]:
        removed: list[pathlib.Path] = []
        for path in list(self.intermediate_files):
            try:
                if path.is_file():
                    path.unlink()
                    removed.append(path)
            except OSError:
                pass
        return removed

    def on_close(self) -> None:
        with self._proc_lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            if not messagebox.askyesno(
                "確認",
                "処理が実行中です。処理を中断して終了しますか？",
            ):
                return
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._seek_tick_job is not None:
            try:
                self.after_cancel(self._seek_tick_job)
            except Exception:
                pass
            self._seek_tick_job = None
        self.player.stop()
        if self.cleanup_on_exit.get():
            self.cleanup_intermediates()
        self.destroy()


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        _configure_utf8_stdio()
        name = sys.argv[2]
        if name not in WORKERS:
            print(f"エラー: 許可されていないワーカーです: {name}", file=sys.stderr, flush=True)
            raise SystemExit(2)
        prepend_ffmpeg_to_path(os.environ)
        WORKERS[name](sys.argv[3:])
        raise SystemExit(0)
    App().mainloop()
