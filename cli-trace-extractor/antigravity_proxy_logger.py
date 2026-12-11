"""Antigravity CLI Trace Extractor - captures conversations with latency metrics."""

from __future__ import annotations

import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import orjson

from cli_utils import ANTIGRAVITY_API_HOSTS, VERSION, get_cli_version
from console import connect_failure, plural, status, turn_line, warn
from session_artifacts import FIRST_PROMPT_CHARS, write_bytes_atomic

def json_loads(s): return orjson.loads(s)
def json_dumps(obj): return orjson.dumps(obj, option=orjson.OPT_INDENT_2)

SAVE_EVERY_TURNS = 5
SAVE_EVERY_SECS = 5.0

# agy titles each new conversation with a model call of its own; turns carrying
# this system instruction are recorded with request_class conversation_title
# and never count as a conversation.
CONVERSATION_TITLE_PROMPT = "You are a conversation title generator"

if TYPE_CHECKING:
    from mitmproxy import http

# Response headers copied into the trace by exact lowercase name or prefix
# (request ids, the proxy's timing header, retry and rate-limit state);
# credential-shaped names never are.
_RESPONSE_HEADER_NAMES = {"request-id", "x-request-id", "x-runtime", "retry-after", "server-timing"}
_RESPONSE_HEADER_PREFIXES = ("x-ratelimit-", "ratelimit-")

# Segments marking a credential-bearing header or body key, matched against the
# "-"/"_"/"."-split (body keys also camelCase-split, lowercased) name, never as
# substrings: maxOutputTokens passes while authorization and x-goog-api-key do not.
_SECRET_SEGMENTS = {"auth", "authorization", "key", "apikey", "token", "secret", "cookie", "password",
                    "passphrase", "credential", "credentials", "bearer", "apitoken", "authtoken", "accesstoken",
                    "sessiontoken", "apisecret", "secretkey", "privatekey", "oauth", "jwt", "passcode", "pwd",
                    "passwd", "secrets", "keys", "signature"}
_SEGMENT_SEPARATORS = re.compile(r"[-_.]")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# Body keys captured in reduced form (contents_count, user_message,
# system_instruction, tool_names); the rest of the request lands in
# request.params minus credential-shaped keys, so new fields need no parser change.
_REQUEST_BODY_BULK_KEYS = ("contents", "systemInstruction", "system_instruction", "tools")

# Every summary.sessions entry carries these keys: one entry per conversation
# (agy's cascade id, from the request labels), filled from the recorded turns.
SESSION_FIELDS = {"id": None, "root_id": None, "order": None, "turns": 0, "first_turn_at": None,
                  "last_turn_at": None, "output_tokens": 0, "first_user_message": None}

# mitmproxy's own content decoder (gzip/deflate/br/zstd), used to decode streamed
# SSE bodies. They arrive still-encoded via flow.response.stream, unlike buffered
# flow.response.content (which mitmproxy decodes automatically). Guarded so the
# module imports even without mitmproxy, matching the addon import below.
try:
    from mitmproxy.net import encoding as _mitm_encoding
except Exception:
    _mitm_encoding = None


def _clean_text(value: str) -> str:
    """Header names and values arrive surrogate-escaped; make them JSON-serialisable."""
    return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _secret_segments(name: str) -> bool:
    return any(segment in _SECRET_SEGMENTS for segment in _SEGMENT_SEPARATORS.split(name))


def _secret_body_key(key) -> bool:
    return _secret_segments(_CAMEL_BOUNDARY.sub("_", str(key)).lower())


def _scrub_params(value):
    """Recursively drop credential-shaped keys from a request-body fragment."""
    if isinstance(value, dict):
        return {k: _scrub_params(v) for k, v in value.items() if not _secret_body_key(k)}
    if isinstance(value, list):
        return [_scrub_params(v) for v in value]
    return value


def _pick_headers(headers, names, prefixes) -> dict:
    """Copy headers whose lowercase name is in `names` or starts with one of
    `prefixes`, never one that looks like a credential."""
    picked = {}
    for name, value in headers.items():
        lname = _clean_text(name.lower())
        if _secret_segments(lname):
            continue
        if lname in names or lname.startswith(prefixes):
            picked[lname] = _clean_text(value)
    return picked


def _bump(counter: dict, key) -> None:
    """Count `key`, coerced to str so the trace stays JSON-serialisable."""
    key = key if isinstance(key, str) else repr(key)
    counter[key] = counter.get(key, 0) + 1


