#!/usr/bin/env python3
"""WAV + title/chapter overlay slides -> YouTube-ready MP4 (720p, fast encode) with progress."""
from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import ImageDraw, ImageFont

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def emit_progress(pct: float, msg: str) -> None:
    clamped = max(0, min(100, int(round(pct))))
    print(f"@@PROGRESS {clamped} {msg}", flush=True)


def _resolve_font_path(args_font: str | None) -> str:
    try:
        from PIL import ImageFont
    except ImportError:
        print("Pillowが必要です: pip install pillow", file=sys.stderr, flush=True)
        raise SystemExit(1)

    candidates = [args_font] if args_font else []
    candidates += [
        "C:/Windows/Fonts/YuGothB.ttc",
        "C:/Windows/Fonts/meiryob.ttc",
        "C:/Windows/Fonts/msgothic.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
    ]
    for p in candidates:
        if p:
            try:
                ImageFont.truetype(p, 72)
                return p
            except Exception:
                pass
    print("日本語フォントが見つかりません。--font で指定してください", file=sys.stderr, flush=True)
    raise SystemExit(1)


def _fit_font(
    font_path: str,
    text: str,
    draw: ImageDraw.ImageDraw,
    base_size: int = 72,
    min_size: int = 28,
    max_width: int = 1152,
) -> ImageFont.FreeTypeFont:
    from PIL import ImageFont

    f = ImageFont.truetype(font_path, base_size)
    box = draw.textbbox((0, 0), text, font=f)
    tw = max(1, box[2] - box[0])
    if tw <= max_width:
        return f
    scaled = max(min_size, int(base_size * (max_width / tw)))
    f = ImageFont.truetype(font_path, scaled)
    while scaled > min_size:
        box = draw.textbbox((0, 0), text, font=f)
        if (box[2] - box[0]) <= max_width:
            break
        scaled = max(min_size, scaled - 2)
        f = ImageFont.truetype(font_path, scaled)
    return f


def make_slide_image(
    title: str,
    chapter: str,
    dst: pathlib.Path,
    *,
    font_path: str,
    w: int = 1280,
    h: int = 720,
) -> None:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (w, h), (24, 28, 38))
    d = ImageDraw.Draw(img)

    margin_x = 64
    margin_top = 56
    margin_bottom = 64
    max_w = w - 2 * margin_x

    title_s = title.strip()
    if title_s:
        tf = _fit_font(font_path, title_s, d, base_size=72, max_width=max_w)
        box = d.textbbox((0, 0), title_s, font=tf)
        d.text((margin_x - box[0], margin_top - box[1]), title_s, font=tf, fill=(240, 240, 240))

    chap_s = chapter.strip()
    if chap_s:
        cf = _fit_font(font_path, chap_s, d, base_size=72, max_width=max_w)
        box = d.textbbox((0, 0), chap_s, font=cf)
        chap_h = box[3] - box[1]
        d.text(
            (margin_x - box[0], h - margin_bottom - chap_h - box[1]),
            chap_s,
            font=cf,
            fill=(210, 226, 250),
        )

    img.save(dst)


def parse_chapters(
    path: str | pathlib.Path, duration: float | None = None
) -> list[tuple[float, float, str]]:
    """Parse YouTube chapter text (M:SS Title / H:MM:SS Title) into (start, end, title)."""
    raw: list[tuple[float, str]] = []
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        m = re.match(r"(?:(\d+):)?(\d+):(\d+)\s+(.*)", line.strip())
        if m:
            t = float(int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3)))
            raw.append((t, m.group(4).strip()))
    entries: list[tuple[float, float, str]] = []
    for i, (t, title) in enumerate(raw):
        if i + 1 < len(raw):
            end = raw[i + 1][0]
        elif duration is not None:
            end = max(t + 1.0, float(duration))
        else:
            end = t + 60.0
        entries.append((t, end, title))
    return entries


def chapters_metadata(path: str | pathlib.Path, duration: float | None = None) -> str:
    """YouTube chapter text (M:SS Title) -> ffmetadata."""
    lines = [";FFMETADATA1"]
    for t, end, title in parse_chapters(path, duration):
        escaped_title = re.sub(r"([=;#\\\n])", r"\\\1", title)
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1",
            f"START={int(round(t))}",
            f"END={int(round(end))}",
            f"title={escaped_title}",
        ]
    return "\n".join(lines) + "\n"


