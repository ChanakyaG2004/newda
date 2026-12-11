from __future__ import annotations

import json
import os
import platform
import re
import shlex
import socket
import subprocess
import zipfile
from functools import lru_cache
from pathlib import Path

import certifi

# Extractor version (surfaced via --version and written into every JSON log)
VERSION = "1.51.0"

# Set to True to require --model argument, False to use defaults
MODEL_REQUIRED = True

# Set to True to require --effort-level/--reasoning-effort/--permission-mode, False to use defaults
CONFIG_REQUIRED = True

# Default models (used when MODEL_REQUIRED = False)
CLAUDE_DEFAULT_MODEL = "claude-opus-4-7"
CODEX_DEFAULT_MODEL = "gpt-5.5"
GEMINI_DEFAULT_MODEL = "gemini-3.1-pro-preview"
ANTIGRAVITY_DEFAULT_MODEL = "gemini-4-argon"
MUSE_DEFAULT_MODEL = "muse-wonder-full-1.0"

# Environment set on every Claude launch. Kept separate from the command so
# each shell renders it natively (NAME=value prefixes on Unix, $env: on
# Windows). A per-model entry may list one of these to fix its position in the
# launch command or to override its value for that model, and a model's
# CLAUDE_UNSET_ENV_BY_MODEL entry drops one for that model.
CLAUDE_CMD_ENV: dict[str, str] = {
    "API_FORCE_IDLE_TIMEOUT": "0",
    "API_TIMEOUT_MS": "1800000",
    "CLAUDE_STREAM_IDLE_TIMEOUT_MS": "600000",
    # Anthropic's required setup. A model alias otherwise defaults to 32000.
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "128000",
    "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL": "1",
}

# Extra environment variables for the Claude launch command, gated per model:
# model prefix -> {NAME: value}, emitted in dict order. The --model value is
# prefix-matched, so an optional "[1m]" suffix (or a dated variant) still
# matches; the first matching entry wins, and a model that matches nothing gets
# no extra vars. Adding an entry here is the only change needed — both the Unix
# and Windows launch paths pick it up. Empty when no model needs any.
CLAUDE_ENV_BY_MODEL: dict[str, dict[str, str]] = {
    "claude-heliodor-eap": {
        "CLAUDE_CODE_DISABLE_EXPLORE_INHERIT_CAP": "1",
        "CLAUDE_CODE_FOOTER_INDICATOR": "model",
    },
}

# Extra Claude CLI flags gated per model, same prefix-match rules as
# CLAUDE_ENV_BY_MODEL. Appended to the claude invocation; one injection site
# serves both the Unix and Windows paths since both build on the same command
# string. Empty when no model needs any.
CLAUDE_FLAGS_BY_MODEL: dict[str, str] = {}

# Text appended to the Claude system prompt via --append-system-prompt-file,
# gated per model with the same prefix-match rules. Written to a file per run
# by seed_claude_append_system_prompt; build_launch_command adds the flag.
# Empty when no model needs any.
CLAUDE_APPEND_SYSTEM_PROMPT_BY_MODEL: dict[str, str] = {}

# Environment variables removed for the Claude launch (env -u on Unix,
# Remove-Item on Windows), gated per model with the same prefix-match rules, so
# a value exported in the worker's shell does not reach the CLI. Empty when no
# model needs any.
CLAUDE_UNSET_ENV_BY_MODEL: dict[str, tuple[str, ...]] = {
    "claude-heliodor-eap": ("CLAUDE_CODE_MAX_OUTPUT_TOKENS",),
}

# Models (prefix-matched) that take the effort level as CLAUDE_CODE_EFFORT_LEVEL
# instead of --effort: the variable locks the session's effort, which /effort
# then cannot change.
CLAUDE_EFFORT_ENV_MODELS: tuple[str, ...] = ("claude-heliodor-eap",)

# Models (prefix-matched) launched without --settings, so without
# CLAUDE_BASE_SETTINGS; --show-thinking-summaries and --disable-thinking, which
# ride on that flag, are refused for them.
CLAUDE_NO_SETTINGS_MODELS: tuple[str, ...] = ("claude-heliodor-eap",)