def _int_or_zero(value) -> int:
    """Integer fields the wire may carry as null or as a numeric string."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return 0


def _text_of(parts, thought: bool = False) -> str:
    """Join the text parts of a content, thought parts only or non-thought parts only."""
    return "\n".join(
        p["text"] for p in parts
        if isinstance(p, dict) and isinstance(p.get("text"), str) and bool(p.get("thought")) is thought
    )


def _api_error(value) -> dict:
    """An error object as the trace records it: the API's dict, or a wrapper
    around whatever else the body carried."""
    return value if isinstance(value, dict) else {"message": str(value)}


def _error_text(error: dict) -> str:
    kind = error.get("status") or error.get("code") or "error"
    message = error.get("message")
    return f"{kind}: {message}" if message else str(kind)


def _parse_error_body(content: bytes) -> Optional[dict]:
    """Return the `error` object from a Gemini API error body
    ({"error":{"code","message","status",...}}), or None if the body is not one."""
    try:
        data = json_loads(content)
    except Exception:
        return None
    if isinstance(data, dict) and "error" in data and "candidates" not in data:
        return _api_error(data["error"])
    return None


def _iter_sse_data(text: str):
    # SSE recognises only CR, LF and CRLF; str.splitlines() would also break
    # on U+2028/U+2029/NEL, which JSON may carry raw inside strings.
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    data_parts = []
    for line in text.split("\n"):
        if line == "":
            if data_parts:
                yield "\n".join(data_parts)
                data_parts = []
            continue
        if line.startswith("data:"):
            data_parts.append(line[5:].lstrip())
    if data_parts:
        yield "\n".join(data_parts)


def _decode_sse_body(raw: bytes, content_encoding: str) -> bytes:
    """Decode a streamed (possibly truncated) SSE body by its Content-Encoding,
    using mitmproxy's own decoder. Returns the raw bytes for identity/unknown
    encodings or on any decode failure, so the turn is still recorded (the SSE
    parser simply finds no events in undecodable bytes)."""
    if not raw:
        return b""
    enc = (content_encoding or "").lower().strip()
    if enc in ("", "identity") or _mitm_encoding is None:
        return bytes(raw)
    try:
        out = _mitm_encoding.decode(bytes(raw), enc)
        return out if isinstance(out, (bytes, bytearray)) else bytes(raw)
    except Exception:
        return bytes(raw)


class TurnMetrics:
    def __init__(self):
        self.turn_id = 0
        self.timestamp = ""
        # Model named in the request URL (or body); response_model is what served it.
        self.model = ""
        self.response_model = ""
        self.response_id = ""
        # x-request-id response header (the LLM proxy's), distinct from the
        # request_id label agy stamps on its requests (kept in request.params).
        self.request_id = ""

        # main (an agent step) or conversation_title (agy's hidden title call).
        self.request_class = "main"
        # agy's cascade ids from the request labels (the root differs for a
        # subagent's conversation); sessionId is constant across conversations.
        self.conversation_id = ""
        self.root_conversation_id = ""
        self.session_id = None
        self.step_index = None
        # agy build and auth method, from the request's User-Agent.
        self.user_agent = ""

        self.contents_count = 0
        self.user_message = ""
        self.system_instruction = ""
        self.request_size_bytes = 0
        self.tools_count = 0
        self.tool_names = []
        self.max_output_tokens = 0
        # thinkingConfig as sent: a budget (-1 dynamic, 0 off) or a level
        # (LOW/MEDIUM/HIGH); None/"" when absent.
        self.thinking_budget = None
        self.thinking_level = ""
        self.include_thoughts = None
        # Request body minus _REQUEST_BODY_BULK_KEYS and credential-shaped keys.
        self.request_params = {}

        self.request_start = 0.0
        self.first_byte = None
        self.stream_end = None

        # usageMetadata counts; promptTokenCount already includes the cached
        # share, so input_uncached is the part actually billed as fresh input.
        self.input_tokens = 0
        self.output_tokens = 0
        self.thoughts_tokens = 0
        self.cached_tokens = 0
        self.tool_use_tokens = 0
        self.total_tokens = 0
        self.usage = None

        self.thinking_parts = []
        self.text_parts = []
        self.function_calls = []
        self.finish_reason = ""
        self.finish_message = ""
        self.prompt_feedback = None
        self.response_size_bytes = 0
        # Per-type tallies so an unhandled part kind or candidate field stays visible.
        self.part_types = {}
        self.candidate_fields = {}
        self.thought_signatures = 0
        self.traffic_type = ""
        self.trace_id = ""

        # HTTP status, the allowlisted response headers and any API error object.
        self.status_code = None
        self.response_headers = {}
        self.api_errors = []
        self.parse_errors = 0
        self.parse_error_sample = ""

        self.total_events = 0
        self.first_thinking_idx = None
        self.first_text_idx = None

        # Streaming-passthrough state. stream_buf accumulates the still-encoded
        # response body forwarded via flow.response.stream. aborted marks a turn
        # that ended mid-flight or failed (recorded so failures stay visible).
        self.stream_buf = None
        self.content_encoding = ""
        self.was_streamed = False
        self.aborted = False
        self.error_message = ""

    def to_dict(self) -> dict:
        fb, rs, se = self.first_byte, self.request_start, self.stream_end

        ttfb = round((fb - rs) * 1000, 1) if fb and rs else None
        ttlt = round((se - rs) * 1000, 1) if se and rs else None
        stream_dur = (se - fb) if se and fb else 0

        # Estimate timing based on event indices
        ttf_thinking = ttf_answer = None
        if self.total_events > 0 and ttfb and stream_dur > 0:
            ms_per_event = (stream_dur * 1000) / self.total_events
            if self.first_thinking_idx is not None:
                ttf_thinking = round(ttfb + (self.first_thinking_idx * ms_per_event), 1)
            if self.first_text_idx is not None:
                ttf_answer = round(ttfb + (self.first_text_idx * ms_per_event), 1)

        # Throughput counts every generated token: candidatesTokenCount leaves
        # the thoughts out, unlike the other APIs' output counts.
        generated = self.output_tokens + self.thoughts_tokens
        otps = round(generated / (ttlt / 1000), 1) if ttlt and ttlt > 0 and generated > 0 else None

        return {
            "turn": self.turn_id,
            "timestamp": self.timestamp,
            "response_id": self.response_id,
            "request_id": self.request_id,
            "model": self.model,
            "response_model": self.response_model,
            "request": {
                "request_class": self.request_class,
                "conversation_id": self.conversation_id,
                "root_conversation_id": self.root_conversation_id,
                "session_id": self.session_id,
                "step_index": self.step_index,
                "user_agent": self.user_agent,
                "contents_count": self.contents_count,
                "user_message": self.user_message,
                "system_instruction": self.system_instruction,
                "size_bytes": self.request_size_bytes,
                "max_output_tokens": self.max_output_tokens,
                "thinking_budget": self.thinking_budget,
                "thinking_level": self.thinking_level,
                "include_thoughts": self.include_thoughts,
                "tools_count": self.tools_count,
                "tool_names": self.tool_names,
                "params": self.request_params,
            },
            "response": {
                "thinking": "".join(self.thinking_parts),
                "text": "".join(self.text_parts),
                "function_calls": self.function_calls,
                "finish_reason": self.finish_reason,
                "finish_message": self.finish_message,
                "prompt_feedback": self.prompt_feedback,
                "size_bytes": self.response_size_bytes,
                "status_code": self.status_code,
                "headers": self.response_headers,
                "api_errors": self.api_errors,
                "part_types": self.part_types,
                "candidate_fields": self.candidate_fields,
                "thought_signatures": self.thought_signatures,
                "traffic_type": self.traffic_type,
                "trace_id": self.trace_id,
                "parse_errors": self.parse_errors,
                "parse_error_sample": self.parse_error_sample,
            },
            "tokens": {
                "input": self.input_tokens,
                "input_uncached": max(self.input_tokens - self.cached_tokens, 0),
                "output": self.output_tokens,
                "thoughts": self.thoughts_tokens,
                "cached": self.cached_tokens,
                "tool_use": self.tool_use_tokens,
                "total": self.total_tokens,
                "total_input": self.input_tokens,
                "usage": self.usage,
            },
            "latency": {
                "ttfb_ms": ttfb,
                "ttf_thinking_ms": ttf_thinking,
                "ttf_answer_ms": ttf_answer,
                "ttlt_ms": ttlt,
            },
            "tool_call_count": len(self.function_calls),
            "aborted": self.aborted,
            "error": self.error_message or None,
            "throughput": {"output_tokens_per_sec": otps},
            "events_count": self.total_events,
        }


class ConversationLog:
    __slots__ = ('log_dir', 'run_id', 'session_id', 'session_start', 'log_file', 'turns', 'turn_counter',
                 'total_input_tokens', 'total_output_tokens', 'total_thoughts', 'total_cached',
                 'total_latency_ms', 'models_used', 'models_responded', 'request_classes',
                 '_sum_ttfb', '_sum_ttlt', '_sum_otps', '_sum_ttf_thinking', '_sum_ttf_answer',
                 '_cnt_ttfb', '_cnt_ttlt', '_cnt_otps', '_cnt_ttf_thinking', '_cnt_ttf_answer',
                 '_last_save_ts', '_last_save_turn', 'total_tool_calls',
                 'cli_version', 'agy_home', 'aborted_turns')

    def __init__(self, log_dir: Path, run_id: str = "", agy_home: str = ""):
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.session_id: Optional[str] = None
        self.session_start: Optional[str] = None
        self.log_file: Optional[Path] = None
        self.turns: list[dict] = []
        self.turn_counter = 0

        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_thoughts = 0
        self.total_cached = 0
        self.total_latency_ms = 0.0
        self.models_used: set = set()
        self.models_responded: set = set()
        self.request_classes: dict = {}

        self._sum_ttfb = self._sum_ttlt = self._sum_otps = 0.0
        self._sum_ttf_thinking = self._sum_ttf_answer = 0.0
        self._cnt_ttfb = self._cnt_ttlt = self._cnt_otps = 0
        self._cnt_ttf_thinking = self._cnt_ttf_answer = 0
        self._last_save_ts = 0.0
        self._last_save_turn = 0
        self.total_tool_calls = 0
        self.aborted_turns = 0
        # None when agy is not on PATH or `agy --version` is unparseable.
        self.cli_version: Optional[str] = get_cli_version("agy")
        # The app data dir's post-rename per-run path (agy_home/<run_id>/), where
        # agy's raw state is preserved after shutdown. None when --no-agy-home
        # was set or the option was not passed.
        self.agy_home: Optional[str] = agy_home or None

    def _init_session(self, metrics: TurnMetrics):
        if self.log_file is None:
            self.session_start = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.log_file = self.log_dir / "trace.json"
        # The title call carries no cascade id and often completes before the
        # first agent step, so the id waits for a main turn that has one.
        if not self.session_id and metrics.request_class == "main" and metrics.conversation_id:
            self.session_id = metrics.conversation_id

    def _session_label(self) -> str:
        """The conversation id once a main turn carried one, else the first
        response id's prefix, else unknown."""
        if self.session_id:
            return self.session_id
        for t in self.turns:
            if t["response_id"]:
                return t["response_id"][:8]
        return "unknown"

    def add_turn(self, metrics: TurnMetrics) -> tuple[bool, str]:
        """Add a turn and maybe save. Returns (saved, filename) if intermediate save occurred."""
        self._init_session(metrics)
        self.turn_counter += 1
        metrics.turn_id = self.turn_counter

        turn_data = metrics.to_dict()
        self.turns.append(turn_data)
        self.models_used.add(turn_data["model"])
        if turn_data["response_model"]:
            self.models_responded.add(turn_data["response_model"])
        _bump(self.request_classes, turn_data["request"]["request_class"])

        # Aborted turns are recorded for visibility but excluded from token/
        # latency/throughput aggregates (their partial counts would skew averages).
        if turn_data.get("aborted"):
            self.aborted_turns += 1
            return self._maybe_save()

        tokens = turn_data["tokens"]
        latency = turn_data["latency"]
        throughput = turn_data["throughput"]

        self.total_input_tokens += tokens["input"]
        self.total_output_tokens += tokens["output"]
        self.total_thoughts += tokens["thoughts"]
        self.total_cached += tokens["cached"]
        self.total_tool_calls += turn_data["tool_call_count"]

        if latency["ttfb_ms"]:
            self._sum_ttfb += latency["ttfb_ms"]
            self._cnt_ttfb += 1
        if latency["ttf_thinking_ms"]:
            self._sum_ttf_thinking += latency["ttf_thinking_ms"]
            self._cnt_ttf_thinking += 1
        if latency["ttf_answer_ms"]:
            self._sum_ttf_answer += latency["ttf_answer_ms"]
            self._cnt_ttf_answer += 1
        if latency["ttlt_ms"]:
            self._sum_ttlt += latency["ttlt_ms"]
            self._cnt_ttlt += 1
            self.total_latency_ms += latency["ttlt_ms"]
        if throughput["output_tokens_per_sec"]:
            self._sum_otps += throughput["output_tokens_per_sec"]
            self._cnt_otps += 1

        return self._maybe_save()

    def _sessions_summary(self) -> list[dict]:
        """One entry per conversation seen in the turns (keyed by agy's cascade
        id), in order of first appearance; title-generation turns open no
        conversation of their own."""
        sessions: dict = {}
        for t in self.turns:
            if t["request"]["request_class"] != "main":
                continue
            cid = t["request"]["conversation_id"] or None
            entry = sessions.get(cid)
            if entry is None:
                entry = sessions[cid] = {**SESSION_FIELDS, "id": cid, "order": len(sessions) + 1}
                entry["root_id"] = t["request"]["root_conversation_id"] or None
                entry["first_turn_at"] = t["timestamp"]
                entry["first_user_message"] = (t["request"]["user_message"] or "")[:FIRST_PROMPT_CHARS] or None
            entry["turns"] += 1
            entry["last_turn_at"] = t["timestamp"]
            entry["output_tokens"] += t["tokens"]["output"]
        return list(sessions.values())

    def _compute_summary(self) -> dict:
        return {
            "total_turns": len(self.turns),
            "aborted_turns": self.aborted_turns,
            "total_tool_calls": self.total_tool_calls,
            "models_used": sorted(self.models_used),
            "models_responded": sorted(self.models_responded),
            "request_classes": self.request_classes,
            "tokens": {
                "total_input": self.total_input_tokens,
                "total_input_uncached": max(self.total_input_tokens - self.total_cached, 0),
                "total_output": self.total_output_tokens,
                "total_thoughts": self.total_thoughts,
                "total_cached": self.total_cached,
            },
            "latency": {
                "avg_ttfb_ms": round(self._sum_ttfb / self._cnt_ttfb, 1) if self._cnt_ttfb else 0.0,
                "avg_ttf_thinking_ms": round(self._sum_ttf_thinking / self._cnt_ttf_thinking, 1) if self._cnt_ttf_thinking else 0.0,
                "avg_ttf_answer_ms": round(self._sum_ttf_answer / self._cnt_ttf_answer, 1) if self._cnt_ttf_answer else 0.0,
                "avg_ttlt_ms": round(self._sum_ttlt / self._cnt_ttlt, 1) if self._cnt_ttlt else 0.0,
                "total_ms": round(self.total_latency_ms, 1),
            },
            "throughput": {
                "avg_output_tokens_per_sec": round(self._sum_otps / self._cnt_otps, 1) if self._cnt_otps else 0.0,
            },
            "sessions": self._sessions_summary(),
        }

    def _save(self) -> bool:
        if not self.log_file:
            return False
        try:
            data = {
                "session": {
                    "id": self._session_label(),
                    "started_at": self.session_start,
                    "exported_at": datetime.now().isoformat(),
                    "extractor_version": VERSION,
                    "cli_version": self.cli_version,
                    "agy_home": self.agy_home,
                },
                "summary": self._compute_summary(),
                "turns": self.turns,
            }
            write_bytes_atomic(self.log_file, json_dumps(data))
        except Exception as e:
            warn(f"trace save failed: {e}")
            return False
        return True

    def _maybe_save(self) -> tuple[bool, str]:
        """Returns (saved, filename) if a save occurred."""
        now = time.monotonic()
        if (
            self.turn_counter - self._last_save_turn >= SAVE_EVERY_TURNS
            or now - self._last_save_ts >= SAVE_EVERY_SECS
        ):
            if self._save():
                self._last_save_ts = now
                self._last_save_turn = self.turn_counter
                return True, self.log_file.name
        return False, ""

    def save(self) -> tuple[bool, str]:
        """Final save. Returns (saved, filename)."""
        if self._save():
            return True, self.log_file.name if self.log_file else ""
        return False, ""

    def get_final_summary(self) -> str:
        if not self.turns:
            return "No conversation data captured."

        summary = self._compute_summary()
        tok = summary["tokens"]
        lat = summary["latency"]

        lines = [
            f"Session: {self._session_label()}",
            f"  Turns: {summary['total_turns']}",
            f"  Models: {', '.join(summary['models_used'])}",
            f"  Tokens: {tok['total_input']:,} in / {tok['total_output']:,} out ({tok['total_thoughts']:,} thoughts)",
            f"  Avg TTFB: {lat['avg_ttfb_ms']:.0f}ms",
            f"  Total time: {lat['total_ms']/1000:.1f}s",
        ]

        return "\n".join(lines)


