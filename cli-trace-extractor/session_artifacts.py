"""Combine a CLI's per-session files into the copies a run directory carries
(session.jsonl/debug.txt for Claude Code, rollout.jsonl for Codex,
transcript_full.jsonl for Antigravity, session.jsonl for Muse Code), keep them
fresh while the run is live, and describe each Claude Code session or Codex
thread in trace.json's summary.sessions."""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, NamedTuple, Optional

import orjson

# How much of a file's head is scanned for its first timestamp.
_HEAD_LINES = 50
FIRST_PROMPT_CHARS = 200
_WINDOW = 65536
# How often the live mirror refreshes the run directory's copies.
MIRROR_INTERVAL_SECS = 30.0
# Where the CLIs write their own session files inside the redirected dirs.
_SESSION_GLOB = "projects/*/*.jsonl"
_DEBUG_GLOB = "debug/*.txt"
_ROLLOUT_GLOBS = ("sessions/**/rollout-*.jsonl", "archived_sessions/**/rollout-*.jsonl")
_TRANSCRIPT_GLOB = "brain/*/.system_generated/logs/transcript_full.jsonl"
# Muse writes a session's log at YYYY/MM/DD/<session id>/session.jsonl under its
# sessions dir; an id is used as a path component only when it looks like one.
_MUSE_SESSION_GLOB = "*/*/*/{sid}/session.jsonl"
MUSE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

# Every summary.sessions entry carries these keys; the proxy logger fills the
# turn-derived ones, enrich_trace_sessions the file-derived ones. For Codex a
# session is a thread and its file the rollout.
SESSION_FIELDS = {
    "id": None, "order": None, "turns": 0, "first_turn_at": None, "last_turn_at": None, "output_tokens": 0,
    "first_user_message": None, "in_trace": False, "jsonl_present": None, "started_at": None, "ended_at": None,
    "lines": None, "prompts": None, "first_prompt": None, "title": None, "started_before_run": False, "source": None,
}
# Codex's hidden title-generation request opens a short-lived thread of its
# own; turns that carry this prompt are recorded with request_class
# thread_title and never count as a thread.
CODEX_THREAD_TITLE_PROMPT = "Generate a concise, single-line task title"


def parse_ts(value) -> Optional[float]:
    """Epoch of an ISO timestamp; naive strings are local time, as the trace writes them."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _local_iso(epoch: float) -> str:
    """Local-time ISO string, the convention used throughout trace.json."""
    return datetime.fromtimestamp(epoch).isoformat()


def replace_file(tmp: Path, dst: Path) -> None:
    """os.replace with a short retry: on Windows a scanner or viewer holding
    dst makes the rename fail for a moment."""
    for attempt in range(5):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def write_bytes_atomic(dst: Path, data: bytes) -> None:
    """Write through a temp file and replace_file so readers never see a
    partial dst; the temp file is removed if the write fails."""
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        tmp.write_bytes(data)
        replace_file(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def session_start(path: Path) -> float:
    """Epoch of the first timestamped line, else the file's mtime."""
    try:
        with open(path, "rb") as f:
            for _ in range(_HEAD_LINES):
                line = f.readline()
                if not line:
                    break
                try:
                    ts = parse_ts(orjson.loads(line).get("timestamp"))
                except Exception:
                    continue
                if ts is not None:
                    return ts
    except OSError:
        pass
    return path.stat().st_mtime


def session_files(config_dir: Path) -> list[Path]:
    """Claude Code session logs under config_dir, oldest session first."""
    return sorted(config_dir.glob(_SESSION_GLOB), key=lambda p: (session_start(p), p.name))


def _rotation(path: Path) -> int:
    """Sort key putting a rotated debug log (<session-uuid>.N.txt, the older
    part) before the live <session-uuid>.txt."""
    parts = path.name.split(".")
    return -int(parts[1]) if len(parts) == 3 and parts[1].isdigit() else 0


def debug_files(config_dir: Path, session_order: list[Path]) -> list[Path]:
    """Debug logs (debug/<session-uuid>.txt, preceded by the rotated
    <session-uuid>.N.txt parts Claude Code leaves once a log passes 10 MiB)
    in the same order as their sessions; logs without a matching session
    follow by mtime."""
    by_id: dict[str, list[Path]] = {}
    for p in config_dir.glob(_DEBUG_GLOB):
        by_id.setdefault(p.name.split(".")[0], []).append(p)
    ordered = [p for s in session_order for p in sorted(by_id.pop(s.stem, []), key=_rotation)]
    rest = [p for paths in by_id.values() for p in paths]
    return ordered + sorted(rest, key=lambda p: p.stat().st_mtime)