# Default config values (used when CONFIG_REQUIRED = False)
CLAUDE_DEFAULT_EFFORT_LEVEL = "xhigh"
CODEX_DEFAULT_REASONING_EFFORT = "xhigh"
MUSE_DEFAULT_REASONING_EFFORT = "high"
CLAUDE_DEFAULT_PERMISSION_MODE = "auto"

# Map our --permission-mode value to the actual Claude Code CLI flag
_CLAUDE_PERMISSION_FLAG = {
    "skip": "--dangerously-skip-permissions",
    "auto": "--permission-mode auto",
}
CLAUDE_PERMISSION_MODES = tuple(_CLAUDE_PERMISSION_FLAG)

# Settings always passed via Claude's --settings flag. By default forces thinking
# mode on regardless of the worker's local /config toggle (which would otherwise
# persist `alwaysThinkingEnabled: false` in ~/.claude/settings.json). When
# --disable-thinking is set, _build_claude_settings_json sets this to False AND
# adds `env: {MAX_THINKING_TOKENS: "0"}` (the authoritative API-level force-off,
# since the bool alone is only a session default). Flag-gated additions (e.g.
# showThinkingSummaries via --show-thinking-summaries) are merged in at
# launch-command-build time by _build_claude_settings_json.
CLAUDE_BASE_SETTINGS: dict[str, object] = {"alwaysThinkingEnabled": True}

# CLI command templates with placeholders. Claude's `effort_flag` and
# `settings_flag` are filled in build_launch_command: --effort unless the model
# takes the effort as CLAUDE_CODE_EFFORT_LEVEL, and --settings built from
# CLAUDE_BASE_SETTINGS plus any flag-gated additions unless the model is
# launched without it. `subcommand` for Codex is " resume <thread id>" when a
# run is reopened, else empty (codex resume takes the same flags).
CLAUDE_CMD_TEMPLATE = "claude --model {model} {permission_flag}{effort_flag}{settings_flag}"
CODEX_CMD_TEMPLATE = (
    'codex{subcommand} --no-alt-screen --sandbox workspace-write --ask-for-approval on-request --disable fast_mode '
    '--config sandbox_workspace_write.network_access=true '
    '--model {model} --config model_reasoning_effort="{reasoning_effort}" '
    '--config model_reasoning_summary="auto"'
)
GEMINI_CMD_TEMPLATE = "gemini --model {model}"
# agy resolves --app_data_dir relative to ~/.gemini/ and rejects absolute paths.
ANTIGRAVITY_CMD_TEMPLATE = "agy{app_data_dir_flag} --model {model}{effort_flag}{permission_flag}"
# On-request approval with the judge is Muse's auto mode. Contributor mode off
# keeps the session out of Meta's product improvement (on, the calls also go to
# the model's -contributor variant). The proxy and CA are per-run settings so
# only Muse's own model calls go through the proxy, not the shell commands it
# runs; Windows sets HTTPS_PROXY and SSL_CERT_FILE instead.
MUSE_CMD_TEMPLATE = (
    "muse --contributor-mode off --approval-mode on-request --approval-judge on "
    "--model {model} --reasoning-effort {reasoning_effort}{transport_flags}"
)

# Proxy base URL seeded into the redirected (empty) CODEX_HOME so Codex routes
# through the LLM proxy instead of api.openai.com.
CODEX_OPENAI_BASE_URL = "https://app-llmproxy.dataannotation.tech/api/llm_proxy/openai/v1"

# Hosts each CLI's model calls go to, matched as substrings of the request
# host. The logger records requests to these hosts only, and mitmdump
# intercepts TLS to these hosts only: every other connection through the
# proxy, such as a download by a command the CLI runs, is tunnelled untouched
# and sees the origin's own certificate.
CLAUDE_API_HOSTS = ("anthropic.com", "dataannotation.tech")
CODEX_API_HOSTS = ("chatgpt.com", "dataannotation.tech")
GEMINI_API_HOSTS = ("generativelanguage.googleapis.com", "dataannotation.tech", "cloudcode-pa.googleapis.com")
# agy: the LLM proxy, the Gemini API and the Cloud Code API (daily-/sandbox
# variants matched by substring).
ANTIGRAVITY_API_HOSTS = ("dataannotation.tech", "generativelanguage.googleapis.com", "cloudcode-pa")
# Muse: the Responses API at /v1/responses (the model catalog it fetches at
# startup is not a turn).
MUSE_API_HOSTS = ("api.meta.ai",)
API_HOSTS = {"claude": CLAUDE_API_HOSTS, "codex": CODEX_API_HOSTS, "gemini": GEMINI_API_HOSTS, "agy": ANTIGRAVITY_API_HOSTS, "muse": MUSE_API_HOSTS}


