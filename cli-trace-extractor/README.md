# CLI Trace Extractor

Captures Claude Code, Codex CLI, Antigravity CLI, Muse Code, or Gemini CLI conversations via MITM proxy. Always produces a machine-readable JSON trace; can optionally produce a human-readable terminal transcript when run with `--capture-transcript`.

## Setup

```bash
uv sync
uv run mitmproxy  # then Ctrl+C (one-time cert setup)
```

`tmux` on PATH is required only when running with `--capture-transcript`. Without that flag, no tmux dependency.

## Usage

```bash
uv run python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto
uv run python main.py --codex --model gpt-5.5 --reasoning-effort xhigh
uv run python main.py --antigravity --model gemini-4-argon --effort-level high
uv run python main.py --muse --model muse-wonder-full-1.0 --reasoning-effort high
uv run python main.py --gemini --model gemini-3.1-pro-preview

# With terminal transcript capture (opt-in)
uv run python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto --capture-transcript

# With transcript and a custom capture interval
uv run python main.py --claude --model claude-opus-4-7 --effort-level xhigh --permission-mode auto --capture-transcript --capture-interval 60
```

Copy the command shown and run it in your project directory. With `--capture-transcript`, the launch command starts a tmux session running the CLI and the extractor polls that session in the background to build the transcript.

The proxy intercepts only the CLI's API hosts, the hosts the trace records (`anthropic.com` for Claude Code, `chatgpt.com` for Codex, `api.meta.ai` for Muse, the Gemini and Cloud Code APIs for agy and Gemini, and the LLM proxy for all but Muse). Every other connection made through it, such as a package download by a command the CLI runs, is tunnelled untouched and sees the server's own certificate, so only the CLI itself needs to trust the mitmproxy certificate, which the launch command arranges.

While the run is live, the extractor's terminal shows one line per event that matters: the proxy becoming ready, each CLI session (Codex: thread, Antigravity: conversation) connecting with its model, each recorded turn with its output tokens and timing, failed turns and failed connections to the API as warnings, and at shutdown the trace being saved, any warnings about the sessions, a one-line run summary and the files to share. mitmproxy's own connection and request log is hidden unless `--proxy-log` is passed; its warnings and errors always show.

### Options

