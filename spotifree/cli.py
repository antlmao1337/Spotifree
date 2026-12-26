"""Spotifree Command Prompt interface with a 24-bit light gradient text banner."""

from __future__ import annotations

import argparse
import ctypes
from pathlib import Path
import queue
import sys
import threading
from typing import Callable

from .converter import (
    ConversionCancelled,
    ConversionStage,
    ProgressEvent,
    convert_spotify_to_mp3,
)
from .spotify_meta import SpotifyLinkError

# 68-column ASCII art so it fits cleanly in standard 80-column cmd.exe windows
_BANNER_LINES = [
    r"  ____              _   _  __               ",
    r" / ___| _ __   ___ | |_(_)/ _|_ __ ___  ___ ",
    r" \___ \| '_ \ / _ \| __| | |_| '__/ _ \/ _ \ ",
    r"  ___) | |_) | (_) | |_| |  _| | |  __/  __/ ",
    r" |____/| .__/ \___/ \__|_|_| |_|  \___|\___| ",
    r"       |_|                                   ",
]

_SPINNER_FRAMES_UTF8 = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_SPINNER_FRAMES_ASCII = ("|", "/", "-", "\\")

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"

# Light pastel gradient stops (mint -> sky blue -> lavender)
_GRADIENT_STOPS = (
    (0.0, (175, 250, 212)),   # Light mint
    (0.5, (175, 230, 255)),   # Light sky blue
    (1.0, (226, 204, 255)),   # Light lavender
)


def enable_windows_ansi() -> bool:
    """Enable 24-bit ANSI escape sequences on Windows Command Prompt / terminals."""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        std_output_handle = -11
        enable_vt_processing = 0x0004
        handle = kernel32.GetStdHandle(std_output_handle)
        if handle in (0, -1):
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if not (mode.value & enable_vt_processing):
            if not kernel32.SetConsoleMode(handle, mode.value | enable_vt_processing):
                return False
        return True
    except Exception:
        return False


def _configure_utf8_stdio() -> bool:
    """Switch stdout to UTF-8 when possible; return True if UTF-8 glyphs are safe."""
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        enc = (getattr(sys.stdout, "encoding", "") or "").lower()
        return "utf" in enc
    except Exception:
        return False


def _lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def sample_light_gradient(t: float) -> tuple[int, int, int]:
    """Sample the 3-stop light pastel RGB gradient at t in [0.0, 1.0]."""
    if t <= _GRADIENT_STOPS[0][0]:
        return _GRADIENT_STOPS[0][1]
    if t >= _GRADIENT_STOPS[-1][0]:
        return _GRADIENT_STOPS[-1][1]
    for idx in range(len(_GRADIENT_STOPS) - 1):
        t0, c0 = _GRADIENT_STOPS[idx]
        t1, c1 = _GRADIENT_STOPS[idx + 1]
        if t0 <= t <= t1:
            local_t = (t - t0) / (t1 - t0)
            return _lerp_rgb(c0, c1, local_t)
    return _GRADIENT_STOPS[-1][1]


def fg_rgb(rgb: tuple[int, int, int]) -> str:
    return f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"


def colorize_gradient_line(text: str, use_color: bool = True, bold: bool = False) -> str:
    """Apply a smooth left-to-right light pastel gradient across text."""
    if not use_color or not text:
        return text
    width = max(len(text) - 1, 1)
    parts: list[str] = [_BOLD] if bold else []
    for idx, ch in enumerate(text):
        if ch == " ":
            parts.append(" ")
            continue
        rgb = sample_light_gradient(idx / width)
        parts.append(f"{fg_rgb(rgb)}{ch}")
    parts.append(_RESET)
    return "".join(parts)


def render_banner(output_dir: Path, use_color: bool = True, use_utf8: bool = True) -> str:
    """Build the Spotifree light-gradient text banner."""
    rule_char = "─" if use_utf8 else "-"
    rule = rule_char * 56
    lines: list[str] = [
        "",
        colorize_gradient_line(rule, use_color=use_color),
    ]
    max_width = max(len(line) for line in _BANNER_LINES)
    for line in _BANNER_LINES:
        padded = line.ljust(max_width)
        lines.append(colorize_gradient_line(padded, use_color=use_color, bold=True))

    subtitle = "  Spotify song link to MP3 converter"
    dest_line = f"  Save folder: {output_dir}"
    if use_color:
        lines.append(f"{fg_rgb((200, 238, 255))}{subtitle}{_RESET}")
        lines.append(f"{fg_rgb((155, 175, 195))}{dest_line}{_RESET}")
    else:
        lines.append(subtitle)
        lines.append(dest_line)
    lines.append(colorize_gradient_line(rule, use_color=use_color))
    lines.append("")
    return "\n".join(lines)