@lru_cache(maxsize=1)
def get_platform_info() -> tuple[str, bool]:
    system = platform.system()
    is_wsl = False
    if system == "Linux":
        try:
            with open("/proc/version", "r") as f:
                is_wsl = "microsoft" in f.read().lower()
        except Exception:
            pass
    return system, is_wsl


@lru_cache(maxsize=1)
def get_cert_path() -> Path:
    return Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"


def intercept_args(cli: str) -> list[str]:
    """mitmdump options limiting TLS interception to the CLI's API hosts
    (mitmproxy searches each pattern in the connection's host:port)."""
    args: list[str] = []
    for host in API_HOSTS[cli]:
        args += ["--allow-hosts", re.escape(host)]
    return args


def write_ca_bundle(cert_path: Path) -> Path:
    """Write the public roots plus the mitmproxy CA beside the CA, for a CLI
    whose CA setting replaces its trust store: the API hosts present the
    mitmproxy certificate, every other host its own."""
    bundle = cert_path.with_name("mitmproxy-ca-bundle.pem")
    roots = Path(certifi.where()).read_bytes().rstrip(b"\n")
    bundle.write_bytes(roots + b"\n" + cert_path.read_bytes().rstrip(b"\n") + b"\n")
    return bundle


def get_shell_name() -> str:
    shell = os.environ.get("SHELL", "")
    if shell:
        return Path(shell).name
    system, _ = get_platform_info()
    return "cmd" if system == "Windows" else "bash"


def _ps_quote(value: str) -> str:
    """PowerShell single-quoted literal: only ' needs escaping, by doubling."""
    return "'" + value.replace("'", "''") + "'"


def _claude_append_system_prompt_for_model(model: str) -> str:
    for prefix, text in CLAUDE_APPEND_SYSTEM_PROMPT_BY_MODEL.items():
        if model.startswith(prefix):
            return text
    return ""


def seed_claude_append_system_prompt(target_dir: Path, model: str) -> Path | None:
    """Write the model's appended system prompt, if it has one, into target_dir
    and return the file path for --append-system-prompt-file; None otherwise."""
    text = _claude_append_system_prompt_for_model(model)
    if not text:
        return None
    path = target_dir / "append_system_prompt.txt"
    path.write_bytes(text.encode("utf-8"))
    return path


def _gemini_dir() -> Path:
    return Path.home() / ".gemini"


def agy_home_dir(script_dir: Path, port: int) -> Path:
    """Runtime app data dir for agy: agy_home/active_<port>/ under the extractor,
    or under ~/.gemini/ when no relative path from there reaches the extractor
    (another Windows drive)."""
    local = script_dir / "agy_home" / f"active_{port}"
    try:
        os.path.relpath(local, _gemini_dir())
    except ValueError:
        return _gemini_dir() / "cli-trace-extractor" / "agy_home" / f"active_{port}"
    return local


def agy_app_data_dir_arg(app_data_dir: Path) -> str:
    """The --app_data_dir value for app_data_dir: agy resolves it relative to
    ~/.gemini/ and rejects absolute paths."""
    return os.path.relpath(app_data_dir, _gemini_dir())


def muse_data_dir() -> Path:
    """Muse's data dir, where it writes its session logs: $XDG_DATA_HOME (an
    empty value counts as unset) or ~/.local/share."""
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def seed_codex_config(codex_home: Path) -> None:
    """Point config.toml in a redirected CODEX_HOME at the LLM proxy: written
    fresh for a new home, otherwise only the openai_base_url line is set so
    what Codex itself stored there (project trust, settings) survives a
    reopened run."""
    path = codex_home / "config.toml"
    line = f'openai_base_url = "{CODEX_OPENAI_BASE_URL}"'
    if not path.exists():
        path.write_text(line + "\n", encoding="utf-8")
        return
    lines = path.read_text(encoding="utf-8").splitlines()
    if any(l.startswith("openai_base_url") and l != line for l in lines) or line not in lines:
        kept = [l for l in lines if not l.startswith("openai_base_url")]
        path.write_text("\n".join([line] + kept).rstrip("\n") + "\n", encoding="utf-8")