- `--version`, `-v` — print extractor version and exit
- `--permission-mode {skip,auto}` — Launch permission mode, required for Claude (`skip` → `--dangerously-skip-permissions`, `auto` → `--permission-mode auto`). Antigravity: `skip` only.
- `--capture-transcript` — opt in to terminal transcript capture. Wraps the CLI launch in a tmux session and writes a transcript file alongside the JSON trace. Requires `tmux` on PATH.
- `--capture-interval <seconds>` — how often to poll the tmux pane for transcript updates (default 30). Requires `--capture-transcript`.
- `--verbose` — Claude only. Passes `--verbose` to Claude Code so the TUI shows full tool calls, full tool results, and thinking text inline (otherwise these are collapsed).
- `--disable-autoupdate` — Claude, Antigravity and Muse only. Sets `DISABLE_AUTOUPDATER=1` (Claude Code), `AGY_CLI_DISABLE_AUTO_UPDATE=true` (agy) or `MUSE_NO_AUTO_UPDATE=1` (muse) on the launch command so the CLI does not auto-update during the session.
- `--show-thinking-summaries` — Claude only. Adds `showThinkingSummaries:true` to the `--settings` JSON in the launch command so summarized thinking text is returned in API responses and captured in the JSON trace (`turns[].response.thinking`). Without this flag Claude Code does not request summarized thinking text and, in its default modes, that field stays empty; the API's own thinking token count, when it reports one, is recorded as `turns[].tokens.thinking`. The display mode Claude Code actually requested is recorded per turn as `turns[].request.thinking_display`.
- `--disable-thinking` — Claude only. Disable extended thinking for the session. Sets `alwaysThinkingEnabled:false` and `env.MAX_THINKING_TOKENS:0` in the `--settings` JSON. `MAX_THINKING_TOKENS=0` is the authoritative force-off (the bool alone is only a session default the in-session toggle can override); it disables thinking on the Anthropic API regardless of `--effort`. Default (flag absent) is thinking enabled. Note: thinking cannot be disabled on Fable 5 (always on by design).
- `--require-cli-version X.Y.Z` — Require an exact installed version of the selected CLI (claude/codex/agy/muse/gemini). The extractor runs `<cli> --version` on PATH before launching and exits 1 with an install command if the installed version doesn't match or the CLI isn't on PATH. The installed version is also recorded as `session.cli_version` in every JSON trace and shown in the startup banner regardless of whether this flag is set.
- `--min-cli-version X.Y.Z` — Require at least this installed version of the selected CLI; any newer version passes. Same detection and exit behavior as `--require-cli-version` (the install command points at the latest release). The two flags cannot be combined. The agy and muse installers have no version pin, so use this flag rather than `--require-cli-version` with `--antigravity` or `--muse`.
- `--no-claude-config` — Claude only. Disable the `CLAUDE_CONFIG_DIR` redirect. Default behavior with `--claude` is to set `CLAUDE_CONFIG_DIR=./claude_config/active_<port>/` on the launch command (and pass `--debug` to Claude) so Claude Code's session JSONLs and debug logs are written there during the run. They are combined in session order into `./logs/<run_id>/session.jsonl` and `debug.txt`, refreshed every 30 seconds during the run and finalized at extractor shutdown (per-subagent transcripts are bundled into `subagents.zip`), and the runtime dir is renamed to `./claude_config/<run_id>/` so the next run starts with an empty `active_<port>/`. The `active_<port>/` path is stable across runs on the same proxy port, so reusing a previously-printed launch command still lands files in the right place. With this flag, no redirect is set up, no combined files are written and nothing is renamed; Claude Code uses the worker's regular `~/.claude/` instead.
- `--resume [last|<session id>]` — Claude and Codex, with their state redirect. Reopens an earlier run instead of starting a new one. Alone, it lists the sessions recorded so far (most recently active first) and asks which one to resume, with the arrow keys on a terminal or by number otherwise; `last` takes the most recently active session; a session id, or a unique prefix of one, takes that session. `trace.json` and the copies of the CLI's own files continue in the chosen run's `./logs/<run_id>/`, and the printed launch command resumes the session (`claude --resume <session id>`, `codex resume <thread id>`). Close any extractor still recording that run first. See "Resuming a session" below.
- `--proxy-log` — Show mitmproxy's own output (every connection and request, info-level addon messages) in addition to the extractor's status lines, for troubleshooting. By default only mitmproxy's warnings and errors are shown.
- `--no-codex-home` — Codex only. Disable the `CODEX_HOME` redirect. Default behavior with `--codex` is to set `CODEX_HOME=./codex_home/active_<port>/` on the launch command so Codex's native session rollout transcripts (`sessions/**/rollout-*.jsonl`) are written there during the run. They are combined, oldest thread first, into `./logs/<run_id>/rollout.jsonl`, refreshed every 30 seconds during the run and finalized at extractor shutdown, and the runtime dir is renamed to `./codex_home/<run_id>/` so the next run starts with an empty `active_<port>/`. The redirected home is seeded with a minimal `config.toml` (the LLM-proxy `openai_base_url`). With this flag, no redirect or seeding happens, no transcripts are collected, and Codex uses the worker's regular `~/.codex/` instead.
- `--agy-gemini-provider` — Antigravity only, not with `--no-agy-home`. For workers who connect agy with `GEMINI_API_KEY` and `GOOGLE_GEMINI_BASE_URL` instead of the `AGY_LLM_GATEWAY_*` variables. Writes `settings.json` with `"modelProvider": "gemini"` into `./agy_home/active_<port>/`. agy reads its settings only from the `--app_data_dir`, so the same line in `~/.gemini/antigravity-cli/settings.json` is not seen and agy shows a sign-in screen. Leave it off for the gateway setup: with it set and no `GEMINI_API_KEY`, agy exits with an error.
- `--no-agy-home` — Antigravity only. Disable the agy app data dir redirect. Default behavior with `--antigravity` is to pass `--app_data_dir` on the launch command pointing at `./agy_home/active_<port>/` (written as a path relative to `~/.gemini/`, which is how agy resolves it) so agy's conversation transcript (`brain/<conversation id>/.system_generated/logs/transcript_full.jsonl`) is written there during the run. It is written into `./logs/<run_id>/transcript_full.jsonl` (numbered `transcript_full_1.jsonl`, `transcript_full_2.jsonl`, ... if several conversations ran), refreshed every 30 seconds during the run and finalized at extractor shutdown, and the runtime dir is renamed to `./agy_home/<run_id>/` so the next run starts with an empty `active_<port>/`. With this flag, no redirect happens, no transcripts are collected, and agy uses the worker's regular `~/.gemini/antigravity-cli/` instead.