def render_progress_bar(
    percent: float | None,
    width: int = 28,
    pulse_tick: int = 0,
    use_color: bool = True,
    use_utf8: bool = True,
) -> str:
    """Render a compact visual progress bar (determinate or animated indeterminate)."""
    filled_ch = "█" if use_utf8 else "#"
    empty_ch = "░" if use_utf8 else "-"

    if percent is None:
        seg = 7
        span = width + seg
        pos = (pulse_tick % span) - seg
        chars: list[str] = []
        for idx in range(width):
            in_seg = pos <= idx < pos + seg
            if in_seg:
                if use_color:
                    rgb = sample_light_gradient(idx / max(width - 1, 1))
                    chars.append(f"{fg_rgb(rgb)}{filled_ch}")
                else:
                    chars.append(filled_ch)
            else:
                if use_color:
                    chars.append(f"{fg_rgb((80, 95, 110))}{empty_ch}")
                else:
                    chars.append(empty_ch)
        if use_color:
            chars.append(_RESET)
        return "[" + "".join(chars) + "]  ... "

    clamped = max(0.0, min(100.0, float(percent)))
    filled_count = int(round((clamped / 100.0) * width))
    chars = []
    for idx in range(width):
        if idx < filled_count:
            if use_color:
                rgb = sample_light_gradient(idx / max(width - 1, 1))
                chars.append(f"{fg_rgb(rgb)}{filled_ch}")
            else:
                chars.append(filled_ch)
        else:
            if use_color:
                chars.append(f"{fg_rgb((80, 95, 110))}{empty_ch}")
            else:
                chars.append(empty_ch)
    if use_color:
        chars.append(_RESET)
    return f"[{''.join(chars)}] {int(round(clamped)):3d}%"


def _stage_tag(stage: ConversionStage) -> str:
    mapping = {
        ConversionStage.RESOLVING: "[1/4] Spotify ",
        ConversionStage.SEARCHING: "[2/4] Search  ",
        ConversionStage.DOWNLOADING: "[3/4] Download",
        ConversionStage.CONVERTING: "[4/4] MP3     ",
        ConversionStage.TAGGING: "[4/4] Tagging ",
        ConversionStage.DONE: "[4/4] Done    ",
    }
    return mapping.get(stage, "[...] Working ")