def zip_subagent_transcripts(claude_config_dir: Path, run_dir: Path) -> int:
    """Bundle Claude Code's per-subagent transcripts from a redirected
    CLAUDE_CONFIG_DIR into run_dir/subagents.zip. Claude Code writes each
    subagent's transcript to projects/<cwd>/<session>/subagents/agent-<id>.jsonl
    with an agent-<id>.meta.json sidecar whose toolUseId ties the subagent to the
    Agent tool call in the main session JSONL. Entries are grouped one level deep
    by session (<session>/agent-<id>.jsonl) so a run with more than one session
    stays separate, alongside a manifest.json listing each transcript by session
    and meta. The zip is always written so the artifact set stays uniform: a run
    that spawned no subagents gets a manifest with an empty subagents list, an
    explicit none rather than a missing file (Claude Code leaves nothing on disk
    for such a run, so there is no native marker to pass through). Returns the
    number of transcripts bundled."""
    projects = claude_config_dir / "projects"
    transcripts: list[Path] = []
    metas: list[Path] = []
    if projects.is_dir():
        transcripts = sorted(p for p in projects.glob("**/subagents/agent-*.jsonl") if p.is_file())
        metas = sorted(p for p in projects.glob("**/subagents/agent-*.meta.json") if p.is_file())

    def _place(p: Path) -> tuple[str, str]:
        """(session, arcname) for a subagent file. The session owns the outermost
        subagents/ dir, so a nested subagent lands with its session too."""
        parts = p.relative_to(projects).parts
        i = parts.index("subagents")
        session = parts[i - 1] if i else ""
        return session, f"{session}/{p.name}" if session else p.name

    manifest = []
    for t in transcripts:
        session, arcname = _place(t)
        entry = {"session": session, "transcript": arcname}
        meta_path = t.parent / f"{t.stem}.meta.json"
        if meta_path.is_file():
            try:
                entry["meta"] = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        manifest.append(entry)
    # Build under a temp name and swap in only on success, so a failure part-way
    # through cannot leave a readable-but-incomplete zip behind (manifest.json is
    # written last). The dot prefix keeps a stray temp out of the shutdown listing.
    tmp = run_dir / ".subagents.zip.tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in transcripts + metas:
                zf.write(p, arcname=_place(p)[1])
            zf.writestr("manifest.json", json.dumps({"subagents": manifest}, indent=2))
        tmp.replace(run_dir / "subagents.zip")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return len(transcripts)


def zip_muse_subagent_logs(sessions_dir: Path, run_dir: Path, main_ids: list[str], roles: dict[str, str]) -> int:
    """Bundle the session logs of the agents Muse ran for a run into
    run_dir/subagents.zip: every log nested under one of the run's main
    sessions (<main id>/subagent/<id>/session.jsonl, the workflow agents and
    observers, at any depth) and every top-level log whose session id appeared on the wire during the run (a workflow may also get a folder of its own beside the main
    session). Entries keep their paths relative to sessions_dir, alongside a
    manifest.json listing each log's main session, id and role. The zip is
    always written so the artifact set stays uniform: a run that ran no agents
    gets a manifest with an empty subagents list. Returns the number of logs
    bundled."""
    entries: list[tuple[Path, dict]] = []
    nested_parent: dict[str, str] = {}
    for sid in main_ids:
        for main_log in sorted(sessions_dir.glob(f"*/*/*/{sid}/session.jsonl")):
            for log in sorted(main_log.parent.glob("subagent/**/session.jsonl")):
                cid = log.parent.name
                nested_parent.setdefault(cid, sid)
                entries.append((log, {"session": sid, "id": cid, "role": roles.get(cid), "log": log.relative_to(sessions_dir).as_posix()}))
    for cid, role in roles.items():
        if cid in main_ids:
            continue
        for log in sorted(sessions_dir.glob(f"*/*/*/{cid}/session.jsonl")):
            entries.append((log, {"session": nested_parent.get(cid), "id": cid, "role": role, "log": log.relative_to(sessions_dir).as_posix()}))
    # Build under a temp name and swap in only on success (manifest.json last).
    tmp = run_dir / ".subagents.zip.tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for log, entry in entries:
                zf.write(log, arcname=entry["log"])
            zf.writestr("manifest.json", json.dumps({"subagents": [entry for _, entry in entries]}, indent=2))
        tmp.replace(run_dir / "subagents.zip")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return len(entries)