### Claude config redirect

By default with `--claude`, the launch command sets `CLAUDE_CONFIG_DIR=<extractor>/claude_config/active_<port>/` and passes `--debug` to `claude`. Claude Code writes its session JSONL and debug log under that runtime dir during the session.

The `active_<port>/` path is stable across runs on the same proxy port: every non-resume launch command for a given port produces byte-identical `CLAUDE_CONFIG_DIR=...` text, so workers can paste a previously-printed launch command and still have files land in the right place.

During the run, every 30 seconds, every session JSONL of the run is combined, in session order, into `./logs/<run_id>/session.jsonl` and every debug log into `./logs/<run_id>/debug.txt`, alongside the proxy JSON trace, so the run directory holds a recent copy even if the extractor dies. At extractor shutdown:

1. The same two files are written one final time and `summary.sessions` in `trace.json` lists the sessions. Per-subagent transcripts (which Claude Code writes under `<session>/subagents/`) are bundled into `./logs/<run_id>/subagents.zip`, always written so the artifact set stays uniform.
2. The runtime dir `./claude_config/active_<port>/` is renamed to `./claude_config/<run_id>/`, preserving the full Claude Code per-run state (`.claude.json`, `backups/`, and the originals of the copied files) at a per-run path for diagnostics. The next extractor run on the same port starts with an empty `active_<port>/`.

The worker's `~/.claude/` is untouched throughout.

Side effects worth knowing:

- User-level plugins, skills, agents, and `~/.claude/settings.json` don't apply during the session. Project-level `.claude/settings.json` and `.claude/settings.local.json` in the worker's cwd still do.
- Each run requires fresh authentication.
- One extractor at a time per proxy port. Two concurrent runs on different ports each get their own `active_<port>/` and don't interfere.
- On a hard-kill of the extractor (terminal closed, `kill -9`, system crash), the final write and rename do not run. Files remain at `./claude_config/active_<port>/`, and the run directory still holds the copies made during the run. Before the next run on that port, either reopen the run with `--resume` (see below), delete `./claude_config/active_<port>/` to start clean, or accept that its existing contents will be bundled into the next run's output (its sessions are flagged `started_before_run` in `summary.sessions`).

Pass `--no-claude-config` to opt out and run against the worker's regular `~/.claude/`.

### Resuming a session

A Claude Code session or Codex thread recorded by an earlier run can be continued inside that run instead of starting a new one. Close the extractor that recorded it (Ctrl+C), then start the extractor with every option the original run used (the same `--model` and effort options, and for Claude `--permission-mode` plus `--disable-thinking`, `--show-thinking-summaries` or `--verbose` if they were set, since the new launch command is built from the options given now) plus `--resume`:

```bash
<your original main.py command> --resume          # pick from a list
<your original main.py command> --resume last     # the most recently active session
<your original main.py command> --resume 3f2a     # a session id or a unique prefix of one
```

The list shows the sessions found under `./claude_config/` (Codex: the threads under `./codex_home/`), most recently active first, each with its last activity time, title or first prompt, prompt count, API turn count and run id. On a terminal it is picked with the arrow keys and Enter; when the extractor's input is not a terminal, by typing the number. The chosen run is reopened:

- The same `./logs/<run_id>/` and the same `trace.json`: turn numbering and the summary continue from the recorded turns, and `session.resumed_at` records each reopening. An unreadable `trace.json` is kept as `trace.json.bad` and a new one is started.
- The same copies of the CLI's own files (`session.jsonl` and `debug.txt`, or `rollout.jsonl`), refreshed as during any run; on Claude runs `subagents.zip` is rebuilt from the whole config dir at shutdown. With `--capture-transcript`, new captures are appended to the run's existing `transcript.txt`.
- A launch command whose `CLAUDE_CONFIG_DIR` or `CODEX_HOME` points at the directory that already holds the session, resuming it with `claude --resume <session id>` or `codex resume <thread id>` followed by the usual flags.

Nothing is renamed at shutdown for a reopened run, since its state already sits at `./claude_config/<run_id>/` or `./codex_home/<run_id>/`. A run whose extractor was killed without shutting down (files still under `active_<port>/`) can be resumed the same way; its state is renamed to its `<run_id>/` directory when the resumed run shuts down (an `active_<port>/` directory left by an older extractor version, which recorded no run id, continues in a new run directory). A run that another extractor is still recording is refused with that extractor's port. With `--capture-transcript`, a tmux session left behind by the earlier run is removed first, or the start is refused while the CLI inside it is still running.

Codex threads are identified by the `prompt_cache_key` Codex sends with every request, which is the thread id in the rollout filename, so the trace's `summary.sessions` lists threads the same way it lists Claude Code sessions (Codex's hidden title-generation request, recorded as a turn with `request_class` `thread_title`, is not a thread; subagent threads are listed but not offered for resuming). A reopened Codex home keeps the `config.toml` Codex wrote into it (project trust and settings); only its `openai_base_url` line is set again, and a thread index left pointing at `active_<port>/` by an extractor older than v1.45.0 is repointed so `codex resume` finds the rollout.

### Codex session transcripts

By default with `--codex`, the launch command sets `CODEX_HOME=<extractor>/codex_home/active_<port>/`. Codex writes its native per-session **rollout transcript** to `sessions/YYYY/MM/DD/rollout-<iso>-<uuid>.jsonl` under that home, automatically (no flag needed).

Because the redirected home starts empty, the extractor seeds a minimal `config.toml` into it containing only `openai_base_url` (pointing Codex at the LLM proxy). The worker's `OPENAI_API_KEY` must be exported in the shell that runs the launch command.

Every rollout of the run is combined, oldest thread first, into `./logs/<run_id>/rollout.jsonl` every 30 seconds during the run and finally at extractor shutdown, `summary.sessions` in `trace.json` lists the threads, and the runtime dir is renamed to `./codex_home/<run_id>/`, preserving the full Codex per-run state; Codex's thread index is updated to the renamed path. To continue a thread inside its run, use `--resume` (see "Resuming a session"); `CODEX_HOME=./codex_home/<run_id>/ codex resume --last` also works outside the extractor. The `active_<port>/` path is stable across runs on the same proxy port.

On a hard-kill of the extractor, the final write and rename don't run; the run directory holds the copies made during the run, and rollouts remain at `./codex_home/active_<port>/`. Before the next run on that port, either reopen the run with `--resume`, clear that dir, or accept that its threads are bundled into the next run's output (flagged `started_before_run` in `summary.sessions`).

