"""Muse Code Trace Extractor - captures conversations with latency metrics."""

from __future__ import annotations

import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import orjson

from cli_utils import MUSE_API_HOSTS, VERSION, get_cli_version
from console import connect_failure, plural, status, turn_line, warn
from session_artifacts import FIRST_PROMPT_CHARS, write_bytes_atomic

def json_loads(s): return orjson.loads(s)
def json_dumps(obj): return orjson.dumps(obj, option=orjson.OPT_INDENT_2)

SAVE_EVERY_TURNS = 5
SAVE_EVERY_SECS = 5.0

# Muse labels each model call with the agent making it (x-tbh-agent-role): main
# for the agent's own steps, workflow-agent for the agents it delegates work to,
# reminder:<name> for the observer agents it runs beside each step and after a
# run (skill, verify, goal, ...) on a smaller model, prompt-hint and the other
# side calls. The role's first segment is the turn's request_class; main turns
# are the conversation.
MAIN_REQUEST_CLASS = "main"
# Muse's auxiliary calls: recorded in full but kept out of the aggregates, which
# cover the agent's work (main and workflow-agent turns).
AUXILIARY_REQUEST_CLASSES = {"reminder", "prompt-hint", "away-recap", "session-description", "judge",
                             "summarizer", "web-fetch", "approval-judge", "side_call"}

if TYPE_CHECKING:
    from mitmproxy import http

# Response headers copied into the trace by exact lowercase name or prefix
# (Meta's request ids, server-timing, retry and rate-limit state); credential-shaped names never are.
_RESPONSE_HEADER_NAMES = {"x-fb-request-id", "x-fb-trace-id", "retry-after", "server-timing"}
_RESPONSE_HEADER_PREFIXES = ("x-ratelimit-", "ratelimit-")

# Segments marking a credential-bearing header or body key, matched against the
# "-"/"_"/"."-split (body keys also camelCase-split, lowercased) name, never as
# substrings: max_output_tokens passes while authorization does not.
_SECRET_SEGMENTS = {"auth", "authorization", "key", "apikey", "token", "secret", "cookie", "password",
                    "passphrase", "credential", "credentials", "bearer", "apitoken", "authtoken", "accesstoken",
                    "sessiontoken", "apisecret", "secretkey", "privatekey", "oauth", "jwt", "passcode", "pwd",
                    "passwd", "secrets", "keys", "signature"}
_SEGMENT_SEPARATORS = re.compile(r"[-_.]")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# Body keys captured in reduced form (messages_count, user_message, instructions,
# developer_message, tool_names); the rest of the request lands in
# request.params minus credential-shaped keys, so new fields need no parser change.
_REQUEST_BODY_BULK_KEYS = ("input", "instructions", "tools")