def _claude_env_for_model(model: str) -> dict[str, str]:
    for prefix, env in CLAUDE_ENV_BY_MODEL.items():
        if model.startswith(prefix):
            return env
    return {}


def _claude_env_vars(model: str) -> dict[str, str]:
    """Per-model vars in their configured order, then any CLAUDE_CMD_ENV var the
    model did not set itself or unset."""
    merged = dict(_claude_env_for_model(model))
    unset = _claude_unset_env_for_model(model)
    for name, value in CLAUDE_CMD_ENV.items():
        if name not in unset:
            merged.setdefault(name, value)
    return merged


def _claude_flags_for_model(model: str) -> str:
    for prefix, flags in CLAUDE_FLAGS_BY_MODEL.items():
        if model.startswith(prefix):
            return flags
    return ""


def _claude_unset_env_for_model(model: str) -> tuple[str, ...]:
    for prefix, names in CLAUDE_UNSET_ENV_BY_MODEL.items():
        if model.startswith(prefix):
            return names
    return ()


def _model_matches(model: str, prefixes: tuple[str, ...]) -> bool:
    return any(model.startswith(prefix) for prefix in prefixes)


def claude_settings_omitted(model: str) -> bool:
    """True when the Claude launch command for model carries no --settings."""
    return _model_matches(model, CLAUDE_NO_SETTINGS_MODELS)


def _build_claude_settings_json(show_thinking_summaries: bool, disable_thinking: bool = False) -> str:
    """Serialize Claude's --settings JSON, shell-quoted for direct insertion into the launch command."""
    settings = dict(CLAUDE_BASE_SETTINGS)
    if disable_thinking:
        # alwaysThinkingEnabled only sets the session DEFAULT — the in-session
        # Option+T toggle can still flip thinking back on. The authoritative
        # force-off is MAX_THINKING_TOKENS=0, which disables thinking on the
        # Anthropic API regardless of effort (per Claude Code docs; no effect on
        # Fable 5). Set both: the env var forces it off, the bool keeps the
        # session default and the display off too.
        settings["alwaysThinkingEnabled"] = False
        settings["env"] = {"MAX_THINKING_TOKENS": "0"}
    if show_thinking_summaries:
        settings["showThinkingSummaries"] = True
    return shlex.quote(json.dumps(settings, separators=(",", ":")))