Pass `--no-codex-home` to opt out (no redirect, no transcript collection) and run against the worker's regular `~/.codex/`.

### Antigravity CLI (agy)

By default with `--antigravity`, the launch command passes `--app_data_dir` pointing at `<extractor>/agy_home/active_<port>/`, written relative to `~/.gemini/` because agy resolves the flag from there and rejects absolute paths (if the extractor is on another drive, the dir is created under `~/.gemini/cli-trace-extractor/agy_home/` instead). agy writes each conversation's transcript to `brain/<conversation id>/.system_generated/logs/transcript_full.jsonl` under that dir. The fresh dir is left empty, so agy shows its first-run screens and the workspace trust prompt on each run.

Instead of `HTTPS_PROXY` and `NODE_EXTRA_CA_CERTS`, the launch command sets `AGY_LLM_GATEWAY_PROXY_URL=http://127.0.0.1:<port>` and `AGY_LLM_GATEWAY_CA_CERT=<mitmproxy CA>`, which route agy's model calls through the extractor. `--effort-level` is optional and passed through as `--effort`. The worker's `AGY_LLM_GATEWAY_URL`, `AGY_LLM_GATEWAY_API_KEY` and `AGY_LLM_GATEWAY_MODELS` (which must include the `--model`) must be exported in the shell that runs the launch command. Alternatively, with `--agy-gemini-provider`, export `GEMINI_API_KEY` and `GOOGLE_GEMINI_BASE_URL` (the LLM proxy's Gemini route) instead; the same proxy variables route those calls through the extractor.

The transcript is written into `./logs/<run_id>/transcript_full.jsonl` every 30 seconds during the run and finally at extractor shutdown (numbered `transcript_full_1.jsonl`, `transcript_full_2.jsonl`, ... if the worker ran agy more than once, oldest conversation first), when the runtime dir is renamed to `./agy_home/<run_id>/`, preserving agy's full per-run state; `agy --app_data_dir=<that path, relative to ~/.gemini/> --conversation <id>` reopens a conversation from it. The `active_<port>/` path is stable across runs on the same proxy port.

On a hard-kill of the extractor, the final write and rename don't run; the run directory holds the copies made during the run, and the transcript remains at `./agy_home/active_<port>/` and would be bundled into the next run on that port unless that dir is cleared first (the same caveat as the Claude config redirect).

Pass `--no-agy-home` to opt out (no redirect, no transcript collection) and run against the worker's regular `~/.gemini/antigravity-cli/`.

### Muse Code

With `--muse`, Muse keeps its regular data dir: `XDG_DATA_HOME` is a generic variable that the shell commands Muse runs would inherit, so there is no per-run redirect. Muse writes each session's log to `<data dir>/muse/sessions/YYYY/MM/DD/<session id>/session.jsonl` (the data dir is `$XDG_DATA_HOME` or `~/.local/share`), with any logs Muse keeps for its observer agents and subagents nested under it (`subagent/<id>/session.jsonl`). The login lives in `~/.config/muse/`; a worker signed in with `muse login` is not asked again.

The proxy and CA are passed as per-run settings, `-c endpoint_transport.proxy=<proxy URL>` and `-c endpoint_transport.ca_bundle=<mitmproxy CA>`, so only Muse's own model calls go through the extractor and the shell commands it runs are not proxied. On Windows the launch command sets `HTTPS_PROXY` and `SSL_CERT_FILE` instead; since `SSL_CERT_FILE` replaces the trust store, it points at `~/.mitmproxy/mitmproxy-ca-bundle.pem`, the public roots plus the mitmproxy CA, which the extractor writes at start. The command also pins `--contributor-mode off` (on, Meta may use the session for product improvement and the calls go to the model's `-contributor` variant), `--approval-mode on-request --approval-judge on` (Muse's defaults, the equivalent of Claude Code's auto mode) and `--reasoning-effort`, which is required.