# Every summary.sessions entry carries these keys: one entry per Muse session
# the main agent ran in (x-tbh-session-id), filled from the recorded turns.
SESSION_FIELDS = {"id": None, "order": None, "turns": 0, "first_turn_at": None,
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


def _message_text(content) -> str:
    """The text of an input message: a plain string, or the text parts of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p["text"] for p in content
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    return ""


def _api_error(value) -> dict:
    """An error object as the trace records it: the API's dict, or a wrapper
    around whatever else the body carried."""
    return value if isinstance(value, dict) else {"message": str(value)}


def _error_text(error: dict) -> str:
    kind = error.get("code") or error.get("type") or "error"
    message = error.get("message")
    return f"{kind}: {message}" if message else str(kind)


def _parse_error_body(content: bytes) -> Optional[dict]:
    """Return the `error` object from a Meta API error body
    ({"error":{"message","type","code",...}}), or None if the body is not one."""
    try:
        data = json_loads(content)
    except Exception:
        return None
    if isinstance(data, dict) and data.get("error") is not None and data.get("object") != "response":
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
        # Model named in the request body; response_model is what served it.
        self.model = ""
        self.response_model = ""
        self.response_id = ""
        # x-fb-request-id response header, when the response carries one.
        self.request_id = ""

        # The role Muse stamped on the call and the request_class derived from it.
        self.agent_role = ""
        self.request_class = MAIN_REQUEST_CLASS
        # Muse's session id for the call (x-tbh-session-id); each observer agent
        # runs in a session of its own.
        self.session_id = ""
        # tbh:tui (interactive) or tbh:exec (headless), from x-client-id.
        self.client_id = ""
        # "1" when the call was made in contributor mode; Muse sends the header
        # only then, so "" otherwise.
        self.contributor_mode = ""
        self.user_agent = ""

        self.messages_count = 0
        self.user_message = ""
        self.instructions = ""
        self.developer_message = ""
        self.request_size_bytes = 0
        self.reasoning_effort = ""
        self.reasoning_summary_mode = ""
        self.tools_count = 0
        self.tool_names = []
        self.prompt_cache_key = ""
        # Request body minus _REQUEST_BODY_BULK_KEYS and credential-shaped keys.
        self.request_params = {}

        self.request_start = 0.0
        self.first_byte = None
        self.stream_end = None
        self.created_at = None
        self.completed_at = None

        # usage counts; input_tokens already includes the cached share and
        # output_tokens the reasoning share.
        self.input_tokens = 0
        self.output_tokens = 0
        self.reasoning_tokens = 0
        self.cached_tokens = 0
        self.total_tokens = 0
        self.usage = None

        self.reasoning_summary_parts = []
        self.reasoning_text_parts = []
        self.text_parts = []
        self.tool_calls = []
        self.status = ""
        # response.completed incomplete_details (why the model stopped early), else None.
        self.incomplete_details = None
        self.response_size_bytes = 0
        self.service_tier = ""
        # Per-type tallies of SSE events, output items and message phases, so an
        # unhandled type stays visible.
        self.event_types = {}
        self.item_types = {}
        self.message_phases = {}
        self.reasoning_items = 0
        # The subscription quota Meta reports after the response (used_percent and
        # reset time of the current window and of the week), None when it sent none.
        self.subscription_usage = None

        # HTTP status, the allowlisted response headers and any API error object.
        self.status_code = None
        self.response_headers = {}
        self.api_errors = []
        self.parse_errors = 0
        self.parse_error_sample = ""

        self.total_events = 0
        self.first_reasoning_seq = None
        self.first_text_seq = None
        self.last_reasoning_seq = None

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

        server_time_ms = None
        if self.created_at and self.completed_at:
            server_time_ms = round((self.completed_at - self.created_at) * 1000, 1)

        # Estimate timing based on sequence numbers
        ttf_thinking = ttf_answer = ttlt_thinking = None
        if self.total_events > 0 and ttfb and stream_dur > 0:
            ms_per_event = (stream_dur * 1000) / self.total_events
            if self.first_reasoning_seq is not None:
                ttf_thinking = round(ttfb + (self.first_reasoning_seq * ms_per_event), 1)
            if self.first_text_seq is not None:
                ttf_answer = round(ttfb + (self.first_text_seq * ms_per_event), 1)
            if self.last_reasoning_seq is not None:
                ttlt_thinking = round(ttfb + (self.last_reasoning_seq * ms_per_event), 1)

        otps = round(self.output_tokens / (ttlt / 1000), 1) if ttlt and ttlt > 0 and self.output_tokens > 0 else None

        return {
            "turn": self.turn_id,
            "timestamp": self.timestamp,
            "response_id": self.response_id,
            "request_id": self.request_id,
            "model": self.model,
            "response_model": self.response_model,
            "service_tier": self.service_tier,
            "request": {
                "request_class": self.request_class,
                "agent_role": self.agent_role,
                "session_id": self.session_id,
                "client_id": self.client_id,
                "contributor_mode": self.contributor_mode,
                "user_agent": self.user_agent,
                "messages_count": self.messages_count,
                "user_message": self.user_message,
                "instructions": self.instructions,
                "developer_message": self.developer_message,
                "size_bytes": self.request_size_bytes,
                "reasoning_effort": self.reasoning_effort,
                "reasoning_summary": self.reasoning_summary_mode,
                "tools_count": self.tools_count,
                "tool_names": self.tool_names,
                "prompt_cache_key": self.prompt_cache_key,
                "params": self.request_params,
            },
            "response": {
                "reasoning_summary": " ".join(self.reasoning_summary_parts),
                "reasoning_text": "".join(self.reasoning_text_parts),
                "text": "".join(self.text_parts),
                "tool_calls": self.tool_calls,
                "status": self.status,
                "incomplete_details": self.incomplete_details,
                "size_bytes": self.response_size_bytes,
                "status_code": self.status_code,
                "headers": self.response_headers,
                "api_errors": self.api_errors,
                "event_types": self.event_types,
                "item_types": self.item_types,
                "message_phases": self.message_phases,
                "reasoning_items": self.reasoning_items,
                "parse_errors": self.parse_errors,
                "parse_error_sample": self.parse_error_sample,
            },
            "tokens": {
                "input": self.input_tokens,
                "input_uncached": max(self.input_tokens - self.cached_tokens, 0),
                "output": self.output_tokens,
                "reasoning": self.reasoning_tokens,
                "cached": self.cached_tokens,
                "total": self.total_tokens,
                "total_input": self.input_tokens,
                "usage": self.usage,
            },
            "latency": {
                "server_time_ms": server_time_ms,
                "ttfb_ms": ttfb,
                "ttf_thinking_ms": ttf_thinking,
                "ttf_answer_ms": ttf_answer,
                "ttlt_thinking_ms": ttlt_thinking,
                "ttlt_ms": ttlt,
            },
            "subscription_usage": self.subscription_usage,
            "tool_call_count": len(self.tool_calls),
            "aborted": self.aborted,
            "error": self.error_message or None,
            "throughput": {"output_tokens_per_sec": otps},
            "events_count": self.total_events,
        }


class ConversationLog:
    __slots__ = ('log_dir', 'run_id', 'session_id', 'session_start', 'log_file', 'turns', 'turn_counter',
                 'total_input_tokens', 'total_output_tokens', 'total_cached', 'total_reasoning',
                 'total_latency_ms', 'models_used', 'models_responded', 'request_classes',
                 'subscription_usage',
                 '_sum_server', '_sum_ttfb', '_sum_ttlt', '_sum_otps', '_sum_ttf_thinking', '_sum_ttf_answer',
                 '_cnt_server', '_cnt_ttfb', '_cnt_ttlt', '_cnt_otps', '_cnt_ttf_thinking', '_cnt_ttf_answer',
                 '_last_save_ts', '_last_save_turn', 'total_tool_calls',
                 'cli_version', 'aborted_turns')

    def __init__(self, log_dir: Path, run_id: str = ""):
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
        self.total_cached = 0
        self.total_reasoning = 0
        self.total_latency_ms = 0.0
        self.models_used: set = set()
        self.models_responded: set = set()
        self.request_classes: dict = {}
        # The last subscription quota reported in the run, None if none was.
        self.subscription_usage: Optional[dict] = None

        self._sum_server = self._sum_ttfb = self._sum_ttlt = self._sum_otps = 0.0
        self._sum_ttf_thinking = self._sum_ttf_answer = 0.0
        self._cnt_server = self._cnt_ttfb = self._cnt_ttlt = self._cnt_otps = 0
        self._cnt_ttf_thinking = self._cnt_ttf_answer = 0
        self._last_save_ts = 0.0
        self._last_save_turn = 0
        self.total_tool_calls = 0
        self.aborted_turns = 0
        # None when muse is not on PATH or `muse --version` is unparseable.
        self.cli_version: Optional[str] = get_cli_version("muse")

    def _init_session(self, metrics: TurnMetrics):
        if self.log_file is None:
            self.session_start = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.log_file = self.log_dir / "trace.json"
        # Observer calls run in sessions of their own and may complete before the
        # first agent step, so the id waits for a main turn.
        if not self.session_id and metrics.request_class == MAIN_REQUEST_CLASS and metrics.session_id:
            self.session_id = metrics.session_id

    def _session_label(self) -> str:
        """The main agent's session id once a main turn carried one, else the
        first response id's prefix, else unknown."""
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
        if turn_data["subscription_usage"] is not None:
            self.subscription_usage = turn_data["subscription_usage"]

        # Aborted turns are recorded for visibility but excluded from token/
        # latency/throughput aggregates (their partial counts would skew averages).
        if turn_data.get("aborted"):
            self.aborted_turns += 1
            return self._maybe_save()

        if turn_data["request"]["request_class"] in AUXILIARY_REQUEST_CLASSES:
            return self._maybe_save()

        tokens = turn_data["tokens"]
        latency = turn_data["latency"]
        throughput = turn_data["throughput"]

        self.total_input_tokens += tokens["input"]
        self.total_output_tokens += tokens["output"]
        self.total_cached += tokens["cached"]
        self.total_reasoning += tokens["reasoning"]
        self.total_tool_calls += turn_data["tool_call_count"]

        if latency["server_time_ms"]:
            self._sum_server += latency["server_time_ms"]
            self._cnt_server += 1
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
        """One entry per Muse session the main agent ran in (keyed by its session
        id), in order of first appearance; workflow agents, observers and side
        calls run in sessions of their own and get no entry."""
        sessions: dict = {}
        for t in self.turns:
            if t["request"]["request_class"] != MAIN_REQUEST_CLASS:
                continue
            sid = t["request"]["session_id"] or None
            entry = sessions.get(sid)
            if entry is None:
                entry = sessions[sid] = {**SESSION_FIELDS, "id": sid, "order": len(sessions) + 1}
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
                "total_reasoning": self.total_reasoning,
                "total_cached": self.total_cached,
            },
            "latency": {
                "avg_server_time_ms": round(self._sum_server / self._cnt_server, 1) if self._cnt_server else 0.0,
                "avg_ttfb_ms": round(self._sum_ttfb / self._cnt_ttfb, 1) if self._cnt_ttfb else 0.0,
                "avg_ttf_thinking_ms": round(self._sum_ttf_thinking / self._cnt_ttf_thinking, 1) if self._cnt_ttf_thinking else 0.0,
                "avg_ttf_answer_ms": round(self._sum_ttf_answer / self._cnt_ttf_answer, 1) if self._cnt_ttf_answer else 0.0,
                "avg_ttlt_ms": round(self._sum_ttlt / self._cnt_ttlt, 1) if self._cnt_ttlt else 0.0,
                "total_ms": round(self.total_latency_ms, 1),
            },
            "throughput": {
                "avg_output_tokens_per_sec": round(self._sum_otps / self._cnt_otps, 1) if self._cnt_otps else 0.0,
            },
            "subscription_usage": self.subscription_usage,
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
            f"  Tokens: {tok['total_input']:,} in / {tok['total_output']:,} out ({tok['total_reasoning']:,} reasoning)",
            f"  Avg TTFB: {lat['avg_ttfb_ms']:.0f}ms",
            f"  Total time: {lat['total_ms']/1000:.1f}s",
        ]

        return "\n".join(lines)