def build_launch_command(
    cert_path: Path,
    port: int,
    cli: str,
    model: str,
    effort_level: str | None = None,
    reasoning_effort: str | None = None,
    permission_mode: str | None = None,
    tmux_session: str | None = None,
    verbose: bool = False,
    disable_autoupdate: bool = False,
    show_thinking_summaries: bool = False,
    disable_thinking: bool = False,
    claude_config_dir: Path | None = None,
    codex_home: Path | None = None,
    append_system_prompt_file: Path | None = None,
    agy_home: Path | None = None,
    resume_session: str | None = None,
) -> str:
    system, _ = get_platform_info()
    proxy_url = f"http://127.0.0.1:{port}"
    env_vars = f'NODE_EXTRA_CA_CERTS="{cert_path}" HTTPS_PROXY="{proxy_url}"'
    gated_env = _claude_env_vars(model) if cli == "claude" else {}
    # A per-model entry may already set DISABLE_AUTOUPDATER; emit it once.
    autoupdate = cli == "claude" and disable_autoupdate and "DISABLE_AUTOUPDATER" not in gated_env
    agy_autoupdate = cli == "agy" and disable_autoupdate
    muse_autoupdate = cli == "muse" and disable_autoupdate
    unset_env: tuple[str, ...] = ()

    if cli == "claude":
        effort = effort_level if effort_level is not None else CLAUDE_DEFAULT_EFFORT_LEVEL
        pmode = permission_mode if permission_mode is not None else CLAUDE_DEFAULT_PERMISSION_MODE
        permission_flag = _CLAUDE_PERMISSION_FLAG[pmode]
        effort_via_env = _model_matches(model, CLAUDE_EFFORT_ENV_MODELS)
        if effort_via_env:
            # Ordered with the model's own vars, ahead of CLAUDE_CMD_ENV.
            gated_env = {**_claude_env_for_model(model), "CLAUDE_CODE_EFFORT_LEVEL": effort, **gated_env}
        unset_env = _claude_unset_env_for_model(model)
        # Quoted: a "[1m]" suffix is a glob pattern to zsh once it is a plain argument.
        cmd = CLAUDE_CMD_TEMPLATE.format(
            model=shlex.quote(model),
            permission_flag=permission_flag,
            effort_flag="" if effort_via_env else f" --effort {effort}",
            settings_flag="" if claude_settings_omitted(model) else f" --settings {_build_claude_settings_json(show_thinking_summaries, disable_thinking)}",
        )
        extra_flags = _claude_flags_for_model(model)
        if extra_flags:
            cmd += f" {extra_flags}"
        if verbose:
            cmd += " --verbose"
        # CLAUDE_CONFIG_DIR redirects Claude Code's per-session state (session
        # JSONL, debug log, etc.) into the supplied dir for this invocation
        # only. --debug is paired so the debug log is actually written under it.
        if claude_config_dir is not None:
            cmd += " --debug"
            env_vars = f"CLAUDE_CONFIG_DIR={shlex.quote(str(claude_config_dir))} {env_vars}"
        if append_system_prompt_file is not None:
            cmd += f" --append-system-prompt-file {shlex.quote(str(append_system_prompt_file))}"
        if resume_session:
            cmd += f" --resume {shlex.quote(resume_session)}"
        if autoupdate:
            env_vars = f"DISABLE_AUTOUPDATER=1 {env_vars}"
        for name, value in gated_env.items():
            env_vars = f"{env_vars} {name}={shlex.quote(value)}"
    elif cli == "codex":
        effort = reasoning_effort if reasoning_effort is not None else CODEX_DEFAULT_REASONING_EFFORT
        subcommand = f" resume {shlex.quote(resume_session)}" if resume_session else ""
        cmd = CODEX_CMD_TEMPLATE.format(subcommand=subcommand, model=model, reasoning_effort=effort)
        # CODEX_HOME redirects Codex's per-run state (including the native session
        # rollout transcripts under sessions/) into the supplied dir for this
        # invocation only.
        if codex_home is not None:
            env_vars = f"CODEX_HOME={shlex.quote(str(codex_home))} {env_vars}"
    elif cli == "gemini":
        cmd = GEMINI_CMD_TEMPLATE.format(model=model)
    elif cli == "agy":
        # --app_data_dir keeps agy's conversations, transcripts and settings for
        # this invocation under the supplied dir (a path relative to ~/.gemini/).
        cmd = ANTIGRAVITY_CMD_TEMPLATE.format(
            app_data_dir_flag=f" --app_data_dir={shlex.quote(agy_app_data_dir_arg(agy_home))}" if agy_home is not None else "",
            model=shlex.quote(model),
            effort_flag=f" --effort {effort_level}" if effort_level else "",
            permission_flag=" --dangerously-skip-permissions" if permission_mode == "skip" else "",
        )
        # The gateway-scoped proxy and CA variables are agy's equivalents of
        # HTTPS_PROXY and NODE_EXTRA_CA_CERTS; the gateway URL, key and model list
        # stay in the worker's shell.
        env_vars = f'AGY_LLM_GATEWAY_PROXY_URL="{proxy_url}" AGY_LLM_GATEWAY_CA_CERT="{cert_path}"'
        if agy_autoupdate:
            env_vars = f"AGY_CLI_DISABLE_AUTO_UPDATE=true {env_vars}"
    elif cli == "muse":
        effort = reasoning_effort if reasoning_effort is not None else MUSE_DEFAULT_REASONING_EFFORT
        transport_flags = ""
        if system != "Windows":
            transport_flags = "".join(
                f" -c {shlex.quote(f'{key}={json.dumps(value)}')}"
                for key, value in (("endpoint_transport.proxy", proxy_url), ("endpoint_transport.ca_bundle", str(cert_path)))
            )
        cmd = MUSE_CMD_TEMPLATE.format(model=shlex.quote(model), reasoning_effort=effort, transport_flags=transport_flags)
        # Muse's data dir is left alone: XDG_DATA_HOME is a generic variable the
        # shell commands Muse runs would inherit. The session log is collected
        # from the regular data dir at shutdown.
        env_vars = "MUSE_NO_AUTO_UPDATE=1" if muse_autoupdate else ""
    else:
        raise ValueError(f"Unknown CLI: {cli}")

    # Windows lacks native tmux; the wrap is not applied here.
    if system == "Windows":
        if cli == "muse":
            muse_prefix = '$env:MUSE_NO_AUTO_UPDATE="1"; ' if muse_autoupdate else ""
            return f'{muse_prefix}$env:HTTPS_PROXY="{proxy_url}"; $env:SSL_CERT_FILE="{cert_path}"; {cmd}'
        if cli == "agy":
            agy_prefix = '$env:AGY_CLI_DISABLE_AUTO_UPDATE="true"; ' if agy_autoupdate else ""
            return f'{agy_prefix}$env:AGY_LLM_GATEWAY_PROXY_URL="{proxy_url}"; $env:AGY_LLM_GATEWAY_CA_CERT="{cert_path}"; {cmd}'
        autoupdate_prefix = '$env:DISABLE_AUTOUPDATER="1"; ' if autoupdate else ""
        config_prefix = ""
        if cli == "claude" and claude_config_dir is not None:
            config_prefix = f'$env:CLAUDE_CONFIG_DIR="{claude_config_dir}"; '
        elif cli == "codex" and codex_home is not None:
            config_prefix = f'$env:CODEX_HOME="{codex_home}"; '
        gated_suffix = "".join(f"$env:{name}={_ps_quote(value)}; " for name, value in gated_env.items())
        unset_prefix = "".join(f"Remove-Item Env:{name} -ErrorAction SilentlyContinue; " for name in unset_env)
        return f'{unset_prefix}{autoupdate_prefix}{config_prefix}$env:NODE_EXTRA_CA_CERTS="{cert_path}"; $env:HTTPS_PROXY="{proxy_url}"; {gated_suffix}{cmd}'

    unset_flags = "".join(f"-u {name} " for name in unset_env)
    if unset_flags:
        base = f"env {unset_flags}{env_vars} {cmd}"
    elif not env_vars:
        base = cmd
    elif get_shell_name() == "fish":
        base = f"env {env_vars} {cmd}"
    else:
        base = f"{env_vars} {cmd}"

    # shlex.quote is required because cmd may contain shell metacharacters (e.g. nested quotes).
    if tmux_session:
        return f"tmux new-session -s {tmux_session} {shlex.quote(base)}"
    return base