Beside the agent's own steps, Muse delegates work to workflow agents on the same model and makes auxiliary calls of its own: observer agents (skill, verify and goal reminders) on a smaller model, prompt hints, the approval judge, side calls. Each is recorded as a turn with `turns[].request.request_class` taken from the role Muse stamps on the request (`main`, `workflow-agent`, `reminder`, `prompt-hint`, `approval-judge`, `side_call`, ...) and the full role in `turns[].request.agent_role`. The `summary` token, tool-call, latency and throughput figures cover the agent's work, `main` and `workflow-agent` turns, and leave out the auxiliary classes (`reminder`, `prompt-hint`, `away-recap`, `session-description`, `judge`, `summarizer`, `web-fetch`, `approval-judge`, `side_call`); `summary.total_turns`, `summary.aborted_turns` and `summary.request_classes` count every class, and `summary.sessions[]` lists the `main` sessions. The subscription quota Meta reports after each call is recorded as `turns[].subscription_usage`, the last one as `summary.subscription_usage`.

The session log of each session the trace recorded (`summary.sessions[].id`) is written into `./logs/<run_id>/session.jsonl` every 30 seconds during the run and finally at extractor shutdown (numbered `session_1.jsonl`, `session_2.jsonl`, ... if the worker ran Muse more than once, in session order), when the logs of the agents Muse ran for those sessions are bundled into `./logs/<run_id>/subagents.zip`: every log nested under a main session (`subagent/<id>/session.jsonl`, the workflow agents and observers) and every top-level folder whose session id appeared on the wire during the run (a workflow may get one beside the main session), at their paths relative to `muse/sessions/`, with a `manifest.json` giving each log's main session, id and role. Always written, so a run that ran no agents gets an empty list. Muse's data dir is left untouched. A session the worker resumed from before the run brings the agent logs it already had.

On a hard-kill of the extractor, the final write and the bundle don't run; the run directory holds the copies made during the run, and the logs remain in Muse's data dir.

### Extended request timeout

All Claude launch commands set `API_TIMEOUT_MS=1800000` (30 minutes), tripling Claude Code's default of 10 minutes. This accommodates long hidden-thinking responses that would otherwise be aborted by the total-request timer.

### Idle timeout opt-out

All Claude launch commands set `API_FORCE_IDLE_TIMEOUT=0`, disabling the 5-minute no-bytes idle timer that Claude Code 2.1.169+ arms on gateway connections (it aborts any request that goes 5 minutes without receiving bytes). Long hidden-thinking turns through the proxy would otherwise abort with `API error: undefined Request timed out` at ~300s and retry from scratch. With the idle timer off, the total-request timer (`API_TIMEOUT_MS`) is the only client-side timeout in effect.

All Claude launch commands also set `CLAUDE_STREAM_IDLE_TIMEOUT_MS=600000`, raising Claude Code's no-bytes streaming watchdog to 10 minutes (its default is 3 minutes on first-party endpoints). The watchdog only arms when Claude Code treats the endpoint as first-party; elsewhere the variable has no effect.

### Disabling thinking

By default thinking is forced on (`alwaysThinkingEnabled:true`). Pass `--disable-thinking` to turn it off for the session: the `--settings` JSON carries `alwaysThinkingEnabled:false` plus `env.MAX_THINKING_TOKENS:0`. `MAX_THINKING_TOKENS=0` is what actually forces thinking off at the Anthropic API (the boolean alone is only a session default that the in-session `Option+T` toggle can override); it applies regardless of `--effort`, which is left untouched. Useful for running a subset of sessions without extended thinking (assign it per task from the orchestration side for a controlled split). Thinking cannot be disabled on Fable 5.

The JSON trace records `session.thinking_disabled` (`true`/`false`) so a reviewer can tell which runs were launched with the flag. This reflects the launch configuration the extractor applied — it is not a wire-level confirmation that the API disabled thinking.

### Per-model launch settings