def _run_ffmpeg_with_progress(cmd: list[str], dur: float) -> None:
    p = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    stderr_lines: list[str] = []

    def _drain_stderr() -> None:
        assert p.stderr is not None
        for line in p.stderr:
            stderr_lines.append(line)

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()

    last_pct = 10
    assert p.stdout is not None
    for line in p.stdout:
        s = line.strip()
        if s.startswith("out_time_us=") and dur > 0:
            try:
                us = int(s.split("=", 1)[1])
                ratio = max(0.0, min(1.0, us / (dur * 1_000_000)))
                pct = int(10 + ratio * 88)
                if pct > last_pct:
                    last_pct = pct
                    emit_progress(pct, f"動画エンコード中... ({pct}%)")
            except ValueError:
                pass
        elif s == "progress=end":
            emit_progress(98, "動画ファイルを仕上げ中...")

    rc = p.wait()
    t_err.join()
    if rc != 0:
        print("".join(stderr_lines)[-3000:], file=sys.stderr, flush=True)
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help="input WAV (or MP3)")
    ap.add_argument("--text", default="", help="title text rendered at top-left")
    ap.add_argument("--font", default=None, help="font file for title/chapter text")
    ap.add_argument("--out", default=None)
    ap.add_argument("--audio-bitrate", default="320k")
    ap.add_argument("--video-crf", type=int, default=28)
    ap.add_argument("--fps", type=int, default=1)
    ap.add_argument("--chapters", default=None, help="chapter text file to embed and overlay")
    args = ap.parse_args(argv)

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print(
            "エラー: ffmpeg / ffprobe が見つかりません。PATHを確認してください。",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)
    src = pathlib.Path(args.input)
    if not src.is_file():
        print(f"エラー: 入力ファイルが見つかりません: {src}", file=sys.stderr, flush=True)
        raise SystemExit(1)

    out = pathlib.Path(args.out) if args.out else src.with_suffix(".mp4")
    dur = float(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(src),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=NO_WINDOW,
        ).stdout
        or 0
    )

    emit_progress(5, "カバー画像を準備中...")
    font_path = _resolve_font_path(args.font)

    has_chapters = bool(args.chapters and pathlib.Path(args.chapters).is_file())
    entries = parse_chapters(args.chapters, dur) if has_chapters and args.chapters else []

    slides: list[tuple[float, str]] = []
    if entries:
        if entries[0][0] > 0.05:
            slides.append((entries[0][0], ""))
        for i, (start, end, chap_title) in enumerate(entries):
            if i == len(entries) - 1 and dur > start:
                seg_dur = max(0.1, dur - start)
            else:
                seg_dur = max(0.0, min(dur, end) - start)
            if seg_dur > 0.05:
                slides.append((seg_dur, chap_title))
    if not slides:
        slides = [(max(1.0, dur), "")]

    with tempfile.TemporaryDirectory(prefix="riharokukun_slides_") as tmp_dir_str:
        tmp_dir = pathlib.Path(tmp_dir_str)
        cached_slides: dict[str, pathlib.Path] = {}
        slide_entries: list[tuple[float, pathlib.Path]] = []
        for idx, (seg_dur, chap_title) in enumerate(slides):
            slide_path = cached_slides.get(chap_title)
            if slide_path is None:
                slide_path = tmp_dir / f"slide_{len(cached_slides):03d}.png"
                make_slide_image(args.text, chap_title, slide_path, font_path=font_path)
                cached_slides[chap_title] = slide_path
            slide_entries.append((seg_dur, slide_path))

        cmd = ["ffmpeg", "-y", "-v", "error"]
        if len(slide_entries) == 1:
            cmd += [
                "-loop",
                "1",
                "-framerate",
                str(args.fps),
                "-i",
                str(slide_entries[0][1]),
            ]
        else:
            concat_file = tmp_dir / "slides.txt"
            concat_lines: list[str] = []
            for seg_dur, slide_path in slide_entries:
                escaped = slide_path.resolve().as_posix().replace("'", "'\\''")
                concat_lines.append(f"file '{escaped}'")
                concat_lines.append(f"duration {seg_dur:.3f}")
            last_escaped = slide_entries[-1][1].resolve().as_posix().replace("'", "'\\''")
            concat_lines.append(f"file '{last_escaped}'")
            concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
            cmd += ["-f", "concat", "-safe", "0", "-i", str(concat_file)]

        cmd += ["-i", str(src)]

        meta = None
        try:
            if has_chapters and args.chapters:
                meta = out.with_name(".chapters.ffmeta")
                meta.write_text(chapters_metadata(args.chapters, dur), encoding="utf-8")
                cmd += ["-i", str(meta), "-map_chapters", "2"]

            cmd += [
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-t",
                f"{dur:.3f}",
                "-vf",
                f"fps={args.fps},format=yuv420p",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "stillimage",
                "-crf",
                str(args.video_crf),
                "-c:a",
                "aac",
                "-b:a",
                args.audio_bitrate,
                "-ar",
                "48000",
                "-shortest",
                "-movflags",
                "+faststart",
                "-progress",
                "pipe:1",
                "-nostats",
                str(out),
            ]
            emit_progress(10, "動画エンコード中...")
            _run_ffmpeg_with_progress(cmd, dur)
        finally:
            if meta and meta.exists():
                meta.unlink()

    size = out.stat().st_size / 1e6
    print(f"done: {out} ({size:.1f} MB)", flush=True)
    emit_progress(100, "動画化完了")


if __name__ == "__main__":
    main()
