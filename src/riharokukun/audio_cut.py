#!/usr/bin/env python3
"""Practice recording processor: fast parallel normalize (-14 LUFS, comp+limiter),
1-pass astats playing-segment detection, parallel cut & concat, YouTube chapters.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def emit_progress(pct: float, msg: str) -> None:
    clamped = max(0, min(100, int(round(pct))))
    print(f"@@PROGRESS {clamped} {msg}", flush=True)


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        print(r.stderr[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)
    return r


def probe_duration(path: pathlib.Path) -> float:
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        print(r.stderr[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)
    try:
        return float((r.stdout or "0").strip() or 0.0)
    except ValueError:
        return 0.0


def probe_channels(path: pathlib.Path) -> int:
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=channels",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        return 2
    try:
        ch = int((r.stdout or "").strip() or 2)
        return ch if ch > 0 else 2
    except ValueError:
        return 2


def _parse_lufs(stderr_text: str) -> float:
    tail = stderr_text[stderr_text.rfind("Summary:") :]
    m = re.search(r"I:\s+(-?[\d.]+) LUFS", tail)
    if m is None:
        print(stderr_text[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)
    return float(m.group(1))


def measure_lufs(path: pathlib.Path) -> float:
    r = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        print(r.stderr[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)
    return _parse_lufs(r.stderr)


def measure_full(path: pathlib.Path) -> tuple[float, float]:
    r = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        print(r.stderr[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)
    tail = r.stderr[r.stderr.rfind("Summary:") :]
    i = re.search(r"I:\s+(-?[\d.]+) LUFS", tail)
    pk = re.search(r"Peak:\s+(-?[\d.]+) dBFS", tail)
    if i is None or pk is None:
        print(r.stderr[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)
    return float(i.group(1)), float(pk.group(1))


def _probe_gain(src: pathlib.Path, gain: float, limit: float) -> float:
    af = (
        f"volume={gain:.2f}dB,"
        f"acompressor=threshold=-18dB:ratio=2:attack=30:release=200:makeup=1,"
        f"alimiter=limit={limit:.4f}:attack=5:release=50:level=false,"
        f"ebur128"
    )
    r = subprocess.run(
        ["ffmpeg", "-i", str(src), "-af", af, "-f", "null", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        print(r.stderr[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)
    return _parse_lufs(r.stderr)


def _select_gain_from_samples(
    samples: list[tuple[float, float]], target: float
) -> tuple[float, bool]:
    pts = sorted(samples, key=lambda x: x[0])
    for idx in range(len(pts) - 1):
        g1, l1 = pts[idx]
        g2, l2 = pts[idx + 1]
        if (l1 <= target <= l2) or (l2 <= target <= l1):
            if abs(l2 - l1) > 1e-6:
                gain = g1 + (target - l1) * (g2 - g1) / (l2 - l1)
                return gain, True
    # Extrapolate from nearest pair, clamped to +-10.0 dB per step
    pts_by_dist = sorted(pts, key=lambda x: abs(x[1] - target))
    nearest_g, nearest_l = pts_by_dist[0]
    if abs(nearest_l - target) <= 0.35:
        return nearest_g, True
    if len(pts) >= 2:
        if target > pts[-1][1]:
            (g1, l1), (g2, l2) = pts[-2], pts[-1]
        else:
            (g1, l1), (g2, l2) = pts[0], pts[1]
        if abs(l2 - l1) > 1e-3:
            slope = (g2 - g1) / (l2 - l1)
            step = max(-10.0, min(10.0, (target - nearest_l) * slope))
            return nearest_g + step, False
    step = max(-10.0, min(10.0, target - nearest_l))
    return nearest_g + step, False


def _render_chunk(
    src: pathlib.Path,
    chunk_path: pathlib.Path,
    t0: float,
    t1: float,
    is_last: bool,
    af_base: str,
) -> pathlib.Path:
    preroll = min(2.0, t0)
    seek = max(0.0, t0 - preroll)
    if is_last:
        trim = f"atrim=start={preroll:.6f},asetpts=PTS-STARTPTS"
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{seek:.6f}",
            "-i",
            str(src),
            "-af",
            f"{af_base},{trim}",
            "-c:a",
            "pcm_s24le",
            "-ar",
            "48000",
            str(chunk_path),
        ]
    else:
        read_dur = (t1 - t0) + preroll
        trim = f"atrim=start={preroll:.6f}:duration={t1 - t0:.6f},asetpts=PTS-STARTPTS"
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{seek:.6f}",
            "-t",
            f"{read_dur:.6f}",
            "-i",
            str(src),
            "-af",
            f"{af_base},{trim}",
            "-c:a",
            "pcm_s24le",
            "-ar",
            "48000",
            str(chunk_path),
        ]
    run(cmd)
    return chunk_path


def normalize(
    src: pathlib.Path,
    dst: pathlib.Path,
    out_dir: pathlib.Path,
    target: float = -14.0,
    ceiling_db: float = -0.8,
) -> float:
    """Fast parallel gain search + chunked 192kHz oversampled normalize."""
    emit_progress(2, "入力ラウドネスを計測中...")
    i0 = measure_lufs(src)
    print(f"input: {i0:.1f} LUFS", flush=True)
    emit_progress(8, "最適ゲインを並列探索中...")

    limit = 10 ** (ceiling_db / 20)
    delta = target - i0
    if delta >= 0:
        candidates = [delta, delta + 3.0, delta + 6.0, delta + 10.0]
    else:
        candidates = [delta - 4.0, delta - 1.5, delta, delta + 2.0]

    samples: list[tuple[float, float]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        fut_map = {ex.submit(_probe_gain, src, g, limit): g for g in candidates}
        done_cnt = 0
        for fut in concurrent.futures.as_completed(fut_map):
            g = fut_map[fut]
            lufs = fut.result()
            samples.append((g, lufs))
            done_cnt += 1
            emit_progress(8 + done_cnt * 3.5, f"ゲイン探索中 ({done_cnt}/{len(candidates)})...")

    samples.sort(key=lambda x: x[0])
    for g, lufs in samples:
        print(f"probe: gain {g:+.2f} dB -> {lufs:.1f} LUFS", flush=True)

    best_gain, bracketed = _select_gain_from_samples(samples, target)
    for step_idx in range(2):
        if bracketed:
            break
        lufs = _probe_gain(src, best_gain, limit)
        samples.append((best_gain, lufs))
        print(f"refine {step_idx + 1}: gain {best_gain:+.2f} dB -> {lufs:.1f} LUFS", flush=True)
        emit_progress(24 + step_idx * 3, f"ゲイン微調整中 ({step_idx + 1}/2)...")
        if abs(lufs - target) <= 0.35:
            break
        best_gain, bracketed = _select_gain_from_samples(samples, target)

    print(f"selected normalize gain: {best_gain:+.2f} dB", flush=True)
    emit_progress(30, "高品質正規化を並列処理中...")

    af = (
        f"volume={best_gain:.2f}dB,"
        f"acompressor=threshold=-18dB:ratio=2:attack=30:release=200:makeup=1,"
        f"aresample=192000,alimiter=limit={limit:.4f}:attack=5:release=50:level=false,aresample=48000"
    )
    duration = probe_duration(src)
    if duration >= 120.0:
        n_chunks = min(8, max(2, (os.cpu_count() or 4) // 2), max(2, int(duration // 60)))
        chunk_paths = [out_dir / f".norm_chunk_{k:03d}.wav" for k in range(n_chunks)]
        norm_list = out_dir / ".norm_concat.txt"
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=n_chunks) as ex:
                futs = []
                for k in range(n_chunks):
                    t0 = duration * k / n_chunks
                    t1 = duration * (k + 1) / n_chunks
                    futs.append(
                        ex.submit(
                            _render_chunk,
                            src,
                            chunk_paths[k],
                            t0,
                            t1,
                            k == n_chunks - 1,
                            af,
                        )
                    )
                done_chunks = 0
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()
                    done_chunks += 1
                    pct = 30 + (35 * done_chunks / n_chunks)
                    emit_progress(pct, f"高品質正規化 ({done_chunks}/{n_chunks})...")

            emit_progress(66, "正規化音声を結合中...")
            norm_list.write_text(
                "".join(
                    "file '" + p.resolve().as_posix().replace("'", "'\\''") + "'\n"
                    for p in chunk_paths
                ),
                encoding="utf-8",
            )
            run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(norm_list),
                    "-c",
                    "copy",
                    str(dst),
                ]
            )
        finally:
            for p in chunk_paths:
                if p.exists():
                    p.unlink()
            if norm_list.exists():
                norm_list.unlink()
    else:
        run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(src),
                "-af",
                af,
                "-c:a",
                "pcm_s24le",
                "-ar",
                "48000",
                str(dst),
            ]
        )
        emit_progress(66, "高品質正規化完了")

    return best_gain


def _parse_db_value(raw: str) -> float:
    try:
        v = float(raw)
        return v if math.isfinite(v) else -180.0
    except ValueError:
        return -180.0


def _db_to_u8(db: float) -> int:
    if db <= -120.0:
        return 0
    amp = 10.0 ** (db / 20.0)
    return max(0, min(255, int(round(amp * 255.0))))


def analyze_levels_and_waveform(
    path: pathlib.Path,
) -> tuple[list[float], list[float], bytes]:
    """Measure 0.1s Peak/RMS waveform and aggregate exact 1-second Peak/RMS in one ffmpeg pass."""
    channels = probe_channels(path)
    if channels <= 1:
        downmix_prefix = "aresample=8000"
    else:
        coef = 1.0 / math.sqrt(channels)
        terms = "+".join(f"{coef:.16f}*c{i}" for i in range(channels))
        downmix_prefix = f"pan=mono|c0={terms},aresample=8000"
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
        "-af",
        (
            f"{downmix_prefix},asetnsamples=n=800:p=0,"
            "astats=metadata=1:reset=1:measure_perchannel=0:measure_overall=Peak_level+RMS_level,"
            "ametadata=mode=print:file=-"
        ),
        "-f",
        "null",
        "-",
    ]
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

    db_01: list[float] = []
    pk_01: list[float] = []
    cur_pk: float | None = None
    cur_rms: float | None = None
    assert p.stdout is not None
    for line in p.stdout:
        s = line.strip()
        if s.startswith("frame:"):
            if cur_pk is not None and cur_rms is not None:
                pk_01.append(cur_pk)
                db_01.append(cur_rms)
            cur_pk = None
            cur_rms = None
        elif s.startswith("lavfi.astats.Overall.Peak_level="):
            cur_pk = _parse_db_value(s.split("=", 1)[1])
        elif s.startswith("lavfi.astats.Overall.RMS_level="):
            cur_rms = _parse_db_value(s.split("=", 1)[1])
    if cur_pk is not None and cur_rms is not None:
        pk_01.append(cur_pk)
        db_01.append(cur_rms)

    rc = p.wait()
    t_err.join()
    if rc != 0:
        print("".join(stderr_lines)[-2000:], file=sys.stderr, flush=True)
        raise SystemExit(1)

    n_01 = min(len(db_01), len(pk_01))
    wf_buf = bytearray(n_01 * 2)
    for i in range(n_01):
        wf_buf[i * 2] = _db_to_u8(pk_01[i])
        wf_buf[i * 2 + 1] = _db_to_u8(db_01[i])

    n_1s = n_01 // 10
    db: list[float] = []
    pk: list[float] = []
    for k in range(n_1s):
        base = k * 10
        pk.append(max(pk_01[base : base + 10]))
        mean_pwr = sum(10.0 ** (v / 10.0) for v in db_01[base : base + 10]) / 10.0
        db.append(max(-180.0, 10.0 * math.log10(max(1e-18, mean_pwr))))

    return db, pk, bytes(wf_buf)


def analyze_levels_per_sec(path: pathlib.Path) -> tuple[list[float], list[float]]:
    """Measure 1-second RMS and Peak levels in a single ffmpeg pass via astats."""
    db, pk, _wf = analyze_levels_and_waveform(path)
    return db, pk


def detect_core_expand(
    db: list[float],
    pk: list[float],
    peak_th: float,
    rms_th: float,
    min_len: int,
    gap: int,
    pre: int,
    post: int,
) -> list[list[int]]:
    """Core = sustained peaks (full-band playing); expand to RMS boundary."""
    cores = detect(pk, peak_th, min_len, gap, 0)
    segs: list[list[int]] = []
    for a, b in cores:
        while a > 0 and db[a - 1] > rms_th:
            a -= 1
        while b < len(db) and db[b] > rms_th:
            b += 1
        a, b = max(0, a - pre), min(len(db), b + post)
        if segs and a <= segs[-1][1]:
            segs[-1][1] = max(segs[-1][1], b)
        else:
            segs.append([a, b])
    return segs


def detect(
    db: list[float], threshold: float, min_len: int, gap: int, margin: int
) -> list[list[int]]:
    sm = [sum(db[max(0, i - 1) : i + 2]) / len(db[max(0, i - 1) : i + 2]) for i in range(len(db))]
    on = [v > threshold for v in sm]
    segs: list[list[int]] = []
    i = 0
    while i < len(on):
        if on[i]:
            j, last = i, i
            while j < len(on):
                if on[j]:
                    last = j
                elif j - last > gap:
                    break
                j += 1
            if last - i + 1 >= min_len:
                segs.append([i, last + 1])
            i = j
        else:
            i += 1
    out: list[list[int]] = []
    for a, b in segs:
        a, b = max(0, a - margin), min(len(db), b + margin)
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def fmt(s: int | float) -> str:
    val = max(0, int(round(s)))
    return (
        f"{val//3600}:{(val%3600)//60:02d}:{val%60:02d}"
        if val >= 3600
        else f"{val//60}:{val%60:02d}"
    )


def _cut_part(
    norm: pathlib.Path, part_path: pathlib.Path, a: float, b: float
) -> pathlib.Path:
    fade_out_st = max(0.0, (float(b) - float(a)) - 0.05)
    run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{float(a):.3f}",
            "-to",
            f"{float(b):.3f}",
            "-i",
            str(norm),
            "-af",
            f"afade=t=in:d=0.05,afade=t=out:st={fade_out_st:.2f}:d=0.05",
            "-c:a",
            "pcm_s24le",
            "-ar",
            "48000",
            str(part_path),
        ]
    )
    return part_path


def _part_filename_stem(idx: int, title: str) -> str:
    base = f"part{idx:02d}"
    sanitized = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", title).strip().rstrip(".")
    if not sanitized or sanitized == base:
        return base
    return f"{base}_{sanitized}"


def _export_split_part(
    norm: pathlib.Path,
    a: float,
    b: float,
    wav_path: pathlib.Path,
    mp3_path: pathlib.Path | None,
    applied_adj: float,
) -> None:
    fade_out_st = max(0.0, (float(b) - float(a)) - 0.05)
    af = f"afade=t=in:d=0.05,afade=t=out:st={fade_out_st:.2f}:d=0.05"
    if abs(applied_adj) > 0.05:
        af += f",volume={applied_adj:.2f}dB"
    run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{float(a):.3f}",
            "-to",
            f"{float(b):.3f}",
            "-i",
            str(norm),
            "-af",
            af,
            "-c:a",
            "pcm_s24le",
            "-ar",
            "48000",
            str(wav_path),
        ]
    )
    if mp3_path is not None:
        run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(wav_path),
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(mp3_path),
            ]
        )


def load_or_analyze_levels(
    norm: pathlib.Path,
    levels_file: pathlib.Path,
    wf_file: pathlib.Path | None = None,
) -> tuple[list[float], list[float]]:
    st = norm.stat()
    if levels_file.is_file() and (wf_file is None or wf_file.is_file()):
        try:
            cached = json.loads(levels_file.read_text(encoding="utf-8"))
            if (
                cached.get("norm_size") == st.st_size
                and cached.get("norm_mtime_ns") == st.st_mtime_ns
                and isinstance(cached.get("db"), list)
                and isinstance(cached.get("pk"), list)
            ):
                print(f"levels cache hit: {levels_file}", flush=True)
                emit_progress(73, "音量解析キャッシュを使用...")
                return [float(x) for x in cached["db"]], [float(x) for x in cached["pk"]]
        except Exception:
            pass
    emit_progress(69, "音量・波形を1パス解析中...")
    db, pk, wf_bytes = analyze_levels_and_waveform(norm)
    if wf_file is not None:
        try:
            wf_file.write_bytes(wf_bytes)
        except OSError:
            pass
    try:
        levels_file.write_text(
            json.dumps(
                {
                    "norm_size": st.st_size,
                    "norm_mtime_ns": st.st_mtime_ns,
                    "wf_hz": 10,
                    "db": db,
                    "pk": pk,
                }
            ),
            encoding="utf-8",
        )
    except OSError:
        pass
    return db, pk


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--analyze", action="store_true", help="normalize + segment candidates only")
    ap.add_argument("--reanalyze-only", action="store_true", help="re-detect segments from existing _norm.wav")
    ap.add_argument("--cut-only", action="store_true", help="cut/export from existing _norm.wav and _segments.json")
    ap.add_argument("--threshold", type=float, default=-22.0)
    ap.add_argument("--min-len", type=int, default=20)
    ap.add_argument("--margin", type=int, default=10, help=argparse.SUPPRESS)  # legacy, unused
    ap.add_argument("--pre", type=int, default=5)
    ap.add_argument("--post", type=int, default=1)
    ap.add_argument("--peak-threshold", type=float, default=-4.5)
    ap.add_argument("--gap", type=int, default=5)
    ap.add_argument("--target-lufs", type=float, default=-14.0)
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--no-mp3", action="store_true", help="skip _cut.mp3 generation")
    ap.add_argument("--split-parts", action="store_true", help="export per-part files under parts_wav / parts_mp3")
    ap.add_argument("--titles-json", default=None, help="JSON list of chapter titles")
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

    out_dir = pathlib.Path(args.out_dir) if args.out_dir else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = src.stem
    norm = out_dir / f"{stem}_norm.wav"
    norm_meta = out_dir / f".{stem}_norm.meta.json"
    levels_file = out_dir / f".{stem}_levels.json"
    wf_file = out_dir / f".{stem}_waveform.bin"
    seg_file = out_dir / f"{stem}_segments.json"

    if args.cut_only:
        if not norm.is_file() or not seg_file.is_file():
            print("エラー: 先に①解析を実行してください。", file=sys.stderr, flush=True)
            raise SystemExit(1)
        try:
            segs = json.loads(seg_file.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"エラー: セグメント情報の読み込みに失敗しました: {exc}", file=sys.stderr, flush=True)
            raise SystemExit(1)
        if not segs:
            print("エラー: カット対象の演奏区間がありません。", file=sys.stderr, flush=True)
            raise SystemExit(1)
    else:
        if args.reanalyze_only:
            if not norm.is_file():
                print("エラー: 先に①解析を実行してください（正規化音声が見つかりません）。", file=sys.stderr, flush=True)
                raise SystemExit(1)
            print(f"reanalyze using: {norm}", flush=True)
            emit_progress(66, "正規化済み音声を再解析中...")
        else:
            st = src.stat()
            expected_meta = {
                "src_size": st.st_size,
                "src_mtime_ns": st.st_mtime_ns,
                "target_lufs": float(args.target_lufs),
            }
            reuse_norm = False
            if norm.exists() and norm_meta.exists():
                try:
                    reuse_norm = json.loads(norm_meta.read_text(encoding="utf-8")) == expected_meta
                except Exception:
                    reuse_norm = False

            if reuse_norm:
                print(f"normalized exists: {norm}", flush=True)
                emit_progress(66, "正規化済みキャッシュを使用...")
            else:
                normalize(src, norm, out_dir, args.target_lufs)
                norm_meta.write_text(json.dumps(expected_meta), encoding="utf-8")

        db, pk = load_or_analyze_levels(norm, levels_file, wf_file)
        emit_progress(74, "演奏区間を検出中...")

        for pth in [args.peak_threshold - 1, args.peak_threshold, args.peak_threshold + 1]:
            segs = detect_core_expand(
                db, pk, pth, args.threshold, args.min_len, args.gap, args.pre, args.post
            )
            total = sum(b - a for a, b in segs)
            print(
                f"peak={pth:.1f}dB rms={args.threshold:.0f}dB segments={len(segs)} kept={total//60}m{total%60:02d}s",
                flush=True,
            )

        segs = detect_core_expand(
            db, pk, args.peak_threshold, args.threshold, args.min_len, args.gap, args.pre, args.post
        )
        print(
            f"\nsegments peak={args.peak_threshold:.1f}dB rms={args.threshold:.0f}dB pre={args.pre} post={args.post}:",
            flush=True,
        )
        for a, b in segs:
            print(f"  {fmt(a)} - {fmt(b)}  ({(b-a)//60}m{(b-a)%60:02d}s)", flush=True)
        with open(seg_file, "w", encoding="utf-8") as f:
            json.dump(segs, f)

        if not segs:
            print(
                "\n演奏区間が検知できませんでした。--peak-threshold を下げて（例: -5.5）再実行してください。",
                flush=True,
            )
            emit_progress(100, "演奏区間が検知されませんでした")
            return
        if args.reanalyze_only:
            emit_progress(100, "再解析完了")
            return
        if args.analyze:
            emit_progress(100, "解析完了")
            return

    emit_progress(76 if not args.cut_only else 10, "演奏パートを並列切り出し中...")
    parts = [out_dir / f".part{idx:03d}.wav" for idx in range(len(segs))]
    lst = out_dir / ".concat.txt"
    cut = out_dir / f"{stem}_cut.wav"
    base_pct = 10.0 if args.cut_only else 76.0
    span_pct = 55.0 if args.cut_only else 12.0
    try:
        workers = min(8, max(2, os.cpu_count() or 4), len(segs))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [
                ex.submit(_cut_part, norm, parts[idx], a, b)
                for idx, (a, b) in enumerate(segs)
            ]
            done_parts = 0
            for fut in concurrent.futures.as_completed(futs):
                fut.result()
                done_parts += 1
                pct = base_pct + (span_pct * done_parts / len(segs))
                emit_progress(pct, f"パート切り出し中 ({done_parts}/{len(segs)})...")

        emit_progress(70 if args.cut_only else 89, "カット音声を結合中...")
        lst.write_text(
            "".join(
                "file '" + p.resolve().as_posix().replace("'", "'\\''") + "'\n"
                for p in parts
            ),
            encoding="utf-8",
        )
        run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(lst),
                "-c",
                "copy",
                str(cut),
            ]
        )
    finally:
        for p in parts:
            if p.exists():
                p.unlink()
        if lst.exists():
            lst.unlink()

    emit_progress(78 if args.cut_only else 92, "最終ラウドネス調整中...")
    i_cut, tp_cut = measure_full(cut)
    i_final, tp_final = i_cut, tp_cut
    applied_adj = 0.0
    if abs(i_cut - args.target_lufs) > 0.3:
        adj = args.target_lufs - i_cut
        if adj > 0:  # never push True Peak past -0.5 dB
            adj = min(adj, -0.5 - tp_cut)
        if abs(adj) > 0.05:
            tmp = out_dir / ".cut_tmp.wav"
            try:
                run(
                    [
                        "ffmpeg",
                        "-y",
                        "-v",
                        "error",
                        "-i",
                        str(cut),
                        "-af",
                        f"volume={adj:.2f}dB",
                        "-c:a",
                        "pcm_s24le",
                        "-ar",
                        "48000",
                        str(tmp),
                    ]
                )
                tmp.replace(cut)
                applied_adj = adj
                i_final = i_cut + adj
                tp_final = tp_cut + adj
            finally:
                if tmp.exists():
                    tmp.unlink()

    if not args.no_mp3:
        emit_progress(84 if args.cut_only else 95, "MP3を書き出し中...")
        run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(cut),
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(out_dir / f"{stem}_cut.mp3"),
            ]
        )

    custom_titles: list[str] = []
    if args.titles_json:
        tp = pathlib.Path(args.titles_json)
        if tp.is_file():
            try:
                loaded = json.loads(tp.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    custom_titles = [str(x) for x in loaded]
            except Exception:
                custom_titles = []

    resolved_titles = [
        (custom_titles[idx].strip() if idx < len(custom_titles) and custom_titles[idx].strip() else f"part{idx:02d}")
        for idx in range(len(segs))
    ]

    if args.split_parts:
        parts_wav_dir = out_dir / "parts_wav"
        parts_wav_dir.mkdir(parents=True, exist_ok=True)
        parts_mp3_dir = out_dir / "parts_mp3"
        if not args.no_mp3:
            parts_mp3_dir.mkdir(parents=True, exist_ok=True)
        emit_progress(90 if args.cut_only else 97, "パート別ファイルを書き出し中...")
        split_workers = min(8, max(2, os.cpu_count() or 4), len(segs))
        with concurrent.futures.ThreadPoolExecutor(max_workers=split_workers) as ex:
            futs = []
            for idx, (a, b) in enumerate(segs):
                fstem = _part_filename_stem(idx, resolved_titles[idx])
                wav_p = parts_wav_dir / f"{fstem}.wav"
                mp3_p = (parts_mp3_dir / f"{fstem}.mp3") if not args.no_mp3 else None
                futs.append(ex.submit(_export_split_part, norm, a, b, wav_p, mp3_p, applied_adj))
            done_split = 0
            for fut in concurrent.futures.as_completed(futs):
                fut.result()
                done_split += 1
                emit_progress(
                    90 + (9 * done_split / len(segs)),
                    f"パート別書き出し中 ({done_split}/{len(segs)})...",
                )

    lines, pos = [], 0.0
    for idx, (a, b) in enumerate(segs):
        lines.append(f"{fmt(pos)} {resolved_titles[idx]}")
        pos += max(0.0, float(b) - float(a))
    pos_sec = int(round(pos))
    (out_dir / f"{stem}_chapters.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\ncut: {cut}  {pos_sec//60}m{pos_sec%60:02d}s  {i_final:.1f} LUFS TP {tp_final:.1f} dB", flush=True)
    print("\n".join(lines), flush=True)
    emit_progress(100, "音声カット完了")


if __name__ == "__main__":
    main()