For `claude-heliodor-eap` models the Claude launch command follows the model's required setup: it sets `CLAUDE_CODE_DISABLE_EXPLORE_INHERIT_CAP=1` and `CLAUDE_CODE_FOOTER_INDICATOR=model`, removes `CLAUDE_CODE_MAX_OUTPUT_TOKENS` from the environment (`env -u`, or `Remove-Item Env:` on Windows), passes the effort as `CLAUDE_CODE_EFFORT_LEVEL` instead of `--effort` (the variable locks it for the session, so `/effort` cannot change it), and carries no `--settings`, so `--show-thinking-summaries` and `--disable-thinking` are refused for them. The permission mode, the config redirect and the timeout variables apply as for any other model.

## Response streaming

For streamed responses (`text/event-stream`), the proxy forwards each chunk to the CLI as it arrives, so the CLI receives the response headers and output immediately and long turns aren't cut off by its connection/idle timeouts (the timeout settings above are a backstop). This applies to all five CLIs. Non-streaming responses are forwarded whole. The full stream is parsed for metrics.

A turn that ends before its terminal event (an upstream cut mid-stream, or the client disconnecting) is recorded with `aborted: true` and an `error` message so failed turns stay visible. Claude runs also record a response that never carried one (such as an empty body) and any turn the API rejected the same way: an in-stream `error` event, a non-streamed error body (for example a classifier block, or an overload before streaming began) or any HTTP status of 400 or above sets `aborted: true` and records the status in `turns[].response.status_code`; the API's error object lands in `turns[].response.api_errors` when the response carried one; `error` starts with `HTTP <status>` on any error status, followed by the API's error text when there was one (an in-stream `error` event records the API's text alone). Aborted turns are counted in `summary.total_turns` and `summary.aborted_turns` but excluded from the token, latency, and throughput averages so partial data doesn't skew them. Codex, Antigravity and Muse runs record failed turns the same way, with `turns[].response.status_code` and `turns[].response.api_errors`.

## When Done

1. Exit the CLI first (`/exit` or close terminal)
2. Then Ctrl+C the proxy to save

All artifacts for a run live under `./logs/<run_id>/`, where `<run_id>` is `{ts}_{pid}` (set by `main.py`; concurrent runs don't collide):

- `trace.json` — Always. Proxy JSON trace (tokens, latency, request/response, effort, etc.).
- `transcript.txt` — Only with `--capture-transcript`. Terminal transcript (rendered text from tmux).
- `session.jsonl` — Only on `--claude` runs without `--no-claude-config` and on `--muse` runs. On `--claude` runs, Claude Code's native session log(s) from `claude_config/active_<port>/`, refreshed every 30 seconds during the run and finalized at shutdown. If multiple sessions ran in the same extractor run (e.g., the worker invoked claude more than once or used `/clear`), they are concatenated whole, in chronological order, so each session's lines are contiguous (message lines carry `sessionId`), and `trace.json`'s `summary.sessions` lists each session with its start/end time, line count, API turn count, prompt count, first prompt and title (`in_trace` false: no recorded API turn carries that session id; `jsonl_present` false: the trace saw a session whose file is not in this run's config dir; `started_before_run` true: left over from an earlier run on the same port). On `--muse` runs, Muse Code's native session log for each session the trace recorded (from Muse's data dir, refreshed every 30 seconds during the run and finalized at shutdown), numbered `session_1.jsonl`, `session_2.jsonl`, ... if the worker ran Muse more than once.
- `debug.txt` — Only on `--claude` runs without `--no-claude-config`. Claude Code's debug log(s) (the launch command also passes `--debug`), concatenated in the same session order, rotated parts included.
- `rollout.jsonl` — Only on `--codex` runs without `--no-codex-home`. Codex's native rollout transcripts (from `codex_home/active_<port>/sessions/**/`, or `archived_sessions/**/` where `codex archive` moves one) combined into one file, oldest thread first with each thread's lines contiguous (each thread begins with its `session_meta` line, `ordinal` 0), refreshed every 30 seconds during the run and finalized at shutdown. `trace.json`'s `summary.sessions` lists each thread with the same fields as for Claude Code sessions (keyed by the thread id, which Codex sends as `prompt_cache_key`; `source` is `cli`, `vscode`, `exec` or `subagent`; `title` is always `null`, `jsonl_present` means its rollout is under the run's home). Codex's hidden title-generation request is recorded as a turn with `request.request_class` `thread_title` and does not count as a thread.
- `transcript_full.jsonl` — Only on `--antigravity` runs without `--no-agy-home`. agy's native conversation transcript (from `agy_home/active_<port>/brain/<conversation id>/.system_generated/logs/`, refreshed every 30 seconds during the run and finalized at shutdown). If several conversations ran in the same extractor run, each is copied with a numbered suffix: `transcript_full_1.jsonl`, `transcript_full_2.jsonl`, etc.
- `subagents.zip` — Only on `--claude` runs without `--no-claude-config` and on `--muse` runs. On `--claude` runs, Claude Code's native per-subagent transcripts (`agent-<id>.jsonl` with their `agent-<id>.meta.json` sidecars, whose `toolUseId` ties each subagent to the `Agent` tool call in `session.jsonl`), plus a `manifest.json` listing them by session and meta. Inside the zip, entries are grouped one level deep by session (`<session>/agent-<id>.jsonl`), so a run with more than one session stays separate. Always written: a run that spawned no subagents gets a manifest with an empty `subagents` list. On `--muse` runs, the session logs of the agents Muse ran (the `subagent/<id>/session.jsonl` logs nested under each main session, plus top-level workflow folders matched by the session ids seen in the run), at their paths relative to `muse/sessions/`, with a `manifest.json` giving each log's main session, id and role; always written the same way.