def run_single_conversion(
    raw_link: str,
    output_dir: Path,
    use_color: bool = True,
    use_utf8: bool = True,
    converter_fn: Callable[
        [str, Path, Callable[[ProgressEvent], None], threading.Event], Path
    ] = convert_spotify_to_mp3,
) -> Path | None:
    """Run one Spotify-to-MP3 conversion with live visual terminal progress."""
    event_queue: queue.Queue[ProgressEvent] = queue.Queue()
    cancel_event = threading.Event()
    result_box: dict[str, Path | None] = {"path": None}
    done_event = threading.Event()

    def emit(event: ProgressEvent) -> None:
        event_queue.put(event)

    def worker() -> None:
        try:
            result_box["path"] = converter_fn(raw_link, output_dir, emit, cancel_event)
        except ConversionCancelled:
            emit(
                ProgressEvent(
                    stage=ConversionStage.CANCELLED,
                    percent=0.0,
                    message="Conversion cancelled",
                    detail="No incomplete files were left behind.",
                )
            )
        except SpotifyLinkError as exc:
            emit(
                ProgressEvent(
                    stage=ConversionStage.ERROR,
                    percent=0.0,
                    message="Invalid Spotify link",
                    detail=str(exc),
                )
            )
        except Exception as exc:
            emit(
                ProgressEvent(
                    stage=ConversionStage.ERROR,
                    percent=0.0,
                    message="Conversion failed",
                    detail=str(exc),
                )
            )
        finally:
            done_event.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    spinner_frames = _SPINNER_FRAMES_UTF8 if use_utf8 else _SPINNER_FRAMES_ASCII
    tick = 0
    track_announced = False
    last_line_len = 0
    current = ProgressEvent(
        stage=ConversionStage.RESOLVING,
        percent=None,
        message="Reading Spotify track info...",
        detail="",
    )
    final_event: ProgressEvent | None = None

    def clear_status_line() -> None:
        nonlocal last_line_len
        if last_line_len > 0:
            sys.stdout.write("\r" + (" " * last_line_len) + "\r")
            sys.stdout.flush()
            last_line_len = 0

    def draw_status_line(ev: ProgressEvent, frame_idx: int) -> None:
        nonlocal last_line_len
        spin = spinner_frames[frame_idx % len(spinner_frames)]
        bar = render_progress_bar(
            ev.percent,
            width=26,
            pulse_tick=frame_idx,
            use_color=use_color,
            use_utf8=use_utf8,
        )
        tag = _stage_tag(ev.stage)
        detail = ev.detail or ev.message
        if len(detail) > 36:
            detail = detail[:33] + "..."

        plain_len = len(f"  {spin} {tag}  [{'#' * 26}] 100%  {detail}")
        if use_color:
            line = (
                f"  {fg_rgb((175, 250, 212))}{spin}{_RESET} "
                f"{fg_rgb((185, 232, 255))}{tag}{_RESET}  "
                f"{bar}  "
                f"{fg_rgb((180, 195, 210))}{detail}{_RESET}"
            )
        else:
            line = f"  {spin} {tag}  {bar}  {detail}"

        pad = max(0, last_line_len - plain_len)
        sys.stdout.write("\r" + line + (" " * pad))
        sys.stdout.flush()
        last_line_len = max(last_line_len, plain_len)

    try:
        while True:
            try:
                ev = event_queue.get(timeout=0.08)
                current = ev
                if ev.track is not None and not track_announced:
                    clear_status_line()
                    track_announced = True
                    album_suffix = f" ({ev.track.album})" if ev.track.album else ""
                    if use_color:
                        print(
                            f"  {fg_rgb((175, 250, 212))}{_BOLD}Track:{_RESET} "
                            f"{fg_rgb((240, 248, 255))}{ev.track.display_name}{album_suffix}{_RESET}"
                        )
                    else:
                        print(f"  Track: {ev.track.display_name}{album_suffix}")

                if ev.stage in {
                    ConversionStage.DONE,
                    ConversionStage.ERROR,
                    ConversionStage.CANCELLED,
                }:
                    final_event = ev
                    break
            except queue.Empty:
                if done_event.is_set() and event_queue.empty():
                    break

            draw_status_line(current, tick)
            tick += 1
    except KeyboardInterrupt:
        cancel_event.set()
        clear_status_line()
        if use_color:
            print(f"  {fg_rgb((253, 224, 71))}Cancelling conversion...{_RESET}")
        else:
            print("  Cancelling conversion...")
        thread.join(timeout=5.0)
        return None

    thread.join(timeout=2.0)
    clear_status_line()

    if final_event is None:
        return result_box["path"]

    if final_event.stage == ConversionStage.DONE and final_event.output_path is not None:
        check = "✓" if use_utf8 else "[OK]"
        bar = render_progress_bar(100.0, width=26, use_color=use_color, use_utf8=use_utf8)
        if use_color:
            print(f"  {fg_rgb((134, 239, 172))}{check} [4/4] Complete{_RESET}  {bar}")
            print(
                f"  {fg_rgb((134, 239, 172))}{_BOLD}Saved MP3:{_RESET} "
                f"{fg_rgb((240, 248, 255))}{final_event.output_path}{_RESET}"
            )
        else:
            print(f"  {check} [4/4] Complete  {bar}")
            print(f"  Saved MP3: {final_event.output_path}")
        return final_event.output_path

    if final_event.stage == ConversionStage.CANCELLED:
        if use_color:
            print(f"  {fg_rgb((253, 224, 71))}Cancelled:{_RESET} {final_event.detail}")
        else:
            print(f"  Cancelled: {final_event.detail}")
        return None

    cross = "✗" if use_utf8 else "[ERR]"
    if use_color:
        print(
            f"  {fg_rgb((252, 165, 165))}{_BOLD}{cross} {final_event.message}:{_RESET} "
            f"{final_event.detail}"
        )
    else:
        print(f"  {cross} {final_event.message}: {final_event.detail}")
    return None


def main(argv: list[str] | None = None) -> int:
    """Launch the Spotifree Command Prompt interface."""
    parser = argparse.ArgumentParser(
        prog="spotifree",
        description="Convert a Spotify song link into a downloaded MP3 file.",
    )
    parser.add_argument(
        "url",
        nargs="?",
        help="Optional Spotify track link to convert immediately.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path.home() / "Downloads" / "Spotifree",
        help="Destination folder for downloaded MP3 files (default: ~/Downloads/Spotifree).",
    )
    args = parser.parse_args(argv)

    ansi_ok = enable_windows_ansi()
    utf8_ok = _configure_utf8_stdio()
    use_color = ansi_ok and sys.stdout.isatty()

    if sys.platform == "win32" and sys.stdout.isatty():
        try:
            ctypes.windll.kernel32.SetConsoleTitleW("Spotifree")
        except Exception:
            pass

    print(render_banner(args.output, use_color=use_color, use_utf8=utf8_ok))

    if args.url:
        saved = run_single_conversion(args.url, args.output, use_color=use_color, use_utf8=utf8_ok)
        print()
        return 0 if saved is not None else 1

    # Single interactive song-link prompt loop
    while True:
        try:
            if use_color:
                prompt_text = (
                    f"{fg_rgb((175, 250, 212))}{_BOLD}Spotify song link{_RESET} "
                    f"{fg_rgb((155, 175, 195))}(or 'q' to quit){_RESET}: "
                )
            else:
                prompt_text = "Spotify song link (or 'q' to quit): "
            raw_link = input(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Goodbye.")
            return 0

        if not raw_link:
            continue
        if raw_link.lower() in {"q", "quit", "exit"}:
            print("  Goodbye.")
            return 0

        print()
        run_single_conversion(raw_link, args.output, use_color=use_color, use_utf8=utf8_ok)
        print()


if __name__ == "__main__":
    raise SystemExit(main())
