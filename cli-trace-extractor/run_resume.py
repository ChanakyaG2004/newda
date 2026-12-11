"""Reopen an earlier run: list the sessions a CLI recorded under its state
dirs (claude_config/ or codex_home/), let the worker pick one, and tell
main.py which run directory and state dir to continue in."""

from __future__ import annotations

import os
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import orjson

from console import plural
from session_artifacts import CLI_STATE, trace_session_id

# Written into the state dir at run start so a dir that was never renamed
# (crash, closed terminal) still maps to its logs/<run_id>/.
RUN_ID_MARKER = ".run_id"
# Run ids encode the run's start time, which --resume reads back.
_RUN_ID_TIME = "%Y%m%d_%H%M%S"
# Touched by the live mirror every tick; a lock younger than this means an
# extractor is still recording that run.
LOCK_NAME = ".extractor.lock"
LIVE_LOCK_SECS = 90
# How much of a session's title or first prompt a picker row shows at most,
# and at least when the terminal is narrow.
_LABEL_CHARS = 56
_LABEL_MIN_CHARS = 16


def make_run_id(started: float) -> str:
    return f"{datetime.fromtimestamp(started).strftime(_RUN_ID_TIME)}_{os.getpid()}"


def run_id_started(run_id: str) -> Optional[float]:
    """Epoch encoded in a run id, None when it has none."""
    try:
        return datetime.strptime(run_id[:15], _RUN_ID_TIME).timestamp()
    except ValueError:
        return None


def write_run_id(state_dir: Path, run_id: str) -> None:
    (state_dir / RUN_ID_MARKER).write_text(run_id)


def write_lock(run_dir: Path, port: int) -> None:
    (run_dir / LOCK_NAME).write_text(f"{os.getpid()} {port}\n")


def touch_lock(run_dir: Path) -> None:
    try:
        os.utime(run_dir / LOCK_NAME)
    except OSError:
        pass


def remove_lock(run_dir: Path) -> None:
    (run_dir / LOCK_NAME).unlink(missing_ok=True)


def live_port(run_dir: Path) -> Optional[int]:
    """Port of an extractor still recording run_dir, else None."""
    lock = run_dir / LOCK_NAME
    try:
        if time.time() - lock.stat().st_mtime > LIVE_LOCK_SECS:
            return None
        return int(lock.read_text().split()[1])
    except (OSError, IndexError, ValueError):
        return None


def _trace_turns(run_dir: Path, cli: str) -> dict[str, int]:
    """API turns per session id from the run's trace, {} when unreadable.
    Traces without summary.sessions are counted from their turns."""
    try:
        trace = orjson.loads((run_dir / "trace.json").read_bytes())
        sessions = trace.get("summary", {}).get("sessions")
        if sessions is not None:
            return {e["id"]: e["turns"] for e in sessions if isinstance(e, dict) and e.get("id")}
        counts: dict[str, int] = {}
        for t in trace.get("turns", []):
            sid = trace_session_id(cli, t)
            if sid:
                counts[sid] = counts.get(sid, 0) + 1
        return counts
    except Exception:
        return {}


def list_sessions(script_dir: Path, cli: str) -> list[dict]:
    """Every session the CLI recorded under its state dirs that can be
    resumed (a Codex subagent's thread cannot), most recently active first.
    Each entry names its state dir (config_dir), run id (None when unknown),
    run dir, API turn count, last activity epoch and the session's facts."""
    state = CLI_STATE[cli]
    entries = []
    for state_dir in sorted(d for d in (script_dir / state.dir_name).glob("*") if d.is_dir()):
        marker = state_dir / RUN_ID_MARKER
        if marker.exists():
            run_id = marker.read_text().strip() or None
        elif state_dir.name.startswith("active_"):
            run_id = None
        else:
            run_id = state_dir.name
        run_dir = script_dir / "logs" / run_id if run_id else None
        turns = _trace_turns(run_dir, cli) if run_dir else {}
        for path in state.list_files(state_dir):
            facts, started, ended = state.facts(path)
            if facts["source"] == "subagent":
                continue
            entries.append({**facts, "config_dir": state_dir, "run_id": run_id, "run_dir": run_dir, "turns": turns.get(facts["id"], 0),
                            "last_active": ended or started or 0.0})
    # Epochs, not the local-naive strings: a string sort misorders the DST fold.
    entries.sort(key=lambda e: e["last_active"], reverse=True)
    return entries


