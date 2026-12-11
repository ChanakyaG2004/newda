"""Unified CLI Trace Extractor - captures conversations as a JSON trace, with optional tmux-based terminal transcript (--capture-transcript)."""

import argparse
import shutil
import signal
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import orjson

from cli_utils import (
    agy_home_dir,
    build_launch_command,
    claude_settings_omitted,
    copy_to_clipboard,
    enforce_cli_version,
    enforce_min_cli_version,
    get_cert_path,
    get_cli_version,
    get_platform_info,
    intercept_args,
    is_port_free,
    muse_data_dir,
    seed_claude_append_system_prompt,
    seed_codex_config,
    write_ca_bundle,
    zip_muse_subagent_logs,
    zip_subagent_transcripts,
    VERSION,
    MODEL_REQUIRED,
    CONFIG_REQUIRED,
    CLAUDE_DEFAULT_MODEL,
    CODEX_DEFAULT_MODEL,
    GEMINI_DEFAULT_MODEL,
    ANTIGRAVITY_DEFAULT_MODEL,
    MUSE_DEFAULT_MODEL,
    CLAUDE_DEFAULT_EFFORT_LEVEL,
    CODEX_DEFAULT_REASONING_EFFORT,
    MUSE_DEFAULT_REASONING_EFFORT,
    CLAUDE_DEFAULT_PERMISSION_MODE,
    CLAUDE_PERMISSION_MODES,
)
from console import error, plural, warn
from run_resume import LIVE_LOCK_SECS, choose_session, list_sessions, live_port, make_run_id, remove_lock, run_id_started, touch_lock, write_lock, write_run_id
from session_artifacts import (CLI_STATE, ArtifactMirror, agy_source_signature, claude_source_signature, codex_rollouts, codex_source_signature,
                               enrich_trace_sessions, muse_source_signature, muse_trace_sessions, parse_ts, session_start, write_agy_artifacts,
                               write_claude_artifacts, write_codex_artifacts, write_muse_artifacts)
from transcript_capture import DEFAULT_CAPTURE_INTERVAL, TranscriptOrchestrator


def _positive_int(s: str) -> int:
    """argparse type that accepts only integers >= 1."""
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def _print_banner(
    title: str,
    platform_str: str,
    cli_name: str,
    cli_version: str | None,
    port: int,
    run_dir: Path,
    launch_cmd: str,
    clipboard_msg: str,
    transcript: TranscriptOrchestrator | None,
    claude_config_dir: Path | None,
    codex_home: Path | None = None,
    agy_home: Path | None = None,
    resume_note: str = "",
) -> None:
    sep = "=" * 70
    transcript_rows = ""
    transcript_note = ""
    if transcript is not None:
        transcript_rows = "\n".join(transcript.banner_rows()) + "\n"
        transcript_note = "  Transcript capture starts automatically when the tmux session is detected.\n"
    config_row = ""
    if claude_config_dir is not None:
        config_row = f"  Claude config:    {claude_config_dir}\n"
    if codex_home is not None:
        config_row = f"  Codex home:       {codex_home}\n"
    if agy_home is not None:
        config_row = f"  Antigravity home: {agy_home}\n"
    installed_cli_str = f"{cli_name} {cli_version}" if cli_version else f"{cli_name} (not detected)"
    print(f"""
{sep}
  {title} TRACE EXTRACTOR v{VERSION}
{sep}
  Platform:         {platform_str}
  Installed CLI:    {installed_cli_str}
  Proxy:            http://127.0.0.1:{port}
  Run dir:          {run_dir}
{config_row}{resume_note}{transcript_rows}{sep}

  Run this in your project directory {clipboard_msg}:

  {launch_cmd}

{sep}
{transcript_note}  When done: exit the CLI first, then press Ctrl+C here to save.
{sep}
""")


def _repoint_codex_threads(old_home: Path, new_home: Path) -> None:
    """Codex's thread index (state_*.sqlite) stores each rollout's absolute
    path, so after the home is renamed `codex resume` cannot find the thread.
    Rewrite the old home prefix to the new one."""
    old, new = str(old_home), str(new_home)
    for db in new_home.glob("state_*.sqlite"):
        with sqlite3.connect(db) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'").fetchone():
                conn.execute("UPDATE threads SET rollout_path = replace(rollout_path, ?, ?), agent_path = replace(agent_path, ?, ?)",
                             (old, new, old, new))


def _repair_codex_threads(home: Path) -> None:
    """A home renamed by an extractor older than v1.45.0 (before the repoint
    above existed) still indexes its rollouts under codex_home/active_<port>/,
    so `codex resume` there fails. Repoint every stale home prefix at home."""
    present = {str(p) for p in codex_rollouts(home)}
    stale: set[str] = set()
    for db in home.glob("state_*.sqlite"):
        with sqlite3.connect(db) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'").fetchone():
                for (path,) in conn.execute("SELECT rollout_path FROM threads"):
                    # <home>/sessions/YYYY/MM/DD/rollout-*.jsonl
                    if path and path not in present and not Path(path).exists() and len(Path(path).parents) > 4:
                        stale.add(str(Path(path).parents[4]))
    for old in stale:
        if old != str(home):
            _repoint_codex_threads(Path(old), home)


