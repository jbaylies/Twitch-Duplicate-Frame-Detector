#!/usr/bin/env python3
"""
Twitch Duplicate Frame Detector

Analyzes a Twitch livestream for duplicate frames and reports the
framerate and number of duplicate frames per second.

Uses streamlink to resolve the stream URL, ffprobe for metadata, and
ffmpeg's mpdecimate filter (running in a two-pass pipeline) for
accurate duplicate-frame detection even with lossy video codecs.

Usage:
    python twitch_dupe_detect.py https://www.twitch.tv/channel
    python twitch_dupe_detect.py https://www.twitch.tv/channel --duration 15
    python twitch_dupe_detect.py https://www.twitch.tv/channel --quality 1080p60
    python twitch_dupe_detect.py https://www.twitch.tv/channel --no-scaling
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import threading
import time


# ── helpers ──────────────────────────────────────────────────────────────


def plural(n: int, word: str) -> str:
    """Return a correctly pluralised string, e.g. '3 frames'."""
    return f"{n} {word}{'s' if n != 1 else ''}"


def fmt_seconds(s: float) -> str:
    """Format seconds to a human-friendly string."""
    if s <= 0:
        return "0s"
    if s < 1:
        return f"{s * 1000:.0f} ms"
    return f"{s:.1f}s"


def bar(n: int, max_n: int, width: int = 24) -> str:
    """Render a minimal horizontal bar."""
    if max_n <= 0:
        return "░" * width
    filled = min(int(n / max_n * width), width)
    return "█" * filled + "░" * (width - filled)


# ── dependency checks ────────────────────────────────────────────────────


DEPENDENCIES = {
    "ffmpeg": "brew install ffmpeg  |  apt install ffmpeg",
    "ffprobe": "brew install ffmpeg  |  apt install ffmpeg",
    "streamlink": "brew install streamlink  |  pip install streamlink",
}


def check_dependencies() -> None:
    """Exit with a helpful message if a required tool is missing."""
    missing: list[str] = []
    for cmd in DEPENDENCIES:
        if shutil.which(cmd) is None:
            missing.append(cmd)

    if missing:
        print("❌ Missing required tools:")
        for cmd in missing:
            print(f"   {cmd}   →   {DEPENDENCIES[cmd]}")
        sys.exit(1)


# ── stream URL resolution ────────────────────────────────────────────────


def resolve_stream_url(twitch_url: str, quality: str = "best") -> str:
    """
    Use streamlink to extract a direct HLS stream URL.

    Quality can be a streamlink quality name: best, 1080p60, 720p60,
    480p30, 360p30, 160p30, or audio_only.
    """
    print(f"🌐 Resolving stream URL (quality: {quality}) …  ", end="", flush=True)
    try:
        result = subprocess.run(
            [
                "streamlink",
                "--stream-url",
                twitch_url,
                quality,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        url = result.stdout.strip()
        if not url:
            print("✗")
            print("Error: No stream URL returned — stream may be offline.")
            sys.exit(1)
        print("✓")
        return url
    except subprocess.TimeoutExpired:
        print("✗")
        print("Error: Timed out resolving stream URL.")
        sys.exit(1)
    except subprocess.CalledProcessError as exc:
        print("✗")
        print(f"Error resolving stream: {exc.stderr.strip() or exc}")
        sys.exit(1)


# ── stream probing ───────────────────────────────────────────────────────


StreamInfo = tuple[int, int, float, str]  # width, height, fps, codec


def probe_stream(stream_url: str) -> StreamInfo:
    """Return (width, height, fps, codec) from ffprobe."""
    print(f"🔍 Probing stream …  ", end="", flush=True)
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "quiet",
                "-select_streams", "v:0",
                "-show_entries",
                "stream=width,height,r_frame_rate,avg_frame_rate,codec_name",
                "-of", "json",
                stream_url,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        data = json.loads(result.stdout)
        streams = data.get("streams", [])
        if not streams:
            raise ValueError("No video stream found")

        s = streams[0]
        width = s.get("width", 0)
        height = s.get("height", 0)
        codec = s.get("codec_name", "?")

        # ffprobe reports framerate as "num/den"
        fps = 0.0
        for key in ("avg_frame_rate", "r_frame_rate"):
            raw = s.get(key, "0/1")
            if "/" in raw:
                try:
                    num, den = raw.split("/")
                    fps = int(num) / int(den)
                except (ValueError, ZeroDivisionError):
                    continue
                if fps > 0:
                    break

        if fps <= 0:
            fps = 30.0  # sensible fallback

        print("✓")
        return width, height, fps, codec

    except Exception as exc:
        print("✗")
        print(f"Warning: Could not probe stream ({exc}), using defaults.")
        return 1920, 1080, 30.0, "?"


# ── mpdecimate sensitivity presets ──────────────────────────────────────

# Presets map name → (hi, lo, frac)
#   hi   = max per-8×8-block diff before frame is kept (default 768)
#   lo   = threshold to count a block as "changed" (default 320)
#   frac = max fraction of changed blocks tolerated (default 0.33)
# Higher values = more aggressive (detect more near-duplicates).

SENSITIVITY_PRESETS: dict[str, tuple[int, int, float]] = {
    "very-low":   (128,   64,  0.05),   # only exact / near-exact
    "low":        (384,  160,  0.15),   # conservative
    "medium":     (768,  320,  0.33),   # ffmpeg default
    "high":       (2048, 1024, 0.50),   # aggressive
    "very-high":  (4096, 2048, 0.70),   # very aggressive
}


# ── duplicate-frame analysis ─────────────────────────────────────────────


AnalysisResult = dict[
    str, int | float | list[tuple[int, int]] | tuple[int, int] | None
]


def _count_frames_no_dupe(
    stream_url: str,
    duration: int,
    width: int,
    height: int,
    frame_bytes: int,
) -> int:
    """Quick pass: count total frames (no duplicate detection)."""
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-i", stream_url,
        "-t", str(duration),
        "-vf", f"scale={width}:{height},format=gray",
        "-f", "rawvideo",
        "-pix_fmt", "gray",
        "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    total_bytes = 0
    while True:
        raw = proc.stdout.read(65536)  # type: ignore[union-attr]
        if not raw:
            break
        total_bytes += len(raw)
    count = total_bytes // frame_bytes
    proc.stdout.close()  # type: ignore[union-attr]
    proc.wait()
    return count


def analyse_duplicates(
    stream_url: str,
    duration: int,
    source_width: int,
    source_height: int,
    stream_fps: float = 30.0,
    scale: bool = True,
    mpdecimate_params: tuple[int, int, float] = SENSITIVITY_PRESETS["low"],
) -> AnalysisResult:
    """
    Analyse a video stream for duplicate frames using FFmpeg's mpdecimate
    filter, which detects near-duplicate frames at the decoded pixel level.

    Strategy:
      1. Quick first pass – count total decoded frames via rawvideo pipe.
      2. Second pass – pipe frames through mpdecimate to let it drop
         near-duplicates, and parse showinfo stderr for PTS timestamps.
      3. From the PTS gaps we derive the number of duplicate frames per
         second that would have fallen between surviving frames.
    """
    # ── choose analysis dimensions ──────────────────────────────────
    if scale and source_width > 0 and source_height > 0:
        MAX_DIM = 320
        if source_width > source_height:
            aw = MAX_DIM
            ah = int(source_height * (MAX_DIM / source_width))
        else:
            ah = MAX_DIM
            aw = int(source_width * (MAX_DIM / source_height))
        aw = aw // 2 * 2  # keep even
        ah = ah // 2 * 2
        frame_bytes = aw * ah
    else:
        aw, ah = source_width, source_height
        frame_bytes = aw * ah if aw > 0 and ah > 0 else 1920 * 1080

    label = f"{aw}×{ah} gray" if scale else f"{source_width}×{source_height} gray (no scaling)"
    print(f"⚙  Counting total frames @ {label} …")
    total_frames = _count_frames_no_dupe(stream_url, duration, aw, ah, frame_bytes)
    if total_frames == 0:
        print("  No frames received — stream may be offline.")
        sys.exit(1)
    actual_fps = total_frames / duration
    print(f"   → {total_frames} frames ({actual_fps:.2f} fps)")

    # ── second pass: mpdecimate + showinfo ────────────────────
    print(f"⚙  Detecting duplicates with mpdecimate @ {label} …")

    mp_hi, mp_lo, mp_frac = mpdecimate_params
    vf = f"mpdecimate=hi={mp_hi}:lo={mp_lo}:frac={mp_frac}:max=0,scale={aw}:{ah},format=gray,showinfo"

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "info",
        "-i", stream_url,
        "-t", str(duration),
        "-vf", vf,
        "-f", "rawvideo",
        "-pix_fmt", "gray",
        "-",
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # Thread: stream stderr looking for pts_time from showinfo
    pts_times: list[float] = []
    _stop = False

    def read_stderr() -> None:
        pattern = re.compile(r"pts_time:([\d.]+)")
        # Read in chunks rather than lines so we don't hold up the pipe
        buf = b""
        while not _stop:
            chunk = proc.stderr.read(4096)  # type: ignore[union-attr]
            if not chunk:
                break
            buf += chunk
            # find all matches in the accumulated buffer
            for m in pattern.finditer(buf.decode(errors="replace")):
                pts_times.append(float(m.group(1)))
            # keep the last partial line for the next read
            buf = buf.split(b'\n')[-1]

    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stderr_thread.start()

    # Main thread: count surviving frames from stdout
    kept_frames = 0
    t_start = time.perf_counter()
    while True:
        raw = proc.stdout.read(frame_bytes)  # type: ignore[union-attr]
        if not raw or len(raw) < frame_bytes:
            break
        kept_frames += 1

    _stop = True
    proc.stdout.close()  # type: ignore[union-attr]
    proc.wait()
    stderr_thread.join(timeout=5.0)
    proc.stderr.close()  # type: ignore[union-attr]

    elapsed = time.perf_counter() - t_start

    # ── calculate duplicates ───────────────────────────────────
    duplicates = total_frames - kept_frames
    unique_frames = kept_frames

    # ── per-second breakdown from PTS gaps ─────────────────────
    dupe_buckets: dict[int, int] = {}
    # Sort pts_times in case they arrive out of order
    pts_times.sort()

    for i in range(len(pts_times) - 1):
        pt1 = pts_times[i]
        pt2 = pts_times[i + 1]
        gap = pt2 - pt1
        if gap <= 0:
            continue
        expected_in_gap = round(gap * stream_fps)
        dupes_in_gap = max(0, expected_in_gap - 1)
        sec = int(pt1)
        dupe_buckets[sec] = dupe_buckets.get(sec, 0) + dupes_in_gap

    dupes_per_sec = sorted(dupe_buckets.items())

    # Surface any ffmpeg warnings
    if proc.returncode != 0:
        stderr_out = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        if stderr_out:
            print(f"  ⚠  ffmpeg warning: {stderr_out[:200].strip()}")

    return {
        "total_frames": total_frames,
        "duplicates": duplicates,
        "unique_frames": unique_frames,
        "actual_fps": actual_fps,
        "dupes_per_second": dupes_per_sec,
        "analysis_time": elapsed,
    }


# ── result rendering ─────────────────────────────────────────────────────


def render_results(
    results: AnalysisResult,
    stream_info: StreamInfo,
    duration: int,
) -> None:
    """Pretty-print the analysis results to the terminal."""
    total_frames = results["total_frames"]
    dupe_count = results["duplicates"]
    unique = results["unique_frames"]
    actual_fps = results["actual_fps"]
    dupes_per_sec: list[tuple[int, int]] = results["dupes_per_second"]  # type: ignore[assignment]
    analysis_time = results["analysis_time"]
    stream_w, stream_h, stream_fps, codec = stream_info

    dupe_pct = (max(dupe_count, 0) / max(total_frames, 1)) * 100
    avg_dupes = max(dupe_count, 0) / duration if duration > 0 else 0.0

    # Clamp negative (should not happen, but guards against counting drift)
    display_dupes = max(dupe_count, 0)
    display_unique = max(unique, 0)

    print()
    print("╔════════════════════════════════════════════════╗")
    print("║          📊  DUPLICATE FRAME REPORT           ║")
    print("╚════════════════════════════════════════════════╝")
    print()

    # ── stream info ───────────────────────────────────────────
    print(f"  Stream")
    print(f"    Resolution   {stream_w}×{stream_h}")
    print(f"    Codec        {codec}")
    print(f"    Framerate    {stream_fps:.2f} fps")
    print()

    # ── frame analysis ────────────────────────────────────────
    print(f"  Analysis")
    print(f"    Duration        {fmt_seconds(duration)}")
    print(f"    Processing      {fmt_seconds(analysis_time)} "
          f"({total_frames / max(analysis_time, 0.001):.0f} fr/s)")
    print(f"    Total frames    {total_frames}")
    print(f"    Actual framerate  {actual_fps:.2f} fps")
    print()

    # ── duplicate summary ─────────────────────────────────────
    print(f"  Duplicates")
    print(f"    Total          {display_dupes}  ({dupe_pct:.1f}% of frames)")
    print(f"    Unique frames  {display_unique}")
    print(f"    Avg dupes/s    {avg_dupes:.2f}")
    print()

    # ── per-second breakdown ──────────────────────────────────
    if dupes_per_sec:
        max_dupes = max(c for _, c in dupes_per_sec)
        n_seconds = max(duration, dupes_per_sec[-1][0] + 1)

        print(f"  📈  Dupes per second  (max {max_dupes} in one second)")
        print(f"  ─{'─' * 38}")
        for sec, count in dupes_per_sec:
            label = f"s {sec:2d}"
            bar_str = bar(count, max_dupes, width=24)
            print(f"    {label}  {bar_str}  {count}")
        print()

    # ── quality assessment ─────────────────────────────────────
    # Thresholds tightened per user feedback: >10 dupes should raise concern
    # For a 5s @ 60fps test (300 frames):
    #   <1 dupe (0.3%)  → Excellent
    #   1-5 dupes       → Good
    #   6-14 dupes      → Fair  (10+ dupes lands here → concern)
    #   15+ dupes (5%+) → Poor
    if dupe_pct < 0.5:
        rating = "🟢  Excellent — very few duplicates"
    elif dupe_pct < 2:
        rating = "🟡  Good — minor duplicate frames"
    elif dupe_pct < 5:
        rating = "🟠  Fair — noticeable duplicates"
    else:
        rating = "🔴  Poor — many duplicate frames (possible stream issues)"

    print(f"  {rating}")
    print()


# ── entry point ──────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="twitch_dupe_detect",
        description=(
            "Analyse a Twitch livestream for framerate and duplicate frames."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s https://www.twitch.tv/xlr8\n"
            "  %(prog)s https://www.twitch.tv/xlr8 --duration 15\n"
            "  %(prog)s https://www.twitch.tv/xlr8 --quality 1080p60\n"
            "  %(prog)s https://www.twitch.tv/xlr8 --no-scaling\n"
        ),
    )
    parser.add_argument(
        "url",
        help="Twitch livestream URL (e.g. https://www.twitch.tv/xlr8)",
    )
    parser.add_argument(
        "--duration", "-t",
        type=int,
        default=10,
        help="Seconds of stream to analyse (3–60, default 10)",
    )
    parser.add_argument(
        "--quality", "-q",
        type=str,
        default="best",
        help=(
            "Stream quality (default: best). "
            "Common values: 1080p60, 720p60, 480p30, 360p30, 160p30, "
            "audio_only. Run 'streamlink <URL>' without --stream-url "
            "to list available qualities for a channel."
        ),
    )
    parser.add_argument(
        "--sensitivity", "-s",
        type=str,
        default="low",
        choices=list(SENSITIVITY_PRESETS.keys()),
        help=(
            "mpdecimate duplicate detection sensitivity (default: low). "
            "Higher sensitivity detects more near-duplicate frames. "
            "Choices: " + ", ".join(SENSITIVITY_PRESETS.keys())
        ),
    )
    parser.add_argument(
        "--no-scaling",
        action="store_true",
        help="Analyse at full resolution (slower, more accurate)",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    duration = max(3, min(args.duration, 60))

    check_dependencies()

    print()
    print(f"  🎬  {args.url}")
    print(f"  ⏱   {plural(duration, 'second')}")
    print()

    stream_url = resolve_stream_url(args.url, quality=args.quality)
    stream_info = probe_stream(stream_url)

    mpdecimate_params = SENSITIVITY_PRESETS[args.sensitivity]

    print(f"  🎛   Sensitivity: {args.sensitivity} "
          f"(hi={mpdecimate_params[0]}, lo={mpdecimate_params[1]}, "
          f"frac={mpdecimate_params[2]})")
    print()

    results = analyse_duplicates(
        stream_url=stream_url,
        duration=duration,
        source_width=stream_info[0],
        source_height=stream_info[1],
        stream_fps=stream_info[2],
        scale=not args.no_scaling,
        mpdecimate_params=mpdecimate_params,
    )

    render_results(results, stream_info, duration)


if __name__ == "__main__":
    main()