def _last_active(entry: dict) -> str:
    """When the session was last active, relative to today where that reads better."""
    last = entry["ended_at"] or entry["started_at"]
    if not last:
        return "unknown time"
    when = datetime.fromisoformat(last)
    today = datetime.now().date()
    if when.date() == today:
        day = "today"
    elif when.date() == today - timedelta(days=1):
        day = "yesterday"
    else:
        day = when.strftime("%Y-%m-%d")
    return f"{day} {when:%H:%M}"


def describe_sessions(entries: list[dict], width: Optional[int] = None) -> list[str]:
    """One aligned row per entry: last activity, title or first prompt,
    prompt and turn counts, the run it belongs to. Rows are fitted to the
    terminal width (the picker cannot wrap them) by shortening the label."""
    if width is None:
        width = shutil.get_terminal_size((120, 24)).columns
    cells = []
    for entry in entries:
        label = (entry["title"] or entry["first_prompt"] or "(no prompt yet)").replace("\n", " ")
        run = f"run {entry['run_id']}" if entry["run_id"] else f"unfinished run in {entry['config_dir'].name}"
        cells.append([_last_active(entry), label, plural(entry["prompts"] or 0, "prompt"), plural(entry["turns"], "turn"), run])
    # Three characters of pointer, four separators of three.
    fixed = max(len(row[0]) + len(row[2]) + len(row[3]) + len(row[4]) for row in cells) + 15
    budget = min(_LABEL_CHARS, max(_LABEL_MIN_CHARS, width - fixed))
    for row in cells:
        if len(row[1]) > budget:
            row[1] = row[1][:budget - 3] + "..."
    widths = [max(len(row[i]) for row in cells) for i in range(4)]
    return [f"{row[0]:<{widths[0]}}   {row[1]:<{widths[1]}}   {row[2]:>{widths[2]}}   {row[3]:>{widths[3]}}   {row[4]}" for row in cells]


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def pick_session(entries: list[dict], what: str) -> Optional[dict]:
    """Ask which session (`what`, such as "Claude Code session") to resume:
    an arrow-key list on a terminal, a numbered prompt otherwise (or without
    questionary). None when nothing was chosen."""
    if not entries:
        return None
    rows = describe_sessions(entries)
    question = f"Which {what} do you want to resume?"
    cancelled = "No session chosen; nothing resumed."
    if _interactive():
        try:
            import questionary
        except ImportError:
            questionary = None
        if questionary is not None:
            index = questionary.select(
                question, choices=[questionary.Choice(row, value=i) for i, row in enumerate(rows)],
                instruction="(arrow keys to move, Enter to choose, Ctrl+C to cancel; most recent first)", qmark="",
            ).ask(kbi_msg=cancelled)
            return None if index is None else entries[index]
    print(f"\n{question} Most recent first.\n")
    for i, row in enumerate(rows, 1):
        print(f"  {i:>2}  {row}")
    print("\nType the number and press Enter. Enter alone picks 1, the most recent. Ctrl+C cancels.")
    while True:
        try:
            answer = input("> ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print(f"\n{cancelled}")
            return None
        try:
            choice = int(answer)
        except ValueError:
            choice = 0
        if 1 <= choice <= len(entries):
            return entries[choice - 1]
        print(f"Enter a number between 1 and {len(entries)}.")


def choose_session(entries: list[dict], selector: Optional[str], what: str) -> tuple[Optional[dict], Optional[str]]:
    """Resolve the --resume value: None asks, "last" takes the most recently
    active session, anything else is a session id or a unique prefix of one.
    Returns (entry, error); both None when the worker cancelled the pick."""
    if selector is None:
        return pick_session(entries, what), None
    if selector == "last":
        return entries[0], None
    matches = [e for e in entries if e["id"] and e["id"].startswith(selector)]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, f"no recorded {what} id starts with {selector!r}; run with --resume alone to see the list."
    return None, f"{selector!r} matches {len(matches)} {what}s; give more of the id, or run with --resume alone to see the list."