try:
    from mitmproxy import http, ctx

    class MuseLatencyAddon:
        __slots__ = ('active_requests', 'conversation_log', '_seen_sessions', '_shutdown_flag')

        def __init__(self):
            self.active_requests: dict[str, TurnMetrics] = {}
            self.conversation_log: Optional[ConversationLog] = None
            # Session ids announced on the terminal so far.
            self._seen_sessions: set = set()
            self._shutdown_flag: bool = False

        def load(self, loader):
            loader.add_option(name="latency_log_dir", typespec=str, default="",
                              help="Directory for logging conversations")
            loader.add_option(name="run_id", typespec=str, default="",
                              help="Run identifier of the extractor run this trace belongs to")

        def configure(self, updates):
            # Only initialize once: a later runtime option change must not discard
            # the in-flight session's accumulated turns.
            if self.conversation_log is not None:
                return
            if "latency_log_dir" in updates or "run_id" in updates:
                log_dir = ctx.options.latency_log_dir
                if log_dir:
                    self.conversation_log = ConversationLog(Path(log_dir), run_id=ctx.options.run_id)

        def running(self):
            status("Proxy ready. Waiting for Muse Code to connect...")

        def done(self):
            """Called when proxy shuts down (Ctrl+C)."""
            if self._shutdown_flag:
                return
            self._shutdown_flag = True
            # Printed here rather than by main.py: on a terminal Ctrl+C reaches
            # both processes and this one answers first.
            print(flush=True)
            log = self.conversation_log
            status("Stopping: saving the trace, then the CLI's files...")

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

        def _note_session(self, metrics: TurnMetrics) -> None:
            """Announce the first step of the main agent in each session."""
            if metrics.request_class != MAIN_REQUEST_CLASS or metrics.session_id in self._seen_sessions:
                return
            self._seen_sessions.add(metrics.session_id)
            who = f"Muse session {metrics.session_id[:8]}" if metrics.session_id else "Muse Code"
            status(f"{who} connected, model {metrics.model}")

        def _announce_turn(self) -> None:
            turn = self.conversation_log.turns[-1]
            # Workflow agents, observers and side calls show the role Muse stamped on the call.
            kind = turn["request"]["agent_role"] if turn["request"]["request_class"] != MAIN_REQUEST_CLASS else ""
            status(turn_line(turn, thinking=turn["tokens"].get("reasoning"), kind=kind), level="WARNING" if turn.get("aborted") else None)

        def request(self, flow: http.HTTPFlow):
            req = flow.request
            if not any(host in req.host for host in MUSE_API_HOSTS):
                return

            # Model calls only. Everything else on the host (the model catalog
            # Muse fetches at startup) is not a turn.
            path = req.path.split("?", 1)[0]
            if req.method != "POST" or not path.endswith("/responses"):
                return

            try:
                body = json_loads(req.content)
                if not isinstance(body, dict):
                    return
                input_items = body.get("input") if isinstance(body.get("input"), list) else []
                reasoning = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else {}
                tools = body.get("tools") if isinstance(body.get("tools"), list) else []

                metrics = TurnMetrics()
                metrics.timestamp = datetime.now().isoformat()
                metrics.request_start = time.perf_counter()
                metrics.model = body.get("model") or "unknown"
                metrics.messages_count = len(input_items)
                metrics.request_size_bytes = len(req.content) if req.content else 0
                metrics.agent_role = _clean_text(req.headers.get("x-tbh-agent-role", ""))
                metrics.request_class = metrics.agent_role.split(":", 1)[0] or "unknown"
                metrics.session_id = _clean_text(req.headers.get("x-tbh-session-id", ""))
                metrics.client_id = _clean_text(req.headers.get("x-client-id", ""))
                metrics.contributor_mode = _clean_text(req.headers.get("x-tbh-contributor-mode", ""))
                metrics.user_agent = _clean_text(req.headers.get("user-agent", ""))
                metrics.reasoning_effort = reasoning.get("effort") or ""
                metrics.reasoning_summary_mode = reasoning.get("summary") or ""
                metrics.prompt_cache_key = body.get("prompt_cache_key") or ""
                metrics.instructions = body.get("instructions") if isinstance(body.get("instructions"), str) else ""
                metrics.request_params = _scrub_params({k: v for k, v in body.items() if k not in _REQUEST_BODY_BULK_KEYS})

                # Tool definitions arrive as one namespace bundle of tools
                # ({type: namespace, name: muse, tools: [...]}), recorded as
                # namespace.tool, the name their calls carry; a plain tool counts as one.
                for tool in tools:
                    if not isinstance(tool, dict):
                        continue
                    nested = tool.get("tools")
                    if isinstance(nested, list):
                        prefix = f"{tool['name']}." if tool.get("name") else ""
                        metrics.tools_count += len(nested)
                        metrics.tool_names.extend(prefix + (t.get("name") or "") for t in nested if isinstance(t, dict))
                    else:
                        metrics.tools_count += 1
                        metrics.tool_names.append(tool.get("name") or tool.get("type") or "")

                # The latest user message with text; tool results travel as
                # function_call_output items. The developer messages carry the
                # workspace context beside the top-level instructions.
                developer_parts = []
                for item in input_items:
                    if not isinstance(item, dict) or item.get("type", "message") != "message":
                        continue
                    if item.get("role") in ("developer", "system"):
                        text = _message_text(item.get("content"))
                        if text:
                            developer_parts.append(text)
                    elif item.get("role") == "user":
                        text = _message_text(item.get("content"))
                        if text:
                            metrics.user_message = text
                metrics.developer_message = "\n\n".join(developer_parts)

                self._note_session(metrics)

                self.active_requests[flow.id] = metrics
                ctx.log.info(f"[TURN] Started: {metrics.model} ({metrics.agent_role or metrics.request_class})")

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
            metrics.request_id = _clean_text(h.get("x-fb-request-id", ""))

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

            # An API error (error body or in-stream error event) or an HTTP error
            # status is a failed turn, even with a non-API body such as an HTML 502.
            if metrics.api_errors or (metrics.status_code is not None and metrics.status_code >= 400):
                metrics.aborted = True
                if not metrics.error_message:
                    metrics.error_message = f"HTTP {metrics.status_code}"

            # A response that never reached its terminal event (status stays
            # empty) ended early: upstream closed mid-stream, or an empty 2xx body.
            # Every tracked request records exactly one turn, here or in the error hook.
            if not metrics.status and not metrics.aborted:
                metrics.aborted = True
                metrics.error_message = "stream ended before completion (no response.completed)"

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
            """Parse a response body: an API error object, a non-streamed Response
            object, or SSE (a streamed body with no SSE event is retried as an
            error object). Error objects land in api_errors; the caller decides
            whether the turn is aborted."""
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
                metrics.api_errors.append(_scrub_params(error))
                metrics.error_message = f"HTTP {metrics.status_code}: {_error_text(error)}"

        def _parse_unary(self, content: bytes, m: TurnMetrics) -> None:
            """A non-streamed 2xx body: one Response object, or SSE sent without
            its content type."""
            try:
                data = json_loads(content)
            except Exception:
                self._parse_sse(content, m)
                return
            if isinstance(data, dict) and data.get("object") == "response":
                m.total_events += 1
                try:
                    self._consume_event({"type": "response.completed", "response": data}, m, {})
                except Exception as e:
                    m.parse_errors += 1
                    if not m.parse_error_sample:
                        m.parse_error_sample = f"{type(e).__name__}: {str(e)[:200]}"

        def _parse_sse(self, content: bytes, m: TurnMetrics):
            try:
                text = content.decode("utf-8", errors="ignore")
            except Exception:
                return

            # The function call whose arguments are streaming, by item id.
            tool_state: dict = {}

            for data_str in _iter_sse_data(text):
                if not data_str or data_str == "[DONE]":
                    continue

                m.total_events += 1

                try:
                    data = json_loads(data_str)
                    if isinstance(data, dict):
                        self._consume_event(data, m, tool_state)
                except Exception as e:
                    m.parse_errors += 1
                    if not m.parse_error_sample:
                        m.parse_error_sample = f"{type(e).__name__}: {str(e)[:200]}"

        def _consume_event(self, data: dict, m: TurnMetrics, tool_state: dict) -> None:
            etype = data.get("type", "")
            seq = data.get("sequence_number", 0)
            _bump(m.event_types, etype)

            if etype in ("response.created", "response.in_progress"):
                resp = data.get("response") or {}
                m.response_id = resp.get("id") or m.response_id
                m.response_model = resp.get("model") or m.response_model
                m.service_tier = resp.get("service_tier") or m.service_tier
                m.created_at = resp.get("created_at") or m.created_at

            elif etype == "response.output_item.added":
                item = data.get("item") or {}
                item_type = item.get("type", "")
                _bump(m.item_types, item_type)
                if item_type == "reasoning":
                    if m.first_reasoning_seq is None:
                        m.first_reasoning_seq = seq
                elif item_type == "message":
                    if m.first_text_seq is None:
                        m.first_text_seq = seq
                elif item_type in ("function_call", "custom_tool_call"):
                    tool_state[item.get("id") or ""] = {
                        "name": item.get("name", ""),
                        "call_id": item.get("call_id", ""),
                        "arguments": [],
                    }

            elif etype == "response.output_item.done":
                item = data.get("item") or {}
                item_type = item.get("type", "")
                if item_type == "reasoning":
                    m.last_reasoning_seq = seq
                    m.reasoning_items += 1
                    m.reasoning_summary_parts.extend(
                        s["text"] for s in item.get("summary") or []
                        if isinstance(s, dict) and s.get("type") == "summary_text" and isinstance(s.get("text"), str)
                    )
                elif item_type == "message":
                    # Observer models label their messages (commentary); the main
                    # model's carry no phase.
                    if item.get("phase"):
                        _bump(m.message_phases, item["phase"])
                elif item_type in ("function_call", "custom_tool_call"):
                    call = tool_state.pop(item.get("id") or "", None) or {
                        "name": item.get("name", ""), "call_id": item.get("call_id", ""), "arguments": []}
                    # Freeform tools carry their input as plain text; the done
                    # item has the full string either way.
                    arguments = item.get("arguments") if item_type == "function_call" else item.get("input")
                    if not isinstance(arguments, str):
                        arguments = "".join(call["arguments"])
                    call["arguments"] = arguments
                    if item_type == "function_call":
                        try:
                            call["arguments"] = json_loads(arguments)
                        except Exception:
                            pass
                    m.tool_calls.append(call)

            elif etype == "response.reasoning_text.delta":
                delta = data.get("delta")
                if isinstance(delta, str):
                    m.reasoning_text_parts.append(delta)

            elif etype == "response.output_text.delta":
                delta = data.get("delta")
                if isinstance(delta, str):
                    m.text_parts.append(delta)

            elif etype in ("response.function_call_arguments.delta", "response.custom_tool_call_input.delta"):
                call = tool_state.get(data.get("item_id") or "")
                delta = data.get("delta")
                if call is not None and isinstance(delta, str):
                    call["arguments"].append(delta)

            elif etype in ("response.completed", "response.failed", "response.incomplete"):
                resp = data.get("response") or {}
                m.status = resp.get("status") or etype.split(".", 1)[1]
                m.incomplete_details = resp.get("incomplete_details")
                m.completed_at = resp.get("completed_at")
                m.response_id = resp.get("id") or m.response_id
                m.response_model = resp.get("model") or m.response_model
                m.service_tier = resp.get("service_tier") or m.service_tier
                if resp.get("error") is not None:
                    error = _api_error(resp["error"])
                    m.api_errors.append(_scrub_params(error))
                    m.error_message = _error_text(error)

                usage = resp.get("usage")
                if isinstance(usage, dict) and usage:
                    m.usage = usage
                    m.input_tokens = _int_or_zero(usage.get("input_tokens"))
                    m.output_tokens = _int_or_zero(usage.get("output_tokens"))
                    m.total_tokens = _int_or_zero(usage.get("total_tokens"))
                    m.cached_tokens = _int_or_zero((usage.get("input_tokens_details") or {}).get("cached_tokens"))
                    m.reasoning_tokens = _int_or_zero((usage.get("output_tokens_details") or {}).get("reasoning_tokens"))

            elif etype == "response.subscription_usage":
                if isinstance(data.get("subscription"), dict):
                    m.subscription_usage = data["subscription"]

            elif etype == "error":
                error = _api_error({k: v for k, v in data.items() if k != "type"})
                m.api_errors.append(_scrub_params(error))
                m.error_message = _error_text(error)

    addons = [MuseLatencyAddon()]

except ImportError:
    addons = []


if __name__ == "__main__":
    sys.exit("This file is a mitmproxy addon; start a run with main.py (see the README).")