def _warn_about_sessions(sessions: list[dict] | None, state_dir: Path, extractor_started: float, cli: str) -> None:
    """Point out sessions whose API traffic the proxy never saw, sessions left
    over from an earlier run on the same port, and sessions the proxy saw
    whose files are not in the state dir. A session that ended before this
    extractor started cannot have bypassed it."""
    state = CLI_STATE[cli]
    def active_since_start(ended_at) -> bool:
        ended = parse_ts(ended_at)
        return ended is None or ended >= extractor_started
    if sessions is None:
        count = sum(1 for p in state.list_files(state_dir) if active_since_start(state.facts(p)[0]["ended_at"]))
        if count:
            warn(f"{plural(count, f'{state.label} {state.noun}')} recorded but no API traffic went through the proxy")
        return
    stale = [s for s in sessions if s["started_before_run"]]
    bypassed = [s for s in sessions if not s["in_trace"] and not s["started_before_run"] and (s["prompts"] or 0) > 0 and active_since_start(s["ended_at"])]
    if stale:
        warn(f"{plural(len(stale), state.noun)} left by an earlier run on this port included in {state.copies} (flagged started_before_run)")
    for s in bypassed:
        warn(f"{state.noun} {s['id']} sent {plural(s['prompts'], 'prompt')} but no API traffic went through the proxy: {s['first_prompt']!r}")
    for s in sessions:
        if s["in_trace"] and not s["jsonl_present"]:
            warn(f"{state.noun} {s['id']} went through the proxy but no file for it is under {state_dir} (launched without the printed {state.env_var}?)")


def _trace_counts(run_dir: Path) -> tuple[int, int] | None:
    """(turns, failed turns) from the run's trace, None without a readable one."""
    try:
        summary = orjson.loads((run_dir / "trace.json").read_bytes()).get("summary", {})
        return int(summary.get("total_turns", 0)), int(summary.get("aborted_turns", 0))
    except Exception:
        return None


def _print_run_summary(run_id: str, run_dir: Path, sessions: list[dict] | None, noun: str) -> None:
    counts = _trace_counts(run_dir)
    if counts is None:
        print(f"\nRun {run_id} finished with no API traffic recorded.")
        return
    turns, failed = counts
    parts = [f"{plural(turns, 'turn')} recorded"]
    if failed:
        parts.append(f"{failed} failed")
    if sessions:
        parts.append(plural(len(sessions), noun))
    print(f"\nRun {run_id} finished: {', '.join(parts)}.")


def _print_run_artifacts(run_dir: Path, preserved_dir: Path | None, state_label: str = "state") -> None:
    """Print the run artifacts header workers use to identify files to share.

    Files are ordered most-prominent first: trace.json, transcript.txt,
    session.jsonl, rollout.jsonl and transcript_full.jsonl (then the numbered
    session_N / transcript_full_N copies), subagents.zip, debug.txt. Anything
    unrecognized is sorted to the end.
    """
    def _order_key(p: Path) -> tuple[int, str]:
        name = p.name
        if name == "trace.json": return (0, name)
        if name == "transcript.txt": return (1, name)
        if name.startswith("session") and name.endswith(".jsonl"): return (2, name)
        if name.startswith("rollout") and name.endswith(".jsonl"): return (2, name)
        if name.startswith("transcript_full") and name.endswith(".jsonl"): return (2, name)
        if name == "subagents.zip": return (3, name)
        if name.startswith("debug") and name.endswith(".txt"): return (4, name)
        return (5, name)
    files = sorted(
        (p for p in run_dir.iterdir() if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".tmp")),
        key=_order_key,
    )
    if not files:
        return
    print(f"\nFiles to share for this run ({run_dir}):")
    for p in files:
        print(f"  {p.name}")
    if preserved_dir is not None and preserved_dir.exists():
        print(f"\nRaw {state_label} kept at {preserved_dir} (not needed for sharing)")