def _complete_length(path: Path) -> int:
    """Bytes up to and including the file's last newline (0 when it has none),
    so a line still being written is left out of an interim copy."""
    end = path.stat().st_size
    with open(path, "rb") as f:
        while end > 0:
            start = max(0, end - _WINDOW)
            f.seek(start)
            cut = f.read(end - start).rfind(b"\n")
            if cut >= 0:
                return start + cut + 1
            end = start
    return 0


def combine(srcs: list[Path], dst: Path, complete_lines_only: bool = False) -> bool:
    """Concatenate srcs into dst, each source newline-terminated. Written to a
    temp file and renamed so readers never see a partial dst; the temp file is
    removed if the write fails. Returns False when there are no sources."""
    if not srcs:
        return False
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        with open(tmp, "wb") as out:
            for src in srcs:
                length = _complete_length(src) if complete_lines_only else src.stat().st_size
                if length == 0:
                    continue
                with open(src, "rb") as f:
                    remaining = length
                    last = b""
                    while remaining > 0:
                        chunk = f.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        out.write(chunk)
                        remaining -= len(chunk)
                        last = chunk[-1:]
                if last and last != b"\n":
                    out.write(b"\n")
        replace_file(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return True


def _remove_stale(run_dir: Path, pattern: str) -> None:
    """Best-effort removal of copies an older extractor left in run_dir."""
    for old in run_dir.glob(pattern):
        try:
            old.unlink()
        except OSError:
            pass


def write_claude_artifacts(config_dir: Path, run_dir: Path, final: bool = True) -> None:
    """Write run_dir/session.jsonl and run_dir/debug.txt from config_dir.
    Interim writes (final=False) drop a trailing partial line. Each file is
    written on its own; a failure is raised after both were attempted."""
    sessions = session_files(config_dir)
    targets = (
        (sessions, "session.jsonl", "session_[0-9]*.jsonl"),
        (debug_files(config_dir, sessions), "debug.txt", "debug_[0-9]*.txt"),
    )
    errors = []
    for srcs, name, stale in targets:
        try:
            if combine(srcs, run_dir / name, complete_lines_only=not final):
                # Numbered copies left by a run recorded before the files were combined.
                _remove_stale(run_dir, stale)
        except Exception as e:
            errors.append(f"{name}: {e}")
    if errors:
        raise OSError("; ".join(errors))


def _signature(paths: list[Path]) -> tuple:
    """Size and mtime of every source file, to tell whether a refresh is needed."""
    stats = [(str(p), p.stat()) for p in paths]
    return tuple(sorted((name, st.st_size, st.st_mtime_ns) for name, st in stats))


def claude_source_signature(config_dir: Path) -> tuple:
    return _signature(list(config_dir.glob(_SESSION_GLOB)) + list(config_dir.glob(_DEBUG_GLOB)))


def codex_rollouts(codex_home: Path) -> list[Path]:
    """Codex's rollouts, sessions/YYYY/MM/DD/rollout-*.jsonl, oldest thread
    first (session_start order, like Claude Code's sessions); `codex archive`
    moves one to archived_sessions/, where it still belongs to the run."""
    return sorted((p for pattern in _ROLLOUT_GLOBS for p in codex_home.glob(pattern)), key=lambda p: (session_start(p), p.name))


def _write_copies(srcs: list[Path], run_dir: Path, stem: str, final: bool) -> None:
    """Write srcs into run_dir as <stem>.jsonl, or <stem>_1.jsonl, <stem>_2.jsonl,
    ... when there are several. Stale <stem>*.jsonl copies outside the current
    set are removed best effort. Interim writes (final=False) drop a trailing
    partial line. Nothing happens without sources."""
    if not srcs:
        return
    targets = {f"{stem}.jsonl": srcs[0]} if len(srcs) == 1 else {f"{stem}_{i}.jsonl": p for i, p in enumerate(srcs, 1)}
    for name, src in targets.items():
        combine([src], run_dir / name, complete_lines_only=not final)
    for stale in run_dir.glob(f"{stem}*.jsonl"):
        if stale.name not in targets:
            try:
                stale.unlink()
            except OSError:
                pass


def write_codex_artifacts(codex_home: Path, run_dir: Path, final: bool = True) -> None:
    """Write run_dir/rollout.jsonl from codex_home: every rollout of the run,
    oldest thread first, each thread's lines contiguous. Interim writes
    (final=False) drop a trailing partial line."""
    if combine(codex_rollouts(codex_home), run_dir / "rollout.jsonl", complete_lines_only=not final):
        # Numbered copies left by a run recorded before the rollouts were combined.
        _remove_stale(run_dir, "rollout_[0-9]*.jsonl")


def codex_source_signature(codex_home: Path) -> tuple:
    return _signature(codex_rollouts(codex_home))


def transcript_started(path: Path) -> Optional[float]:
    """Epoch of an agy transcript's first step (its created_at), None if unreadable."""
    try:
        with open(path, "rb") as f:
            for line in f:
                if line.strip():
                    return parse_ts(orjson.loads(line).get("created_at"))
    except Exception:
        pass
    return None


def agy_transcripts(agy_home: Path) -> list[Path]:
    """Each conversation's transcript_full.jsonl under agy's app data dir
    (brain/<id>/.system_generated/logs/), oldest conversation first by the
    transcript's first step, else by file mtime."""
    def _started(p: Path) -> tuple[float, str]:
        started = transcript_started(p)
        return (started if started is not None else p.stat().st_mtime, p.parents[2].name)

    return sorted(agy_home.glob(_TRANSCRIPT_GLOB), key=_started)


def write_agy_artifacts(agy_home: Path, run_dir: Path, final: bool = True) -> None:
    """Write agy's conversation transcripts into run_dir as transcript_full.jsonl,
    or transcript_full_1.jsonl, transcript_full_2.jsonl, ... when several
    conversations ran (the worker started agy more than once, or resumed),
    oldest first. agy's SQLite trajectories stay in the app data dir."""
    _write_copies(agy_transcripts(agy_home), run_dir, "transcript_full", final)


def agy_source_signature(agy_home: Path) -> tuple:
    return _signature(list(agy_home.glob(_TRANSCRIPT_GLOB)))


def muse_trace_sessions(run_dir: Path) -> tuple[list[str], dict[str, str]]:
    """The Muse sessions a run's trace recorded: the main session ids
    (summary.sessions[].id, in order) and every session id seen on the wire
    with the role of the agent that used it. Both empty without a readable trace."""
    try:
        trace = orjson.loads((run_dir / "trace.json").read_bytes())
        sessions = sorted(trace["summary"]["sessions"], key=lambda s: s.get("order") or 0)
        turns = trace.get("turns") or []
    except Exception:
        return [], {}
    main_ids = [str(s.get("id")) for s in sessions if MUSE_SESSION_ID_RE.match(str(s.get("id") or ""))]
    roles: dict[str, str] = {}
    for t in turns:
        req = t.get("request") if isinstance(t, dict) and isinstance(t.get("request"), dict) else {}
        sid = str(req.get("session_id") or "")
        if MUSE_SESSION_ID_RE.match(sid):
            roles.setdefault(sid, req.get("agent_role") or "")
    return main_ids, roles


def muse_session_logs(sessions_dir: Path, main_ids: list[str]) -> list[Path]:
    """The session log of each main session, in the trace's session order."""
    return [p for sid in main_ids for p in sorted(sessions_dir.glob(_MUSE_SESSION_GLOB.format(sid=sid)))]


def write_muse_artifacts(sessions_dir: Path, run_dir: Path, final: bool = True) -> None:
    """Write the session log of each session the run's trace recorded into
    run_dir as session.jsonl, or session_1.jsonl, session_2.jsonl, ... when
    the worker ran Muse more than once. The agents' logs nested under a
    session stay in sessions_dir (zip_muse_subagent_logs bundles them)."""
    _write_copies(muse_session_logs(sessions_dir, muse_trace_sessions(run_dir)[0]), run_dir, "session", final)


def muse_source_signature(sessions_dir: Path, run_dir: Path) -> tuple:
    """The main session ids the trace names (they decide which logs are copied)
    and the state of those logs."""
    main_ids = muse_trace_sessions(run_dir)[0]
    return (tuple(main_ids), _signature(muse_session_logs(sessions_dir, main_ids)))


class ArtifactMirror:
    """Daemon thread that calls `write` every `interval` seconds while the run
    is live, but only when `signature` changed, so the run directory holds a
    recent copy of the CLI's files even if the extractor dies before shutdown.
    A failing tick is reported once and retried next time. `heartbeat`, when
    given, runs every tick (used to keep the run's lock file fresh)."""

    def __init__(self, write: Callable[[], None], signature: Callable[[], tuple], interval: float = MIRROR_INTERVAL_SECS,
                 heartbeat: Optional[Callable[[], None]] = None):
        self._write, self._signature, self._interval, self._heartbeat = write, signature, interval, heartbeat
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="artifact-mirror", daemon=True)
        self._last: Optional[tuple] = None
        self._failed = False

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Returns once any tick in flight has finished."""
        self._stop.set()
        self._thread.join()

    def tick(self) -> bool:
        """Refresh if any source changed; returns whether a write happened."""
        try:
            current = self._signature()
            if current == self._last:
                return False
            self._write()
            self._last = current
            self._failed = False
            return True
        except Exception as e:
            if not self._failed:
                print(f"WARNING: live copy of the CLI's files failed (will retry): {e}")
            self._failed = True
            return False

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if self._heartbeat is not None:
                self._heartbeat()
            self.tick()


def _prompt_text(line: dict) -> Optional[str]:
    """Text of a user prompt line; None for tool results, meta, compaction and
    transcript-only lines, interrupt markers and text starting with "<"
    (command echoes, task notifications)."""
    if line.get("type") != "user" or line.get("isMeta") or line.get("isCompactSummary") or line.get("isVisibleInTranscriptOnly"):
        return None
    content = (line.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    else:
        return None
    text = text.strip()
    if not text or text.startswith("<") or text.startswith("[Request interrupted"):
        return None
    return text


def session_facts(path: Path) -> tuple[dict, Optional[float], Optional[float]]:
    """Facts about one session file (id, time span, line count, user prompt
    count, the first prompt, the session title: the worker's custom title,
    else Claude Code's) and the start and end epochs, None when no line is
    timestamped."""
    facts = {"id": path.stem, "started_at": None, "ended_at": None, "lines": 0, "prompts": 0, "first_prompt": None, "title": None, "source": None}
    first = last = None
    ai_title = None
    with open(path, "rb") as f:
        for raw in f:
            facts["lines"] += 1
            try:
                line = orjson.loads(raw)
            except Exception:
                continue
            if not isinstance(line, dict):
                continue
            ts = parse_ts(line.get("timestamp"))
            if ts is not None:
                first = ts if first is None else first
                last = ts
            prompt = _prompt_text(line)
            if prompt is not None:
                facts["prompts"] += 1
                if facts["first_prompt"] is None:
                    facts["first_prompt"] = prompt[:FIRST_PROMPT_CHARS]
            if line.get("type") == "custom-title" and isinstance(line.get("customTitle"), str):
                facts["title"] = line["customTitle"]
            elif line.get("type") == "ai-title" and isinstance(line.get("aiTitle"), str):
                ai_title = line["aiTitle"]
    if facts["title"] is None:
        facts["title"] = ai_title
    if first is not None:
        facts["started_at"], facts["ended_at"] = _local_iso(first), _local_iso(last)
    return facts, first, last


def _rollout_prompt_text(line: dict) -> Optional[str]:
    """Text of a user prompt in a Codex rollout: a response_item message with
    role user, skipping the context items Codex injects (their text starts
    with "<", such as environment_context)."""
    payload = line.get("payload")
    if line.get("type") != "response_item" or not isinstance(payload, dict):
        return None
    if payload.get("type") != "message" or payload.get("role") != "user":
        return None
    text = " ".join(c.get("text", "") for c in payload.get("content") or [] if isinstance(c, dict) and c.get("type") == "input_text").strip()
    if not text or text.startswith("<"):
        return None
    return text


def rollout_facts(path: Path) -> tuple[dict, Optional[float], Optional[float]]:
    """Facts about one Codex rollout, shaped like session_facts: the thread id
    and source (cli, vscode, exec, subagent) from the file's first
    session_meta (a subagent's rollout replays its parent's session_meta
    further down), time span, line count, user prompt count and the first
    prompt. Codex keeps no title in the file."""
    facts = {"id": path.stem[-36:], "started_at": None, "ended_at": None, "lines": 0, "prompts": 0, "first_prompt": None, "title": None, "source": None}
    first = last = None
    meta_seen = False
    with open(path, "rb") as f:
        for raw in f:
            facts["lines"] += 1
            try:
                line = orjson.loads(raw)
            except Exception:
                continue
            if not isinstance(line, dict):
                continue
            ts = parse_ts(line.get("timestamp"))
            if ts is not None:
                first = ts if first is None else first
                last = ts
            payload = line.get("payload")
            if line.get("type") == "session_meta" and isinstance(payload, dict) and not meta_seen:
                meta_seen = True
                if isinstance(payload.get("id"), str):
                    facts["id"] = payload["id"]
                source = payload.get("source")
                if isinstance(source, dict) and source:
                    source = next(iter(source))
                facts["source"] = source if isinstance(source, str) else None
            prompt = _rollout_prompt_text(line)
            if prompt is not None:
                facts["prompts"] += 1
                if facts["first_prompt"] is None:
                    facts["first_prompt"] = prompt[:FIRST_PROMPT_CHARS]
    if first is not None:
        facts["started_at"], facts["ended_at"] = _local_iso(first), _local_iso(last)
    return facts, first, last


class CliState(NamedTuple):
    """Where a CLI keeps its own session files under the extractor dir and how
    to read them."""
    label: str
    dir_name: str
    env_var: str
    noun: str
    copies: str
    list_files: Callable[[Path], list[Path]]
    facts: Callable[[Path], tuple[dict, Optional[float], Optional[float]]]


CLI_STATE = {
    "claude": CliState("Claude Code", "claude_config", "CLAUDE_CONFIG_DIR", "session", "session.jsonl", session_files, session_facts),
    "codex": CliState("Codex", "codex_home", "CODEX_HOME", "thread", "rollout.jsonl", codex_rollouts, rollout_facts),
}


def trace_session_id(cli: str, turn: dict) -> Optional[str]:
    """The CLI session a recorded turn belongs to: Claude Code's metadata
    session id, or Codex's prompt_cache_key, which is its thread id (None
    for Codex's title-generation turns, whose thread is not a session)."""
    request = turn.get("request") or {}
    if cli == "codex":
        if request.get("request_class") == "thread_title":
            return None
        return request.get("prompt_cache_key") or None
    return (request.get("client_metadata") or {}).get("session_id")


def enrich_trace_sessions(trace_path: Path, config_dir: Path, run_started: Optional[float] = None, cli: str = "claude") -> Optional[list[dict]]:
    """Merge session-file facts into trace.json's summary.sessions: entries
    the trace has (from API turns) gain the file-derived fields and
    jsonl_present; sessions with a file but no turns are appended with turns
    0. Entries are ordered by start time; a session that started before
    run_started is flagged started_before_run (left over from an earlier run
    on the same port). Returns the entries, or None when there is no trace."""
    if not trace_path.exists():
        return None
    state = CLI_STATE[cli]
    trace = orjson.loads(trace_path.read_bytes())
    summary = trace.setdefault("summary", {})
    entries = {e.get("id"): {**SESSION_FIELDS, **e} for e in summary.get("sessions", []) if isinstance(e, dict)}
    starts: dict = {}
    for path in state.list_files(config_dir):
        facts, started, _ = state.facts(path)
        entry = entries.setdefault(facts["id"], {**SESSION_FIELDS, "id": facts["id"]})
        entry.update(facts, jsonl_present=True)
        starts[facts["id"]] = started
    for entry in entries.values():
        entry["jsonl_present"] = bool(entry["jsonl_present"])
        started = starts.get(entry["id"])
        entry["started_before_run"] = bool(run_started is not None and started is not None and started < run_started)
    # Epochs, not the local-naive strings, decide the order (a string re-parse
    # loses the DST fold).
    ordered = sorted(entries.values(), key=lambda e: starts.get(e["id"]) or parse_ts(e["first_turn_at"]) or 0.0)
    for i, entry in enumerate(ordered, 1):
        entry["order"] = i
    summary["sessions"] = ordered
    write_bytes_atomic(trace_path, orjson.dumps(trace, option=orjson.OPT_INDENT_2))
    return ordered