At shutdown the extractor prints a one-line run summary (turns recorded, failed turns, sessions) and "Files to share for this run:" with the resolved paths. On Claude and Codex runs it also warns when a session's prompts produced no API traffic through the proxy (the CLI was started without the printed command, so those turns are not in `trace.json`), when a session the proxy saw has no file under the run's state dir (started without the printed `CLAUDE_CONFIG_DIR` or `CODEX_HOME`), and when sessions left by an earlier run on the port were bundled (flagged `started_before_run`).

For `--claude` runs without `--no-claude-config`, the full Claude Code per-run state (`.claude.json`, `backups/`, etc.) is preserved at `./claude_config/<run_id>/` after the shutdown rename. See the "Claude config redirect" section above for details and crash-recovery notes.

JSON trace metadata: `session.extractor_version` (extractor version), `session.cli_version` (wrapped CLI's installed version at session start, or `null` if not on PATH). Claude traces additionally include `session.claude_config_dir` — the per-run path under `claude_config/` where Claude Code's raw state ends up after the shutdown rename (`claude_config/<run_id>/`), or `null` if `--no-claude-config` was set. This differs from the `CLAUDE_CONFIG_DIR` literal in the launch command, which uses the stable runtime path `claude_config/active_<port>/` for a new run (a reopened run's command points at its `claude_config/<run_id>/`). Claude traces also carry `session.thinking_disabled` (`true`/`false`), recording whether the run was launched with `--disable-thinking`. Claude and Codex traces carry `session.resumed_at`, the timestamps at which the run was reopened with `--resume` (empty when it never was). Gemini and Muse traces do not have these fields. Codex traces include the parallel `session.codex_home` — the per-run path under `codex_home/` where Codex's raw state (including the rollout transcripts) ends up after the shutdown rename (`codex_home/<run_id>/`), or `null` if `--no-codex-home` was set. Antigravity traces include `session.agy_home` the same way (`agy_home/<run_id>/`, or `null` with `--no-agy-home`).