# Regex for extracting M.N.P from `<cli> --version` stdout. Observed outputs:
#   claude --version  -> "2.1.138 (Claude Code)"
#   codex --version   -> "codex-cli 0.125.0"
#   gemini --version  -> "0.39.1"
#   agy --version     -> "1.3.3"
#   muse --version    -> "Muse Code 1.4.9 (1.4.9-R6297.1)"
# Pre-release suffixes (e.g. "0.131.0-alpha.4") are not captured beyond M.N.P.
_CLI_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")

# Subprocess timeout for `<cli> --version`. Bounds banner-display delay if the
# binary hangs.
_CLI_VERSION_TIMEOUT_S = 5


def get_cli_version(cli: str) -> str | None:
    """Return the installed semver of <cli>, or None if not detectable.

    Runs `<cli> --version` and extracts the first M.N.P semver from stdout.
    Returns None on: not-on-PATH, non-zero exit, timeout, no match, or any
    subprocess error. Never raises (called from proxy logger addon __init__).
    """
    env = None
    if cli == "muse":
        # muse is a launcher that may check for updates first; skip that here.
        env = {**os.environ, "MUSE_NO_AUTO_UPDATE": "1"}
    try:
        result = subprocess.run(
            [cli, "--version"],
            capture_output=True,
            text=True,
            timeout=_CLI_VERSION_TIMEOUT_S,
            env=env,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    match = _CLI_VERSION_RE.search(result.stdout)
    return match.group(0) if match else None


def format_cli_install_hint(cli: str, version: str) -> str:
    """Return the shell command for installing <cli> at <version>.

    Claude uses Anthropic's native installer (platform-specific); codex and
    gemini use npm `@<version>` syntax; the agy and muse installers
    (platform-specific) have no version pin and always install the latest
    build. Returns "" for an unknown CLI.
    """
    if cli == "claude":
        # https://code.claude.com/docs/en/setup#install-a-specific-version
        system, _ = get_platform_info()
        if system == "Windows":
            template = "& ([scriptblock]::Create((irm https://claude.ai/install.ps1))) {version}"
        else:
            template = "curl -fsSL https://claude.ai/install.sh | bash -s {version}"
    elif cli == "codex":
        # https://www.npmjs.com/package/@openai/codex
        template = "npm install -g @openai/codex@{version}"
    elif cli == "gemini":
        # https://www.npmjs.com/package/@google/gemini-cli
        template = "npm install -g @google/gemini-cli@{version}"
    elif cli == "agy":
        # https://antigravity.google/docs/cli
        system, _ = get_platform_info()
        if system == "Windows":
            template = "irm https://antigravity.google/cli/install.ps1 | iex"
        else:
            template = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
    elif cli == "muse":
        # https://dev.meta.ai/docs/muse-code
        system, _ = get_platform_info()
        if system == "Windows":
            template = "irm https://dev.meta.ai/install.ps1 | iex"
        else:
            template = "curl -fsSL https://dev.meta.ai/install.sh | sh"
    else:
        return ""
    return template.format(version=version)


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def enforce_min_cli_version(cli: str, minimum: str) -> str | None:
    """Check that <cli> on PATH is <minimum> or newer. Returns None when it is, else a multi-line error message ready to print."""
    installed = get_cli_version(cli)
    hint = format_cli_install_hint(cli, "latest")
    install_line = f"\n  To install the latest version, run:\n    {hint}" if hint else ""
    if installed is None:
        return (
            f"ERROR: {cli} is not on PATH or its version could not be detected.\n"
            f"  --min-cli-version is set to {minimum}.{install_line}"
        )
    if _version_key(installed) < _version_key(minimum):
        return (
            f"ERROR: {cli} version too old.\n"
            f"  Installed: {installed}\n"
            f"  Minimum:   {minimum} (via --min-cli-version){install_line}"
        )
    return None


def enforce_cli_version(cli: str, required: str) -> str | None:
    """Check that <cli> on PATH is exactly <required>. Returns None on match, else a multi-line error message ready to print."""
    installed = get_cli_version(cli)
    hint = format_cli_install_hint(cli, required)
    install_line = f"\n  To install the required version, run:\n    {hint}" if hint else ""
    if cli in ("agy", "muse"):
        # The installer only provides the latest build, so an exact pin is rarely satisfiable.
        install_line = f"\n  {cli}'s installer only installs the latest build:\n    {hint}\n  Prefer --min-cli-version for {cli}."
    if installed is None:
        return (
            f"ERROR: {cli} is not on PATH or its version could not be detected.\n"
            f"  --require-cli-version is set to {required}.{install_line}"
        )
    if installed != required:
        return (
            f"ERROR: {cli} version mismatch.\n"
            f"  Installed: {installed}\n"
            f"  Required:  {required} (via --require-cli-version){install_line}"
        )
    return None


def is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def copy_to_clipboard(text: str) -> bool:
    """Copy text to clipboard. Returns True if successful."""
    system, _ = get_platform_info()
    try:
        if system == "Darwin":
            subprocess.run(["pbcopy"], input=text.encode(), check=True)
            return True
        if system == "Linux":
            try:
                subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), check=True)
                return True
            except FileNotFoundError:
                try:
                    subprocess.run(["xsel", "--clipboard", "--input"], input=text.encode(), check=True)
                    return True
                except FileNotFoundError:
                    return False
        if system == "Windows":
            subprocess.run(["clip"], input=text.encode(), check=True, shell=True)
            return True
    except Exception:
        pass
    return False
