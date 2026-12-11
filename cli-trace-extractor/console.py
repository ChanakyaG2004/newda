"""Terminal lines meant for the worker, shared by main.py and the proxy
loggers: live events carry a time prefix, warnings and errors a tag that is
coloured when stdout is a terminal. mitmproxy's own output is quiet by default
(see --proxy-log in main.py), so these lines are what a worker sees during a
run."""

from __future__ import annotations

import os
import sys
from datetime import datetime

_COLOURS = {"WARNING": "\033[33m", "ERROR": "\033[31m"}
_RESET = "\033[0m"
_colour_enabled: bool | None = None


def _enable_windows_vt() -> bool:
    """Turn on ANSI escape processing in a Windows console; False when that fails."""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def _use_colour() -> bool:
    global _colour_enabled
    if _colour_enabled is None:
        try:
            enabled = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        except (AttributeError, ValueError):
            enabled = False
        if enabled and os.name == "nt":
            enabled = _enable_windows_vt()
        _colour_enabled = enabled
    return _colour_enabled


def _tag(level: str) -> str:
    return f"{_COLOURS[level]}{level}{_RESET}" if _use_colour() else level


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def status(message: str, level: str | None = None) -> None:
    """One live event line: time, an optional WARNING/ERROR tag, the text."""
    prefix = f"{datetime.now():%H:%M:%S}  "
    if level:
        prefix += f"{_tag(level)}: "
    print(prefix + message, flush=True)


def warn(message: str) -> None:
    print(f"{_tag('WARNING')}: {message}", flush=True)


def error(message: str) -> None:
    print(f"{_tag('ERROR')}: {message}", flush=True)


def connect_failure(flow) -> None:
    """The proxy could not open the upstream connection a CONNECT asked for
    (DNS, VPN, network down): mitmproxy answers 502 and logs it only at info
    level, so say it here."""
    reason = flow.response.text if flow.response is not None else str(flow.error or "unknown error")
    reason = reason.split(" If you plan to redirect")[0].strip()
    status(f"could not reach {flow.request.host}:{flow.request.port} ({reason})", level="WARNING")


def turn_line(turn: dict, thinking: int | None = None, kind: str = "") -> str:
    """Describe a recorded turn: number, class, model, output and thinking
    tokens, first byte and total time; a failed turn carries its error."""
    kind_text = f" ({kind})" if kind else ""
    if turn.get("aborted"):
        return f"Turn {turn['turn']}{kind_text} failed: {turn.get('error') or 'unknown error'}"
    tokens, latency = turn["tokens"], turn["latency"]
    detail = f"{tokens['output']:,} output tokens"
    if thinking:
        detail += f" ({thinking:,} thinking)"
    timing = [f"first byte {latency['ttfb_ms'] / 1000:.1f} s"] if latency.get("ttfb_ms") else []
    # Request-to-last-byte: total_ms in the Codex turn shape, ttlt_ms in the others.
    total = latency.get("total_ms") if "total_ms" in latency else latency.get("ttlt_ms")
    if total:
        timing.append(f"total {total / 1000:.1f} s")
    line = f"Turn {turn['turn']}{kind_text} recorded, {turn['model']}: {detail}"
    return f"{line}, {', '.join(timing)}" if timing else line