try:
    from mitmproxy import http, ctx

    class AntigravityLatencyAddon:
        __slots__ = ('active_requests', 'conversation_log', '_seen_conversations', '_shutdown_flag')

        def __init__(self):
            self.active_requests: dict[str, TurnMetrics] = {}
            self.conversation_log: Optional[ConversationLog] = None
            # Conversation ids announced on the terminal so far.
            self._seen_conversations: set = set()
            self._shutdown_flag: bool = False

        def load(self, loader):
            loader.add_option(name="latency_log_dir", typespec=str, default="",
                              help="Directory for logging conversations")
            loader.add_option(name="run_id", typespec=str, default="",
                              help="Run identifier of the extractor run this trace belongs to")
            loader.add_option(name="agy_home", typespec=str, default="",
                              help="Per-run path under agy_home/ where agy's raw state (conversation transcripts and SQLite trajectories) ends up after the shutdown rename (agy_home/<run_id>/). Recorded as session.agy_home in the JSON trace. Differs from the --app_data_dir literal in the launch command, which names the stable runtime path agy_home/active_<port>/ relative to ~/.gemini/.")

        def configure(self, updates):
            # Only initialize once: a later runtime option change must not discard
            # the in-flight session's accumulated turns.
            if self.conversation_log is not None:
                return
            if "latency_log_dir" in updates or "run_id" in updates or "agy_home" in updates:
                log_dir = ctx.options.latency_log_dir
                if log_dir:
                    self.conversation_log = ConversationLog(Path(log_dir), run_id=ctx.options.run_id, agy_home=ctx.options.agy_home)

        def running(self):
            status("Proxy ready. Waiting for Antigravity CLI to connect...")

        def done(self):
            """Called when proxy shuts down (Ctrl+C)."""
            if self._shutdown_flag:
                return
            self._shutdown_flag = True
            # Printed here rather than by main.py: on a terminal Ctrl+C reaches
            # both processes and this one answers first.
            print(flush=True)
            log = self.conversation_log
            status("Stopping: saving the trace, then the CLI's files..." if log and log.agy_home else "Stopping: saving the trace...")

            # Tracked turns still in flight at shutdown were never recorded (e.g. a
            # mid-turn Ctrl+C). Surface the count rather than dropping them silently.
            if self.active_requests:
                warn(f"{plural(len(self.active_requests), 'request')} still in flight at shutdown (not recorded)")

            saved = False
            if log:
                saved, filename = log.save()
                if saved:
                    ctx.log.info(f"[LOG] Final save completed → {filename}")

            if log and log.log_file and log.turns:
                if saved:
                    status(f"Trace saved: {plural(len(log.turns), 'turn')} in {log.log_file}")
                else:
                    warn(f"final save failed, {log.log_file} holds the last checkpoint if any")
            else:
                status("No API traffic was recorded, so there is no trace.json.")

        def http_connect_error(self, flow: http.HTTPFlow):
            connect_failure(flow)

        def _note_conversation(self, metrics: TurnMetrics) -> None:
            """Announce the first agent step of each conversation."""
            if metrics.request_class != "main" or metrics.conversation_id in self._seen_conversations:
                return
            self._seen_conversations.add(metrics.conversation_id)
            who = f"Antigravity conversation {metrics.conversation_id[:8]}" if metrics.conversation_id else "Antigravity CLI"
            status(f"{who} connected, model {metrics.model}")

        def _announce_turn(self) -> None:
            turn = self.conversation_log.turns[-1]
            kind = "conversation title" if turn["request"]["request_class"] == "conversation_title" else ""
            status(turn_line(turn, thinking=turn["tokens"].get("thoughts"), kind=kind), level="WARNING" if turn.get("aborted") else None)

        def request(self, flow: http.HTTPFlow):
            req = flow.request
            if not any(host in req.host for host in ANTIGRAVITY_API_HOSTS):
                return

            # Model calls only: streaming or unary generateContent. Everything
            # else on these hosts (model listings, token counts) is not a turn.
            path = req.path.split("?", 1)[0]
            if req.method != "POST" or not (path.endswith(":streamGenerateContent") or path.endswith(":generateContent")):
                return

            try:
                body = json_loads(req.content)
                if not isinstance(body, dict):
                    return
                # The Cloud Code API wraps the GenerateContent body in `request`
                # with the model and the envelope fields beside it.
                inner = body.get("request") if isinstance(body.get("request"), dict) else None
                request_data = inner if inner is not None else body
                contents = request_data.get("contents") or []
                system_inst = request_data.get("systemInstruction") or request_data.get("system_instruction") or {}
                tools = request_data.get("tools") or []
                gen_config = request_data.get("generationConfig") or {}
                thinking_config = gen_config.get("thinkingConfig") or {}
                labels = request_data.get("labels") if isinstance(request_data.get("labels"), dict) else {}

                metrics = TurnMetrics()
                metrics.timestamp = datetime.now().isoformat()
                metrics.request_start = time.perf_counter()
                # Model in the URL path (Gemini API, gateway) or the body (Cloud Code).
                if "/models/" in path:
                    metrics.model = path.split("/models/")[-1].split(":")[0]
                else:
                    metrics.model = body.get("model") or request_data.get("model") or "unknown"
                metrics.contents_count = len(contents)
                metrics.request_size_bytes = len(req.content) if req.content else 0
                metrics.user_agent = _clean_text(req.headers.get("user-agent", ""))
                metrics.max_output_tokens = _int_or_zero(gen_config.get("maxOutputTokens"))
                budget = thinking_config.get("thinkingBudget")
                metrics.thinking_budget = budget if isinstance(budget, int) and not isinstance(budget, bool) else None
                metrics.thinking_level = thinking_config.get("thinkingLevel") or ""
                include = thinking_config.get("includeThoughts")
                metrics.include_thoughts = include if isinstance(include, bool) else None
                metrics.conversation_id = str(labels.get("cascade_id") or "")
                metrics.root_conversation_id = str(labels.get("root_cascade_id") or "")
                session_id = request_data.get("sessionId", body.get("sessionId"))
                metrics.session_id = str(session_id) if session_id is not None else None
                step = labels.get("last_step_index")
                metrics.step_index = _int_or_zero(step) if step is not None else None

                params = {k: v for k, v in request_data.items() if k not in _REQUEST_BODY_BULK_KEYS}
                if inner is not None:
                    params["envelope"] = {k: v for k, v in body.items() if k != "request"}
                metrics.request_params = _scrub_params(params)

                # Tool declarations, plus any built-in tool given as its own key.
                for tool in tools:
                    if not isinstance(tool, dict):
                        continue
                    declarations = tool.get("functionDeclarations")
                    if isinstance(declarations, list):
                        metrics.tools_count += len(declarations)
                        metrics.tool_names.extend(d.get("name") or "" for d in declarations if isinstance(d, dict))
                    else:
                        metrics.tools_count += len(tool)
                        metrics.tool_names.extend(str(k) for k in tool)

                # The latest user content with text: agy wraps the prompt in
                # <USER_REQUEST> tags; tool results travel as functionResponse parts.
                for content in reversed(contents):
                    if isinstance(content, dict) and content.get("role") == "user":
                        text = _text_of(content.get("parts") or [])
                        if text:
                            metrics.user_message = text
                            break

                if isinstance(system_inst, dict):
                    metrics.system_instruction = _text_of(system_inst.get("parts") or [])
                elif isinstance(system_inst, str):
                    metrics.system_instruction = system_inst
                if metrics.system_instruction.startswith(CONVERSATION_TITLE_PROMPT):
                    metrics.request_class = "conversation_title"

                self._note_conversation(metrics)

                self.active_requests[flow.id] = metrics
                ctx.log.info(f"[TURN] Started: {metrics.model} ({metrics.request_class})")

            except Exception as e:
                ctx.log.warn(f"[TURN] Parse error: {e}")

        def responseheaders(self, flow: http.HTTPFlow):
            metrics = self.active_requests.get(flow.id)
            if not metrics:
                return

            metrics.first_byte = time.perf_counter()

            # Forward SSE chunks to the client as they arrive instead of mitmproxy's
            # default buffer-until-complete, so the client is not blocked until the
            # upstream response finishes. The tap copies each chunk for metric
            # parsing while passing it through unchanged. Non-SSE responses stay
            # buffered. Installed before any header parsing so a malformed header
            # can never leave the response buffered.
            h = flow.response.headers
            if "text/event-stream" in h.get("content-type", ""):
                metrics.content_encoding = h.get("content-encoding", "")
                metrics.was_streamed = True
                metrics.stream_buf = bytearray()
                buf = metrics.stream_buf

                def stream_handler(chunk: bytes) -> bytes:
                    if chunk:
                        buf.extend(chunk)
                    return chunk

                flow.response.stream = stream_handler

            metrics.status_code = flow.response.status_code
            metrics.response_headers = _pick_headers(h, _RESPONSE_HEADER_NAMES, _RESPONSE_HEADER_PREFIXES)
            metrics.request_id = _clean_text(h.get("x-request-id", h.get("request-id", "")))

        def response(self, flow: http.HTTPFlow):
            metrics = self.active_requests.pop(flow.id, None)
            if not metrics:
                return

            metrics.stream_end = time.perf_counter()
            # Streamed flows leave flow.response.content empty, so parse the bytes
            # the tap accumulated (decoded by the captured Content-Encoding).
            if metrics.was_streamed:
                content = _decode_sse_body(metrics.stream_buf or b"", metrics.content_encoding)
            else:
                # strict=False returns an undecodable body raw instead of
                # raising, so the turn is still recorded.
                content = flow.response.get_content(strict=False)
            self._record_body(metrics, content)

            # An API error (error body or in-stream error object) or an HTTP error
            # status is a failed turn, even with a non-API body such as an HTML 502.
            if metrics.api_errors or (metrics.status_code is not None and metrics.status_code >= 400):
                metrics.aborted = True
                if not metrics.error_message:
                    metrics.error_message = f"HTTP {metrics.status_code}"

            # A prompt the API refused to answer arrives as promptFeedback with
            # no candidates; a response that never reached a finishReason ended
            # early (upstream closed mid-stream, or an empty 2xx body). Every
            # tracked request records exactly one turn, here or in the error hook.
            if not metrics.aborted and isinstance(metrics.prompt_feedback, dict) and metrics.prompt_feedback.get("blockReason"):
                metrics.aborted = True
                metrics.error_message = f"prompt blocked: {metrics.prompt_feedback.get('blockReason')}"
            if not metrics.finish_reason and not metrics.aborted:
                metrics.aborted = True
                metrics.error_message = "response ended before completion (no finishReason)"

            if self.conversation_log:
                saved, filename = self.conversation_log.add_turn(metrics)
                if saved:
                    ctx.log.info(f"[LOG] Checkpoint saved → {filename}")
                self._announce_turn()

        def error(self, flow: http.HTTPFlow):
            # A flow that errors mid-stream (client disconnect, upstream cut, etc.)
            # never reaches the response hook, so this hook records the partial turn
            # from whatever the tap salvaged, keeping the failure visible. pop()
            # keeps this safe against mitmproxy versions that fire both error and
            # response for one flow.
            metrics = self.active_requests.pop(flow.id, None)
            if not metrics:
                return

            metrics.stream_end = time.perf_counter()
            metrics.aborted = True
            if metrics.was_streamed and metrics.stream_buf:
                self._record_body(metrics, _decode_sse_body(metrics.stream_buf, metrics.content_encoding))
            # An API error salvaged from the body is the more specific cause; the
            # transport error is the fallback, prefixed with any HTTP error status.
            if not metrics.error_message:
                transport = str(flow.error) if flow.error else "stream aborted"
                if metrics.status_code is not None and metrics.status_code >= 400:
                    metrics.error_message = f"HTTP {metrics.status_code}: {transport}"
                else:
                    metrics.error_message = transport

            if self.conversation_log:
                saved, filename = self.conversation_log.add_turn(metrics)
                if saved:
                    ctx.log.info(f"[LOG] Aborted turn recorded → {filename}")
                self._announce_turn()

        def _record_body(self, metrics: TurnMetrics, content: bytes) -> None:
            """Parse a response body: an API error object, a unary JSON response,
            or SSE (a streamed body with no SSE event is retried as an error
            object). Error objects land in api_errors; the caller decides whether
            the turn is aborted."""
            if not content:
                return
            metrics.response_size_bytes = len(content)
            error = None if metrics.was_streamed else _parse_error_body(content)
            if error is None:
                if metrics.was_streamed:
                    self._parse_sse(content, metrics)
                    if metrics.total_events == 0:
                        error = _parse_error_body(content)
                else:
                    self._parse_unary(content, metrics)
            if error is not None:
                # Scrubbed: the LLM proxy's 401 body echoes a masked key fragment.
                metrics.api_errors.append(_scrub_params(error))
                metrics.error_message = f"HTTP {metrics.status_code}: {_error_text(error)}"

        def _parse_unary(self, content: bytes, m: TurnMetrics) -> None:
            """A non-streamed 2xx body: one GenerateContentResponse, the JSON
            array a streamGenerateContent call without alt=sse returns, or SSE
            sent without its content type."""
            try:
                data = json_loads(content)
            except Exception:
                self._parse_sse(content, m)
                return
            chunks = data if isinstance(data, list) else [data]
            for idx, chunk in enumerate(chunks):
                if not isinstance(chunk, dict):
                    continue
                m.total_events += 1
                try:
                    self._consume_chunk(chunk, m, idx)
                except Exception as e:
                    m.parse_errors += 1
                    if not m.parse_error_sample:
                        m.parse_error_sample = f"{type(e).__name__}: {str(e)[:200]}"

        def _parse_sse(self, content: bytes, m: TurnMetrics):
            try:
                text = content.decode("utf-8", errors="ignore")
            except Exception:
                return

            event_idx = 0

            for data_str in _iter_sse_data(text):
                if not data_str or data_str == "[DONE]":
                    continue

                m.total_events += 1

                try:
                    data = json_loads(data_str)
                    if isinstance(data, dict):
                        self._consume_chunk(data, m, event_idx)
                except Exception as e:
                    m.parse_errors += 1
                    if not m.parse_error_sample:
                        m.parse_error_sample = f"{type(e).__name__}: {str(e)[:200]}"

                event_idx += 1

        def _consume_chunk(self, data: dict, m: TurnMetrics, event_idx: int) -> None:
            # Response data location: top-level (Gemini API) or nested in
            # `response` (Cloud Code), where traceId sits beside it.
            response_data = data.get("response") if isinstance(data.get("response"), dict) else data
            if isinstance(data.get("traceId"), str) and not m.trace_id:
                m.trace_id = data["traceId"]

            # An error object in place of (or inside) a chunk fails the turn.
            if isinstance(response_data.get("error"), dict):
                error = _api_error(response_data["error"])
                m.api_errors.append(_scrub_params(error))
                m.error_message = f"HTTP {m.status_code}: {_error_text(error)}"

            if not m.response_id and isinstance(response_data.get("responseId"), str):
                m.response_id = response_data["responseId"]
            if isinstance(response_data.get("modelVersion"), str):
                m.response_model = response_data["modelVersion"]
            if isinstance(response_data.get("promptFeedback"), dict):
                m.prompt_feedback = response_data["promptFeedback"]

            for candidate in response_data.get("candidates") or []:
                if not isinstance(candidate, dict):
                    continue
                for key in candidate:
                    if key not in ("content", "index", "finishReason"):
                        _bump(m.candidate_fields, key)
                if candidate.get("finishReason"):
                    m.finish_reason = str(candidate["finishReason"])
                if candidate.get("finishMessage"):
                    m.finish_message = str(candidate["finishMessage"])

                content_obj = candidate.get("content") or {}
                for part in content_obj.get("parts") or []:
                    if not isinstance(part, dict):
                        continue
                    if "thoughtSignature" in part:
                        m.thought_signatures += 1
                    if part.get("thought") is True:
                        _bump(m.part_types, "thought")
                        if m.first_thinking_idx is None:
                            m.first_thinking_idx = event_idx
                        if isinstance(part.get("text"), str):
                            m.thinking_parts.append(part["text"])
                    elif isinstance(part.get("text"), str):
                        _bump(m.part_types, "text")
                        if part["text"]:
                            if m.first_text_idx is None:
                                m.first_text_idx = event_idx
                            m.text_parts.append(part["text"])
                    elif isinstance(part.get("functionCall"), dict):
                        _bump(m.part_types, "functionCall")
                        fc = part["functionCall"]
                        m.function_calls.append({
                            "name": fc.get("name", ""),
                            "args": fc.get("args", {}),
                            "id": fc.get("id"),
                        })
                    else:
                        for key in part:
                            if key != "thoughtSignature":
                                _bump(m.part_types, key)

            # usageMetadata grows chunk by chunk; the last one is authoritative.
            usage = response_data.get("usageMetadata")
            if isinstance(usage, dict) and usage:
                m.usage = usage
                m.input_tokens = _int_or_zero(usage.get("promptTokenCount"))
                m.output_tokens = _int_or_zero(usage.get("candidatesTokenCount"))
                m.total_tokens = _int_or_zero(usage.get("totalTokenCount"))
                m.thoughts_tokens = _int_or_zero(usage.get("thoughtsTokenCount"))
                m.cached_tokens = _int_or_zero(usage.get("cachedContentTokenCount"))
                m.tool_use_tokens = _int_or_zero(usage.get("toolUsePromptTokenCount"))
                if isinstance(usage.get("trafficType"), str):
                    m.traffic_type = usage["trafficType"]

    addons = [AntigravityLatencyAddon()]

except ImportError:
    addons = []


if __name__ == "__main__":
    sys.exit("This file is a mitmproxy addon; start a run with main.py (see the README).")