def main():
    parser = argparse.ArgumentParser(
        description="CLI Trace Extractor - captures Claude Code, Codex CLI, Antigravity CLI, Muse Code, or Gemini CLI conversations as a JSON trace, with optional tmux-based terminal transcript",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto
  python main.py --codex --model gpt-5.5 --reasoning-effort xhigh
  python main.py --antigravity --model gemini-4-argon --effort-level high
  python main.py --antigravity --model gemini-4-argon --min-cli-version 1.3.5
  python main.py --muse --model muse-wonder-full-1.0 --reasoning-effort high
  python main.py --muse --model muse-wonder-full-1.0 --reasoning-effort high --min-cli-version 1.4.9
  python main.py --gemini --model gemini-3.1-pro-preview
  python main.py --claude --model claude-opus-4-7 --effort-level medium --permission-mode skip -p 8081 --verbose --disable-autoupdate --show-thinking-summaries
  python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto --require-cli-version 2.1.138
  python main.py --codex --model gpt-5.5 --reasoning-effort xhigh --min-cli-version 0.160.0
  python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto --no-claude-config
  python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto --capture-transcript
  python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto --capture-transcript --capture-interval 60
  python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto --resume
  python main.py --codex --model gpt-5.5 --reasoning-effort xhigh --resume last
"""
    )
    parser.add_argument("--version", "-v", action="version", version=f"cli-trace-extractor v{VERSION}")

    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--claude", action="store_true", help="Log Claude Code conversations")
    mode_group.add_argument("--codex", action="store_true", help="Log Codex CLI conversations")
    mode_group.add_argument("--antigravity", action="store_true", help="Log Antigravity CLI (agy) conversations")
    mode_group.add_argument("--muse", action="store_true", help="Log Muse Code conversations")
    mode_group.add_argument("--gemini", action="store_true", help="Log Gemini CLI conversations")

    parser.add_argument("--port", "-p", type=int, default=8080, help="Proxy port (default: 8080)")
    if MODEL_REQUIRED:
        parser.add_argument("--model", "-m", required=True, help="Model name to use")
    else:
        parser.add_argument("--model", "-m", help="Model name to use (uses CLI-specific default if not provided)")
    permission_help = (
        "Launch permission mode "
        "(skip = --dangerously-skip-permissions, auto = --permission-mode auto; agy: skip only)"
    )
    if CONFIG_REQUIRED:
        parser.add_argument("--effort-level", "-e", help="Thinking effort level for Claude (e.g., medium, high, xhigh); optional for Antigravity, passed as agy --effort")
        parser.add_argument("--reasoning-effort", "-r", help="Reasoning effort for Codex or Muse (e.g., medium, high, xhigh)")
        parser.add_argument("--permission-mode", choices=CLAUDE_PERMISSION_MODES, help=permission_help)
    else:
        parser.add_argument("--effort-level", "-e", help=f"Thinking effort level for Claude (default: {CLAUDE_DEFAULT_EFFORT_LEVEL}); optional for Antigravity, passed as agy --effort")
        parser.add_argument("--reasoning-effort", "-r", help=f"Reasoning effort for Codex (default: {CODEX_DEFAULT_REASONING_EFFORT}) or Muse (default: {MUSE_DEFAULT_REASONING_EFFORT})")
        parser.add_argument("--permission-mode", choices=CLAUDE_PERMISSION_MODES, default=CLAUDE_DEFAULT_PERMISSION_MODE, help=f"{permission_help} (default: {CLAUDE_DEFAULT_PERMISSION_MODE})")
    parser.add_argument(
        "--capture-transcript", action="store_true",
        help="Capture a tmux-based terminal transcript alongside the JSON trace. Requires tmux on PATH.",
    )
    parser.add_argument(
        "--capture-interval", type=_positive_int, default=None,
        help=f"Tmux transcript capture interval in seconds (default: {DEFAULT_CAPTURE_INTERVAL}; requires --capture-transcript).",
    )
    parser.add_argument("--verbose", action="store_true", help="Pass --verbose to Claude (shows full tool calls, results, and thinking inline). Claude only.")
    parser.add_argument("--disable-autoupdate", action="store_true", help="Stop the CLI from auto-updating during the session: sets DISABLE_AUTOUPDATER=1 on the Claude launch command, AGY_CLI_DISABLE_AUTO_UPDATE=true on the Antigravity one, MUSE_NO_AUTO_UPDATE=1 on the Muse one. Claude, Antigravity and Muse only.")
    parser.add_argument("--show-thinking-summaries", action="store_true", help="Add showThinkingSummaries:true to the Claude --settings JSON so summarized thinking text is returned in API responses (and captured in the JSON trace). Claude only.")
    parser.add_argument("--disable-thinking", action="store_true", help="Disable extended thinking for the session: sets alwaysThinkingEnabled:false and env.MAX_THINKING_TOKENS:0 in the Claude --settings JSON (the latter is the authoritative API-level force-off). Default is thinking enabled. Claude only.")
    parser.add_argument("--require-cli-version", metavar="X.Y.Z", default=None, help="Require an exact installed version of the selected CLI (claude/codex/agy/muse/gemini) before running. Prints an install command and exits 1 if the installed version doesn't match or the CLI isn't on PATH. Detection runs `<cli> --version`.")
    parser.add_argument("--min-cli-version", metavar="X.Y.Z", default=None, help="Require at least this installed version of the selected CLI (claude/codex/agy/muse/gemini) before running. Prints an install command and exits 1 if the installed version is older or the CLI isn't on PATH. Detection runs `<cli> --version`. Cannot be combined with --require-cli-version.")
    parser.add_argument("--no-claude-config", action="store_true", help="Disable the CLAUDE_CONFIG_DIR redirect. By default with --claude, the launch command sets CLAUDE_CONFIG_DIR to ./claude_config/active_<port>/ (a stable path keyed by proxy port so reusing a previously-printed launch command still works). Claude Code's session JSONLs and debug logs are written there during the run and combined in session order into ./logs/<run_id>/session.jsonl and debug.txt, refreshed every 30 s and finalized at extractor shutdown (per-subagent transcripts are bundled into subagents.zip); the runtime dir is renamed to ./claude_config/<run_id>/ at the same time so the next run starts with an empty active_<port>/. With this flag, no redirect happens and Claude Code uses the worker's regular ~/.claude/ instead. Claude only.")
    parser.add_argument("--resume", nargs="?", const=True, default=None, metavar="last|SESSION_ID", help="Reopen an earlier run instead of starting a new one. Alone, it lists the sessions recorded so far (most recently active first) and asks which one to resume; `last` takes the most recently active one; a session id, or a unique prefix of one, takes that one. The run that recorded it is reopened: trace.json and the copies of the CLI's own files continue in its logs/<run_id>/, and the printed launch command resumes the session (claude --resume <id>, codex resume <id>). Add it to the original run's options (the launch command is rebuilt from the options given now). Close any extractor still recording that run first. Claude and Codex, with their state redirect (not with --no-claude-config or --no-codex-home).")
    parser.add_argument("--proxy-log", action="store_true", help="Show mitmproxy's own output (every connection and request, info-level addon messages) for troubleshooting. By default only the extractor's status lines and mitmproxy's warnings and errors are shown.")
    parser.add_argument("--no-codex-home", action="store_true", help="Disable the CODEX_HOME redirect. By default with --codex, the launch command sets CODEX_HOME to ./codex_home/active_<port>/ (a stable path keyed by proxy port). Codex's native session rollout transcripts (sessions/**/rollout-*.jsonl) are written there during the run and combined, oldest thread first, into ./logs/<run_id>/rollout.jsonl, refreshed every 30 s and finalized at extractor shutdown; the runtime dir is renamed to ./codex_home/<run_id>/ so the next run starts with an empty active_<port>/. The redirected home is seeded with a minimal config.toml (the LLM-proxy openai_base_url). With this flag, no redirect happens and Codex uses the worker's regular ~/.codex/ instead (no transcript collection). Codex only.")
    parser.add_argument("--no-agy-home", action="store_true", help="Disable the agy app data dir redirect. By default with --antigravity, the launch command passes --app_data_dir pointing at ./agy_home/active_<port>/ (as a path relative to ~/.gemini/, which is how agy resolves it; a stable path keyed by proxy port). agy's conversation transcript (brain/<id>/.system_generated/logs/transcript_full.jsonl) is written there during the run and copied into ./logs/<run_id>/transcript_full.jsonl (transcript_full_1.jsonl, transcript_full_2.jsonl, ... if several conversations ran), refreshed every 30 s and finalized at extractor shutdown; the runtime dir is renamed to ./agy_home/<run_id>/ so the next run starts with an empty active_<port>/. With this flag, no redirect happens and agy uses the worker's regular ~/.gemini/antigravity-cli/ instead (no transcript collection). Antigravity only.")
    parser.add_argument("--agy-gemini-provider", action="store_true", help="Antigravity only. For agy connected with GEMINI_API_KEY + GOOGLE_GEMINI_BASE_URL: sets modelProvider gemini in the per-run settings.json.")
    args = parser.parse_args()

    # Validate required config flags based on selected CLI
    if CONFIG_REQUIRED:
        if args.claude and args.effort_level is None:
            parser.error("--effort-level is required for Claude")
        if args.claude and args.permission_mode is None:
            parser.error("--permission-mode is required for Claude")
        if args.antigravity and args.permission_mode == "auto":
            parser.error("--permission-mode auto is not available for --antigravity")
        if (args.codex or args.muse) and args.reasoning_effort is None:
            parser.error("--reasoning-effort is required for Codex and Muse")

    if args.verbose and not args.claude:
        parser.error("--verbose is only supported with --claude")

    if args.disable_autoupdate and not (args.claude or args.antigravity or args.muse):
        parser.error("--disable-autoupdate is only supported with --claude, --antigravity or --muse")

    if args.show_thinking_summaries and not args.claude:
        parser.error("--show-thinking-summaries is only supported with --claude")

    if args.disable_thinking and not args.claude:
        parser.error("--disable-thinking is only supported with --claude")

    if args.no_claude_config and not args.claude:
        parser.error("--no-claude-config is only supported with --claude")

    if args.no_codex_home and not args.codex:
        parser.error("--no-codex-home is only supported with --codex")

    if args.resume is not None:
        if not (args.claude or args.codex):
            parser.error("--resume is only supported with --claude or --codex")
        if args.claude and args.no_claude_config:
            parser.error("--resume needs the CLAUDE_CONFIG_DIR redirect; drop --no-claude-config")
        if args.codex and args.no_codex_home:
            parser.error("--resume needs the CODEX_HOME redirect; drop --no-codex-home")

    if args.no_agy_home and not args.antigravity:
        parser.error("--no-agy-home is only supported with --antigravity")

    if args.agy_gemini_provider and (not args.antigravity or args.no_agy_home):
        parser.error("--agy-gemini-provider is only supported with --antigravity, without --no-agy-home")

    if args.capture_interval is not None and not args.capture_transcript:
        parser.error("--capture-interval requires --capture-transcript")

    if args.min_cli_version is not None:
        if args.require_cli_version is not None:
            parser.error("--min-cli-version cannot be combined with --require-cli-version")
        if not all(part.isdigit() for part in args.min_cli_version.split(".")):
            parser.error(f"--min-cli-version expects a version like 0.160.0, got {args.min_cli_version!r}")

    # Determine which logger to use
    if args.claude:
        script_name = "claude_proxy_logger.py"
        cli_name = "claude"
        title = "CLAUDE CODE"
        default_model = CLAUDE_DEFAULT_MODEL
    elif args.codex:
        script_name = "codex_proxy_logger.py"
        cli_name = "codex"
        title = "CODEX CLI"
        default_model = CODEX_DEFAULT_MODEL
    elif args.antigravity:
        script_name = "antigravity_proxy_logger.py"
        cli_name = "agy"
        title = "ANTIGRAVITY CLI"
        default_model = ANTIGRAVITY_DEFAULT_MODEL
    elif args.muse:
        script_name = "muse_proxy_logger.py"
        cli_name = "muse"
        title = "MUSE CODE"
        default_model = MUSE_DEFAULT_MODEL
    else:
        script_name = "gemini_proxy_logger.py"
        cli_name = "gemini"
        title = "GEMINI CLI"
        default_model = GEMINI_DEFAULT_MODEL

    # Use provided model or fall back to default
    model = args.model if args.model else default_model

    if args.claude and (args.show_thinking_summaries or args.disable_thinking) and claude_settings_omitted(model):
        parser.error(f"--show-thinking-summaries and --disable-thinking are not available for {model}: it is launched without --settings")

    script_dir = Path(__file__).parent.resolve()
    script_path = script_dir / script_name

    if not script_path.exists():
        error(f"{script_name} not found in {script_dir}")
        sys.exit(1)

    if not is_port_free(args.port):
        error(f"Port {args.port} is in use. Try --port {args.port + 1}")
        sys.exit(1)

    cert_path = get_cert_path()
    if not cert_path.exists():
        error("mitmproxy certificate not found.")
        print("Run 'mitmproxy' once to generate certificates, then try again.")
        sys.exit(1)

    mitmdump_cmd = shutil.which("mitmdump")
    if not mitmdump_cmd:
        error("mitmdump not found. Install mitmproxy: pip install mitmproxy")
        sys.exit(1)

    # Gate before banner/clipboard so a failed check leaves no side effects.
    if args.require_cli_version is not None:
        err = enforce_cli_version(cli_name, args.require_cli_version)
        if err:
            print(err)
            sys.exit(1)
    if args.min_cli_version is not None:
        err = enforce_min_cli_version(cli_name, args.min_cli_version)
        if err:
            print(err)
            sys.exit(1)

    # For the banner; each proxy logger detects independently for the JSON trace.
    installed_cli_version = get_cli_version(cli_name)

    # Stable identifier for this extractor run; used as the per-run subdir name
    # under logs/ (and, post-shutdown, under claude_config/ when the Claude
    # redirect is on) so all artifacts from the same run live together and
    # concurrent runs don't collide.
    process_started = datetime.now().timestamp()
    run_id = make_run_id(process_started)

    # Per-run subdir under logs/. The proxy logger writes trace.json directly
    # here; transcript capture writes transcript.txt here; the CLI's own
    # session files are combined here (session.jsonl/debug.txt, rollout.jsonl
    # or transcript_full.jsonl) every 30 s while the run is live and at shutdown.
    # Sessions that started before run_started were left by an earlier run.
    run_started: float | None = process_started
    run_dir = script_dir / "logs" / run_id

    # --resume reopens the run that recorded the chosen session: same run id
    # and run dir (the proxy logger extends the existing trace), the state
    # dir that holds the session stays in place, and the launch command
    # resumes the session (claude --resume <id>, codex resume <id>).
    cli_state = CLI_STATE.get(cli_name)
    resume_session: str | None = None
    resume_config_dir: Path | None = None
    resume_note = ""
    if args.resume is not None:
        what = f"{cli_state.label} {cli_state.noun}"
        entries = list_sessions(script_dir, cli_name)
        if not entries:
            error(f"no {what}s found under {script_dir / cli_state.dir_name}; nothing to resume.")
            sys.exit(1)
        chosen, problem = choose_session(entries, None if args.resume is True else args.resume, what)
        if problem:
            error(problem)
            sys.exit(1)
        if chosen is None:
            sys.exit(1)
        # Checked after the pick, since the prompt may have waited a while.
        busy_port = live_port(chosen["run_dir"]) if chosen["run_dir"] else None
        if busy_port is not None:
            error(f"that run looks like it is still being recorded by an extractor on port {busy_port}. Close it (Ctrl+C) first, or wait {LIVE_LOCK_SECS} seconds if it already stopped, then rerun with --resume.")
            sys.exit(1)
        resume_session, resume_config_dir = chosen["id"], chosen["config_dir"]
        if chosen["run_id"]:
            run_id, run_dir = chosen["run_id"], chosen["run_dir"]
            run_started = run_id_started(run_id)
            origin = f"run {run_id}"
        else:
            # Every session in the adopted dir belongs to this run; the run id
            # takes the earliest session's start so a later reopen keeps
            # treating them as this run's own.
            run_id = make_run_id(min(session_start(p) for p in cli_state.list_files(resume_config_dir)))
            run_dir = script_dir / "logs" / run_id
            run_started = None
            origin = f"unfinished run in {resume_config_dir.name}, continuing as run {run_id}"
        resume_note = f"  Resuming:         {cli_state.noun} {resume_session} from {origin} ({plural(chosen['turns'], 'turn')} so far)\n"
    run_dir.mkdir(parents=True, exist_ok=True)
    # Marks the run as being recorded (kept fresh by the mirror) so --resume
    # refuses to reopen it while this extractor is alive.
    write_lock(run_dir, args.port)

    # CLAUDE_CONFIG_DIR for Claude, and CODEX_HOME for Codex below. Two paths
    # (with --resume the runtime dir is the chosen session's own dir, usually
    # already <state>/<run_id>/):
    #   runtime: claude_config/active_<port>/ — stable across runs on the same
    #     port, so reusing a previously-printed launch command still lands
    #     files in the right place. This is the path baked into the launch
    #     command text.
    #   final:   claude_config/<run_id>/ — where the runtime dir is renamed at
    #     shutdown so each run's raw state is preserved at a per-run path. The
    #     proxy logger records this path as session.claude_config_dir in JSON.
    # Default-on for --claude; --no-claude-config opts out (no redirect at all).
    claude_config_runtime: Path | None = None
    claude_config_final: Path | None = None
    if args.claude and not args.no_claude_config:
        claude_config_runtime = resume_config_dir or script_dir / "claude_config" / f"active_{args.port}"
        claude_config_runtime.mkdir(parents=True, exist_ok=True)
        claude_config_final = script_dir / "claude_config" / run_id
        write_run_id(claude_config_runtime, run_id)

    # Per-model appended system prompt, written next to the run's other
    # per-run state so the launch command can point at it.
    append_system_prompt_file: Path | None = None
    if args.claude:
        append_system_prompt_file = seed_claude_append_system_prompt(claude_config_runtime or run_dir, model)

    # Redirect CODEX_HOME to codex_home/active_<port>/ so Codex's native session
    # rollout transcripts are mirrored from there, then renamed to
    # codex_home/<run_id>/ at shutdown. Default-on for --codex; --no-codex-home opts out.
    codex_home_runtime: Path | None = None
    codex_home_final: Path | None = None
    if args.codex and not args.no_codex_home:
        codex_home_runtime = resume_config_dir or script_dir / "codex_home" / f"active_{args.port}"
        codex_home_runtime.mkdir(parents=True, exist_ok=True)
        seed_codex_config(codex_home_runtime)
        codex_home_final = script_dir / "codex_home" / run_id
        write_run_id(codex_home_runtime, run_id)
        if resume_config_dir is not None:
            try:
                _repair_codex_threads(codex_home_runtime)
            except Exception as e:
                warn(f"could not check Codex's thread index in {codex_home_runtime}: {e}")

    # Point agy's --app_data_dir at agy_home/active_<port>/ so its conversation
    # transcripts are mirrored from there, then renamed to agy_home/<run_id>/
    # at shutdown. Default-on for --antigravity; --no-agy-home opts out.
    agy_home_runtime: Path | None = None
    agy_home_final: Path | None = None
    if args.antigravity and not args.no_agy_home:
        agy_home_runtime = agy_home_dir(script_dir, args.port)
        agy_home_runtime.mkdir(parents=True, exist_ok=True)
        agy_home_final = agy_home_runtime.parent / run_id
        if args.agy_gemini_provider:
            (agy_home_runtime / "settings.json").write_text('{"modelProvider": "gemini"}\n', encoding="utf-8")

    # Muse keeps its regular data dir (no redirect); the session logs are
    # mirrored from there by the ids the trace records.
    muse_sessions_dir: Path | None = None
    if args.muse:
        muse_sessions_dir = muse_data_dir() / "muse" / "sessions"

    transcript: TranscriptOrchestrator | None = None
    if args.capture_transcript:
        try:
            transcript = TranscriptOrchestrator.create(run_dir, run_id, args.capture_interval)
        except RuntimeError as e:
            error(str(e))
            remove_lock(run_dir)
            sys.exit(1)

    system, is_wsl = get_platform_info()
    platform_str = f"{system}" + (" (WSL)" if is_wsl else "")

    # SSL_CERT_FILE replaces Muse's trust store, so on Windows it gets the
    # public roots together with the mitmproxy CA.
    launch_ca = write_ca_bundle(cert_path) if cli_name == "muse" and system == "Windows" else cert_path
    launch_cmd = build_launch_command(
        launch_ca, args.port, cli_name, model,
        effort_level=args.effort_level if (args.claude or args.antigravity) else None,
        reasoning_effort=args.reasoning_effort,
        permission_mode=args.permission_mode,
        tmux_session=transcript.tmux_session if transcript is not None else None,
        verbose=args.verbose,
        disable_autoupdate=args.disable_autoupdate,
        show_thinking_summaries=args.show_thinking_summaries,
        disable_thinking=args.disable_thinking,
        claude_config_dir=claude_config_runtime,
        codex_home=codex_home_runtime,
        append_system_prompt_file=append_system_prompt_file,
        resume_session=resume_session,
        agy_home=agy_home_runtime,
    )

    # Try to copy to clipboard
    copied = copy_to_clipboard(launch_cmd)
    clipboard_msg = "(copied to clipboard)" if copied else "(copy the command below)"

    # Banner shows the runtime path because that's where Claude Code is
    # actually writing during the session. The rename to the final path
    # happens at shutdown.
    _print_banner(title, platform_str, cli_name, installed_cli_version, args.port, run_dir, launch_cmd, clipboard_msg, transcript, claude_config_runtime, codex_home_runtime, agy_home_runtime, resume_note)

    # Start the capture thread before launching the proxy so it observes the tmux
    # session from the moment it appears.
    if transcript is not None:
        transcript.start()

    mitmdump_args = [
        mitmdump_cmd, "-p", str(args.port),
        "-s", str(script_path),
        "--set", f"latency_log_dir={run_dir}",
        "--set", f"run_id={run_id}",
    ]
    # The JSON field session.claude_config_dir records the post-rename path
    # (claude_config/<run_id>/), which is where the raw state lives after a
    # graceful shutdown — what auditors looking at the trace later care about.
    if claude_config_final is not None:
        mitmdump_args += ["--set", f"claude_config_dir={claude_config_final}"]
    # Record the --disable-thinking launch choice in the trace (session.thinking_disabled).
    # Only the Claude logger defines this option, so passing it to codex/gemini would error.
    if args.claude:
        mitmdump_args += ["--set", f"thinking_disabled={'true' if args.disable_thinking else 'false'}"]
    # Records the post-rename CODEX_HOME path as session.codex_home in the trace.
    # Only the Codex logger defines this option.
    if codex_home_final is not None:
        mitmdump_args += ["--set", f"codex_home={codex_home_final}"]
    # Records the post-rename app data dir as session.agy_home in the trace.
    # Only the Antigravity logger defines this option.
    if agy_home_final is not None:
        mitmdump_args += ["--set", f"agy_home={agy_home_final}"]
    # mitmproxy's event log (every connection and request) stays off unless
    # asked for; its warnings and errors, such as a client that does not
    # trust the certificate, still show. The addon prints the worker-facing lines.
    if not args.proxy_log:
        mitmdump_args += ["--set", "termlog_verbosity=warn", "--set", "flow_detail=0"]
    # Only the CLI's API hosts are intercepted; every other connection is
    # tunnelled untouched with the origin's certificate, so the commands the
    # CLI runs need no trust in the mitmproxy CA.
    mitmdump_args += intercept_args(cli_name)
    mitmdump_args.append("--ssl-insecure")
    proc = subprocess.Popen(mitmdump_args)

    # Keep the run directory's copies of the CLI's own files fresh while the
    # run is live, so they survive a crash or a closed terminal.
    mirror: ArtifactMirror | None = None
    if claude_config_runtime is not None:
        mirror = ArtifactMirror(lambda: write_claude_artifacts(claude_config_runtime, run_dir, final=False),
                                lambda: claude_source_signature(claude_config_runtime), heartbeat=lambda: touch_lock(run_dir))
    elif codex_home_runtime is not None:
        mirror = ArtifactMirror(lambda: write_codex_artifacts(codex_home_runtime, run_dir, final=False),
                                lambda: codex_source_signature(codex_home_runtime), heartbeat=lambda: touch_lock(run_dir))
    elif agy_home_runtime is not None:
        mirror = ArtifactMirror(lambda: write_agy_artifacts(agy_home_runtime, run_dir, final=False),
                                lambda: agy_source_signature(agy_home_runtime), heartbeat=lambda: touch_lock(run_dir))
    elif muse_sessions_dir is not None:
        mirror = ArtifactMirror(lambda: write_muse_artifacts(muse_sessions_dir, run_dir, final=False),
                                lambda: muse_source_signature(muse_sessions_dir, run_dir), heartbeat=lambda: touch_lock(run_dir))
    if mirror is not None:
        mirror.start()

    interrupted = False
    try:
        proc.wait()
    except KeyboardInterrupt:
        interrupted = True
        # A second Ctrl+C during the wait below must not skip the shutdown steps.
        # The proxy announces the stop; on a terminal it gets the same Ctrl+C.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    finally:
        # A Ctrl+C from here on must not skip the artifact write and rename below.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if mirror is not None:
            mirror.stop()
        if transcript is not None:
            transcript.stop()
    if not interrupted:
        error(f"the proxy stopped on its own (mitmdump exit code {proc.returncode}); see its message above. Nothing is being recorded.")

    # Write the copies of the CLI's own files (every session of the run, in
    # order), describe the sessions in the trace, bundle subagents.zip, then
    # rename the runtime dir to its per-run name so the next run starts with
    # an empty active_<port>/. Rename is best-effort; on failure, files remain
    # at the runtime path and the shutdown summary points there.
    preserved_dir: Path | None = claude_config_final
    sessions: list[dict] | None = None
    if claude_config_runtime is not None:
        try:
            write_claude_artifacts(claude_config_runtime, run_dir)
        except Exception as e:
            warn(f"could not write session.jsonl/debug.txt: {e}")
        try:
            sessions = enrich_trace_sessions(run_dir / "trace.json", claude_config_runtime, run_started)
            _warn_about_sessions(sessions, claude_config_runtime, process_started, "claude")
        except Exception as e:
            warn(f"could not describe the sessions in trace.json: {e}")
        try:
            zip_subagent_transcripts(claude_config_runtime, run_dir)
        except Exception as e:
            warn(f"could not bundle subagent transcripts: {e}")
        # Already in place for a reopened run.
        if claude_config_runtime != claude_config_final:
            try:
                claude_config_runtime.rename(claude_config_final)
            except OSError as e:
                warn(f"could not rename {claude_config_runtime} -> {claude_config_final}: {e}")
                preserved_dir = claude_config_runtime
    if codex_home_runtime is not None:
        preserved_dir = codex_home_final
        try:
            write_codex_artifacts(codex_home_runtime, run_dir)
        except Exception as e:
            warn(f"could not write rollout.jsonl: {e}")
        try:
            sessions = enrich_trace_sessions(run_dir / "trace.json", codex_home_runtime, run_started, cli="codex")
            _warn_about_sessions(sessions, codex_home_runtime, process_started, "codex")
        except Exception as e:
            warn(f"could not describe the threads in trace.json: {e}")
        # Already in place for a reopened run.
        if codex_home_runtime != codex_home_final:
            try:
                codex_home_runtime.rename(codex_home_final)
            except OSError as e:
                warn(f"could not rename {codex_home_runtime} -> {codex_home_final}: {e}")
                preserved_dir = codex_home_runtime
            else:
                try:
                    _repoint_codex_threads(codex_home_runtime, codex_home_final)
                except Exception as e:
                    warn(f"could not update Codex's thread index for {codex_home_final}: {e}")
    if agy_home_runtime is not None:
        preserved_dir = agy_home_final
        try:
            write_agy_artifacts(agy_home_runtime, run_dir)
        except Exception as e:
            warn(f"could not write the transcript copies: {e}")
        try:
            agy_home_runtime.rename(agy_home_final)
        except OSError as e:
            warn(f"could not rename {agy_home_runtime} -> {agy_home_final}: {e}")
            preserved_dir = agy_home_runtime
    # Muse keeps its regular data dir; the session log of each session the trace
    # recorded is copied from there and the logs of the agents it ran bundled.
    if muse_sessions_dir is not None:
        try:
            write_muse_artifacts(muse_sessions_dir, run_dir)
        except Exception as e:
            warn(f"could not write the session log copies: {e}")
        try:
            zip_muse_subagent_logs(muse_sessions_dir, run_dir, *muse_trace_sessions(run_dir))
        except Exception as e:
            warn(f"could not bundle Muse's agent logs: {e}")

    state_label = "state"
    if claude_config_runtime is not None:
        state_label = "Claude Code state"
    elif codex_home_runtime is not None:
        state_label = "Codex state"
    elif agy_home_runtime is not None:
        state_label = "Antigravity state"
    _print_run_summary(run_id, run_dir, sessions, cli_state.noun if cli_state else "session")
    _print_run_artifacts(run_dir, preserved_dir, state_label)
    remove_lock(run_dir)


if __name__ == "__main__":
    main()
