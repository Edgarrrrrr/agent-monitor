#!/usr/bin/env python3
"""agent-monitor — live terminal dashboard for every local AI coding agent.

Watches the transcripts and logs that Codex, Antigravity (agy) and ReClaude
already write, and renders one row per agent (root session + subagents) with
live state, throughput, context usage and cache hit rate.

Read-only with respect to agent state.  The only network access is the updater:
`--update` (or a background check every 6 hours) fetches the latest script from GitHub.
Quota figures come from running the providers' own CLI commands.

Usage
  agent-monitor                  # interactive TUI
  agent-monitor --once           # one plain-text snapshot (good over ssh)
  agent-monitor --once --json    # machine-readable
  agent-monitor --update         # fetch the latest version from GitHub

See README.md for the full key map and options.
"""

from __future__ import annotations

import argparse
import math
import curses
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from functools import lru_cache
from itertools import groupby, islice
import sys
import unicodedata
import time
from collections import Counter, deque
from datetime import datetime, timedelta, timezone

CODEX_HOME = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))
SEED_BYTES = 1_500_000
SEED_OLD_BYTES = 192_000
OLD_AFTER = 1800.0
HEAD_BYTES = 400_000
DETAIL_EVENTS = 40

ICONS = {
    "run": ">",
    "think": "*",
    "tool": "#",
    "wait": "=",
    "done": "+",
    "idle": ".",
    "dead": "x",
    "agent": "@",
    "msg": "/",
    "sub": "-",
}

LEVELS = {"ok": 1, "warn": 2, "bad": 3, "dim": 4, "sel": 5, "title": 6}


# --------------------------------------------------------------------------- tail


def bucket_add(store: dict, slot: int, out: int = 0, cached: int = 0, uncached: int = 0, write: int = 0) -> None:
    cell = store.get(slot)
    if cell is None:
        cell = [0, 0, 0, 0]
        store[slot] = cell
    cell[0] += out
    cell[1] += cached
    cell[2] += uncached
    cell[3] += write


RATE_WINDOW = 60.0


def output_rate(samples, now, window=RATE_WINDOW):
    """Recent output per wall second, including the time waiting for new usage."""
    if len(samples) < 2 or window <= 0 or samples[-1][0] <= now - window:
        return None
    start = max(now - window, samples[0][0])
    if now - start < 1:
        return None
    last = later = None
    for stamp, count in reversed(samples):
        if stamp > now:
            continue
        if stamp <= start:
            if later is None:
                return None
            # Only the interval crossing the left boundary needs interpolation.
            if stamp < start:
                later_stamp, later_count = later
                count += (later_count - count) * (start - stamp) / (later_stamp - stamp)
            return (last - count) / (now - start) if last > count else None
        if last is None:
            last = count
        later = stamp, count
    return None


def record_output(samples, stamp, total):
    """Coalesce simultaneous completions and keep delayed updates monotonic."""
    if samples and stamp <= samples[-1][0]:
        samples[-1] = (samples[-1][0], total)
    else:
        samples.append((stamp, total))


class Tail:
    """Incrementally read complete lines appended to a file."""

    def __init__(self, path: str, seed: int = SEED_BYTES):
        self.path = path
        self.offset = 0
        self.last_size = 0
        self.last_poll = time.monotonic()
        try:
            size = os.path.getsize(path)
            self.last_size = size
            self.offset = max(0, size - seed)
        except OSError:
            pass

    def poll(self) -> tuple[list[bytes], float]:
        """Return new complete lines and the average write rate in bytes/s."""
        try:
            size = os.path.getsize(self.path)
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return [], 0.0
        now = time.monotonic()
        growth = max(0, size - self.last_size) / max(0.001, now - self.last_poll)
        self.last_poll = now
        self.last_size = size
        if not chunk:
            return [], growth
        cut = chunk.rfind(b"\n")
        if cut < 0:
            # The writer may be in the middle of a JSON record. Leave the
            # cursor on its first byte until we see the terminating newline.
            return [], growth
        data = chunk[: cut + 1]
        self.offset += len(data)
        return data.splitlines(), growth


# --------------------------------------------------------------------------- time


def _event_epoch(value) -> float | None:
    # Agent logs use positive Unix seconds. Antigravity can emit the year-one
    # sentinel as either a negative epoch or an unsigned protobuf varint.
    if isinstance(value, (int, float)) and 0 < value < 253_402_300_800:
        return value
    return None


def iso_epoch(value) -> float | None:
    """ISO-8601 timestamp -> epoch seconds (tolerates a trailing Z)."""
    if not value:
        return None
    stamp = str(value).replace("Z", "+00:00")
    # Python 3.9 and 3.10 only accept three or six fractional digits.
    if sys.version_info < (3, 11) and stamp[19:20] == ".":
        stamp = re.sub(r"(?<=\.)[0-9]+", lambda m: m[0][:6].ljust(6, "0"), stamp, count=1)
    try:
        return _event_epoch(datetime.fromisoformat(stamp).timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def rec_ts(rec: dict) -> float | None:
    return iso_epoch(rec.get("timestamp"))


def short_age(sec: float | None) -> str:
    if sec is None:
        return "-"
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}"
    if sec < 86400:
        return f"{sec // 3600}h{sec % 3600 // 60:02d}"
    return f"{sec // 86400}d"


def _local_time(epoch) -> datetime | None:
    if _event_epoch(epoch) is None:
        return None
    try:
        return datetime.fromtimestamp(epoch)
    except (ValueError, OverflowError, OSError):
        return None


def clock(epoch: float | None, fmt: str = "%H:%M:%S") -> str:
    local = _local_time(epoch)
    return local.strftime(fmt) if local else "-"


def num(n) -> str:
    if n is None:
        return "-"
    n = int(n)
    if n >= 1_000_000_000:
        return f"{n / 1e9:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.1f}k"
    return str(n)


def dwidth(text: str) -> int:
    if text.isascii():
        return len(text)
    return sum(char_width(ch) for ch in text)


def char_width(ch):
    if unicodedata.combining(ch) or ch in ("\u200d", "\ufe0f"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - dwidth(text))


def clipw(text: str, width: int) -> str:
    """Clip to a display width, keeping CJK alignment."""
    out = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def wrapw(text: str, width: int, limit: int = 0) -> list[str]:
    """Wrap text to a display width, optionally capping the number of lines."""
    lines: list[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if dwidth(cur) + dwidth(ch) > width:
            lines.append(cur)
            cur = ch
            if limit and len(lines) >= limit:
                return lines
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines[:limit] if limit else lines


def clip(text: str, width: int) -> str:
    text = " ".join(str(text).split())
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)] + "~"


# --------------------------------------------------------------------------- session


def describe_item(item: dict) -> tuple[str, str]:
    """(glyph, one-line description) for an item_completed / response_item entry."""
    kind = item.get("type") or "?"
    if kind == "Reasoning":
        return ICONS["think"], "reasoning"
    if kind == "AgentMessage":
        txt = ""
        for c in item.get("content") or []:
            if isinstance(c, dict):
                txt = c.get("text") or txt
        return ICONS["msg"], f"reply: {clip(txt, 90)}"
    if kind in ("CommandExecution", "LocalShellCall"):
        cmd = item.get("command") or item.get("parsed_cmd") or item.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(c) for c in cmd)
        code = item.get("exit_code")
        suffix = "" if code is None else f" (exit {code})"
        return ICONS["tool"], f"exec: {clip(cmd, 80)}{suffix}"
    if kind in ("CustomToolCall", "FunctionCall", "McpToolCall", "WebSearch"):
        name = item.get("name") or item.get("tool_name") or kind
        arg = item.get("input") or item.get("arguments") or ""
        return ICONS["tool"], f"tool {name}: {clip(arg, 70)}"
    if kind == "SubAgentActivity":
        ap = item.get("agent_path") or "?"
        return ICONS["agent"], f"subagent {ap} {item.get('kind') or ''}".strip()
    if kind in ("FileChange", "PatchApply", "ApplyPatch"):
        return "~", kind
    return ".", kind


class Session:
    provider = "codex"
    _token_fields = (
        "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
        "output_tokens", "reasoning_output_tokens", "total_tokens",
    )

    def __init__(self, path: str, seed: int = SEED_BYTES, *, read_initial: bool = True):
        self.path = path
        self.tail = Tail(path, seed)
        self.id: str | None = None
        self.parent: str | None = None
        self.kind = "user"
        self.nickname: str | None = None
        self.agent_path: str | None = None
        self.depth = 0
        self.cwd: str | None = None
        self.model: str | None = None
        self.effort: str | None = None
        self.cli: str | None = None
        self.origin: str | None = None

        self.running = False
        self.turn_marker: str | None = None
        self.turn_start: float | None = None
        self.turn_usage: dict = {}
        self.last_turn: dict = {}

        self.totals: dict = {}
        self.usage_by_model: dict[tuple, list[int]] = {}
        self.daily_usage = {}
        self._has_usage_records = False
        self._seen_responses: set[str] = set()
        self._last_snapshot: dict = {}
        self._seen_snapshots: set[tuple] = set()
        self._copied_history = False
        self.history_complete = False
        self.ctx_tokens: int = 0
        self.ctx_window: int | None = None
        self.rate: dict = {}
        self.rate_ts: float | None = None

        self.steps = 0
        self.tools = 0
        self.records = 0
        self.turns = 0
        self.last_prompt: str | None = None
        self.last_prompt_ts: float | None = None
        self.sandbox: str | None = None
        self.network: bool | None = None
        self.reviewer: str | None = None
        self.approval: str | None = None
        self.timeline: deque = deque(maxlen=400)

        self.awaiting_tool = False
        self.tool_state_ts: float | None = None
        self.tool_label = ""
        self.last_kind = ""
        self.last_kind_ts: float | None = None
        self.last_step_ts = 0.0
        self.last_gen_ts = 0.0
        self.tool_state_ts = 0.0

        self.events: deque = deque(maxlen=DETAIL_EVENTS)
        self.replies: deque = deque(maxlen=4)
        self.subs: dict[str, dict] = {}
        self.errors: deque = deque(maxlen=4)

        self.tool_counts: Counter = Counter()
        self.buckets: dict[int, list[int]] = {}
        self.scan_pos = 0
        self.scan_end = 0
        self.scan_buckets: dict[int, int] = {}
        self.scan_tools: Counter = Counter()
        self.samples: deque = deque(maxlen=400)
        self.out_cum = 0
        self.step_tps: float | None = None
        self.prev_sample: tuple[float, int] | None = None

        self.meta_done = False
        self.prompt_tokens = 0
        self.cached_tokens = 0
        self.cache_write_tokens = 0
        self.last_cache_pct: float | None = None

        self.bytes_per_s = 0.0
        self.first_ts: float | None = None
        self.last_event: float | None = None
        self.next_poll = 0.0
        self.last_tps: float | None = None
        self.last_tps_ts = 0.0
        self.mtime: float = 0.0
        self.growth_seen = 0.0
        # Rebuild Codex accounting once, in chronological order. Cold and hot
        # seeds change only how much UI detail to decode, never the totals.
        self._seed = seed
        self.tail.offset = 0
        if not read_initial:  # An archive reader supplies the decompressed stream.
            return
        try:
            with open(path, "rb") as fh:
                stat = os.fstat(fh.fileno())
                self._file_id = (stat.st_dev, stat.st_ino)
                self.mtime = stat.st_mtime
                self.tail.last_size = stat.st_size
                detail_start = max(0, stat.st_size - seed)
                for raw in fh:
                    if not raw.endswith(b"\n"):
                        break
                    self.tail.offset += len(raw)
                    if self.tail.offset <= detail_start:
                        # Avoid decoding large tool results, images and prompts.
                        head = raw[:256]
                        if b'"response_item"' in head and not any(tag in head for tag in (
                            b'"function_call"', b'"custom_tool_call"', b'"local_shell_call"',
                        )):
                            continue
                        if b'"item_completed"' in head and b'"UserMessage"' not in head:
                            continue
                    self._read_record(raw)
                self.history_complete = True
        except OSError:
            pass

    def _read_record(self, raw: bytes) -> None:
        try:
            rec = json.loads(raw)
            if isinstance(rec, dict) and isinstance(rec.get("payload"), dict):
                self.apply(rec)
        except (ValueError, TypeError, AttributeError, OverflowError):
            # A malformed event must not skip the rest of the appended chunk.
            return

    def poll(self) -> None:
        try:
            stat = os.stat(self.path)
        except OSError:
            return
        if (not self.history_complete or stat.st_size < self.tail.offset
                or self._file_id != (stat.st_dev, stat.st_ino)):
            self.__init__(self.path, self._seed)
            if not self.history_complete:
                return
        self.mtime = stat.st_mtime
        lines, growth = self.tail.poll()
        self.bytes_per_s = growth if not self.bytes_per_s else 0.6 * self.bytes_per_s + 0.4 * growth
        for raw in lines:
            self._read_record(raw)
        tps_now = self.window_tps()
        if self.samples and tps_now and 0 < tps_now < 400:
            self.last_tps, self.last_tps_ts = tps_now, self.samples[-1][0]
        if self.running and self.last_event and time.time() - self.last_event > 900:
            self.running = False
            self.turn_marker = "stalled"
        # a long turn may have started before the tail window: infer from freshness
        if self.turn_marker is None and self.events and self.last_event:
            fresh = time.time() - self.last_event < 180
            self.running = fresh
            if fresh:
                self.turns = max(self.turns, 1)
                if not self.turn_start:
                    self.turn_start = self.events[0][0]

    def _record_usage(self, ts, snapshot, usage, *, authoritative=False, response_id=None,
                      model=None) -> None:
        """Apply a single request, falling back to a delta for cumulative-only logs."""
        def tokens(data):
            values = {k: max(0, int(data.get(k) or 0)) for k in self._token_fields}
            values["total_tokens"] = values["input_tokens"] + values["output_tokens"]
            return values

        snapshot = tokens(snapshot) if snapshot else {}
        usage = tokens(usage) if usage else {}
        if not (snapshot.get("total_tokens") or usage.get("total_tokens")):
            return
        if response_id:
            if response_id in self._seen_responses:
                return
            self._seen_responses.add(response_id)
        if authoritative and not self._has_usage_records:
            self._has_usage_records = True
            # A client can start writing usage records after an older token_count
            # transcript. Keep its earlier requests if the new counter continues
            # from them, but never charge a first snapshot twice.
            if (self.totals and snapshot and (
                    snapshot["total_tokens"] <= self.totals["total_tokens"]
                    or (usage and snapshot["total_tokens"] - usage["total_tokens"]
                        < self.totals["total_tokens"]))):
                self.totals.clear()
                self.turn_usage.clear()
                self.usage_by_model.clear()
                self.daily_usage.clear()
                self.buckets.clear()
                self.samples.clear()
                self.prev_sample = None
                self.step_tps = None
                self.records = self.steps = self.out_cum = 0
                self._last_snapshot.clear()
            self._seen_snapshots.clear()
        if snapshot:
            signature = tuple(snapshot.values())
            if signature in self._seen_snapshots:
                return
            self._seen_snapshots.add(signature)
            if not usage.get("total_tokens"):
                usage = {k: max(0, v - self._last_snapshot.get(k, 0)) for k, v in snapshot.items()}
            self._last_snapshot = snapshot
        elif not response_id and ts:
            # A few older clients log last_token_usage without a cumulative
            # counter. Only identical events at the same instant are replays.
            signature = (ts, *usage.values())
            if signature in self._seen_snapshots:
                return
            self._seen_snapshots.add(signature)
        if not usage.get("total_tokens"):
            return
        inp, out = usage["input_tokens"], usage["output_tokens"]
        cached = usage["cached_input_tokens"] = min(inp, usage["cached_input_tokens"])
        write = usage["cache_write_input_tokens"] = min(inp - cached, usage["cache_write_input_tokens"])
        for key, value in usage.items():
            self.totals[key] = self.totals.get(key, 0) + value
            self.turn_usage[key] = self.turn_usage.get(key, 0) + value
        self.records += 1
        self.steps += 1
        self.prompt_tokens = self.totals["input_tokens"]
        self.cached_tokens = self.totals["cached_input_tokens"]
        self.cache_write_tokens = self.totals["cache_write_input_tokens"]
        self.out_cum = self.totals["output_tokens"]
        if inp:
            self.ctx_tokens = inp
            self.last_cache_pct = 100.0 * cached / inp
        model = model or self.model or ""
        key = (model, inp > 272_000)
        version = _price_version(model, ts)
        if version is not None:
            key += (version,)
        cell = self.usage_by_model.setdefault(key, [0, 0, 0, 0])
        for i, value in enumerate((inp, cached, write, out)):
            cell[i] += value

        _add_daily_usage(self, ts, model, inp > 272_000, inp, cached, write, out, version=version)
        if ts is None:
            return
        stamp = ts
        self.add_bucket(stamp, out, cached, inp - cached - write, write)
        if self.prev_sample:
            dt = stamp - self.prev_sample[0]
            if dt >= 1.5:
                self.step_tps = (self.out_cum - self.prev_sample[1]) / dt
        self.prev_sample = (stamp, self.out_cum)
        if not self.samples and self.turn_start and self.turn_start < stamp:
            self.samples.append((self.turn_start, self.out_cum - out))
        record_output(self.samples, stamp, self.out_cum)

    def apply(self, rec: dict) -> None:
        typ = rec.get("type")
        p = rec.get("payload") or {}
        ts = rec_ts(rec)
        if typ == "token_usage_record" and self.id and p.get("thread_id") not in (None, "", self.id):
            return
        if self._copied_history:
            # Forked transcripts include the parent's previous turns, tool calls
            # and sometimes token snapshots before the child's own settings.
            if typ == "event_msg" and p.get("type") in ("turn_aborted", "thread_settings_applied"):
                self._copied_history = False
                if p["type"] == "turn_aborted":
                    return
            elif typ == "token_usage_record" and p.get("thread_id") == self.id:
                self._copied_history = False
            else:
                return
        if ts:
            self.last_event = ts
            if self.first_ts is None:
                self.first_ts = ts

        if typ == "session_meta":
            if self.meta_done:  # forked threads embed the parent meta right after their own
                self._copied_history = bool(p.get("id") and p["id"] != self.id)
                return
            self.meta_done = True
            self.id = p.get("id") or p.get("session_id") or self.id
            self.parent = p.get("parent_thread_id")
            self.kind = p.get("thread_source") or ("subagent" if p.get("parent_thread_id") else "user")
            self.nickname = p.get("agent_nickname")
            self.agent_path = p.get("agent_path")
            self.cwd = p.get("cwd") or self.cwd
            self.cli = p.get("cli_version")
            src = p.get("source")
            if isinstance(src, str):
                self.origin = src
            elif isinstance(src, dict):
                subagent = src.get("subagent")
                sub = (subagent.get("thread_spawn") or {}) if isinstance(subagent, dict) else {}
                self.parent = self.parent or sub.get("parent_thread_id")
                if isinstance(subagent, dict) and subagent.get("other") == "guardian":
                    self.kind = "guardian_review"
                elif self.parent and not p.get("thread_source"):
                    self.kind = "subagent"
                self.depth = sub.get("depth") or self.depth
                self.agent_path = self.agent_path or sub.get("agent_path")
                self.nickname = self.nickname or sub.get("agent_nickname")
                self.origin = "subagent" if sub else (list(src)[0] if src else self.origin)
            return

        if typ == "turn_context":
            self.model = p.get("model") or self.model
            self.effort = p.get("effort") or p.get("model_reasoning_effort") or self.effort
            self.cwd = p.get("cwd") or self.cwd
            sandbox = p.get("sandbox_policy") or {}
            if isinstance(sandbox, dict):
                self.sandbox = sandbox.get("type") or self.sandbox
                net = sandbox.get("network_access")
                self.network = net if isinstance(net, bool) else self.network
            self.reviewer = p.get("approvals_reviewer") or self.reviewer
            ap = p.get("approval_policy")
            if isinstance(ap, str):
                self.approval = ap
            elif isinstance(ap, dict):
                self.approval = "granular" if "granular" in ap else ",".join(ap.keys())
            return

        if typ == "token_usage_record":
            self._record_usage(ts, p.get("thread_token_usage"), p.get("usage"),
                               authoritative=True, response_id=p.get("response_id"), model=p.get("model"))
            return

        if typ == "event_msg":
            ptype = p.get("type")
            if ptype == "task_started":
                self.running = True
                self.turn_marker = "started"
                self.steps = 0
                self.tools = 0
                self.turns += 1
                self.turn_start = _event_epoch(p.get("started_at")) or ts
                self.turn_usage = {}
                self.step_tps = self.last_tps = None
                self.last_tps_ts = 0.0
                self.samples.clear()
                self.prev_sample = (ts, self.out_cum) if ts else None
                if self.prev_sample:
                    self.samples.append(self.prev_sample)
                self.last_kind = ""
                self.ctx_window = p.get("model_context_window") or self.ctx_window
                self.awaiting_tool = False
                self.push(ts, ">", "turn started")
            elif ptype == "thread_settings_applied":
                self.model = (p.get("thread_settings") or {}).get("model") or self.model
            elif ptype == "turn_aborted":
                self.running = self.awaiting_tool = False
                self.turn_marker = "aborted"
                self.last_turn = {"end": ts, "out": self.turn_usage.get("output_tokens", 0)}
                self.push(ts, "x", "turn aborted")
            elif ptype == "task_complete":
                self.running = False
                self.turn_marker = "completed"
                dur = (p.get("duration_ms") or 0) / 1000.0
                ttft = (p.get("time_to_first_token_ms") or 0) / 1000.0
                out = self.turn_usage.get("output_tokens") or 0
                tps = out / (dur - ttft) if dur > ttft > 0 and out else None
                self.last_turn = {"end": ts, "dur": dur, "ttft": ttft, "out": out, "tps": tps}
                self.awaiting_tool = False
                self.push(ts, "+", f"turn done in {short_age(dur)}" + (f", {tps:.1f} tok/s" if tps else ""))
            elif ptype == "token_count":
                info = p.get("info") or {}
                last = info.get("last_token_usage") or {}
                if not self._has_usage_records:
                    self._record_usage(ts, info.get("total_token_usage"), last)
                if last.get("input_tokens"):
                    self.last_cache_pct = 100.0 * (last.get("cached_input_tokens") or 0) / last["input_tokens"]
                self.ctx_tokens = last.get("input_tokens") or self.ctx_tokens
                self.ctx_window = info.get("model_context_window") or self.ctx_window
                if p.get("rate_limits"):
                    self.rate = p["rate_limits"]
                    self.rate_ts = ts or self.rate_ts
            elif ptype == "item_completed":
                item = p.get("item") or {}
                kind = item.get("type") or "?"
                glyph, text = describe_item(item)
                start_ms = p.get("started_at_ms")
                end_ms = p.get("completed_at_ms")
                slot = {
                    "Reasoning": "think", "AgentMessage": "msg", "SubAgentActivity": "agent",
                    "CommandExecution": "tool", "LocalShellCall": "tool", "FunctionCall": "tool",
                    "CustomToolCall": "tool", "McpToolCall": "tool",
                }.get(kind)
                if slot:
                    if isinstance(start_ms, (int, float)) and isinstance(end_ms, (int, float)):
                        self.timeline.append((start_ms / 1000.0, max(end_ms, start_ms) / 1000.0, slot))
                    elif ts:
                        self.timeline.append((ts, ts, slot))
                if kind == "UserMessage":
                    body = ""
                    for c in item.get("content") or []:
                        if isinstance(c, dict) and c.get("type") in ("text", "Text", "input_text"):
                            body = c.get("text") or body
                    if body:
                        self.last_prompt, self.last_prompt_ts = body, ts
                self.last_kind, self.last_kind_ts = kind, ts
                if kind in ("CommandExecution", "LocalShellCall", "CustomToolCall", "FunctionCall", "McpToolCall"):
                    self.awaiting_tool = False
                self.push(ts, glyph, text)
                if kind == "AgentMessage":
                    body = ""
                    for c in item.get("content") or []:
                        if isinstance(c, dict):
                            body = c.get("text") or body
                    if body:
                        self.replies.append((ts, body))
                elif kind == "SubAgentActivity":
                    tid = item.get("agent_thread_id") or ""
                    self.subs[tid] = {
                        "path": item.get("agent_path"),
                        "kind": item.get("kind"),
                        "ts": ts,
                    }
            elif "error" in str(ptype) or p.get("error"):
                self.errors.append((ts, clip(str(p.get("message") or p.get("error") or ptype), 120)))
            return

        if typ == "response_item":
            ptype = p.get("type")
            # Some rollouts only have point events. Do not invent durations
            # across the potentially long gap between two transcript records.
            if ts:
                if ptype == "reasoning":
                    self.timeline.append((ts, ts, "think"))
                elif ptype in ("custom_tool_call", "function_call", "local_shell_call"):
                    self.timeline.append((ts, ts, "tool"))
                elif ptype == "agent_message" or (ptype == "message" and p.get("role") == "assistant"):
                    self.timeline.append((ts, ts, "msg"))
            if ptype == "reasoning":
                self.last_kind, self.last_kind_ts = "Reasoning", ts
            elif ptype in ("custom_tool_call", "function_call", "local_shell_call"):
                name = p.get("name") or p.get("tool_name") or ("exec" if ptype == "local_shell_call" else "tool")
                if name in ("exec", "exec_command", "shell", "shell_command"):
                    self.tools += 1
                self.tool_counts[str(name)[:24]] += 1
                self.awaiting_tool = True
                self.tool_state_ts = ts
                self.tool_label = name
                self.last_kind, self.last_kind_ts = "ToolCall", ts
            elif ptype in ("custom_tool_call_output", "function_call_output", "local_shell_call_output"):
                self.awaiting_tool = False
                self.last_kind, self.last_kind_ts = "ToolOutput", ts
            elif ptype == "agent_message":
                body = ""
                for c in p.get("content") or []:
                    if isinstance(c, dict):
                        body = c.get("text") or body
                if body:
                    self.replies.append((ts, body))
            elif ptype == "error" or p.get("error"):
                self.errors.append((ts, clip(str(p.get("message") or ptype), 120)))
            return

        if typ and "error" in str(typ):
            self.errors.append((ts, clip(str(p)[:160], 120)))

    def _seg_start(self, ts: float | None) -> float:
        t = ts or time.time()
        start = getattr(self, "_last_ts", None) or t - 3.0
        self._last_ts = t
        return min(start, t)

    def push(self, ts: float | None, glyph: str, text: str) -> None:
        self.events.append((ts or time.time(), glyph, text))

    # -- derived -----------------------------------------------------------
    def window_tps(self, window: float = 60.0, *, now=None) -> float | None:
        return output_rate(self.samples, time.time() if now is None else now, window)

    def status(self, now: float) -> tuple[str, str, str]:
        """(level, glyph, label)."""
        idle_for = now - (self.last_event or self.mtime or now)
        if self.running:
            if idle_for > 120:
                return "warn", ICONS["wait"], f"quiet {short_age(idle_for)}"
            if self.awaiting_tool:
                waited = now - (self.tool_state_ts or now)
                if waited > 120:
                    return "warn", ICONS["wait"], f"tool {self.tool_label} {short_age(waited)} (approval?)"
                return "ok", ICONS["tool"], f"{clip(self.tool_label, 18)} {short_age(waited)}"
            if self.last_kind == "Reasoning":
                since = now - (self.last_kind_ts or now)
                return "ok", ICONS["think"], f"thinking {short_age(since)}"
            return "ok", ICONS["run"], f"working {short_age(now - (self.turn_start or now))}"
        if self.turn_marker == "stalled":
            return "warn", ICONS["wait"], f"stalled {short_age(idle_for)}"
        if self.turn_marker == "aborted":
            return "dim", ICONS["dead"], f"aborted {short_age(idle_for)} ago"
        if self.last_turn:
            return "dim", ICONS["done"], f"done {short_age(now - (self.last_turn.get('end') or now))} ago"
        return "dim", ICONS["idle"], f"idle {short_age(idle_for)}"

    def add_bucket(
        self, ts: float, out: int = 0, cached: int = 0, uncached: int = 0, write: int = 0
    ) -> None:
        if out or cached or uncached or write:
            bucket_add(self.buckets, int(ts // 300 * 300), out, cached, uncached, write)

    def cache_pct(self) -> float | None:
        if self.prompt_tokens:
            return 100.0 * self.cached_tokens / self.prompt_tokens
        return None

    def ctx_pct(self) -> float | None:
        if self.ctx_window and self.ctx_tokens:
            return 100.0 * self.ctx_tokens / self.ctx_window
        return None

    def name(self) -> str:
        if self.nickname:
            return self.nickname
        if self.kind == "subagent" or self.parent:
            leaf = (self.agent_path or "").rsplit("/", 1)[-1]
            if leaf:
                return leaf
            role = "review" if "auto-review" in (self.model or "") else "sub"
            return f"{role}·{(self.id or '?')[:8]}"
        base = os.path.basename((self.cwd or "").rstrip("/"))
        return base or (self.id or "?")[:8]


PROXY_KEYS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)
PROBE_ENV_FILE = os.path.expanduser("~/.config/agent-monitor/env")


def _env_file_values() -> dict[str, str]:
    """KEY=VALUE lines from ~/.config/agent-monitor/env (optional, `export` allowed)."""
    out: dict[str, str] = {}
    try:
        with open(PROBE_ENV_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                key, sep, value = line.partition("=")
                if sep:
                    out[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _tmux_environment() -> dict[str, str]:
    """Proxy variables from tmux's global environment, when the monitor lacks them."""
    out: dict[str, str] = {}
    try:
        raw = subprocess.run(
            ["tmux", "show-environment", "-g"], capture_output=True, text=True, timeout=3
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in PROXY_KEYS:
            out[key.strip()] = value.strip()
    return out


def _provider_process_proxies() -> dict[str, str]:
    """Proxy variables borrowed from a running agent process (Linux /proc)."""
    try:
        pids = [pid for pid in os.listdir("/proc") if pid.isdigit()]
    except OSError:
        return {}
    for pid in pids:
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as fh:
                comm = fh.read().strip()
            if comm not in ("agy", "claude", "codex", "node"):
                continue
            with open(f"/proc/{pid}/environ", "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        found: dict[str, str] = {}
        for item in raw.split(b"\0"):
            key, sep, value = item.partition(b"=")
            if not sep:
                continue
            name = key.decode("utf-8", "ignore")
            if name in PROXY_KEYS:
                found[name] = value.decode("utf-8", "ignore")
        if found:
            return found
    return {}


def provider_env() -> dict[str, str]:
    """Environment for provider CLI probes.

    Order of preference for proxy variables: our own environment, an explicit
    ~/.config/agent-monitor/env file, tmux's global environment, then a live
    agent process.  The monitor is often started from a shell (or a detached
    tmux session) that does not carry the proxy settings the agent CLIs use.
    """
    env = dict(os.environ)
    if any(key in env for key in PROXY_KEYS):
        return env
    for source in (_env_file_values(), _tmux_environment(), _provider_process_proxies()):
        found = {k: v for k, v in source.items() if k in PROXY_KEYS and v}
        if found:
            env.update(found)
            return env
    return env


class Probe:
    """Non-blocking periodic shell probe (used for provider quota)."""

    def __init__(self, cmd: list[str], parse, every: float = 90.0):
        self.cmd = cmd
        self.parse = parse
        self.every = every
        self.proc = None
        self.value = None
        self.checked = 0.0
        self.next_at = 0.0
        self.started = 0.0
        self.timeout = 20.0

    def force(self) -> None:
        """Ask for a fresh run on the next tick (does not interrupt a running probe)."""
        if self.proc is None:
            self.next_at = 0.0

    def tick(self, now: float) -> bool:
        """Return True only when a new readable result replaced the old one."""
        if self.proc is not None:
            status = self.proc.poll()
            if status is None:
                if now - self.started > self.timeout:
                    try:
                        self.proc.kill()
                        self.proc.wait(timeout=2)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    self.proc = None
                    self.checked = now
                    self.next_at = now + 60.0
                return False
            try:
                out = self.proc.stdout.read() or ""
            except (OSError, ValueError):
                out = ""
            self.proc = None
            try:
                parsed = self.parse(out) if status == 0 else None
                if parsed is not None:
                    self.value = parsed
            except Exception:  # noqa: BLE001 - probe must never break the ui
                parsed = None
            self.checked = now
            self.next_at = now + self.every
            return parsed is not None
        if now >= self.next_at:
            try:
                self.proc = subprocess.Popen(
                    self.cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    env=provider_env(),
                )
            except OSError:
                self.next_at = now + self.every
            else:
                self.started = now
                self.next_at = now + 600.0
        return False


def _reclaude_week() -> dict:
    """The org command reports a cached percentage, not a fresh sample."""
    try:
        with open(os.path.expanduser("~/.rec/claude/current"), "r", encoding="utf-8") as fh:
            account = fh.read().strip()
        if not account:
            return {}
        path = os.path.expanduser(f"~/.rec/claude/accounts/{account}/usage.json")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    usage = data.get("usage") or {}
    week = usage.get("seven_day") or {}
    limit = next((item for item in usage.get("limits") or [] if item.get("kind") == "weekly_all"), {})
    stamp = data.get("usage_updated_at_ms") or data.get("fetched_at_ms")
    return {
        "used": week.get("utilization", limit.get("percent")),
        "resets_at": iso_epoch(week.get("resets_at")) or iso_epoch(limit.get("resets_at")),
        "observed": _event_epoch(stamp / 1000) if isinstance(stamp, (int, float)) else None,
        "scope": (data.get("account_uuid") or account, data.get("organization_uuid")),
    }


def pack_segments(segments: list, inner: int) -> list:
    """Join header segments with a vertical rule, wrapping to new rows when narrow."""
    rows: list = []
    current = None
    sep = " " + G.v + " "
    sep_w = dwidth(sep)
    for seg in segments:
        if not seg.spans:
            continue
        if current is None:
            current = Line().add(" ")
            current.spans.extend(seg.spans)
            continue
        if current.width() + sep_w + seg.width() > inner:
            rows.append(current)
            current = Line().add(" ")
            current.spans.extend(seg.spans)
        else:
            current.add(sep, "grid")
            current.spans.extend(seg.spans)
    if current is not None:
        rows.append(current)
    return rows


def parse_reclaude(text: str):
    """`reclaude org` prints: <org> <email> <plan> <owner>  7d NN%  bound"""
    import re

    entries = []
    for line in text.splitlines():
        line = line.strip()
        if " 7d " not in line:
            continue
        used = re.search(r"7d\s+(\d+)%", line)
        reset = re.search(r"7d\s+now reset", line, re.IGNORECASE)
        if not used and not reset:
            continue
        parts = [p for p in re.split(r"\s{2,}", line) if p]
        plan = parts[2] if len(parts) > 2 else ""
        account = parts[1] if len(parts) > 1 else ""
        value = int(used.group(1)) if used else 0
        if value <= 100:
            entries.append(dict(used=value, plan=plan, account=account, reset=bool(reset),
                                selected=line.startswith("*")))
    if not entries:
        return None
    # Only the selected binding owns the cache at claude/current.
    best = next((entry for entry in entries if entry["selected"]), entries[0])
    if (best["selected"] or len(entries) == 1) and not best["reset"]:
        cached = _reclaude_week()
        used = cached.get("used")
        if isinstance(used, (int, float)) and 0 <= used <= 100 and abs(used - best["used"]) < 1:
            best.update(cached)
    return best


def parse_agy_usage(text: str):
    """Quota groups from `agy usage --output-format json`.

    Returns {"groups": [{"name", "short", "weekly", "5h"}, ...]} with used percentages
    (0-100).  Antigravity keeps two independent windows per model family, e.g.
    "Gemini Models" and "Claude and GPT models".
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    groups = (((data.get("command") or {}).get("data") or {}).get("groups")) or []
    out: list[dict] = []
    for group in groups:
        windows: dict[str, float] = {}
        resets: dict[str, float] = {}
        for bucket in group.get("buckets") or []:
            window = bucket.get("window")
            remaining = bucket.get("remaining_fraction")
            if window not in ("weekly", "5h") or remaining is None:
                continue
            try:
                remaining = float(remaining)
            except (ValueError, TypeError):
                continue
            if not math.isfinite(remaining):
                continue
            windows[window] = max(0.0, min(100.0, (1.0 - remaining) * 100.0))
            reset = iso_epoch(bucket.get("reset_time"))
            if reset:
                resets[window] = reset
        if not windows:
            continue
        name = str(group.get("name") or "models")
        short = name.replace(" Models", "").replace(" and ", "/").replace(" models", "")
        out.append({"name": name, "short": short, **windows, "resets": resets})
    return {"groups": out} if out else None


QUOTA_SPANS = (2700, 5400, 7200, 14400)
QUOTA_MIN_SPAN = 9 * 60


def _quota_burn(points, now):
    """Percent per hour from the shortest recent interval with enough history."""
    recent = []
    for stamp, used in points:
        if not 0 <= now - stamp <= QUOTA_SPANS[-1]:
            continue
        if recent and used < recent[-1][1]:
            recent.clear()  # A reset must not look like negative consumption.
        recent.append((stamp, used))
    if len(recent) < 2:
        return None
    end, value = recent[-1]
    for span in QUOTA_SPANS:
        for start, initial in recent:
            if now - start <= span:
                if end - start >= QUOTA_MIN_SPAN:
                    return (value - initial) * 3600 / (end - start), value, end
                break
    return None


class QuotaHistory:
    """Short, independent histories for CLI quotas. Only the poll worker writes."""

    def __init__(self, path):
        self.path = path
        self.samples = {}
        try:
            with open(path, encoding="utf-8") as fh:
                for key, (reset, points) in json.load(fh).items():
                    valid = [(t, p) for t, p in points if _event_epoch(t) and
                             isinstance(p, (int, float)) and 0 <= p <= 100]
                    if valid:
                        self.samples[key] = (_event_epoch(reset), valid)
        except (OSError, ValueError, TypeError, AttributeError):
            self.samples.clear()

    def observe(self, provider, reading, now):
        """Annotate a newly parsed result before publishing it to the UI."""
        dirty = False
        if provider == "agy":
            reading["observed"] = now
            groups = reading["groups"]
        else:
            groups = [reading]
        stamp = reading.get("observed")
        if not stamp or not 0 <= now - stamp <= QUOTA_SPANS[-1]:
            return
        for group in groups:
            rates = group["rates"] = {}
            for window in (("weekly", "5h") if provider == "agy" else ("used",)):
                used = group.get(window)
                reset = (group.get("resets") or {}).get(window) or group.get("resets_at")
                if used is None or (reset and reset <= now):
                    continue
                identity = [provider, reading.get("scope") or reading.get("account"),
                            group.get("name") or group.get("short"), window]
                key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
                previous, points = self.samples.get(key, (None, []))
                if previous != reset or (points and used < points[-1][1] and stamp > points[-1][0]):
                    points = []
                if points and stamp < points[-1][0]:
                    continue
                if not points or stamp > points[-1][0]:
                    points = [pt for pt in points if now - pt[0] <= QUOTA_SPANS[-1]]
                    points.append((stamp, used))
                    self.samples[key] = (reset, points)
                    dirty = True
                burn = _quota_burn(points, now)
                if burn and burn[1] == used:
                    rates[window] = burn[0]
        if dirty:
            self.samples = {k: v for k, v in self.samples.items()
                            if 0 <= now - v[1][-1][0] <= QUOTA_SPANS[-1]}
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = self.path + f".{os.getpid()}.tmp"
                with open(tmp, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as fh:
                    json.dump(self.samples, fh, separators=(",", ":"))
                os.replace(tmp, self.path)
            except OSError:
                pass  # Read-only installations still get in-memory predictions.


# --------------------------------------------------------------------------- claude


AGY_ROOT = os.path.expanduser("~/.gemini/antigravity-cli")
AGY_CONVERSATIONS = os.path.join(AGY_ROOT, "conversations")
AGY_SUMMARIES = os.path.join(AGY_ROOT, "conversation_summaries.db")
AGY_PRESENCE = os.path.join(AGY_ROOT, "presence")
AGY_SIDE_QUESTION = 22  # trajectory_meta.trajectory_type for /btw
# CORTEX_STEP_STATUS: unspecified, pending, running, generating, waiting, queued.
AGY_PENDING = {0, 1, 2, 8, 9, 11}
AGY_RUNNING = {"CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_BUSY"}


def pb_varint(buf: bytes, i: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            break
    raise ValueError("bad varint")


def pb_fields(buf: bytes) -> list[tuple[int, bytes | int]]:
    """Minimal protobuf walker: [(field, value)] with bytes for length-delimited fields."""
    out: list[tuple[int, bytes | int]] = []
    i = 0
    try:
        while i < len(buf):
            key, i = pb_varint(buf, i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                value, i = pb_varint(buf, i)
                out.append((field, value))
            elif wire == 2:
                length, i = pb_varint(buf, i)
                out.append((field, buf[i : i + length]))
                i += length
            elif wire == 5:
                i += 4
            elif wire == 1:
                i += 8
            else:
                break
    except (ValueError, IndexError):
        pass
    return out


def _agy_wal_stamp(path: str) -> float:
    try:
        wal = os.stat(path + "-wal")
    except FileNotFoundError:
        return 0.0
    return wal.st_mtime if wal.st_size else 0.0


def agy_db_stamp(path: str) -> float:
    """Uncheckpointed commits change the WAL without touching the main database."""
    return max(os.path.getmtime(path), _agy_wal_stamp(path))


def _agy_connect(path: str) -> sqlite3.Connection:
    """Open a read-only SQLite snapshot, including live WAL transactions."""
    from pathlib import Path

    uri = Path(path).absolute().as_uri() + "?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        # SQLite can defer opening -shm until the first schema access.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 255
        if code not in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY) or _agy_wal_stamp(path):
            raise
        # An archived WAL-mode file may have no sidecars and a read-only
        # directory. Immutable ignores the WAL, so never use it on live data.
        return sqlite3.connect(uri + "&immutable=1", uri=True, timeout=1.0)


def pretty_model(model_id: str) -> str:
    parts = [p for p in model_id.split("-") if p]
    while parts and parts[-1] in ("tiered", "high", "xhigh", "low", "medium", "thinking"):
        parts.pop()
    if not parts:
        return model_id
    words: list[str] = []
    for part in parts:
        if words and part.isdigit() and words[-1].split(".")[-1].isdigit():
            words[-1] = f"{words[-1]}.{part}"
        else:
            words.append(part)
    name = " ".join(words).title()
    return name.replace("Gpt ", "GPT ")


def agy_summaries() -> dict[str, dict]:
    """Conversation metadata from the CLI's summaries database."""
    out: dict[str, dict] = {}
    if not os.path.exists(AGY_SUMMARIES):
        return out
    try:
        conn = _agy_connect(AGY_SUMMARIES)
    except (OSError, sqlite3.Error):
        return out
    try:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)")}
        killed = "killed" if "killed" in columns else "0"
        rows = conn.execute(
            "select conversation_id, title, step_count, last_modified_time, workspace_uris, status, "
            f"parent_conversation_id, nesting_depth, {killed} from conversation_summaries"
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    for conv_id, title, steps, modified, workspace, status, parent, depth, killed in rows:
        cwd = ""
        try:
            uris = json.loads(workspace or "[]")
            if uris:
                cwd = str(uris[0]).replace("file://", "")
        except ValueError:
            pass
        mtime = iso_epoch(modified) or 0.0
        out[str(conv_id)] = {
            "title": (title or "").strip(),
            "steps": int(steps or 0),
            "cwd": cwd,
            "status": status or "",
            "killed": bool(killed),
            "parent": parent or None,
            "depth": int(depth or 0),
            "mtime": mtime,
        }
    return out


def agy_step_usage(meta: bytes) -> tuple[float, float, dict[int, int], int | None]:
    """Read timestamps, numeric ModelUsage fields and the generation reference.

    Field 1 is when the model request was created; fields 6/7/8/32 carry the
    completion timestamp of the step.
    """
    ts = 0.0
    completed = 0.0
    usage = {}
    generation = None
    for field, value in pb_fields(meta):
        if not isinstance(value, bytes):
            continue
        if field == 1:
            for sub, inner in pb_fields(value):
                if sub == 1 and _event_epoch(inner) is not None:
                    ts = float(inner)
        elif field in (6, 7, 8, 32):
            for sub, inner in pb_fields(value):
                if sub == 1 and _event_epoch(inner) is not None and inner > completed:
                    completed = float(inner)
        elif field == 9:
            usage = {k: v for k, v in pb_fields(value) if isinstance(v, int)}
        elif field == 20:
            # The protobuf default for an omitted index is generation zero.
            index = dict(pb_fields(value)).get(3, 0)
            if isinstance(index, int):
                generation = index
    if completed and ts and completed < ts:
        completed = ts
    return ts, completed, usage, generation


def _agy_copied_step(meta, sid, directory, sources):
    """Verify a foreign source_trajectory_step_info against the original step."""
    if not meta or sid.encode() in meta:
        return False
    fields = dict(pb_fields(meta))
    origin = fields.get(20)
    if not isinstance(origin, bytes):
        return False
    ref = dict(pb_fields(origin))
    source, idx = ref.get(4), ref.get(2, 0)
    if (not isinstance(source, bytes) or not isinstance(idx, int)
            or not re.fullmatch(rb"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", source)):
        return False
    try:
        if source not in sources:
            sources[source] = None
            sources[source] = _agy_connect(os.path.join(directory, source.decode("ascii") + ".db"))
        db = sources[source]
        if db is None:
            return False
        row = db.execute("SELECT metadata FROM steps WHERE idx=?", (idx,)).fetchone()
    except (OSError, sqlite3.Error):
        return False
    if not row or not row[0]:
        return False
    if row[0] == meta:
        return True
    # Some copies update surrounding metadata. Require the original request
    # identity as well as identical usage, never just a timestamp or token sum.
    usage = fields.get(9)
    if not isinstance(usage, bytes) or dict(pb_fields(row[0])).get(9) != usage:
        return False
    ids = dict(pb_fields(usage))
    return bool(ids.get(11) or ids.get(7))


def agy_text_fields(buf: bytes, depth: int = 0) -> list[str]:
    """Printable UTF-8 strings inside a protobuf blob (recursive)."""
    out: list[str] = []
    if depth > 4:
        return out
    for _, value in pb_fields(buf):
        if not isinstance(value, bytes):
            continue
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if len(text) >= 8:
            printable = sum(1 for ch in text if ch.isprintable() or ch in "\n\t")
            if printable / max(1, len(text)) > 0.95:
                out.append(text.strip())
                continue
        out.extend(agy_text_fields(value, depth + 1))
    return out


def agy_tool_call(payload: bytes) -> tuple[str, str]:
    """(tool name, argument summary) from a tool-call step payload."""
    def walk(buf: bytes, depth: int = 0):
        if depth > 4:
            return None
        fields = pb_fields(buf)
        table = {field: value for field, value in fields}
        name = table.get(2)
        args = table.get(3)
        if isinstance(name, bytes) and isinstance(args, bytes) and re.fullmatch(rb"[a-z_]{2,32}", name):
            return name.decode("utf-8", "ignore"), args
        for _, value in fields:
            if isinstance(value, bytes):
                found = walk(value, depth + 1)
                if found:
                    return found
        return None

    found = walk(payload)
    if not found:
        return "", ""
    tool, raw = found
    text = raw.decode("utf-8", "ignore")
    args: dict = {}
    try:
        args = json.loads(text)
    except ValueError:
        for key in ("CommandLine", "Path", "Query", "Url"):
            match = re.search(r'"' + key + r'"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
            if match:
                return tool, match.group(1).replace("\\n", " ").replace("\\\\", "\\")
    if isinstance(args, dict):
        for key in ("CommandLine", "Path", "Query", "Url", "TargetFile", "CodeContent", "SearchTerm"):
            if key in args:
                return tool, str(args[key]).replace("\n", " ")
    return tool, ""


AGY_STEP_KIND = {14: ("user", "/"), 15: ("model", "*"), 101: ("checkpoint", "+"), 132: ("tool", "#")}


def agy_step_event(step_type: int, payload: bytes) -> tuple[str, str]:
    """(glyph, text) for the recent-events list."""
    kind, glyph = AGY_STEP_KIND.get(step_type, ("step", "."))
    if step_type == 132:
        tool, arg = agy_tool_call(payload or b"")
        if tool:
            return "#", f"{tool} {arg}".strip()
        return "#", "tool"
    if step_type == 14:
        texts = [t for t in agy_text_fields(payload or b"") if len(t) > 12]
        prompt = max(texts, key=len) if texts else ""
        return "/", prompt.replace("\n", " ") if prompt else "user prompt"
    if step_type == 15:
        return "*", "model reply"
    return glyph, kind


class AgySession:
    """An Antigravity (agy) conversation, read from its SQLite step log."""

    def __init__(self, path: str, summary: dict) -> None:
        self.path = path
        self.provider = "agy"
        self.origin = "agy"
        self.kind = "user"
        self.finished = False
        self.id = os.path.basename(path).rsplit(".", 1)[0]
        self.parent: str | None = summary.get("parent") or None
        self.kind = "subagent" if self.parent else "user"
        self.depth = int(summary.get("depth") or 0)
        self.title = summary.get("title") or ""
        self.cwd = summary.get("cwd") or ""
        self.model = ""
        self.meta: dict = {}
        self.running = False
        self.ctx_tokens = 0
        self.peak_ctx = 0
        self.prompt_tokens = 0
        self.cached_tokens = 0
        self.cache_write_tokens = 0
        self.out_cum = 0
        self.totals: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "reasoning_output_tokens": 0,
        }
        self.steps = summary.get("steps", 0)
        self.tools = 0
        self.turns = 0
        self.awaiting_tool = False
        self.tool_label = ""
        self.last_kind = ""
        self.last_kind_ts: float | None = None
        self.last_step_ts = 0.0
        self.last_gen_ts = 0.0
        self.tool_state_ts = 0.0
        self.events: deque = deque(maxlen=DETAIL_EVENTS)
        self.replies: deque = deque(maxlen=4)
        self.subs: dict[str, dict] = {}
        self.errors: deque = deque(maxlen=4)
        self.tool_counts: Counter = Counter()
        self.buckets: dict[int, list[int]] = {}
        self.scan_pos = 0
        self.scan_end = 0
        self.scan_buckets: dict[int, list[int]] = {}
        self.scan_tools: Counter = Counter()
        self.scan_ids: set[str] = set()
        self.bucket_floor = 0.0
        self.samples: deque = deque(maxlen=400)
        self.step_tps: float | None = None
        self.prev_sample: tuple[float, int] | None = None
        self.bytes_per_s = 0.0
        self.first_ts: float | None = None
        self.last_event: float | None = _event_epoch(summary.get("mtime"))
        self.next_poll = 0.0
        self.last_tps: float | None = None
        self.last_tps_ts = 0.0
        self.mtime = 0.0
        self.seen_idx = -1
        self.history_complete = False
        self._pending_steps: set[int] = set()
        self._model_names: dict[int, str] = {}
        self._generations: dict[int, int] = {}
        self._usage_by_id: dict[int, list[int]] = {}
        self._is_side_question = False
        self._side_start = None
        self.parent_estimate = None
        self.usage_by_model: dict[tuple[str, bool], list[int]] = {}
        self.daily_usage = {}
        self.status_text = summary.get("status") or ""
        self.finished = bool(summary.get("killed"))
        self.summary_ts = self.last_event or 0.0
        self.summary_steps = summary.get("steps") or 0
        self.rate: dict = {}
        self.rate_ts = 0.0
        self.plan = ""
        self.effort = ""
        self.sandbox = ""
        self.approval = ""
        self.reviewer = ""
        self.instructions = ""
        self.created = self.summary_ts
        self.cli_version = ""
        self.turn_started = 0.0
        self.turn_marker = ""
        self.meta_done = True
        self.turn_start = 0.0
        self.cfg_window: int | None = None
        self.plan = ""
        self.effort = ""
        self.sandbox = ""
        self.approval = ""
        self.reviewer = ""
        self.instructions = ""
        self.cli_version = ""
        self.nickname = ""
        self.agent_path = ""
        self.last_turn: dict = {}
        self.timeline: deque = deque(maxlen=4000)
        self.cli = "antigravity"
        self.network: bool | None = None
        self.last_cache_pct: float | None = None
        self.last_prompt = ""
        self.last_prompt_ts = 0.0
        self.backfill_pos = 0
        self.backfill_end = 0
        self.backfill_done = True
        self.ctx_window = 1_000_000
        self.ctx_window_note = "antigravity"

    def backfill(self, budget: int) -> None:
        """No transcript backfill needed: the step table is read incrementally."""
        self.backfill_done = True

    def refresh_activity(self, now, summary=None):
        """An open handle is not evidence of work. Summaries can arrive after the DB."""
        if summary is not None:
            self.status_text = summary.get("status") or ""
            self.finished = bool(summary.get("killed"))
            self.summary_ts = _event_epoch(summary.get("mtime")) or 0.0
            self.summary_steps = summary.get("steps") or 0
            self.title = summary.get("title") or self.title
            self.cwd = summary.get("cwd") or self.cwd
            self.depth = summary.get("depth") or 0
            self.parent = summary.get("parent") or self.parent
            self.kind = "subagent" if self.parent else "user"
        if self.finished:
            self.running = False
        elif self.status_text in AGY_RUNNING:
            # The summary can lag hundreds of steps behind a busy child.
            self.running = now - max(self.summary_ts, self.last_event or 0, self.mtime) < 900
        elif self.status_text == "CASCADE_RUN_STATUS_IDLE":
            # Only a new generation beyond this idle snapshot can supersede it.
            self.running = bool(self._pending_steps and self.steps > self.summary_steps
                                and (self.last_step_ts or 0) > self.summary_ts and now - self.mtime < 90)
        elif self.status_text == "CASCADE_RUN_STATUS_CANCELING":
            self.running = False
        else:
            self.running = bool(self.last_step_ts and now - self.last_step_ts < 45)

    # ---- presentation -------------------------------------------------
    def name(self) -> str:
        if self.title:
            return self.title
        if self.cwd:
            base = os.path.basename(self.cwd.rstrip("/")) or self.cwd
            return base
        return f"agy {self.id[:8]}"

    def status(self, now: float) -> tuple[int, str, str]:
        age = now - (self.last_event or self.mtime or now)
        if self.running:
            if self._pending_steps:
                return 2, "*", f"generating {short_age(age)}"
            if self.awaiting_tool and self.last_kind == "exec":
                label = (self.tool_label or "tool").split(" ")[0][:18]
                return 2, "#", f"tool {label} {short_age(age)}"
            if self.last_kind == "msg":
                return 2, "*", f"thinking {short_age(age)}" if age > 2 else "thinking"
            return 2, ">", f"working {short_age(age)}" if age > 2 else "working"
        if self.last_event:
            return 0, "+", f"done {short_age(age)} ago"
        return 0, ".", "idle"

    def window_tps(self, window: float = 60.0, *, now=None) -> float | None:
        return output_rate(self.samples, time.time() if now is None else now, window)

    def cache_pct(self) -> float | None:
        if self.prompt_tokens:
            return 100.0 * self.cached_tokens / self.prompt_tokens
        return None

    def ctx_pct(self) -> float | None:
        if self.ctx_tokens and self.ctx_window:
            return min(100.0, 100.0 * self.ctx_tokens / self.ctx_window)
        return None

    def _apply_model(self, raw: str) -> None:
        if not raw:
            return
        self.model = pretty_model(raw)
        self.cfg_window = (
            200_000 if raw.startswith("claude") else (400_000 if raw.startswith("gpt") else 1_000_000)
        )
        tier = re.search(r"-(?:tiered-)?(low|medium|high|xhigh)$", raw)
        self.effort = tier.group(1) if tier else ""

    def _read_model(self, conn) -> None:
        if not conn.execute("select 1 from sqlite_master where name='gen_metadata'").fetchone():
            return
        # A generation blob can contain megabytes of prompts and tool text.
        # Read one referenced generation per model id, not every prompt.
        latest = conn.execute("select max(idx) from gen_metadata").fetchone()[0]
        if latest is None:
            return
        indexes = {idx for code, idx in self._generations.items() if code not in self._model_names}
        indexes.add(latest)
        for index in sorted(indexes):
            row = conn.execute("select data from gen_metadata where idx=?", (index,)).fetchone()
            if not row or not row[0]:
                continue
            outer = dict(pb_fields(row[0]))
            payload = outer.get(1)
            gen = dict(pb_fields(payload)) if isinstance(payload, bytes) else outer
            # Model name lives at 1.19. Some earlier formats used field 28.
            raw = gen.get(19) or gen.get(28) or outer.get(28)
            if not isinstance(raw, bytes) or not re.fullmatch(rb"[a-z0-9][a-z0-9.\-]+", raw):
                continue
            name = raw.decode("ascii")
            code = gen.get(3, 0)
            if isinstance(code, int):
                self._model_names[code] = pretty_model(name)
            if index == latest:
                self._apply_model(name)

    # ---- polling ------------------------------------------------------
    def poll(self) -> None:
        try:
            mtime = agy_db_stamp(self.path)
            if self.history_complete and mtime == self.mtime and not self._pending_steps:
                return
            conn = _agy_connect(self.path)
        except (sqlite3.Error, OSError):
            return
        sources = {}
        copied = set()
        try:
            conn.execute("BEGIN")
            count = conn.execute("select count(*) from steps").fetchone()[0]
            if not self.history_complete:
                try:
                    self._is_side_question = bool(conn.execute(
                        "SELECT 1 FROM trajectory_meta WHERE trajectory_type=? LIMIT 1",
                        (AGY_SIDE_QUESTION,)).fetchone())
                except sqlite3.OperationalError:
                    pass  # Some older databases have no trajectory type.
            # A pending generation can receive its usage via UPDATE rather
            # than INSERT. Revisit just those rows, even after later inserts.
            pending = tuple(self._pending_steps)
            where = "idx > ?"
            if pending:
                where += " or idx in (" + ",".join("?" for _ in pending) + ")"
            rows = conn.execute(
                "select idx, step_type, metadata, step_payload, status, error_details from steps "
                f"where {where} order by idx", (self.seen_idx, *pending),
            )
            new_rows = []
            for idx, kind, meta, payload, status, error in rows:
                if _agy_copied_step(meta, self.id, os.path.dirname(self.path), sources):
                    copied.add(idx)
                    continue
                ts, completed, usage, gen_idx = agy_step_usage(meta or b"")
                if usage and gen_idx is not None:
                    self._generations[usage.get(1, 0)] = gen_idx
                new_rows.append((idx, kind, ts, completed, usage, payload, status, error))
            if not self.history_complete or mtime != self.mtime or any(
                    row[6] not in AGY_PENDING for row in new_rows):
                self._read_model(conn)
        except sqlite3.Error:
            # A busy or uninitialized database is retryable even at the same mtime.
            return
        finally:
            conn.close()
            for source in sources.values():
                if source is not None:
                    source.close()
        if copied:
            self.seen_idx = max(self.seen_idx, max(copied))
            self._pending_steps.difference_update(copied)
            if self._is_side_question and not self.parent and len(sources) == 1:
                self.parent = next(iter(sources)).decode("ascii")
                self.kind = "subagent"
        self.steps = count
        for idx, step_type, ts, completed, usage, payload, step_status, error_detail in new_rows:
            self.seen_idx = max(self.seen_idx, int(idx))
            step_int = int(step_type or 0)
            # An empty DB can precede the first step. Neither the summary's
            # last-modified time nor the file mtime is a session start.
            started = ts or completed
            if started and (self.first_ts is None or started < self.first_ts):
                self.first_ts = started
            if self._is_side_question and self._side_start is None and (ts or completed):
                self._side_start = ts or completed
            if step_int in (15, 23, 101) and step_status in AGY_PENDING:
                # GENERATING can already contain a model ID or partial counts.
                # Only the terminal update owns the usage and one rate sample.
                self._pending_steps.add(idx)
                if ts or completed:
                    self.last_step_ts = max(self.last_step_ts, ts or completed)
                    self.last_event = max(self.last_event or 0, ts or completed)
                continue
            self._pending_steps.discard(idx)
            # ModelUsage tracks new input, cache writes and reads separately.
            tokens_in, tokens_out = usage.get(2, 0), usage.get(3, 0)
            write, cached = usage.get(4, 0), usage.get(5, 0)
            context = tokens_in + write + cached
            if step_int == 132:
                tool, arg = agy_tool_call(payload or b"")
                if tool:
                    self.tool_counts[tool] += 1
                    self.tools = sum(self.tool_counts.values())
                    self.tool_label = f"{tool} {arg}" if arg else tool
            elif step_int == 15:
                self.turns += 1
            glyph, label = agy_step_event(step_int, payload or b"")
            if int(step_type or 0) == 15 and tokens_out:
                label = f"reply {tokens_out} tok"
            when = completed or ts or self.last_event or mtime
            step_kind = int(step_type or 0)
            if label and glyph != ".":
                self.events.append((when, glyph, label[:110]))
            if step_status == 7 or error_detail:
                text = error_detail or b""
                if isinstance(text, bytes):
                    text = text.decode("utf-8", "ignore")
                text = " ".join(str(text).split())[:110]
                if text:
                    self.errors.append((when, text))
                    self.events.append((when, "x", f"tool failed: {text[:90]}"))
            # --- lifecycle bookkeeping (mirrors codex/claude) ------------
            gap = when - (self.last_step_ts or when)
            if step_kind == 14:
                if self.turn_start and when > self.turn_start:
                    self.last_turn = {"start": self.turn_start, "end": when}
                self.turn_start = when
                self.samples.clear()
                self.samples.append((when, self.out_cum))
                self.step_tps = self.last_tps = None
                self.last_tps_ts = 0.0
                self.awaiting_tool = False
                self.last_kind = "msg"
                prompt_text = label if label and not label.startswith("user prompt") else ""
                if prompt_text:
                    self.last_prompt = prompt_text
                    self.last_prompt_ts = when
                self.timeline.append((max(self.turn_start, when - gap), when, "msg"))
            elif step_kind == 15:
                duration = (completed - ts) if (ts and completed and completed > ts) else 0.0
                tps = None
                if duration >= 1.0 and tokens_out:
                    estimate = tokens_out / duration
                    if 0 < estimate < 400:
                        tps = estimate
                        self.step_tps = estimate
                self.last_gen_ts = when
                self.last_turn = {
                    "start": self.turn_start or ts or (when - gap),
                    "end": when,
                    "out": tokens_out,
                    "tps": tps or 0.0,
                }
                self.turn_start = 0.0
                self.awaiting_tool = False
                self.last_kind = "msg"
                reply = ""
                texts = [t for t in agy_text_fields(payload or b"") if len(t) > 12]
                if texts:
                    reply = max(texts, key=len).replace("\n", " ")
                self.replies.append((when, reply[:200] if reply else f"{tokens_out} tok"))
                self.timeline.append((ts or (when - max(1.0, gap)), when, "think"))
            elif step_kind == 132:
                self.awaiting_tool = True
                self.tool_state_ts = when
                self.last_kind = "exec"
                self.timeline.append((when - max(1.0, gap), when, "tool"))
            self.last_step_ts = max(self.last_step_ts, when)
            if context or tokens_out:
                self.totals["input_tokens"] += context
                self.totals["cached_input_tokens"] += cached
                self.totals["cache_write_input_tokens"] += write
                self.totals["output_tokens"] += tokens_out
                self.totals["reasoning_output_tokens"] += usage.get(9, 0)
                self.out_cum += tokens_out
                self.prompt_tokens += context
                self.cached_tokens += cached
                self.cache_write_tokens += write
                counts = self._usage_by_id.setdefault(usage.get(1, 0), [0, 0, 0, 0])
                for i, value in enumerate((context, cached, write, tokens_out)):
                    counts[i] += value
                # Resolve numeric model IDs at read time, since generation
                # metadata can arrive in a later SQLite transaction.
                _add_daily_usage(self, completed or ts or None, usage.get(1, 0), False,
                                 context, cached, write, tokens_out)
                self.ctx_tokens = context
                self.peak_ctx = max(self.peak_ctx, context)
                self.last_cache_pct = (100.0 * cached / context) if context else None
                # The step index is unique. Concurrent steps often share a second.
                if completed or ts:
                    bucket_add(self.buckets, int(when // 300 * 300), tokens_out, cached, tokens_in, write)
                    # The first completed generation already has a measured
                    # interval. Do not smear its output across an earlier pause.
                    if ts and ts < when and (not self.samples or ts > self.samples[-1][0]):
                        self.samples.append((ts, self.out_cum - tokens_out))
                    record_output(self.samples, when, self.out_cum)
            self.last_event = max(self.last_event or 0, when)

        # Generation metadata can arrive after its step. Resolve the per-model
        # totals anew so a late mapping can fill in previously unknown prices.
        missing_model = self._usage_by_id.keys() - self._model_names.keys()
        if not missing_model:
            self.parent_estimate = None
        elif (self._is_side_question and self.parent and self._side_start is not None
              and not self.parent_estimate):
            self.parent_estimate = _parent_model_at(agy_model_history(self.parent), self._side_start)
        self.usage_by_model = {}
        for code, counts in self._usage_by_id.items():
            model = self._model_names.get(code) or (self.parent_estimate or {}).get("model", "")
            group = self.usage_by_model.setdefault((model, False), [0, 0, 0, 0])
            for i, value in enumerate(counts):
                group[i] += value
        self.history_complete = True
        self.mtime = mtime
        self.refresh_activity(time.time())
        tps_now = self.window_tps()
        if tps_now and 0 < tps_now < 400:
            self.last_tps, self.last_tps_ts = tps_now, self.samples[-1][0]


def agy_model_history(sid):
    """Read the parent's metered requests in start order, including model switches."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
        return []
    path = os.path.join(AGY_CONVERSATIONS, sid + ".db")
    parent = AgySession(path, {})
    requests = []
    try:
        db = _agy_connect(path)
        try:
            db.execute("BEGIN")
            for idx, meta in db.execute("SELECT idx, metadata FROM steps ORDER BY idx"):
                created, end, usage, gen = agy_step_usage(meta or b"")
                if not (created or end) or not any(usage.get(i) for i in (2, 3, 4, 5)):
                    continue
                code = usage.get(1, 0)
                if gen is not None:
                    parent._generations[code] = gen
                requests.append((created or end, idx, code))
            parent._read_model(db)
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return []
    return [(ts, parent._model_names.get(code, "")) for ts, _, code in sorted(requests)]


def _parent_model_at(timeline, started, hour=None):
    # The relevant model is the one in use when the side question began,
    # even if that request had not finished. Never use the parent's final model.
    when = started if started is not None else hour
    prior = next(((ts, model) for ts, model in reversed(timeline) if ts <= when), None)
    if started is None:
        # For old branches with no exact start, resolve only an unambiguous
        # hour. A switch inside it would make either model speculative.
        within = [(ts, model) for ts, model in timeline if hour <= ts < hour + 3600]
        candidates = ([prior] if prior else []) + within
        if len({model for _, model in candidates}) != 1:
            return None
        prior = candidates[0]
    if not prior or not prior[1]:
        return None
    return {"model": prior[1], "request_at": prior[0], "basis": "started" if started is not None else "hour"}


def estimate_agy_branches(history):
    """Attach parent-model evidence only to deduplicated, model-less branches."""
    timelines = {}
    updated = 0
    for key, entry in history.sessions.items():
        proof = entry.get("reconciliation") or {}
        parent = proof.get("parent")
        if (not key.startswith("agy:") or not parent or proof.get("model_estimate")
                or "daily_usage" in entry or not entry.get("hourly")):
            continue
        if parent not in timelines:
            timelines[parent] = agy_model_history(parent)
        estimate = _parent_model_at(timelines[parent], proof.get("started"), min(map(int, entry["hourly"])))
        if estimate:
            proof["model_estimate"] = estimate
            updated += 1
    history.dirty |= bool(updated)
    return updated


def discover_agy_transcripts() -> list[tuple[float, str, str, None]]:
    """Find archived full transcripts that lack an authoritative SQLite steps table."""
    from pathlib import Path

    found = []
    for path in Path(AGY_ROOT, "brain").glob("*/.system_generated/logs/transcript_full.jsonl"):
        sid = path.parents[2].name
        db = os.path.join(AGY_CONVERSATIONS, sid + ".db")
        try:
            stat = path.stat()
            if not stat.st_size:
                continue
            if os.path.exists(db):
                conn = _agy_connect(db)
                try:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='steps'").fetchone():
                        continue
                finally:
                    conn.close()
            found.append((stat.st_mtime, str(path), sid, None))
        except (OSError, sqlite3.Error):
            # A busy or unreadable DB is not evidence that its steps are missing.
            continue
    return found


def load_agy_transcript(path: str) -> AgySession:
    """Recover one archived session from step metadata. Do not load truncated mirrors."""
    from pathlib import Path

    sess = AgySession(path, {})
    sess.id = Path(path).parents[2].name
    sess.mtime = os.path.getmtime(path)
    # Keep only the final metadata for each step, never prompts or arguments.
    steps = {}
    with open(path, "rb") as stream:
        for raw in stream:
            if not raw.strip():
                continue
            row = json.loads(raw)
            idx = row["step_index"]
            counts = tuple(int(row.get(k) or 0) for k in (
                "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"
            ))
            if min(counts) < 0:
                raise ValueError("negative transcript usage")
            # Checkpoints, failed and cancelled requests can also have usage.
            # An unknown model must stay unpriced even in a mixed-model session.
            model = row.get("model") or ""
            stamp = iso_epoch(row.get("completed_at")) or iso_epoch(row.get("created_at"))
            calls = [c["name"] for c in row.get("tool_calls") or [] if isinstance(c, dict) and c.get("name")]
            steps[idx] = (stamp, model, counts, calls)

    sess.steps = len(steps)
    for stamp, raw_model, counts, calls in steps.values():
        sess.tool_counts.update(calls)
        if not any(counts):
            continue
        if stamp is None:
            raise ValueError("undated transcript usage")
        fresh, cached, write, out = counts
        prompt = fresh + cached + write
        model = pretty_model(raw_model)
        sess._apply_model(raw_model)
        group = sess.usage_by_model.setdefault((model, False), [0, 0, 0, 0])
        for i, value in enumerate((prompt, cached, write, out)):
            group[i] += value
        sess.prompt_tokens += prompt
        sess.cached_tokens += cached
        sess.cache_write_tokens += write
        sess.out_cum += out
        sess.first_ts = min(sess.first_ts or stamp, stamp)
        sess.last_event = max(sess.last_event or stamp, stamp)
        bucket_add(sess.buckets, int(stamp // 300 * 300), out, cached, fresh, write)
        _add_daily_usage(sess, stamp, model, False, prompt, cached, write, out)
    sess.tools = sum(sess.tool_counts.values())
    sess.totals.update(input_tokens=sess.prompt_tokens, cached_input_tokens=sess.cached_tokens,
                       cache_write_input_tokens=sess.cache_write_tokens, output_tokens=sess.out_cum)
    # A transcript with no usage cannot replace a previously recorded total.
    sess.history_complete = bool(sess.daily_usage)
    return sess


class ClaudeSession:
    """A ReClaude (Claude Code) session, read from its JSONL transcript."""

    def __init__(
        self,
        path: str,
        provider: str,
        parent: str | None = None,
        seed: int = SEED_BYTES,
        ctx_window: int | None = None,
        owners: dict | None = None,
    ):
        self.path = path
        self.provider = provider
        self.tail = Tail(path, seed)
        self.id = os.path.basename(path).rsplit(".", 1)[0]
        self.parent: str | None = parent
        self.kind = "subagent" if parent else "user"
        self.meta: dict = {}
        self.finished = False
        if parent:
            meta_path = path[: -len(".jsonl")] + ".meta.json"
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    self.meta = json.load(fh)
            except (OSError, ValueError):
                self.meta = {}
            self.finished = bool(self.meta.get("finished"))
        self.nickname: str | None = None
        self.agent_path: str | None = None
        self.title: str | None = None
        self.cwd: str | None = None
        self.model: str | None = self.meta.get("model") if self.meta else None
        self.effort: str | None = None
        self.cli: str | None = None
        self.origin = provider
        self.branch: str | None = None

        self.running = False
        self.turn_marker: str | None = None
        self.turn_start: float | None = None
        self.turn_usage: dict = {}
        self.last_turn: dict = {}

        self.totals: dict = {}
        self.ctx_tokens = 0
        self.peak_ctx = 0
        self.cfg_window: int = ctx_window or 200_000
        self.ctx_window: int = self.cfg_window
        self.ctx_window_note: str | None = "auto-compact" if ctx_window else None
        self.rate: dict = {}
        self.rate_ts: float | None = None

        self.prompt_tokens = 0
        self.cached_tokens = 0
        self.cache_write_tokens = 0
        self.last_cache_pct: float | None = None
        self.cache_write_1h_tokens = 0
        self.usage_by_model: dict[tuple[str, bool], list[int]] = {}
        self.daily_usage = {}
        self.hour_writes: Counter = Counter()
        self.msg_seen: dict[str, tuple[tuple[int, ...], float | None, tuple[str, bool]]] = {}
        self.msg_done: set[str] = set()
        self._tool_ids: set = set()
        self._owners = owners if owners is not None else {}
        self._indexed_sources: set[str] = set()
        self._seed = seed
        self.history_complete = self.backfill_done = False

        self.steps = 0
        self.tools = 0
        self.records = 0
        self.turns = 0
        self.last_prompt: str | None = None
        self.last_prompt_ts: float | None = None
        self.sandbox: str | None = None
        self.network: bool | None = None
        self.reviewer: str | None = None
        self.approval: str | None = None
        self.timeline: deque = deque(maxlen=400)

        self.awaiting_tool = False
        self.tool_state_ts: float | None = None
        self.tool_label = ""
        self.last_kind = ""
        self.last_kind_ts: float | None = None
        self.last_step_ts = 0.0
        self.last_gen_ts = 0.0
        self.tool_state_ts = 0.0

        self.events: deque = deque(maxlen=DETAIL_EVENTS)
        self.replies: deque = deque(maxlen=4)
        self.subs: dict[str, dict] = {}
        self.errors: deque = deque(maxlen=4)

        self.tool_counts: Counter = Counter()
        self.buckets: dict[int, list[int]] = {}
        self.scan_pos = self.scan_end = 0
        self.samples: deque = deque(maxlen=400)
        self.out_cum = 0
        self.step_tps: float | None = None
        self.prev_sample: tuple[float, int] | None = None

        self.bytes_per_s = 0.0
        self.first_ts: float | None = None
        self.last_event: float | None = None
        self.next_poll = 0.0
        self.last_tps: float | None = None
        self.last_tps_ts = 0.0
        self.mtime = 0.0
        self.tail.offset = 0
        # Start at a record boundary. One pass supplies pricing, charts and
        # history, so a changing tail window cannot drop or repeat a request.
        try:
            with open(path, "rb") as fh:
                stat = os.fstat(fh.fileno())
                self._file_id = (stat.st_dev, stat.st_ino)
                self.mtime = stat.st_mtime
                self.tail.last_size = stat.st_size
                detail_start = max(0, stat.st_size - seed)
                for raw in fh:
                    if not raw.endswith(b"\n"):
                        break
                    self.tail.offset += len(raw)
                    if self.tail.offset <= detail_start:
                        # Large tool results and progress records contain no
                        # billable assistant message.
                        head = raw[:1024]
                        if b'"tool_result"' in head or b'"progress"' in head:
                            if b'"usage"' not in raw and b'"tool_use"' not in head:
                                continue
                    self._read_record(raw)
                self.history_complete = self.backfill_done = True
        except OSError:
            pass

    def _read_record(self, raw: bytes) -> None:
        try:
            rec = json.loads(raw)
            if isinstance(rec, dict):
                self.apply(rec)
        except (ValueError, TypeError, AttributeError, OverflowError):
            return

    def poll(self) -> None:
        try:
            stat = os.stat(self.path)
        except OSError:
            return
        if (not self.history_complete or stat.st_size < self.tail.offset
                or self._file_id != (stat.st_dev, stat.st_ino)):
            self.__init__(self.path, self.provider, self.parent, self._seed, self.cfg_window, self._owners)
            if not self.history_complete:
                return
        self.mtime = stat.st_mtime
        lines, growth = self.tail.poll()
        self.bytes_per_s = growth if not self.bytes_per_s else 0.6 * self.bytes_per_s + 0.4 * growth
        for raw in lines:
            self._read_record(raw)
        self.running = bool(not self.finished and self.last_event and time.time() - self.last_event < 150)
        tps_now = self.window_tps()
        if self.samples and tps_now and 0 < tps_now < 400:
            self.last_tps, self.last_tps_ts = tps_now, self.samples[-1][0]

    def _index_source(self, source: str) -> None:
        """If a fork loads first, verify its original's actual request IDs."""
        self._indexed_sources.add(source)
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", source):
            return
        path = os.path.join(os.path.dirname(self.path), source + ".jsonl")
        try:
            with open(path, "rb") as fh:
                for raw in fh:
                    if b'"assistant"' not in raw or (self.provider != "opclaude" and b'"requestId"' not in raw):
                        continue
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict) or rec.get("type") != "assistant":
                        continue
                    msg = rec.get("message")
                    if not isinstance(msg, dict) or not msg.get("id"):
                        continue
                    rid = rec.get("requestId")
                    if not rid and self.provider != "opclaude":
                        continue
                    key = (msg.get("model") or "", msg["id"])
                    self._owners.setdefault(key, {}).setdefault(rid, source)
        except OSError:
            pass  # A standalone archived fork must retain its own available usage.

    def _owns_request(self, rec: dict, msg: dict) -> bool:
        mid, rid = msg.get("id"), rec.get("requestId")
        # Older OpClaude exports omit requestId but preserve message.id and
        # requestSessionId when a fork copies its parent's assistant messages.
        if not mid or (not rid and self.provider != "opclaude"):
            return True
        key = (msg.get("model") or "", mid)
        # Claude rewrites sessionId/agentId on fork, but preserves requestSessionId
        # on a root copy and parentAgentId in a subagent's metadata.
        source = rec.get("requestSessionId")
        if self.parent:
            agent = self.meta.get("parentAgentId")
            source = "agent-" + str(agent).removeprefix("agent-") if agent else None
        if source and source != self.id and source not in self._indexed_sources:
            if self._owners.get(key, {}).get(rid) == source:
                self._indexed_sources.add(source)
            else:
                self._index_source(source)
        return self._owners.setdefault(key, {}).setdefault(rid, self.id) == self.id

    def apply(self, rec: dict) -> None:
        ts = rec_ts(rec)
        if ts:
            self.last_event = ts
            if self.first_ts is None:
                self.first_ts = ts
        typ = rec.get("type")
        self.cwd = rec.get("cwd") or self.cwd
        self.branch = rec.get("gitBranch") or self.branch

        if typ in ("ai-title", "agent-name", "last-prompt", "permission-mode", "mode", "summary"):
            if typ == "ai-title":
                self.title = rec.get("aiTitle") or self.title
            elif typ == "agent-name":
                self.nickname = rec.get("agentName") or self.nickname
            elif typ == "last-prompt":
                lp = rec.get("lastPrompt")
                if isinstance(lp, str) and lp:
                    self.last_prompt, self.last_prompt_ts = lp, ts
            elif typ == "permission-mode":
                self.approval = rec.get("permissionMode") or self.approval
            return

        if typ == "assistant":
            msg = rec.get("message") or {}
            usage = msg.get("usage") or {}
            blocks = [c for c in (msg.get("content") or []) if isinstance(c, dict)]
            if not self._owns_request(rec, msg):
                return
            model = msg.get("model")
            if model and model != "<synthetic>":
                self.model = model
            mid = msg.get("id") or rec.get("uuid") or rec.get("requestId")
            if usage:
                self._accumulate(mid, usage, self.model or "", ts)
            fresh = not mid or mid not in self.msg_done
            if fresh:
                if mid:
                    self.msg_done.add(mid)
                self.steps += 1
                self.records += 1
            # A single message can contain text and many tool blocks on
            # different JSONL lines. Message deduplication must not hide tools.
            names = []
            for index, block in enumerate(blocks):
                if block.get("type") != "tool_use":
                    continue
                identifier = block.get("id") or (rec.get("uuid") or mid, index)
                if identifier in self._tool_ids:
                    continue
                self._tool_ids.add(identifier)
                name = str(block.get("name") or "tool")[:24]
                names.append(name)
                self.tool_counts[name] += 1
                self.tools += 1
            if names:
                self.awaiting_tool = True
                self.tool_state_ts = ts
                self.tool_label = ",".join(n for n in names if n)[:20]
                self.last_kind = "tool_use"
                self.last_kind_ts = ts
                self.timeline.append((self._seg_start(ts), ts or 0, "tool"))
                self.push(ts, ICONS["tool"], "tool " + self.tool_label)
            elif fresh:
                self.awaiting_tool = False
                kinds = {b.get("type") for b in blocks}
                self.last_kind = "text" if "text" in kinds else "thinking" if "thinking" in kinds else "assistant"
                self.last_kind_ts = ts
                text = " ".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
                if text:
                    self.replies.append((ts or 0, text))
                    self.push(ts, ICONS["msg"], "reply: " + clip(text, 80))
                self.timeline.append((self._seg_start(ts), ts or 0, "msg" if text else "think"))
            return

        if typ == "user":
            content = (rec.get("message") or {}).get("content")
            blocks = [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []
            if any(b.get("type") == "tool_result" for b in blocks):
                self.last_kind = "tool_result"
                self.last_kind_ts = ts
                self.awaiting_tool = False
                self.timeline.append((self._seg_start(ts), ts or 0, "tool"))
                return
            text = content if isinstance(content, str) else " ".join(
                b.get("text") or "" for b in blocks if b.get("type") == "text"
            )
            if text:
                self.last_prompt, self.last_prompt_ts = text, ts
                self.turns += 1
                self.samples.clear()
                self.prev_sample = (ts, self.out_cum) if ts else None
                if self.prev_sample:
                    self.samples.append(self.prev_sample)
                self.step_tps = self.last_tps = None
                self.last_tps_ts = 0.0
                self.push(ts, ICONS["run"], "prompt: " + clip(text, 70))
            return

    def _accumulate(self, mid: str | None, usage: dict, model: str, stamp: float | None) -> None:
        """Count growth per message, using the same deltas everywhere."""
        raw, cached, write, out = (max(0, int(usage.get(k) or 0)) for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"
        ))
        creation = usage.get("cache_creation") or {}
        hour = min(write, max(0, int(creation.get("ephemeral_1h_input_tokens") or 0)))
        values = (raw, cached, write, out, hour)
        previous, started, previous_key = self.msg_seen.get(mid, ((0, 0, 0, 0, 0), stamp, None))
        delta = tuple(max(0, value - old) for value, old in zip(values, previous))
        if not any(delta):
            return
        updated = tuple(old + extra for old, extra in zip(previous, delta))
        # The whole request, including cache reads and writes, determines the tier.
        key = (model, price_key(model) == "claude-haiku-5-5" and sum(updated[:3]) > 100_000)
        if mid:
            self.msg_seen[mid] = (updated, started, key)
        self.ctx_tokens = raw + cached + write
        self.peak_ctx = max(self.peak_ctx, self.ctx_tokens)
        if self.ctx_tokens:
            self.last_cache_pct = 100.0 * cached / self.ctx_tokens

        raw, cached, write, out, hour = delta
        prompt = raw + cached + write
        self.prompt_tokens += prompt
        self.cached_tokens += cached
        self.cache_write_tokens += write
        self.cache_write_1h_tokens += hour
        self.out_cum += out
        self.totals = {
            "input_tokens": self.prompt_tokens,
            "cached_input_tokens": self.cached_tokens,
            "cache_write_input_tokens": self.cache_write_tokens,
            "output_tokens": self.out_cum,
            "total_tokens": self.prompt_tokens + self.out_cum,
        }
        # A late stream fragment can move the entire request up a tier.
        if previous_key is not None and previous_key != key:
            self._price_usage(started, previous_key, tuple(-v for v in previous), -1)
            self._price_usage(started, key, updated, 1)
        else:
            self._price_usage(started, key, delta, int(previous_key is None))
        if stamp is None:
            return
        bucket_add(self.buckets, int(stamp // 300 * 300), out, cached, raw, write)
        if self.prev_sample:
            gap = stamp - self.prev_sample[0]
            if gap >= 1.5:
                self.step_tps = (self.out_cum - self.prev_sample[1]) / gap
        self.prev_sample = (stamp, self.out_cum)
        record_output(self.samples, stamp, self.out_cum)

    def _price_usage(self, started, key, counts, requests):
        raw, cached, write, out, hour = counts
        prompt = raw + cached + write
        group = self.usage_by_model.setdefault(key, [0, 0, 0, 0])
        for i, count in enumerate((prompt, cached, write, out)):
            group[i] += count
        self.hour_writes[key] += hour
        if not any(group):
            del self.usage_by_model[key], self.hour_writes[key]
        # Incremental fragments belong to one request, even across midnight.
        _add_daily_usage(self, started, *key, prompt, cached, write, out, hour, requests)

    def _seg_start(self, ts: float | None) -> float:
        t = ts or time.time()
        start = getattr(self, "_last_ts", None) or t - 3.0
        self._last_ts = t
        return min(start, t)

    def push(self, ts: float | None, glyph: str, text: str) -> None:
        self.events.append((ts or time.time(), glyph, text))

    # -- derived -----------------------------------------------------------
    def window_tps(self, window: float = 60.0, *, now=None) -> float | None:
        return output_rate(self.samples, time.time() if now is None else now, window)

    def cache_pct(self) -> float | None:
        if self.prompt_tokens:
            return 100.0 * self.cached_tokens / self.prompt_tokens
        return None

    def ctx_pct(self) -> float | None:
        if self.ctx_window and self.ctx_tokens:
            return 100.0 * self.ctx_tokens / self.ctx_window
        return None

    def status(self, now: float) -> tuple[str, str, str]:
        idle = now - (self.last_event or self.mtime or now)
        if self.finished and not self.running:
            return "dim", ICONS["done"], f"done {short_age(idle)} ago"
        if self.running:
            if idle > 120:
                return "warn", ICONS["wait"], f"quiet {short_age(idle)}"
            if self.last_kind == "tool_result":
                return "ok", ICONS["think"], f"thinking {short_age(now - (self.last_kind_ts or now))}"
            if self.last_kind == "tool_use":
                return "ok", ICONS["tool"], f"{clip(self.tool_label, 16)} {short_age(now - (self.tool_state_ts or now))}"
            return "ok", ICONS["run"], f"working {short_age(idle)}"
        return "dim", ICONS["done"], f"idle {short_age(idle)}"

    def name(self) -> str:
        desc = (self.meta.get("description") or "").strip()
        if desc:
            return clip(desc, 24)
        for candidate in (self.title, self.nickname):
            text = (candidate or "").strip()
            if len(text) >= 4 and text.lower() not in ("ok", "new", "untitled"):
                return clip(text, 24)
        base = os.path.basename((self.cwd or "").rstrip("/"))
        return base or self.id[:8]


# --------------------------------------------------------------------------- discovery


# A rollout can move into compressed storage after it leaves the live window.
# A resumed thread may have several segments in different dated directories.
_ROLLOUT_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_ARCHIVED_PARTS: dict[str, tuple[str, ...]] = {}


def archived_rollouts() -> list[tuple[float, str, str]]:
    """One work item per compressed thread, newest first. No decompression here."""
    global _ARCHIVED_PARTS
    groups = {}
    for folder in ("sessions", "archived_sessions"):
        pattern = os.path.join(CODEX_HOME, folder, "**", "rollout-*.jsonl.zst")
        for path in glob.iglob(pattern, recursive=True):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            name = os.path.basename(path)
            # A second UUID after "_" identifies the part, not the thread.
            match = _ROLLOUT_ID.search(name)
            sid = match.group().lower() if match else name[8:-10]
            groups.setdefault(sid, []).append((mtime, path))
    parts = {}
    items = []
    for sid, sources in groups.items():
        mtime, path = max(sources)
        if len(sources) > 1:
            parts[path] = tuple(p for _, p in sorted(sources, key=lambda x: (os.path.basename(x[1]), x[0])))
        items.append((mtime, path, sid))
    _ARCHIVED_PARTS = parts
    return sorted(items, reverse=True)


_ARCHIVE_EVENTS = re.compile(
    rb'"type"\s*:\s*"(?:session_meta|turn_context|token_usage_record|token_count|'
    rb'thread_settings_applied|turn_aborted|function_call|custom_tool_call|local_shell_call)"'
)


def _read_archived_events(stream, session):
    # Discard lengthy tool results, prompts and images in bounded chunks. Only
    # decode accounting events, model/fork boundaries and tool-call counters.
    while raw := stream.readline(65536):
        keep = _ARCHIVE_EVENTS.search(raw, 0, 1024)
        if not raw.endswith(b"\n"):
            parts = [raw] if keep else []
            while rest := stream.readline(65536):
                if keep:
                    parts.append(rest)
                if rest.endswith(b"\n"):
                    break
            if keep:
                raw = b"".join(parts)
        if keep:
            session._read_record(raw)


def load_archived_rollout(path: str) -> Session:
    """Stream compressed parts through the normal deduplication and price logic."""
    path = os.fspath(path)
    decoder = shutil.which("zstd")
    if not decoder:
        raise RuntimeError("Cannot load .jsonl.zst history: zstd executable not found")
    session = Session(path, seed=0, read_initial=False)
    for part in _ARCHIVED_PARTS.get(path, (path,)):
        stat = os.stat(part)
        # A new part starts with the thread header, even after a fork boundary.
        session._copied_history = False
        with subprocess.Popen([decoder, "-dqc", "--", part], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            _read_archived_events(proc.stdout, session)
            if proc.wait():
                raise OSError("Cannot decompress .jsonl.zst rollout (corrupt or incomplete)")
        if not session.id:
            raise ValueError("Cannot find session metadata in .jsonl.zst rollout")
        session.tail.offset += stat.st_size
        session.mtime = max(session.mtime, stat.st_mtime)
    session.history_complete = True
    return session


def _jsonl_files(root, prefix=""):
    # A recursive **/*.jsonl glob enumerates each directory twice. Walk once
    # and keep the same hidden-file exclusions on network-mounted homes.
    for directory, subdirs, files in os.walk(root, followlinks=True):
        subdirs[:] = [name for name in subdirs if not name.startswith(".")]
        for name in files:
            if name.startswith(prefix) and name.endswith(".jsonl") and not name.startswith("."):
                yield os.path.join(directory, name)


def rollout_files() -> list[str]:
    return [path for root in ("sessions", "archived_sessions")
            for path in _jsonl_files(os.path.join(CODEX_HOME, root), "rollout-")]


_LIST_CACHE: dict = {"at": 0.0, "codex": [], "claude": []}
_CTX_CACHE: dict[str, tuple[float, int | None]] = {}


def claude_ctx_window(root: str) -> int | None:
    """Claude Code config may declare the auto-compaction window; that is the practical ceiling."""
    path = os.path.join(root, "settings.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _CTX_CACHE.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    value: int | None = None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for key in ("autoCompactWindow", "maxContextTokens", "autoCompactTokenLimit"):
            raw = data.get(key)
            if isinstance(raw, (int, float)) and raw > 1000:
                value = int(raw)
                break
        if value is None:
            env = data.get("env") or {}
            for key in ("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "MAX_THINKING_TOKENS"):
                raw = env.get(key)
                try:
                    if raw and int(raw) > 1000:
                        value = int(raw)
                        break
                except (TypeError, ValueError):
                    continue
    except (OSError, ValueError):
        value = None
    _CTX_CACHE[path] = (mtime, value)
    return value


def family_ids(entries):
    """Keep entire connected trees when any member is in the activity window."""
    edges = {}
    keep = set()
    for sid, parent, active in entries:
        if active:
            keep.add(sid)
        if parent and sid != parent:
            edges.setdefault(sid, []).append(parent)
            edges.setdefault(parent, []).append(sid)
    queue = list(keep)
    while queue:
        for other in edges.get(queue.pop(), ()):
            if other not in keep:
                keep.add(other)
                queue.append(other)
    return keep


def rollout_identity(path: str):
    # Only read the first metadata record. A fork can contain more headers.
    try:
        with open(path, "rb") as fh:
            rec = json.loads(fh.readline(2_000_000))
        if rec["type"] == "session_meta":
            p = rec["payload"]
            src = p.get("source")
            sub = src.get("subagent") if isinstance(src, dict) else None
            spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
            parent = p.get("parent_thread_id") or (spawn or {}).get("parent_thread_id")
            return p.get("id") or p.get("session_id") or path, parent
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        pass
    return path, None


def _scan_catalog(previous):
    """Build an isolated directory snapshot. The main loop owns the cache."""
    identities = {path: previous.get(path) or rollout_identity(path) for path in rollout_files()}
    return identities, claude_files()


def cached_lists(now: float, monitor=None):
    """Refresh live paths while a single background catalog walk handles older sessions."""
    worker = getattr(monitor, "catalog_loader", None)
    job = getattr(monitor, "catalog_job", None)
    previous = _LIST_CACHE.get("identity", {})
    forced = not _LIST_CACHE["at"]
    due = forced or now - _LIST_CACHE["at"] >= 15
    full = None
    if job is not None:
        if job.done():
            monitor.catalog_job = None
            try:
                full = job.result()
                monitor.catalog_ready = True
            except Exception as exc:
                monitor.scan_error = f"{type(exc).__name__}: {exc}"[:80]
            # Start the interval at completion, even after a slow or failed walk.
            _LIST_CACHE["at"] = now
    elif due:
        if worker is None:
            full = _scan_catalog(previous)
        else:
            monitor.catalog_job = worker.submit(_scan_catalog, previous)
        _LIST_CACHE["at"] = now
    if full is None and not forced and now - _LIST_CACHE.get("checked", 0) < 1:
        return _LIST_CACHE["codex"], _LIST_CACHE["claude"]

    paths = {row[1] for row in _LIST_CACHE.get("codex", ())}
    claude_paths = [(p, path, parent) for _, path, _, parent, p in _LIST_CACHE.get("claude", ())]
    if full is not None:
        scanned, claude_paths = full
        # Never replace a newer child or a completed header with a stale
        # directory snapshot. Re-stat the union to remove any deleted files.
        if worker is None:
            paths.clear()
        paths.update(scanned)
        previous = {**scanned, **previous}
    if worker is not None or full is None:
        today = datetime.fromtimestamp(now).date()
        for day in (today, today - timedelta(days=1)):
            paths.update(glob.glob(os.path.join(CODEX_HOME, "sessions", day.strftime("%Y/%m/%d"),
                                                "rollout-*.jsonl")))
    codex, claude, identity = [], [], {}
    for path in paths:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        info = previous.get(path)
        if info is None and worker is not None and not monitor.catalog_ready and now - mtime > 180:
            # Hundreds of yesterday's files may still be present. Their headers
            # are already being read by the catalog worker, so use a provisional
            # identity until it publishes the parent relationships.
            match = _ROLLOUT_ID.search(os.path.basename(path))
            if match:
                codex.append((mtime, path, match.group().lower(), None))
                continue
        sid, parent = info or rollout_identity(path)
        if sid != path:
            identity[path] = sid, parent
        codex.append((mtime, path, sid, parent))
    for provider, path, parent in claude_paths:
        try:
            claude.append((os.path.getmtime(path), path, os.path.basename(path)[:-6], parent, provider))
        except OSError:
            continue
    _LIST_CACHE.update(checked=now, codex=sorted(codex, reverse=True),
                       claude=sorted(claude, reverse=True), identity=identity)
    return _LIST_CACHE["codex"], _LIST_CACHE["claude"]


CLAUDE_ROOTS: list[tuple[str, str]] = []  # only reclaude is monitored
OPCLAUDE_PROJECTS = os.path.expanduser("~/.opusclaude/claude-env/projects")


def opclaude_archives(history):
    """Rebuild historical OpClaude roots and their children, without tracking unrelated accounts."""
    tracked = {key.partition(":")[2] for key in history.sessions if key.startswith("opclaude:")}
    if not tracked:
        return []
    from pathlib import Path
    files = []
    for path in Path(OPCLAUDE_PROJECTS).glob("**/*.jsonl"):
        parent = path.parents[1].name if path.parent.name == "subagents" else None
        if path.stem in tracked or parent in tracked:
            try:
                files.append((path.stat().st_mtime, str(path), path.stem, parent))
            except OSError:
                continue
    return sorted(files, reverse=True)


def claude_roots() -> list[tuple[str, str]]:
    roots = list(CLAUDE_ROOTS)
    for d in glob.glob(os.path.expanduser("~/.rec/claude/accounts/*/config")):
        roots.append(("reclaude", d))
    for d in glob.glob(os.path.expanduser("~/.rec/*/config")):
        if ("reclaude", d) not in roots:
            roots.append(("reclaude", d))
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for provider, root in roots:
        if root in seen or not os.path.isdir(root):
            continue
        seen.add(root)
        out.append((provider, root))
    return out


def claude_files() -> list[tuple[str, str, str | None]]:
    """(provider, path, parent session id or None) for every Claude transcript."""
    out: list[tuple[str, str, str | None]] = []
    for provider, root in claude_roots():
        for path in _jsonl_files(os.path.join(root, "projects")):
            parent = None
            if "/subagents/" in path.replace(os.sep, "/"):
                parent = os.path.basename(os.path.dirname(os.path.dirname(path)))
                try:
                    with open(path[:-6] + ".meta.json", encoding="utf-8") as fh:
                        parent_agent = json.load(fh).get("parentAgentId")
                    if parent_agent:
                        nested = "agent-" + parent_agent.removeprefix("agent-")
                        if os.path.isfile(os.path.join(os.path.dirname(path), nested + ".jsonl")):
                            parent = nested
                except (OSError, ValueError, AttributeError):
                    pass
            out.append((provider, path, parent))
    return out


def agent_procs() -> list[dict]:
    """Every agent process owned by this user: pid, tty, cwd, pane, age, cpu."""
    try:
        ps = subprocess.run(
            ["ps", "-u", str(os.getuid()), "-o", "pid=,tty=,etimes=,pcpu=,args="],
            capture_output=True,
            text=True,
            timeout=6,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    procs: list[dict] = []
    own_pid = str(os.getpid())
    for line in ps.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, tty, etimes, pcpu, args = parts
        if pid_s == own_pid or "codex-agents" in args:
            continue
        is_codex = "codex" in args
        is_claude = "claude" in args
        is_agy = bool(re.search(r"(^|/)agy(\s|$)", args))
        if not (is_codex or is_claude or is_agy):
            continue
        skip = (
            "app-server",
            "code-mode-host",
            "bg-pty-host",
            "bg-spare",
            "_daemon",
            "daemon run",
            "claude daemon",
        )
        if any(flag in args for flag in skip):
            continue
        if "/bin/sh" in args and "claude" in args:
            continue
        if not pid_s.isdigit():
            continue
        pid = int(pid_s)
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = ""
        try:
            age = float(etimes)
        except ValueError:
            age = 0.0
        procs.append(
            {
                "family": "agy" if is_agy else ("claude" if is_claude and not is_codex else "codex"),
                "pid": pid,
                "tty": tty,
                "cwd": cwd,
                "cpu": pcpu,
                "agemin": age / 60.0 if age < 900 else age / 3600.0,
                "started": time.time() - age,
                "interactive": tty not in ("?", "", "-"),
            }
        )
    return procs


def tmux_panes() -> dict[str, str]:
    """tty -> session:window.pane."""
    try:
        out = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", "#{pane_tty} #{session_name}:#{window_index}.#{pane_index}"],
            capture_output=True,
            text=True,
            timeout=6,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    panes: dict[str, str] = {}
    for line in out.splitlines():
        if " " in line:
            tty, pane = line.split(None, 1)
            panes[tty] = pane
    return panes


class ProcessMap:
    """Maps agent threads to the tmux pane whose codex process owns them.

    Codex TUIs do not keep the rollout file open (a shared app-server daemon does),
    so ownership is inferred from the process working directory: panes running
    codex in the same cwd as the thread are candidates, paired oldest-first.
    """

    def __init__(self) -> None:
        self.by_session: dict[str, dict] = {}
        self.tuis: list[dict] = []
        self.at = 0.0
        self.count = 0

    def refresh(self) -> None:
        panes = tmux_panes()
        procs = agent_procs()
        self.count = len(procs)
        tuis: list[dict] = []
        for info in procs:
            if not info["interactive"]:
                continue
            tty = info["tty"]
            pane = panes.get(tty if tty.startswith("/") else "/dev/" + tty)
            tuis.append({**info, "pane": pane, "tty_path": "/dev/" + tty if not tty.startswith("/") else tty})
        tuis.sort(key=lambda t: t["started"])
        self.tuis = tuis
        self.at = time.time()

    def assign(self, sessions) -> None:
        """Pair sessions with panes by cwd and provider family; ambiguous cwds pair oldest-first."""
        by_cwd_tui: dict[tuple[str, str], list[dict]] = {}
        for tui in self.tuis:
            by_cwd_tui.setdefault((tui["cwd"], tui.get("family", "codex")), []).append(tui)
        roots = [s for s in sessions if s.id and not s.parent]
        by_cwd_sess: dict[tuple[str, str], list] = {}
        for s in roots:
            provider = getattr(s, "provider", "codex")
            family = "codex" if provider == "codex" else ("agy" if provider == "agy" else "claude")
            by_cwd_sess.setdefault((s.cwd or "", family), []).append(s)

        mapping: dict[str, dict] = {}
        for (cwd, family), sess_list in by_cwd_sess.items():
            candidates = by_cwd_tui.get((cwd, family)) or []
            if not candidates:
                continue
            sess_sorted = sorted(sess_list, key=lambda s: s.mtime)
            if len(candidates) == 1:
                for s in sess_sorted:
                    mapping[s.id] = {**candidates[0], "guess": False}
            else:
                for i, s in enumerate(sess_sorted):
                    if i < len(candidates):
                        mapping[s.id] = {**candidates[i], "guess": len(candidates) > 1}
        self.by_session = mapping

    def get(self, sid: str | None) -> dict:
        if not sid:
            return {}
        return self.by_session.get(sid, {})


HISTORY_PATH = os.path.expanduser("~/.local/state/agent-monitor/history.json")
UI_STATE_PATH = os.path.expanduser("~/.local/state/agent-monitor/ui.json")


def load_ui_state() -> dict:
    try:
        with open(UI_STATE_PATH, "r", encoding="utf-8") as fh:
            state = json.load(fh)
            return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_ui_state(**values) -> None:
    state = load_ui_state()
    state.update(values)
    try:
        os.makedirs(os.path.dirname(UI_STATE_PATH), exist_ok=True)
        tmp = UI_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, UI_STATE_PATH)
    except OSError:
        pass


class HistoryStore:
    """Per-session hourly tokens, tools and daily priceable usage."""

    def __init__(self, path: str = HISTORY_PATH):
        self.path = path
        self.sessions: dict[str, dict] = {}
        self.at = 0.0
        self.dirty = False
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.sessions = data.get("sessions", {})
        except (OSError, ValueError):
            self.sessions = {}

    def record_session(self, sess) -> None:
        if not sess.id or not sess.history_complete:
            return
        key = f"{sess.provider}:{sess.id}"
        scanned = sess.tail.offset if hasattr(sess, "tail") else sess.steps
        extra = {"daily_usage": _daily_snapshot(sess)}
        if getattr(sess, "parent_estimate", None):
            extra["parent_estimate"] = {**sess.parent_estimate, "parent": sess.parent}
        self.record(key, sess.buckets, sess.tool_counts, scanned,
                    (sess.totals or {}).get("output_tokens", 0), extra, complete=True)

    def record(self, key: str, buckets: dict, tools: Counter, scanned: int, out_total: int,
               extra: dict | None = None, *, complete: bool = False) -> None:
        hourly: dict[str, list[int]] = {}
        for slot, cell in buckets.items():
            if isinstance(cell, (int, float)):
                cell = [int(cell), 0, 0, 0]
            hour = str(int(slot // 3600 * 3600))
            agg = hourly.get(hour)
            if agg is None:
                agg = [0, 0, 0, 0]
                hourly[hour] = agg
            for i in range(4):
                agg[i] += int(cell[i])
        entry = self.sessions.get(key, {})
        # Partial scans cannot replace older hours. A complete replay, however,
        # must be able to lower erroneous counts persisted by earlier versions.
        previous = {} if complete else entry
        merged_hourly: dict[str, list[int]] = {}
        for hour, cell in (previous.get("hourly") or {}).items():
            if isinstance(cell, (int, float)):
                cell = [int(cell), 0, 0, 0]
            merged_hourly[hour] = [int(v) for v in cell][:4]
        for hour, cell in hourly.items():
            old = merged_hourly.get(hour)
            if old is None:
                merged_hourly[hour] = cell
            else:
                merged_hourly[hour] = [max(a, b) for a, b in zip(old, cell)]
        merged_tools = {k: int(v) for k, v in (previous.get("tools") or {}).items()}
        for name, count in tools.items():
            merged_tools[name] = max(merged_tools.get(name, 0), int(count))
        record = {
            "hourly": merged_hourly,
            "tools": merged_tools,
            "scanned": scanned,
            "out": out_total,
        }
        if "daily_usage" in previous:
            record["daily_usage"] = previous["daily_usage"]
        if extra:
            record.update(extra)
        if record != entry:
            self.dirty = True
        self.sessions[key] = record

    def save(self, force: bool = False) -> None:
        now = time.time()
        if not self.dirty or (not force and now - self.at < 20):
            return
        self.at = now
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"version": 1, "sessions": self.sessions}, separators=(",", ":")))
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError:
            pass

    def hourly_series(self, now: float, hours: int) -> list[list[int]]:
        end = int(now // 3600 * 3600)
        slots = [end - (hours - 1 - i) * 3600 for i in range(hours)]
        index = {slot: i for i, slot in enumerate(slots)}
        out = [[0, 0, 0, 0] for _ in slots]
        for entry in self.sessions.values():
            for key, cell in (entry.get("hourly") or {}).items():
                try:
                    slot = int(key)
                except ValueError:
                    continue
                pos = index.get(slot)
                if pos is None:
                    continue
                if isinstance(cell, (int, float)):
                    cell = [int(cell), 0, 0, 0]
                for i in range(4):
                    out[pos][i] += int(cell[i])
        return out

    def tool_totals(self) -> Counter:
        out: Counter = Counter()
        for entry in self.sessions.values():
            out.update(entry.get("tools") or {})
        return out


class ArchiveIndex:
    """Replay inactive logs in small batches without putting them in the live tree."""

    def __init__(self):
        self.queue = deque()
        self.job = None
        self.lookup = None
        self.total = self.remaining = 0
        self.errors = []
        self.refresh_at = 0

    def prepare(self, now, sources, wanted, history):
        # Filter on modification time only to avoid opening years of cold data.
        # A session started long ago can still have usage inside the last 90 days.
        cutoff = (datetime.fromtimestamp(now) - timedelta(days=89)).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        seen = set()
        todo = []
        self.errors.clear()
        zone = os.environ.get("TZ") or str(time.tzname)
        for provider, files in sources:
            for mtime, path, sid, parent, *rest in files:
                key = f"{provider}:{sid}"
                if key in seen:
                    continue
                seen.add(key)
                if mtime < cutoff or path in wanted:
                    continue
                revision = [mtime, zone]
                if history.sessions.get(key, {}).get("archive_revision") == revision:
                    continue
                todo.append((mtime, key, path, parent, revision))
        self.queue = deque(sorted(todo, key=lambda item: -item[0]))
        self.total = self.remaining = len(todo)
        self.refresh_at = now + 600

    @staticmethod
    def replay(batch, load):
        # Do not retain the transcript or share a mutable history with the UI.
        staged = HistoryStore(os.devnull)
        errors = []
        for _, key, path, parent, revision in batch:
            provider, _, sid = key.partition(":")
            try:
                if path.endswith(".zst"):
                    sess = load_archived_rollout(path)
                elif provider == "agy" and path.endswith("transcript_full.jsonl"):
                    sess = load_agy_transcript(path)
                else:
                    sess = load(provider, path, parent, 0, {})
                if provider == "agy" and not sess.history_complete:
                    # An unused conversation can have an empty database. Do
                    # not replace any earlier history or call that a bad scan.
                    db = _agy_connect(path)
                    try:
                        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
                            continue
                    finally:
                        db.close()
                if not sess.history_complete or sess.id != sid:
                    raise ValueError("incomplete transcript or mismatched session")
                staged.record_session(sess)
                staged.sessions[key]["archive_revision"] = revision
            except Exception as exc:
                errors.append((key, type(exc).__name__, str(exc)[:80]))
        return staged.sessions, errors

    @staticmethod
    def _scan(history):
        archives = [(mt, path, sid, None) for mt, path, sid in archived_rollouts()]
        return discover_agy_transcripts(), archives, opclaude_archives(history)

    def tick(self, monitor, now, sources, wanted):
        if self.job is not None:
            if not self.job.done():
                return
            records, errors = self.job.result()
            self.job = None
            self.errors.extend(errors)
            self.remaining = len(self.queue)
            if records:
                monitor.history.sessions.update(records)
                monitor.history.dirty = True
        if self.lookup is not None:
            if not self.lookup.done():
                return
            lookup, self.lookup = self.lookup, None
            try:
                agy, archives, opclaude = lookup.result()
            except Exception as exc:
                self.errors.append(("archives", type(exc).__name__, str(exc)[:80]))
                self.refresh_at = now + 60
                return
            # A transcript fallback is offered only if SQLite is missing or
            # uninitialised. Give it priority over the corresponding empty DB.
            self.prepare(now, [("agy", agy), *sources, ("codex", archives), ("opclaude", opclaude)],
                         wanted, monitor.history)
        elif not self.queue and now >= self.refresh_at and monitor.catalog_ready:
            # Recursive archive walks can take seconds on a network mount.
            # Use the current live catalog when the result arrives.
            history = copy(monitor.history)
            history.sessions = monitor.history.sessions.copy()
            self.lookup = monitor.loader.submit(self._scan, history)
            return
        if self.queue and not monitor.loading:
            batch = [self.queue.popleft() for _ in range(min(64, len(self.queue)))]
            self.job = monitor.loader.submit(self.replay, batch, monitor._load_session)


class Monitor:
    def __init__(self, window_min: float, *, interactive: bool = False):
        self.window = window_min * 60
        # Replay a file completely before publishing it. Loading in a worker
        # keeps navigation responsive on large transcripts and network drives.
        self.loader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-reader") if interactive else None
        # New agent files should not queue behind an archive replay. Keep
        # Claude files on one worker because their deduplication state is shared.
        self.live_loader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="live-reader") if interactive else None
        self.catalog_loader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="catalog") if interactive else None
        self.catalog_job = None
        self.catalog_ready = not interactive
        self.loading = {}
        self.claude_owners = {}
        self.sessions: dict[str, Session] = {}
        self.by_id: dict[str, Session] = {}
        self.quota: dict[float, float] = {}
        self.usage_ts = 0.0
        self.quota_scan_at = 0.0
        self.seed_rl: dict | None = None
        self.seed_rl_ts = 0.0
        self.processes = ProcessMap()
        self.pending = 0
        self.history = HistoryStore()
        if interactive:
            self.quota_history = QuotaHistory(os.path.join(os.path.dirname(self.history.path), "quotas.json"))
        estimate_agy_branches(self.history)
        self.archives = ArchiveIndex()
        self.history_at = 0.0
        self.scan_error = ""
        self.probe = Probe(
            [resolve_bin("agy"), "usage", "--output-format", "json"], parse_agy_usage, 180.0
        )
        self.probe.timeout = 60.0
        self.rec_probe = Probe([os.path.expanduser("~/.local/bin/reclaude"), "org"], parse_reclaude, 60.0)
        if not interactive:
            self.processes.refresh()

    def _load_session(self, provider, path, parent, seed, summary):
        if provider == "codex":
            session = Session(path, seed)
        elif provider == "agy":
            session = AgySession(path, summary)
        else:
            root = path.split(os.sep + "projects" + os.sep)[0]
            session = ClaudeSession(path, provider, parent, seed, claude_ctx_window(root),
                                    owners=self.claude_owners)
        session.poll()
        return session

    def discover(self, now: float) -> None:
        # Only the poller publishes sessions and records history. An unfinished
        # initial replay cannot leak into a display snapshot.
        for path, job in list(self.loading.items()):
            if job.done():
                del self.loading[path]
                try:
                    self.sessions[path] = job.result()
                except Exception as exc:
                    self.scan_error = f"{type(exc).__name__}: {exc}"[:80]
        candidates = []
        load_window = max(self.window, 6 * 3600)
        codex_list, claude_list = cached_lists(now, self)
        agy_sum = agy_summaries()
        agy_list = []
        for path in glob.glob(os.path.join(AGY_CONVERSATIONS, "*.db")):
            try:
                mtime = agy_db_stamp(path)
            except OSError:
                continue
            sid = os.path.basename(path)[:-3]
            agy_list.append((mtime, path, sid, agy_sum.get(sid, {}).get("parent")))
        agy_list.sort(reverse=True)
        wanted = set()
        sources = (("codex", codex_list), ("reclaude", claude_list), ("agy", agy_list))
        for provider, files in sources:
            ids = family_ids((sid, parent, now - mtime <= load_window or
                              (provider == "agy" and now - agy_sum.get(sid, {}).get("mtime", 0) <= load_window))
                             for mtime, _, sid, parent, *_ in files)
            loaded = set()
            for mtime, path, sid, parent, *extra in files:
                if sid not in ids or sid in loaded:
                    continue
                loaded.add(sid)
                wanted.add(path)
                if path not in self.sessions and path not in self.loading:
                    seed = SEED_BYTES if now - mtime < OLD_AFTER else SEED_OLD_BYTES
                    params = (extra[0] if extra else provider, path, parent, seed, agy_sum.get(sid, {}))
                    candidates.append((mtime, params))
                if path in self.sessions:
                    session = self.sessions[path]
                    if provider == "agy":
                        session.refresh_activity(now, agy_sum.get(sid))
                    if mtime != session.mtime:
                        session.next_poll = 0
        for mtime, params in sorted(candidates, key=lambda x: -x[0]):
            provider, path, _, _, _ = params
            if self.loader:
                worker = self.live_loader if provider in ("agy", "codex") and now - mtime < 180 else self.loader
                self.loading[path] = worker.submit(self._load_session, *params)
            else:
                self.sessions[path] = self._load_session(*params)
                if provider == "agy":
                    self.sessions[path].refresh_activity(now)
        self.pending = len(self.loading)
        if self.loader:
            self.archives.tick(self, now, sources, wanted)
        # Do not evict part of a visible tree or reload the same 601st file on every tick.
        for path, session in list(self.sessions.items()):
            if path not in wanted and (session.provider == "agy" or not session.running or not os.path.exists(path)):
                del self.sessions[path]

    def set_window(self, minutes: float) -> None:
        self.window = max(60.0, minutes * 60.0)

    def step_window(self, direction: int) -> float:
        current = int(self.window // 60)
        steps = list(WINDOW_STEPS)
        if direction > 0:
            nxt = next((v for v in steps if v > current), steps[-1])
        else:
            nxt = next((v for v in reversed(steps) if v < current), steps[0])
        self.set_window(nxt)
        return nxt

    def poll(self, now: float) -> None:
        self.discover(now)
        for sess in self.sessions.values():
            if now >= getattr(sess, "next_poll", 0):
                try:
                    sess.poll()
                    if sess.provider == "agy":
                        sess.refresh_activity(now)
                except Exception as exc:  # A bad transcript must not kill the panel.
                    self.scan_error = f"{type(exc).__name__}: {exc}"[:80]
                    sess.next_poll = now + 30.0
                    continue
                active = sess.running or (sess.last_event and now - sess.last_event < 120)
                sess.next_poll = now + (1.5 if active else 15.0)
        self.by_id = {s.id: s for s in self.sessions.values() if s.id}
        for s in self.sessions.values():
            if getattr(s, "provider", "codex") != "codex":
                if s.parent and not s.cwd:
                    parent = self.by_id.get(s.parent)
                    if parent is not None:
                        s.cwd = parent.cwd
                if s.provider == "reclaude" and s.kind == "subagent" and not s.finished:
                    meta_path = s.path[: -len(".jsonl")] + ".meta.json"
                    try:
                        with open(meta_path, "r", encoding="utf-8") as fh:
                            s.finished = bool(json.load(fh).get("finished"))
                            if s.finished:
                                s.running = False
                    except (OSError, ValueError):
                        pass
        if self.seed_rl is None and now >= self.quota_scan_at:
            self._scan_quota()
            self.quota_scan_at = now + (60 if getattr(self, "catalog_ready", True) else 5)
        if self.loader:
            # Time spent waiting for remote files is not probe runtime.
            for provider, probe in (("agy", self.probe), ("reclaude", self.rec_probe)):
                if probe.tick(time.time()):
                    self.quota_history.observe(provider, probe.value, probe.checked)
            if now - self.history_at >= 5:
                self.history_at = now
                self._record_history()
        self._refresh_ctx_windows()
        self.processes.assign(self.sessions.values())
        for s in self.sessions.values():
            rate = getattr(s, "rate", None)
            if getattr(s, "rate_ts", None) and rate:
                pr = rate.get("primary") or {}
                if pr.get("used_percent") is not None:
                    self.quota[s.rate_ts] = float(pr["used_percent"])
        if len(self.quota) > 5000:
            cutoff = now - 6 * 3600
            self.quota = {t: v for t, v in self.quota.items() if t >= cutoff}

    def burn(self, now: float) -> tuple[float, float, float] | None:
        """(percent per hour, latest percent, latest ts) from the tightest usable window."""
        return _quota_burn(sorted((t, v) for t, v in self.quota.items()
                                  if now - t <= QUOTA_SPANS[-1]), now)

    def pane_for(self, s: Session | None) -> str | None:
        """tmux pane of this agent, walking up to the parent that owns the process."""
        seen: set[str] = set()
        while s is not None and (s.id or "?") not in seen:
            seen.add(s.id or "?")
            pane = self.processes.get(s.id).get("pane")
            if pane:
                return pane
            s = self.by_id.get(s.parent) if s.parent else None
        return None

    def roots_and_rows(self, now: float, *, live_order=None) -> list[tuple[int, Session, str]]:
        """Return tree rows, optionally retaining the order of ongoing live branches."""
        by_parent: dict[str | None, list[Session]] = {}
        def fresh(s: Session) -> bool:
            if s.running:
                return True
            activity = s.last_event or s.mtime
            return (now - activity) <= self.window

        # Reviewers are internal safety checks. Keep them in the ledger but
        # exclude them before computing tree membership, counts and throughput.
        agents = [s for s in self.sessions.values() if not is_auto_review(s)]
        live = [
            s
            for s in agents
            if fresh(s)
            and not (getattr(s, "provider", "codex") != "codex" and s.steps == 0 and now - s.mtime > 600)
        ]
        active = {s.path for s in live}
        keep = family_ids((s.id or s.path, s.parent, s.path in active) for s in agents)
        live = [s for s in agents if (s.id or s.path) in keep]
        ids = {s.id for s in live if s.id}
        for s in live:
            parent = s.parent if s.parent in ids and s.parent != s.id else None
            by_parent.setdefault(parent, []).append(s)

        # Order sibling branches by their most active member, even when a
        # grandchild is the only one still working. Seed the cache before the
        # descent so malformed parent cycles cannot recurse forever.
        priority = {}

        def key(s: Session):
            sid = row_id(s)
            if sid not in priority:
                priority[sid] = _activity_order(s)
                if s.id:
                    for child in by_parent.get(s.id, ()):
                        priority[sid] = min(priority[sid], key(child))
                # A new message changes the metrics, not the position of a
                # continuously running branch. New live branches still rank
                # by recent activity, including a newly active grandchild.
                if live_order is not None and not priority[sid][0] and sid in live_order:
                    priority[sid] = live_order[sid]
            return priority[sid]

        rows: list[tuple[int, Session, str]] = []
        seen: set[str] = set()

        def walk(s: Session, flags: list[bool]) -> None:
            if (s.id or s.path) in seen:
                return
            seen.add(s.id or s.path)
            depth = len(flags)
            if depth == 0:
                prefix = ""
            else:
                prefix = "".join("   " if f else G.ve for f in flags[:-1])
                prefix += G.le if flags[-1] else G.te
            rows.append((depth, s, prefix))
            kids = sorted(by_parent.get(s.id, []), key=key) if s.id else []
            for i, child in enumerate(kids):
                walk(child, flags + [i == len(kids) - 1])

        for root in sorted(by_parent.get(None, []), key=key):
            walk(root, [])
        # orphans (parent outside window)
        for s in sorted(live, key=key):
            if (s.id or s.path) not in seen:
                walk(s, [])
        if live_order is not None:
            live_order.clear()
            live_order.update((sid, rank) for sid, rank in priority.items() if not rank[0])
        return limit_roots(rows, None, live_order)

    def _record_history(self, force=False) -> None:
        for sess in self.sessions.values():
            self.history.record_session(sess)
        self.history.save(force=force)

    def _refresh_ctx_windows(self) -> None:
        """Claude Code only caches its compaction window per model; infer a stable one per provider."""
        tiers = (200_000, 400_000, 800_000, 1_000_000, 2_000_000)
        groups: dict[str, dict] = {}
        for s in self.sessions.values():
            if getattr(s, "provider", "codex") == "codex":
                continue
            group = groups.setdefault(s.provider, {"peak": 0, "base": 0, "sessions": []})
            group["peak"] = max(group["peak"], getattr(s, "peak_ctx", 0) or 0)
            group["base"] = max(group["base"], getattr(s, "cfg_window", None) or 0)
            group["sessions"].append(s)
        for group in groups.values():
            need = max(group["base"], group["peak"])
            window = next((t for t in tiers if t >= need), ((need + 99_999) // 100_000) * 100_000)
            for s in group["sessions"]:
                s.ctx_window = window
                if getattr(s, "provider", "") == "agy":
                    s.ctx_window_note = "assumed"
                else:
                    s.ctx_window_note = "auto-compact" if window <= group["base"] else "inferred"

    def _scan_quota(self) -> None:
        """Seed the last known codex rate-limit snapshot from the newest journals."""
        for _, path, *_ in _LIST_CACHE["codex"][:10]:
            try:
                size = os.path.getsize(path)
                with open(path, "rb") as fh:
                    fh.seek(max(0, size - 400_000))
                    chunk = fh.read()
            except OSError:
                continue
            for line in reversed(chunk.splitlines()):
                if b'"rate_limits"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = rec.get("payload") or {}
                if payload.get("type") != "token_count":
                    continue
                limits = payload.get("rate_limits") or {}
                if not limits:
                    continue
                self.seed_rl = limits
                self.seed_rl_ts = rec_ts(rec) or 0.0
                return

    def usage(self) -> dict:
        best = None
        best_ts = 0.0
        for s in self.sessions.values():
            ts = getattr(s, "rate_ts", None) or 0.0
            if s.rate and ts >= best_ts:
                best, best_ts = s.rate, ts
        if (not best or best_ts <= 0) and self.seed_rl:
            self.usage_ts = self.seed_rl_ts
            raw = self.seed_rl
        else:
            self.usage_ts = best_ts
            raw = best or {}
        # A snapshot can outlive its window: after resets_at the quota is fresh
        # again even if no new rollout has been written since.
        now = time.time()
        self.usage_reset_from = 0.0
        if raw:
            raw = dict(raw)
            for key in ("primary", "secondary"):
                part = raw.get(key)
                if not isinstance(part, dict):
                    continue
                resets = part.get("resets_at")
                window = part.get("window_minutes") or 0
                if not resets or not window or now < resets:
                    continue
                period = window * 60.0
                jumps = int((now - resets) // period) + 1
                part = dict(part)
                part["used_percent"] = 0
                part["resets_at"] = resets + jumps * period
                raw[key] = part
                self.usage_reset_from = max(self.usage_reset_from, float(resets))
        return raw


def _session_view(session):
    """Detach presentation data without copying the parser's transcript indexes."""
    view = copy(session)
    # The parser mutates cumulative counts, queues and individual token cells
    # in place. Event tuples and strings inside those queues are immutable.
    for key in ("samples", "events", "replies", "errors", "timeline", "tool_counts", "scan_tools",
                "totals", "turn_usage", "hour_writes", "_model_names", "_pending_steps"):
        value = getattr(session, key, None)
        if value is not None:
            setattr(view, key, value.copy())
    for key in ("buckets", "scan_buckets", "daily_usage", "usage_by_model"):
        values = getattr(session, key, None)
        if values is not None:
            setattr(view, key, {k: v.copy() if isinstance(v, list) else v for k, v in values.items()})
    return view


def display_snapshot(m):
    """Publish one coherent read-only generation for navigation and charts."""
    view = copy(m)
    view.sessions = {path: _session_view(s) for path, s in m.sessions.items()}
    view.by_id = {s.id: s for s in view.sessions.values() if s.id}
    view.quota = m.quota.copy()
    view.history = copy(m.history)
    # HistoryStore replaces entire records. A shallow map copy keeps the last
    # version accessible while the worker updates or saves the next one.
    view.history.sessions = m.history.sessions.copy()
    view.archives = copy(m.archives)
    view.archives.errors = m.archives.errors.copy()
    view.processes = copy(m.processes)
    view.probe, view.rec_probe = copy(m.probe), copy(m.rec_probe)
    view._frame_cache = {}
    return view


class MonitorFeed:
    """A single writer owns the files. Curses never waits for an unfinished poll."""

    def __init__(self, monitor, interval):
        self.monitor = monitor
        self.interval = max(0.2, interval)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="monitor-poll")
        self.current = display_snapshot(monitor)
        self.job = None
        self.due = 0.0
        self.force = self.refresh_processes = False

    def request(self, *, force=False, processes=False):
        self.force |= force
        self.refresh_processes |= processes
        self.due = 0.0

    def _collect(self, force, processes):
        m = self.monitor
        if force:
            _LIST_CACHE["at"] = 0
            for s in m.sessions.values():
                s.next_poll = 0
            m.quota_scan_at = 0.0
            m.probe.force()
            m.rec_probe.force()
        if processes or time.time() - m.processes.at >= 20:
            m.processes.refresh()
        m.poll(time.time())
        return display_snapshot(m)

    def tick(self):
        if self.job is not None:
            if not self.job.done():
                return self.current
            job, self.job = self.job, None
            try:
                self.current = job.result()
            except Exception as exc:
                # Retain the last complete frame on transient source failures.
                self.current.scan_error = f"{type(exc).__name__}: {exc}"[:80]
                self.due = time.monotonic() + self.interval
        now = time.monotonic()
        if now >= self.due:
            self.job = self.worker.submit(self._collect, self.force, self.refresh_processes)
            self.force = self.refresh_processes = False
            # Publish completed initial replays promptly, without busy-waiting.
            loading = self.current.pending or not self.current.catalog_ready
            delay = min(0.5, self.interval) if loading else self.interval
            self.due = now + delay
        return self.current

    def close(self):
        self.worker.shutdown(wait=True)
        m = self.monitor
        for pool in (m.live_loader, m.loader, m.catalog_loader):
            pool.shutdown(wait=False, cancel_futures=True)
        m._record_history(force=True)


# --------------------------------------------------------------------------- theme

UNICODE = True
STYLE_NAMES = (
    "",
    "title",
    "accent",
    "ok",
    "warn",
    "bad",
    "dim",
    "sub",
    "num",
    "sel",
    "bar_ok",
    "bar_warn",
    "bar_bad",
)


class Glyphs:
    """Box-drawing / status glyphs, with an ASCII fallback for dumb terminals."""

    def __init__(self, unicode_ok: bool):
        if unicode_ok:
            self.tl, self.tr, self.bl, self.br = "╭", "╮", "╰", "╯"
            self.h, self.v = "─", "│"
            self.lt, self.rt = "├", "┤"
            self.te, self.le, self.ve = "├─ ", "╰─ ", "│  "
            self.block, self.shade = "█", "░"
            self.gutter = "▌"
            self.spark = " ▁▂▃▄▅▆▇█"
            self.dot = "●"
            self.idle_mark = "·"
            self.t_think, self.t_exec, self.t_msg, self.t_agent = "░", "█", "▓", "▚"
            self.icons = {
                "run": "▶",
                "think": "◐",
                "tool": "⚙",
                "wait": "⏸",
                "done": "✓",
                "idle": "○",
                "dead": "✗",
                "msg": "✉",
                "agent": "◆",
            }
            self.rule = "─"
        else:
            self.tl = self.tr = self.bl = self.br = "+"
            self.h, self.v = "-", "|"
            self.lt, self.rt = "+", "+"
            self.te, self.le, self.ve = "|- ", "`- ", "|  "
            self.block, self.shade = "#", "-"
            self.gutter = "#"
            self.spark = " .:-=+*#%@"
            self.dot = "o"
            self.idle_mark = "."
            self.t_think, self.t_exec, self.t_msg, self.t_agent = ".", "#", "%", "@"
            self.icons = {
                "run": ">",
                "think": "*",
                "tool": "#",
                "wait": "!",
                "done": "+",
                "idle": ".",
                "dead": "x",
                "msg": "m",
                "agent": "@",
            }
            self.rule = "-"


G = Glyphs(True)
UI_LANG = "en"

ICON_NAME = {
    ">": "run",
    "*": "think",
    "#": "tool",
    "=": "wait",
    "+": "done",
    ".": "idle",
    "x": "dead",
    "/": "msg",
    "@": "agent",
}


def detect_unicode(stream) -> bool:
    enc = (getattr(stream, "encoding", "") or "").lower()
    if not enc:
        enc = "utf-8"
    return "utf" in enc


# --------------------------------------------------------------------------- palette


def init_attrs() -> dict[str, int]:
    """Colour pairs for both 256-colour and 8-colour terminals."""
    attrs: dict[str, int] = {}
    try:
        curses.start_color()
        curses.use_default_colors()
    except curses.error:
        pass

    def make(idx: int, fg, bg) -> int:
        curses.init_pair(idx, fg, bg)
        return curses.color_pair(idx)

    rich = curses.COLORS >= 256
    try:
        if rich:
            accent = make(1, 81, -1)
            ok = make(2, 114, -1)
            warn = make(3, 221, -1)
            bad = make(4, 203, -1)
            dim = make(5, 244, -1)
            sub = make(6, 141, -1)
            num = make(7, 252, -1)
            sel = make(8, 231, 24)
            p_codex = make(9, 81, -1)
            p_agy = make(10, 75, -1)
            p_reclaude = make(11, 141, -1)
            p_claude = make(12, 213, -1)
            edge_cyan = make(13, 117, -1)
            edge_purple = make(14, 219, -1)
        else:
            accent = make(1, curses.COLOR_CYAN, -1)
            ok = make(2, curses.COLOR_GREEN, -1)
            warn = make(3, curses.COLOR_YELLOW, -1)
            bad = make(4, curses.COLOR_RED, -1)
            dim = make(5, curses.COLOR_BLUE, -1)
            sub = make(6, curses.COLOR_MAGENTA, -1)
            num = make(7, curses.COLOR_WHITE, -1)
            sel = make(8, curses.COLOR_BLACK, curses.COLOR_CYAN)
            p_codex = make(9, curses.COLOR_CYAN, -1)
            p_agy = make(10, curses.COLOR_CYAN, -1)
            p_reclaude = make(11, curses.COLOR_MAGENTA, -1)
            p_claude = make(12, curses.COLOR_BLUE, -1)
            edge_cyan = make(13, curses.COLOR_CYAN, -1)
            edge_purple = make(14, curses.COLOR_MAGENTA, -1)
    except curses.error:
        return {name: curses.A_NORMAL for name in STYLE_NAMES}

    attrs.update(
        {
            "": curses.A_NORMAL,
            "title": accent | curses.A_BOLD,
            "accent": accent,
            "ok": ok,
            "warn": warn,
            "bad": bad,
            "dim": dim,
            "sub": sub,
            "num": num,
            "sel": sel | curses.A_BOLD,
            "bar_ok": ok,
            "bar_warn": warn,
            "bar_bad": bad,
            "p_codex": p_codex,
            "p_agy": p_agy,
            "p_reclaude": p_reclaude,
            "p_claude": p_claude,
            "edge_cyan": edge_cyan,
            "edge_purple": edge_purple,
        }
    )
    # Keep dashboard colors distinct on tmux-256color. The numbers and labels
    # remain usable on 8-color terminals without relying on the palette.
    attrs.update(ice=accent | curses.A_BOLD, mint=ok | curses.A_BOLD,
                 iris=sub | curses.A_BOLD, gold=warn | curses.A_BOLD,
                 muted=dim, grid=dim, cursor=sel | curses.A_BOLD,
                 tile_label=num, tile_hint=dim)
    for i, style in enumerate(("dim", "dim", "sub", "accent", "accent", "ok")):
        attrs[f"heat{i}"] = attrs[style]
    for name in ("ice", "mint", "iris", "gold"):
        attrs["tile_" + name] = attrs[name]
    if rich and curses.COLOR_PAIRS >= 36:
        palette = {"ice": (81, -1), "mint": (121, -1), "iris": (147, -1), "gold": (222, -1),
                   "muted": (247, -1), "grid": (239, -1), "cursor": (17, 117),
                   "tile_label": (254, 235), "tile_hint": (248, 235),
                   "tile_ice": (81, 235), "tile_mint": (121, 235),
                   "tile_iris": (147, 235), "tile_gold": (222, 235)}
        palette.update({f"heat{i}": (color, -1) for i, color in enumerate((240, 61, 69, 75, 80, 122))})
        for idx, (name, pair) in enumerate(palette.items(), 15):
            attrs[name] = make(idx, *pair)
            if name in ("ice", "mint", "iris", "gold", "cursor", "tile_ice", "tile_mint", "tile_iris", "tile_gold"):
                attrs[name] |= curses.A_BOLD
    attrs["sel"] = attrs["cursor"]
    for provider, (_, name) in PROVIDER_TAG.items():
        attrs[name] = attrs[_SPEND_COLORS[provider]]
    return attrs


# --------------------------------------------------------------------------- line builder


class Line:
    __slots__ = ("spans",)

    def __init__(self) -> None:
        self.spans: list[tuple[str, str]] = []

    def add(self, text: str, style: str = "") -> "Line":
        if text:
            self.spans.append((str(text), style))
        return self

    def width(self) -> int:
        return sum(dwidth(t) for t, _ in self.spans)

    def pad(self, target: int, style: str = "") -> "Line":
        gap = target - self.width()
        if gap > 0:
            self.spans.append((" " * gap, style))
        return self

    def fit(self, target: int) -> "Line":
        if self.width() <= target:
            return self
        kept: list[tuple[str, str]] = []
        used = 0
        for text, style in self.spans:
            if used >= target:
                break
            buf = []
            for ch in text:
                w = char_width(ch)
                if used + w > target:
                    break
                buf.append(ch)
                used += w
            if buf:
                kept.append(("".join(buf), style))
        self.spans = kept
        return self

    def text(self) -> str:
        return "".join(t for t, _ in self.spans)


def fit_cell(line: Line, text: str, width: int, align: str = "left", style: str = "", pad_style: str = "") -> None:
    if dwidth(text) > width:
        text = clipw(text, width)
    gap = width - dwidth(text)
    if align == "right":
        line.add(" " * max(0, gap), pad_style)
        line.add(text, style)
    else:
        line.add(text, style)
        line.add(" " * max(0, gap), pad_style)


# --------------------------------------------------------------------------- widgets


def meter(pct: float, width: int = 10) -> tuple[str, str]:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    text = G.block * filled + G.shade * (width - filled)
    style = "bar_ok" if pct < 60 else ("bar_warn" if pct < 85 else "bar_bad")
    return text, style


def sparkline(s: Session, width: int = 12, window: float = 300.0, *, now=None, series=None) -> str:
    """Sum output deltas on a common timeline, leaving unsampled time empty."""
    if width <= 0 or window <= 0:
        return ""
    end = time.time() if now is None else now
    start = end - window
    step = window / width
    buckets = [0.0] * width
    for samples in ((s.samples,) if series is None else series):
        if len(samples) < 2 or samples[-1][0] <= start:
            continue
        # Each agent owns its own cumulative counter. Differences must be
        # taken before combining siblings, including across counter resets.
        for (t1, c1), (t2, c2) in zip(samples, islice(samples, 1, None)):
            a, b = max(t1, start), min(t2, end)
            if c2 <= c1 or b <= a:
                continue
            first = int((a - start) / step)
            last = min(width, math.ceil((b - start) / step))
            for i in range(first, last):
                seg_a = max(a, start + i * step)
                seg_b = min(b, start + (i + 1) * step)
                if seg_b > seg_a:
                    buckets[i] += (c2 - c1) * (seg_b - seg_a) / (t2 - t1)
    top = max(buckets)
    if top <= 0:
        return ""
    ramp = G.spark.strip() or "▁▂▃▄▅▆▇█"
    out = []
    for value in buckets:
        if value <= 0:
            out.append(G.idle_mark)
        else:
            out.append(ramp[min(len(ramp) - 1, max(1, int(round(value / top * (len(ramp) - 1)))))] )
    return "".join(out)


def state_cell(s: Session, now: float) -> tuple[str, str, str]:
    level, glyph, label = s.status(now)
    if isinstance(level, int):
        level = "ok" if s.running else "dim"
    return level, G.icons.get(ICON_NAME.get(glyph, "idle"), "."), label


SHORT_EFFORT = {"medium": "med", "xhigh": "xh", "auto-review": "auto"}

WINDOW_STEPS = (5, 15, 30, 45, 120, 360, 720, 1440, 4320, 10080)
WINDOW_PRESETS = (5, 15, 45, 120, 360, 720, 1440, 4320, 10080)
ALL_ROOTS = 10 ** 6
ROW_STEPS = (*range(1, 11), 15, 20, 25, 30, 40, 50, 80, 120, 200, 320, ALL_ROOTS)
CHILD_BATCH = 5
RESUME_CMD = {
    "codex": "codex resume {id}",
    "agy": "agy --conversation {id}",
    "reclaude": "reclaude cli --resume {id}",
}

HOST = os.uname().nodename.split(".")[0] if hasattr(os, "uname") else "local"
PROVIDER_ORDER = ("codex", "agy", "reclaude")
PROVIDER_TAG = {
    "codex": ("cx", "p_codex"),
    "agy": ("ag", "p_agy"),
    "reclaude": ("rc", "p_reclaude"),
}
PROVIDER_LABEL = {
    "codex": "codex",
    "agy": "antigravity",
    "reclaude": "reclaude",
}


def display_model(s):
    if s.model:
        return s.model
    estimate = getattr(s, "parent_estimate", None)
    return "~" + estimate["model"] if estimate else "-"


def model_badge(s: Session) -> str:
    model = display_model(s)
    for prefix in ("gpt-", "openai/", "codex-"):
        if model.startswith(prefix):
            model = model[len(prefix):]
    if s.effort:
        model += "/" + SHORT_EFFORT.get(s.effort, s.effort)
    return model


# Per million tokens, standard API equivalent (USD). Update the reference
# rates in tests/pricing_cases.py when refreshing the pricing snapshots.
# (new input, cache read, cache write, output[, 1-hour write]).
PRICES = {
    # Local accounting convention for ChatGPT safety checks, not an API tariff.
    "codex-auto-review": (0.0, 0.0, 0.0, 0.0),
    "gpt-6-astra": (10.0, 1.0, 12.5, 50.0),
    "gpt-6-sol": (2.0, 0.20, 2.5, 10.0),
    "gpt-6-luna": (0.10, 0.01, 0.125, 0.50),
    "gpt-6-1-sol": (2.0, 0.10, 2.5, 10.0),
    "gpt-6-1-terra": (1.0, 0.05, 1.25, 5.0),
    "gpt-6-2-sol": (2.0, 0.10, 2.5, 10.0),
    "gpt-6-2-astra": (8.0, 0.40, 10.0, 40.0),
    "gpt-6-3-astra": (8.0, 0.40, 10.0, 40.0),
    "gemini-4-neon": (3.0, 0.15, 0.0, 15.0),
    "gemini-4-hydrogen": (1.5, 0.075, 0.0, 7.5),
    "gemini-helium": (1.5, 0.075, 0.0, 7.5),
    "claude-fable-5-2": (8.0, 0.20, 10.0, 40.0, 16.0),
    # https://platform.claude.com/docs/en/models/haiku-5-5/overview
    "claude-haiku-5-5": (0.10, 0.01, 0.125, 0.50, 0.20),
    "claude-opus-5-5": (4.0, 0.20, 5.0, 20.0, 8.0),
    "claude-opus-5-6": (4.0, 0.20, 5.0, 20.0, 8.0),
    "claude-sonnet-5-6": (2.0, 0.10, 2.5, 10.0, 4.0),
}


@lru_cache(maxsize=512)
def price_key(model: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "-", (model or "").lower().removeprefix("openai/")).strip("-")
    return {"gpt-astra-6-3": "gpt-6-3-astra", "gemini-4-helium": "gemini-helium",
            "gpt-5-6": "gpt-5-6-sol"}.get(key, key)


def is_auto_review(s):
    if not s or s.provider != "codex":
        return False
    if s.kind == "guardian_review" or price_key(s.model) == "codex-auto-review":
        return True
    return bool(s.usage_by_model) and all(price_key(key[0]) == "codex-auto-review"
                                         for key in s.usage_by_model)


# UTC effective dates from codex-usage/pricing/openai-pricing.snapshot.json, latest first.
# A local day can straddle a UTC price change, so select at request time.
_JUL_09 = datetime(2026, 7, 9, tzinfo=timezone.utc).timestamp()
_JUL_30 = datetime(2026, 7, 30, tzinfo=timezone.utc).timestamp()
PRICE_VERSIONS = {
    "gpt-5-6-sol": {_JUL_09: (5, 0.5, 6.25, 30)},
    "gpt-5-6-terra": {_JUL_30: (2, 0.2, 2.5, 12), _JUL_09: (2.5, 0.25, 3.125, 15)},
    "gpt-5-6-luna": {_JUL_30: (0.2, 0.02, 0.25, 1.2), _JUL_09: (1, 0.1, 1.25, 6)},
}


def _price_version(model, stamp):
    if stamp is None:
        return None
    versions = PRICE_VERSIONS.get(price_key(model))
    if versions:
        return next((start for start in versions if stamp >= start), None)
    return None


def _rates(model, version):
    key = price_key(model)
    return PRICE_VERSIONS[key].get(version) if key in PRICE_VERSIONS else PRICES.get(key)


def _cost_groups(s):
    # Long context depends on one request, never on cumulative thread input.
    groups = getattr(s, "usage_by_model", None)
    if groups:
        for (model, long_context, *version), counts in groups.items():
            yield (model, long_context, counts, getattr(s, "hour_writes", {}).get((model, long_context), 0),
                   version[0] if version else None)
        return
    tot = s.totals or {}
    prompt = tot.get("input_tokens") or 0
    cached = tot.get("cached_input_tokens") or 0
    write = tot.get("cache_write_input_tokens") or 0
    hour = 0
    if s.provider == "reclaude":
        prompt = s.prompt_tokens or prompt
        cached = s.cached_tokens
        write = s.cache_write_tokens
        hour = getattr(s, "cache_write_1h_tokens", 0)
    yield s.model, False, (prompt, cached, write, tot.get("output_tokens") or 0), hour, None


def cost_incomplete(s) -> bool:
    """Unpriced usage or a transcript still being read makes this a subtotal."""
    if not getattr(s, "backfill_done", True):
        return True
    return any(any(counts) and _rates(model, version) is None
               for model, _, counts, _, version in _cost_groups(s))


def cost_parts(s) -> tuple[float, float, float, float, float] | None:
    """Total and component estimates. Reasoning is already included in output."""
    return _priced_parts(_cost_groups(s))


def _priced_parts(groups):
    parts = [0.0] * 4
    priced = False
    for model, long_context, counts, hour, version in groups:
        price = _rates(model, version)
        if price is None:
            continue
        priced = True
        inp, cached, write, out = (max(0, int(x or 0)) for x in counts)
        cached = min(inp, cached)
        write = min(inp - cached, write)
        hour = min(write, max(0, hour))
        if long_context and price_key(model) == "claude-haiku-5-5":
            price = tuple(5 * rate for rate in price)
        p_in, p_read, p_write, p_out = price[:4]
        if long_context and price_key(model).startswith(("gpt-6", "gpt-5-6")):
            p_in, p_read, p_write, p_out = 2 * p_in, 2 * p_read, 2 * p_write, 1.5 * p_out
        parts[0] += (inp - cached - write) * p_in / 1e6
        parts[1] += cached * p_read / 1e6
        parts[2] += ((write - hour) * p_write + hour * (price[4] if len(price) > 4 else p_write)) / 1e6
        parts[3] += out * p_out / 1e6
    return (sum(parts), *parts) if priced else None


def session_cost(s) -> float | None:
    parts = cost_parts(s)
    return parts[0] if parts else None


def _add_daily_usage(sess, stamp, model, long_context, inp, cached, write, out,
                     hour=0, requests=1, version=None):
    """Keep one cell per local date and price class, not one per request."""
    local = _local_time(stamp)
    if local is None:
        return  # Undated usage counts toward the agent, never toward today.
    day = local.date().isoformat()
    key = (day, model, long_context, version)
    cell = sess.daily_usage.setdefault(key, [0, 0, 0, 0, 0, 0, stamp, stamp])
    for i, value in enumerate((inp, cached, write, out, hour, requests)):
        cell[i] += value
    if requests < 0 and not any(cell[:6]):
        del sess.daily_usage[key]
        return
    cell[6] = min(cell[6], stamp)
    cell[7] = max(cell[7], stamp)


def first_usage_ts(sess):
    return min((v[6] for v in getattr(sess, "daily_usage", {}).values()), default=None)


def _daily_snapshot(sess):
    """Save counts so archived and live sessions use the same price table."""
    data = {}
    for (day, model, long_context, _version), counts in sess.daily_usage.items():
        if isinstance(model, int):
            model = sess._model_names.get(model, "")
        data.setdefault(day, []).append([model, long_context, *counts])
    return data


class DailyCost:
    """One calendar day or subtotal. None means no priced usage is available."""

    def __init__(self, date=None):
        self.date = date
        self.usd = None
        self.parts = [0.0] * 4
        self.partial = False
        self.unpriced_tokens = 0
        self.parent_model_usd = 0.0
        self.input = self.cached = self.write = self.output = self.requests = 0
        self.earliest_ts = self.latest_ts = None
        self.providers = {}
        self.models = {}
        self._agents = set()

    @property
    def tokens(self):
        return self.input + self.output

    @property
    def agents(self):
        return len(self._agents)

    def _merge(self, other):
        self._agents.update(other._agents)
        self.input += other.input
        self.output += other.output
        self.cached += other.cached
        self.write += other.write
        self.requests += other.requests
        self.unpriced_tokens += other.unpriced_tokens
        self.parent_model_usd += other.parent_model_usd
        if other.earliest_ts is not None:
            if self.earliest_ts is None or other.earliest_ts < self.earliest_ts:
                self.earliest_ts = other.earliest_ts
            if self.latest_ts is None or other.latest_ts > self.latest_ts:
                self.latest_ts = other.latest_ts
        if other.usd is not None:
            self.usd = (self.usd or 0) + other.usd
            for i, amount in enumerate(other.parts):
                self.parts[i] += amount
        self.partial |= other.partial

    def _add_group(self, key, group, *, parent_model=""):
        model, long_context, inp, cached, write, out, hour, requests, start, end = group
        inferred = bool(parent_model and not model)
        if inferred:
            model = parent_model
        if not (inp or out):
            return
        item = DailyCost(self.date)
        item._agents.add(key)
        item.input, item.cached, item.write, item.output = inp, cached, write, out
        item.requests, item.earliest_ts, item.latest_ts = requests, start, end
        parts = _priced_parts([(model, long_context, (inp, cached, write, out), hour,
                                _price_version(model, start))])
        if parts is None:
            item.partial = True
            item.unpriced_tokens = item.tokens
        else:
            item.usd, *item.parts = parts
            if inferred:
                item.parent_model_usd = item.usd
        self._merge(item)
        self.providers.setdefault(key.partition(":")[0], DailyCost(self.date))._merge(item)
        self.models.setdefault(model or "unknown", DailyCost(self.date))._merge(item)


def sum_daily_costs(days):
    """Sum a date range while counting sessions spanning several days once."""
    total = DailyCost()
    for day in days:
        total._merge(day)
        for source, target in ((day.providers, total.providers), (day.models, total.models)):
            for name, cost in source.items():
                target.setdefault(name, DailyCost())._merge(cost)
    return total


def daily_costs(m, now, days=7, *, provider="", sessions=None, offset=0):
    """Local calendar days, oldest first. Complete live scans replace saved rows.

    By default include all providers and archived agents. Supplying sessions
    limits both live and historical data to these identities.
    """
    last = datetime.fromtimestamp(now).date() - timedelta(days=offset)
    # Repeated keystrokes and resizes reuse the same immutable generation.
    # Filtered trees have their own scope. Never reuse an unfiltered total.
    cache = getattr(m, "_frame_cache", None) if sessions is None else None
    cache_key = ("cost", last, days, provider)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    result = {}
    for i in reversed(range(days)):
        day = last - timedelta(days=i)
        result[day.isoformat()] = DailyCost(day)
    sources = m.sessions.values() if sessions is None else sessions
    live = {f"{s.provider}:{s.id or s.path}": s for s in sources
            if not provider or s.provider == provider}
    saved = m.history.sessions
    keys = dict.fromkeys((*saved, *live)) if sessions is None else live
    for key in keys:
        if provider and not key.startswith(provider + ":"):
            continue
        sess = live.get(key)
        entry = saved.get(key, {})
        if sess is not None and sess.history_complete:
            usage = _daily_snapshot(sess)
            estimate = getattr(sess, "parent_estimate", None)
        else:
            usage = entry.get("daily_usage")
            estimate = entry.get("parent_estimate") or (entry.get("reconciliation") or {}).get("model_estimate")
        parent_model = (estimate or {}).get("model", "") if key.startswith("agy:") else ""
        if usage is not None:
            for stamp, groups in usage.items():
                if stamp in result:
                    for group in groups:
                        result[stamp]._add_group(key, group, parent_model=parent_model)
            continue

        # Only the surviving branch counts use the inferred model. Preserve the
        # hour and token classes without inventing request counts or exact times.
        for hour, cell in (entry.get("hourly") or {}).items():
            try:
                stamp = datetime.fromtimestamp(int(hour)).date().isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            if stamp not in result:
                continue
            if isinstance(cell, (int, float)):
                cell = [cell, 0, 0, 0]
            out, cached, raw, write = cell
            result[stamp]._add_group(key, ["", False, cached + raw + write, cached, write,
                                          out, 0, 0, None, None], parent_model=parent_model)
    amounts = list(result.values())
    if cache is not None:
        cache[cache_key] = amounts
    return amounts


def fmt_usd(v: float) -> str:
    if v >= 1000:
        return f"${v / 1000:.2f}k"
    if 0 < v < 0.005:
        return "<$0.01"
    return f"${v:.2f}"


def add_cost_line(c: Line, s) -> None:
    """Append the estimated cost and its token-class breakdown to a detail row."""
    parts = cost_parts(s)
    if parts is None:
        c.add(_ui(f"{s.model or '该模型'} 暂无报价", f"no rate for {s.model or 'this model'}"), "muted")
        return
    total, in_cost, cached_cost, write_cost, out_cost = parts
    c.add(f"≈ ${total:,.2f}", "num")
    if cost_incomplete(s):
        c.add(_ui(" +? 已计价小计", " +? partial"), "gold")
    for label, value in ((_ui("输入", "in"), in_cost), (_ui("缓存读取", "cache read"), cached_cost),
                         (_ui("缓存写入", "cache write"), write_cost), (_ui("输出", "out"), out_cost)):
        if value:
            c.add(f"  /  {label} ${value:,.2f}", "muted")


def safe_tps(s: Session, now: float | None = None) -> float | None:
    """Plausible live tok/s.  Only running agents have a "now" number; a finished
    agent keeps history in OUT and the trend sparkline, not a live rate."""
    if not s.running or is_auto_review(s):
        return None
    now = time.time() if now is None else now
    samples = getattr(s, "samples", None)
    if samples and now - samples[-1][0] >= RATE_WINDOW:
        return None
    tps = s.window_tps(now=now)
    return tps if tps and math.isfinite(tps) and tps > 0 else None


def display_tps(s: Session, now: float) -> tuple[float | None, bool]:
    """(tok/s, stale) - falls back to the last measurement while a long step is running."""
    tps = safe_tps(s, now)
    if tps is not None:
        return tps, False
    last = getattr(s, "last_tps", None)
    last_ts = getattr(s, "last_tps_ts", 0.0)
    if last and s.running and math.isfinite(last) and 0 <= now - last_ts < 1800:
        return last, True
    return None, False


# --------------------------------------------------------------------------- layout


def panel_top(title: Line, right: str, width: int) -> Line:
    """╭─ title ─────── right ─╮ stretched to exactly width-1 cells."""
    line = Line().add(f"{G.tl}{G.h} ", "dim")
    title.fit(max(0, width - 12))
    line.spans.extend(title.spans)
    right = clipw(right, max(0, width - line.width() - 6))
    line.add(" " * max(1, width - line.width() - dwidth(right) - 5), "dim")
    line.add(f" {right} {G.h}{G.tr}", "dim")
    return line.fit(width - 1).pad(width - 1, "dim")


def panel_row(content: Line, width: int) -> Line:
    """│ content … │ with the right border pinned to the panel edge."""
    inner = width - 5
    line = Line().add(f"{G.v} ", "dim")
    content = content.fit(inner)
    line.spans.extend(content.spans)
    line.add(" " * max(0, inner - content.width()), "")
    line.add(f" {G.v}", "dim")
    return line


def panel_mid(width: int, label: str = "") -> Line:
    if not label:
        return Line().add(f"{G.lt}{G.h * max(0, width - 3)}{G.rt}", "dim")
    line = Line().add(f"{G.lt}{G.h} ", "dim")
    line.add(label, "dim")
    line.add(" " + G.h * max(0, width - 4 - dwidth(label) - 2), "dim")
    line.add(G.rt, "dim")
    return line.fit(width - 1).pad(width - 1, "dim")


def panel_bottom(width: int) -> Line:
    return Line().add(f"{G.bl}{G.h * max(0, width - 3)}{G.br}", "dim")


# --------------------------------------------------------------------------- table


def columns(width: int) -> list[tuple[str, int, str]]:
    """Always keep both money and output rate, even in a split tmux pane."""
    cols = [
        ("name", 17, "left"), ("state", 14, "left"), ("model", 18, "left"),
        ("cache", 6, "right"), ("ctx", 15, "left"), ("out", 7, "right"),
        ("cost", 10, "right"), ("tps", 7, "right"), ("trend", 13, "left"),
        ("age", 6, "right"),
    ]
    def spare():
        return width - 1 - sum(w + 2 for _, w, _ in cols)
    for drop in ("trend", "age", "ctx", "model", "cache", "out", "state"):
        if spare() >= 0:
            break
        cols = [c for c in cols if c[0] != drop]
    room = spare()
    state = min(10, max(0, room // 3)) if cols[1][0] == "state" else 0
    cols[0] = ("name", max(4, 17 + room - state), "left")
    if state:
        cols[1] = ("state", 14 + state, "left")
    return cols


def table_header(cols, width: int) -> list[Line]:
    names = {"name": _ui("会话", "Agent"), "state": _ui("状态", "State"), "model": _ui("模型", "Model"),
             "cache": _ui("命中率", "Hit"), "ctx": _ui("上下文", "Context"), "out": _ui("输出", "Output"),
             "cost": _ui("预估费用", "Est. cost"), "tps": "tok/s", "trend": _ui("趋势 · 5 分钟", "Trend / 5m"),
             "age": _ui("时长", "Age")}
    line = Line().add("  ", "")
    for i, (key, cw, align) in enumerate(cols):
        if i:
            line.add("  ", "")
        fit_cell(line, names[key], cw, align, "ice" if key in ("name", "cost", "tps") else "muted")
    # The second row receives the tree legend and viewport position in render.
    return [line.fit(width - 1).pad(width - 1), Line()]


def provider_section(prov: str, items, width: int) -> Line:
    """Counts and sums do not change when a branch is opened."""
    _, style = PROVIDER_TAG.get(prov, ("cx", "p_codex"))
    roots = sum(d == 0 for d, _, _ in items)
    label = PROVIDER_LABEL.get(prov, prov)
    if prov == "live":
        label, style = "LIVE", "mint"
    running = sum(s.running for _, s, _ in items)
    stats = _ui(f"{roots} 根会话  /  {len(items) - roots} 子代理",
                f"{roots} {'root' if roots == 1 else 'roots'}  /  {len(items) - roots} sub")
    if running:
        stats += _ui(f"  /  {running} 运行中", f"  /  {running} running") if width >= 55 else f"  {G.icons['run']}{running}"
    if dwidth(label + stats) + 7 > width:
        stats = f"{roots}  /  +{len(items) - roots}" + (f"  {G.icons['run']}{running}" if running else "")
    line = Line().add(f"{G.h * 2} {label} ", style)
    return line.add(G.h * max(1, width - line.width() - dwidth(stats) - 2), "grid").add(" " + stats, "muted").fit(width - 1)


def row_id(s):
    return s.id or s.path


def root_groups(rows):
    groups = []
    for row in rows:
        if row[0] == 0 or not groups:
            groups.append([])
        groups[-1].append(row)
    return groups


def _activity_order(s):
    return not s.running, -(s.last_event or s.mtime or 0)


def tree_priority(group):
    return min(_activity_order(s) for _, s, _ in group)


def step_limit(limit, total, direction):
    """Step from what is actually shown, skipping limits beyond the last root."""
    if total < 2:
        return limit
    current = min(limit, total)
    if direction < 0:
        return max((v for v in ROW_STEPS if v < current), default=1)
    if current == total:
        return limit
    nxt = next(v for v in ROW_STEPS if v > current)
    return ALL_ROOTS if nxt >= total else nxt


def apply_view(rows, text="", focus=None):
    """Search whole trees before applying the root budget, preserving totals."""
    needle = text.casefold()
    def matches(s):
        return needle in " ".join(str(x or "") for x in (
            s.name(), s.cwd, s.model, s.provider, s.id, s.agent_path)).casefold()
    return [row for group in root_groups(rows)
            if not focus or row_id(group[0][1]) == focus
            if not text or any(matches(s) for _, s, _ in group)
            for row in group]


def limit_roots(rows, limit, live_order=None):
    # Use the same order for the root budget and the tree. Otherwise two busy
    # agents just above and below the cutoff swap places on every message.
    order_by_id = live_order or {}
    ranked = [(order_by_id.get(row_id(group[0][1])) or tree_priority(group), group)
              for group in root_groups(rows)]
    ranked.sort(key=lambda pair: pair[0])
    order = {p: i for i, p in enumerate(PROVIDER_ORDER)}
    def section(pair):
        (idle, _), group = pair
        return order.get(group[0][1].provider, len(order)) if idle else -1

    return [row for _, group in sorted(ranked[:limit], key=section) for row in group]


def is_open(s, expand_all, exceptions):
    return bool(expand_all) != (row_id(s) in (exceptions or ()))


def list_view_top(selected, height, count, previous):
    """Keep the viewport stationary until the cursor reaches an edge."""
    if previous is None:
        previous = selected - height // 2
    margin = 1 if height >= 4 else 0
    first = selected - height + 1 + margin
    last = selected - margin
    top = min(last, max(first, previous))
    return max(0, min(top, count - height))


class MoreChildren:
    """A selectable control in the viewport only, never a session or a charge."""

    def __init__(self, parent, first_hidden, limit, total):
        self.id = f"more:{parent}"
        self.parent = parent
        self.first_hidden = first_hidden
        self.limit = limit
        self.total = total

    def line(self, prefix, width):
        n = min(CHILD_BATCH, self.total - self.limit)
        action = _ui(f"再显示 {n} 个", f"Show {n} more")
        hint = _glyph("Enter / →", "Enter / l")
        count = f"{self.limit}/{self.total}"
        room = max(0, width - dwidth(action + hint + count) - 7)
        return (Line().add("  " + clipw(prefix, room), "grid").add(action, "ice")
                .add(f"  {count}  ", "muted").add(hint, "mint").fit(width))


def visible_rows(rows, expand_all=False, expand_ids=None, child_limits=None):
    """Page direct children independently. A hidden child hides its entire subtree."""
    out = []
    hidden_below = None
    limits = child_limits or {}
    totals = Counter(s.parent for depth, s, _ in rows if depth) if not expand_all else {}
    seen = Counter()
    for row in rows:
        depth, s, prefix = row
        if hidden_below is not None and depth > hidden_below:
            continue
        if depth and not expand_all:
            limit = limits.get(s.parent, CHILD_BATCH)
            seen[s.parent] += 1
            if seen[s.parent] > limit:
                if seen[s.parent] == limit + 1:
                    more = MoreChildren(s.parent, row_id(s), limit, totals[s.parent])
                    out.append((depth, more, prefix[:-len(G.te)] + G.le))
                hidden_below = depth
                continue
        out.append(row)
        hidden_below = None if is_open(s, expand_all, expand_ids) else depth
    return out


def reveal_child(rows, anchor, opened, limits):
    """Extend only open pages along the path to a selection displaced by a refresh."""
    path = []
    offsets = Counter()
    for depth, s, _ in rows:
        del path[depth:]
        if depth:
            offsets[s.parent] += 1
        path.append((s.parent, offsets[s.parent]))
        if row_id(s) != anchor:
            continue
        changed = False
        for parent, position in path[1:]:
            if parent not in opened:
                break
            if position > limits.get(parent, CHILD_BATCH):
                limits[parent] = math.ceil(position / CHILD_BATCH) * CHILD_BATCH
                changed = True
        return changed
    return False


def tree_move(rows, shown, index, action, expand_all, exceptions, child_limits=None):
    """Open -> first child, close -> parent. Always return a visible anchor."""
    depth, s, _ = shown[index]
    if isinstance(s, MoreChildren):
        if action == "left" or child_limits is None:
            return s.parent
        child_limits[s.parent] = s.limit + CHILD_BATCH
        return s.first_hidden
    sid = row_id(s)
    has_children = any(child.parent == sid and d == depth + 1 for d, child, _ in rows)
    opened = has_children and is_open(s, expand_all, exceptions)
    if action == "right" and opened:
        return row_id(shown[index + 1][1])
    if action == "left" and not opened:
        return s.parent if depth else sid
    if has_children:
        if opened and child_limits is not None:
            child_limits.pop(sid, None)
        if sid in exceptions:
            exceptions.remove(sid)
        else:
            exceptions.add(sid)
    return sid


class TreeUsage:
    """One subtree; each child subtotal is added to its parent exactly once."""
    def __init__(self, s, now):
        self.count = 1
        self.running = int(s.running)
        self.last_live = (s.last_event or s.mtime or 0) if s.running else 0
        self.trends = [s.samples] if len(s.samples) >= 2 and s.samples[-1][0] > now - 300 else []
        self.usd = session_cost(s)
        self.partial = cost_incomplete(s)
        self.tps = safe_tps(s, now)
        self.out = (s.totals or {}).get("output_tokens") or 0

    def merge(self, child):
        self.count += child.count
        self.running += child.running
        self.last_live = max(self.last_live, child.last_live)
        self.trends.extend(child.trends)
        self.out += child.out
        self.partial |= child.partial
        if child.usd is not None:
            self.usd = (self.usd or 0) + child.usd
        if child.tps is not None:
            self.tps = (self.tps or 0) + child.tps

    def cost_text(self):
        return "-" if self.usd is None else fmt_usd(self.usd) + ("+?" if self.partial else "")


def subtree_totals(rows, now):
    totals = {}
    stack, parents = [], []
    for depth, s, _ in rows:
        del stack[depth:]
        totals[row_id(s)] = current = TreeUsage(s, now)
        if stack:
            parents.append((stack[-1], current))
        stack.append(current)
    for parent, child in reversed(parents):
        parent.merge(child)
    return totals


def speed_cell(tps, running):
    if tps is not None:
        return f"{tps:.1f}", "ok"
    if running:
        return ("…" if G.h != "-" else "wait"), "warn"
    return "-", "dim"


def add_family_line(c, total):
    c.add(_ui(f"{total.count} 个会话", f"{total.count} agents"), "ice")
    c.add(f"  {total.cost_text()}", "gold" if total.partial else "num")
    speed, style = speed_cell(total.tps, total.running)
    c.add(f"  {speed} tok/s", style)
    c.add(_ui(f"  输出 {num(total.out)}  {total.running} 运行中",
              f"  {num(total.out)} out  {total.running} running"), "muted")


def agent_row(depth, s, prefix, cols, now, tag="", total=None, opened=False) -> Line:
    level, icon, label = state_cell(s, now)
    total = total or TreeUsage(s, now)
    kids = total.count - 1
    folded = kids and not opened
    live_kids = total.running - int(s.running) if folded else 0
    if live_kids and not s.running:
        level, icon, label = "ok", G.icons["run"], f"{live_kids} sub live"
    line = Line()
    provider, pstyle = PROVIDER_TAG.get(getattr(s, "provider", "codex"), ("cx", "p_codex"))
    if depth == 0:
        line.add(G.gutter + " ", pstyle)
    else:
        line.add("  ", "")

    for ci, (key, cw, align) in enumerate(cols):
        if ci:
            line.add("  ", "")
        if key == "name":
            if not depth and total.running:
                line.add(provider + " ", pstyle)
                cw -= len(provider) + 1
            marker = ("v " if opened else "> ") if G.h == "-" else ("▾ " if opened else "▸ ")
            marker = marker if kids else "  "
            count = f" +{kids}" if kids else ""
            badge = ""
            if live_kids and (s.running or not any(k == "state" for k, _, _ in cols)):
                badge = f" {G.icons['run']}{live_kids}"
                cw -= dwidth(badge)
            tag_txt = f" · {tag}" if tag else ""
            if cw - dwidth(prefix + marker + count + tag_txt) < 9:
                tag_txt = ""
            if cw < dwidth(marker + count) + 4:
                count = ""
            prefix = clipw(prefix, max(0, cw - dwidth(marker + count) - 5))
            name_w = cw - dwidth(prefix + marker + count + tag_txt)
            name = clipw(" ".join(s.name().split()), name_w)
            line.add(prefix, "dim").add(marker, "accent")
            line.add(name, pstyle).add(count, "sub").add(badge, "ok").add(tag_txt, "dim")
            line.add(" " * max(0, name_w - dwidth(name)))
        elif key == "state":
            txt = clipw(label, max(0, cw - 2))
            line.add(icon + " ", level)
            line.add(txt, level if level != "dim" else "dim")
            line.add(" " * max(0, cw - 2 - dwidth(txt)), "")
        elif key == "model":
            fit_cell(line, model_badge(s), cw, "left", "num" if depth == 0 else "dim")
        elif key == "cache":
            pct = s.cache_pct()
            if pct is None:
                fit_cell(line, "-", cw, "right", "dim")
            else:
                style = "ok" if pct >= 80 else ("warn" if pct >= 50 else "bad")
                scanning = not getattr(s, "backfill_done", True)
                text = f"~{pct:.0f}%" if scanning else f"{pct:.0f}%"
                fit_cell(line, text, cw, "right", "dim" if scanning else style)
        elif key == "ctx":
            pct = s.ctx_pct()
            if pct is None and s.ctx_tokens:
                fit_cell(line, f"{num(s.ctx_tokens)} ctx", cw, "right", "dim")
            elif pct is None:
                fit_cell(line, "-", cw, "left", "dim")
            else:
                bar, style = meter(pct, 10)
                line.add(bar, style)
                line.add(f" {pct:3.0f}%", "num")
                line.add(" " * max(0, cw - 15), "")
        elif key == "out":
            fit_cell(line, num(total.out if folded else (s.totals or {}).get("output_tokens")), cw, "right", "num")
        elif key == "cost":
            own = total if not opened else TreeUsage(s, now)
            fit_cell(line, own.cost_text(), cw, "right", "warn" if own.partial else "num")
        elif key == "tps":
            tps = total.tps if folded else safe_tps(s, now)
            running = total.running if folded else s.running
            txt, style = speed_cell(tps, running)
            fit_cell(line, txt, cw, "right", style)
        elif key == "trend":
            trend = sparkline(s, max(4, cw - 1), now=now, series=total.trends if folded else None)
            fit_cell(line, trend, cw, "left", "accent")
        elif key == "age":
            if live_kids and not s.running and total.last_live:
                age = now - total.last_live
            elif s.running and s.turn_start:
                age = now - s.turn_start
            elif s.last_turn.get("end"):
                age = now - s.last_turn["end"]
            else:
                age = now - (s.last_event or now)
            fit_cell(line, short_age(age), cw, "right", "dim")
    return line


# --------------------------------------------------------------------------- render


def _stats_snapshot(m: Monitor, now: float, sessions: list, span_hours: int):
    """Overlay unsaved scan and tail deltas on the per-session history snapshot."""
    hourly = m.history.hourly_series(now, span_hours)
    tools = m.history.tool_totals()
    saved = m.history.sessions

    # Keep the unfinished 5-minute interval out of rate averages and peaks.
    end = int(now // 300) * 300
    first = end - 6 * 3600
    first_hour = int(now // 3600 - span_hours + 1) * 3600
    recent = [[0, 0, 0, 0] for _ in range(72)]
    calls = {}
    for s in sessions:
        key = f"{s.provider}:{s.id or s.path}"
        entry = saved.get(key, {})
        persisted = Counter(entry.get("tools") or {})
        live = Counter(getattr(s, "scan_tools", {}))
        live.update(getattr(s, "tool_counts", {}))
        # Replace previously recorded totals when the whole source is available.
        complete = getattr(s, "history_complete", False)
        if complete:
            tools.subtract(persisted)
            tools.update(live)
            calls[id(s)] = sum(live.values())
        else:
            tools.update(live - persisted)
            calls[id(s)] = sum((live | persisted).values())

        hours = {}
        for source in (getattr(s, "scan_buckets", {}), getattr(s, "buckets", {})):
            for slot, cell in source.items():
                if slot < min(first, first_hour) or slot > now:
                    continue
                if isinstance(cell, (int, float)):
                    cell = [int(cell), 0, 0, 0]
                if first <= slot < end:
                    bucket = recent[(slot - first) // 300]
                    for i in range(4):
                        bucket[i] += cell[i]
                bucket_add(hours, slot // 3600 * 3600, *cell)
        if complete:
            for old_hour in (entry.get("hourly") or {}):
                hours.setdefault(int(old_hour), [0, 0, 0, 0])
        for hour, cell in hours.items():
            pos = (hour - first_hour) // 3600
            if not 0 <= pos < len(hourly):
                continue
            old = (entry.get("hourly") or {}).get(str(hour), [0, 0, 0, 0])
            if isinstance(old, (int, float)):
                old = [int(old), 0, 0, 0]
            for i in range(4):
                delta = cell[i] - old[i]
                hourly[pos][i] += delta if complete else max(0, delta)
    return hourly, recent, +tools, calls


def _stats_plot(values, width, height, start, end, fmt, style) -> list[Line]:
    """Compress by peak, preserving narrow spikes and the last time interval."""
    peak = max(values, default=0)
    gutter = max(7, dwidth(fmt(peak))) + 1
    size = max(1, width - gutter)
    n = len(values)
    if not peak:
        return [Line().add("No tokens recorded in this period", "dim")]
    samples = []
    for x in range(size):
        lo = x * n // size
        hi = max(lo + 1, (x + 1) * n // size)
        samples.append(max(values[lo:hi]))
    result = []
    for row in range(height):
        label = fmt(peak) if row == 0 else ("0" if row == height - 1 else "")
        line = Line().add(label.rjust(gutter - 1) + " ", "dim")
        bars = []
        for value in samples:
            frac = value / peak * height - (height - row - 1)
            if frac >= 1:
                bars.append(G.block)
            elif frac > 0:
                bars.append(G.spark[max(1, round(frac * (len(G.spark) - 1)))])
            else:
                bars.append(" ")
        result.append(line.add("".join(bars), style))
    pattern = "%m-%d %H:%M" if end - start >= 23 * 3600 else "%H:%M"
    left, mid, right = (clock(ts, pattern) for ts in (start, (start + end) / 2, end))
    ticks = Line().pad(gutter).add(left, "dim")
    if size >= len(left + mid + right) + 4:
        ticks.pad(gutter + (size - len(mid)) // 2).add(mid, "dim")
    ticks.pad(width - len(right)).add(right, "dim")
    result.append(ticks)
    return result


# --------------------------------------------------------------------------- spend dashboard


def _ui(zh, en):
    return zh if UI_LANG == "zh" and G.h != "-" else en


def _glyph(symbol, fallback):
    return fallback if G.h == "-" else symbol


def _dashboard_top(page, status, width, paused):
    """Use the same navigation, selected page and pause indicator in all views."""
    pages = [(_ui("会话", "Agents"), "ice"), (_ui("费用", "Spend"), "ice"),
             (_ui("活动", "Activity"), "iris")]
    title = Line().add(_glyph("◈ ", "* "), "ice")
    for index, (label, color) in enumerate(pages):
        if width < 62 and index != page:
            continue
        if title.width() > 2:
            title.add("  /  ", "grid")
        title.add(label, color if index == page else "muted")
    if paused:
        title.add(_ui("  已暂停", "  PAUSED"), "gold")
    hint = _ui("Tab 切换视图", "Tab switch") if page else _ui("s 统计", "s stats")
    if title.width() + dwidth(hint + status) + 15 <= width:
        title.add("    " + hint, "muted")
    return panel_top(title, status, width)


def _key_legend(actions, width):
    line = Line().add(" ")
    for key, what in actions:
        if line.width() + dwidth(key + what) + 1 > width - 1:
            break
        line.add(key, "ice").add(f" {what}  ", "muted")
    return line.fit(width - 1)


def _overview_tiles(tiles, width):
    """Keep tile boundaries stable as amounts change, wrapping whole time scopes."""
    cards = []
    for label, value, note, color in tiles:
        card = Line().add(G.gutter, color).add(" " + label + " ", "tile_label")
        card.add(value, "tile_" + color).add(note, "tile_hint")
        cards.append(card)
    rows = []
    while cards:
        sizes = [cards[0].width()]
        for card in cards[1:]:
            size = card.width()
            if sum(sizes) + 2 * len(sizes) + size > width:
                break
            sizes.append(size)
        count = len(sizes)
        row = Line()
        for i, card in enumerate(cards[:count]):
            if i:
                row.add("  ")
            row.spans.extend(card.spans)
            right = (i + 1) * (width + 2) // count - 2
            # A long date or unusually large amount can borrow spare room.
            reserve = sum(sizes[i+1:]) + 2 * (count - i - 1)
            row.pad(min(right, width - reserve), "tile_hint")
        rows.append(row)
        del cards[:count]
    return rows


def _quota_meter(line, percent, period, reset, bar_width=8, show_reset=True, *, compact_at=None):
    # Match the muted tracks in the daily spend charts while keeping the
    # quota thresholds distinct from the colors identifying each provider.
    color = "mint" if percent < 60 else ("gold" if percent < 85 else "bad")
    if bar_width:
        # One eighth of a cell is visible even for low, nonzero usage.
        used = max(0, min(percent, 100))
        if G.h == "-":
            _segments(line, [(used, color)], bar_width, 100)
        else:
            ticks = max(int(used > 0), round(used * bar_width * 8 / 100))
            whole, part = divmod(ticks, 8)
            fill = G.block * whole + ("▏▎▍▌▋▊▉"[part - 1] if part else "")
            line.add(fill, color).add(G.h * (bar_width - len(fill)), "grid")
        line.add(" ")
    line.add(f"{percent:3.0f}%/{period}", "num" if bar_width else color)
    if show_reset and compact_at is not None:
        # Seven cells. Within a day the next occurrence of HH:MM is unambiguous.
        # For later resets show the days and hours left instead of losing the rate.
        if reset:
            hours = int((reset - compact_at) // 3600)
            when = clock(reset, "%H:%M") if hours < 24 else f"{hours // 24}d{hours % 24:02}h"
            line.add(_glyph(" ↻", " @") + when, "muted")
        else:
            line.add(" " * 7)
    elif show_reset:
        mark = _glyph(" ↻ ", " -> ")
        line.add(mark + clock(reset, "%m-%d %H:%M") if reset else " " * (len(mark) + 11), "muted")


def _quota_note(line, text, room, style="muted", sep="  /  "):
    """Keep each annotation intact when the terminal shrinks."""
    available = room - line.width() - dwidth(text)
    if available > 0:
        line.add((sep if len(sep) <= available else " ") + text, style)


def _quota_forecast(line, room, used, reset, hours, observed, rate, now, *,
                    stale_after=3600, prefer_rate=False):
    """Prefer recent consumption, then a clearly marked average for this window."""
    def note(*choices, style="muted"):
        for text in choices:
            if line.width() + dwidth(text) < room:
                _quota_note(line, text, room, style, "  ")
                return True
        return False

    if reset and now >= reset:
        note("expired")
        return
    age = now - observed if observed else None
    if age is not None and age > stale_after:
        stamp = clock(observed, "%H:%M" if clock(observed, "%F") == clock(now, "%F") else "%m-%d %H:%M")
        as_of = "as of " + stamp
        if room - line.width() < dwidth(as_of) + 11:
            as_of = "@" + stamp
        if not note(as_of, "stale", style="gold"):
            return
        if age >= min(hours * 3600, 86400):
            return
        rate = None
    if used >= 100:
        note("capped", style="bad")
        return
    if not used:
        note("unused", style="muted")
        return

    average = rate is None
    if average and observed and reset and hours:
        elapsed = hours * 3600 - (reset - observed)
        if QUOTA_MIN_SPAN <= elapsed <= hours * 3600:
            rate = used * 3600 / elapsed
    if rate is None:
        note("sampling" if observed else "pending")
        return
    if rate <= 0:
        if prefer_rate:
            note("+0.0%/h  flat", "+0.0%/h", "flat", style="mint")
        else:
            note("flat", style="mint")
        return
    eta = (100 - used) / rate
    remaining = (reset - observed) / 3600 if reset and observed else None
    speed = f"{rate:.1f}%/h" if rate >= 0.1 else f"{rate:.2f}%/h"
    basis = "avg " if average else ""
    arrow = _glyph("→", "->")
    if remaining is not None and eta >= remaining:
        projected = round(used + rate * remaining)
        result = f"{projected}%"
        style = "gold" if projected >= 90 else "mint"
    else:
        # The ETA is anchored at the reading, not the time of the redraw.
        left = max(0, eta - (age or 0) / 3600)
        if left <= 0:
            note("may be capped", "stale", style="gold")
            return
        result = f"{left:.1f}".removesuffix(".0") + "h" if left >= 1 else f"{math.ceil(left * 60)}m"
        style = "bad" if left < 12 else "gold"
    # Keep the hourly rate next to the projection, even in a shared column.
    rate_text = basis + speed if average else "+" + speed
    compact = _glyph("≈", "~") + speed if average else rate_text
    prefixes = [f"{rate_text} {arrow} "]
    if prefer_rate:
        if average:
            prefixes.append(f"{compact} {arrow} ")
        prefixes.append(f"{compact} {arrow}")
    for prefix in prefixes:
        space = room - line.width() - len(prefix) - len(result)
        if space >= 1:
            line.add(" " * min(2, space) + prefix, "muted").add(result, style)
            return
    if prefer_rate and note(rate_text, compact, style=style):
        return
    note(f"{basis}{arrow} {result}", (basis or arrow) + result, style=style)


def _quota_rows(left, right, split):
    """Keep labels, meters and reset times on shared column boundaries."""
    def column(items):
        label_width = max((label.width() for label, _ in items), default=0)
        lines = []
        for label, body in items:
            line = Line()
            line.spans.extend(label.spans)
            line.pad(label_width + 1)
            line.spans.extend(body.spans)
            lines.append(line)
        return lines

    if split is not None:
        a, b = column(left), column(right)
        lines = []
        for i in range(max(len(a), len(b))):
            row = Line()
            if i < len(a):
                row.spans.extend(a[i].spans)
            if i < len(b):
                row.pad(split).add(f" {G.v} ", "grid")
                row.spans.extend(b[i].spans)
            lines.append(row)
        return lines
    return column(left + right)


def _money(usd, partial=False):
    if usd is None:
        return _ui("未计价", "unpriced") if partial else "-"
    amount = "<$0.01" if 0 < usd < 0.005 else f"${usd:,.2f}"
    return amount + ("+?" if partial else "")


def _cash(day):
    return _money(day.usd, day.partial)


def _period_clock(start, now, short=False):
    zone = datetime.fromtimestamp(now).astimezone().strftime("%z")
    fmt = "%m/%d" if short else "%Y/%m/%d"
    return (f"{start.strftime(fmt)} 00:00 " + _glyph("→", "->") +
            f" {clock(now, '%m/%d %H:%M')}  UTC{zone[:3]}:{zone[3:]}")


def _scope_start(sessions):
    dates = (first_usage_ts(s) for s in sessions)
    return min((stamp for stamp in dates if stamp is not None), default=None)


def _section(label, size, note="", color="ice"):
    line = Line().add(G.gutter + " " + label, color)
    if note and line.width() + 2 + dwidth(note) <= size:
        line.pad(size - dwidth(note)).add(note, "muted")
    return line.fit(size)


def _paired(left, right, width, ratio=0.54, threshold=106):
    if width < threshold:
        return [*left(width), Line(), *right(width)]
    lw = int((width - 5) * ratio)
    rw = width - 5 - lw
    a, b = left(lw), right(rw)
    lines = []
    for i in range(max(len(a), len(b))):
        line = a[i] if i < len(a) else Line()
        line.fit(lw).pad(lw).add(f"  {G.v}  ", "grid")
        if i < len(b):
            line.spans.extend(b[i].fit(rw).spans)
        lines.append(line)
    return lines


def _percent(n, d):
    return f"{100 * n / d:.1f}%" if d else "-"


_SPEND_COLORS = {"codex": "ice", "agy": "mint", "reclaude": "iris", "opclaude": "gold"}


def _segments(line, items, width, scale):
    """Allocate bar cells at cumulative boundaries to avoid rounding inflation."""
    used, total = 0, 0
    for amount, style in items:
        total += amount or 0
        stop = min(width, round(width * total / scale)) if scale else 0
        if stop > used:
            line.add(G.block * (stop - used), style)
            used = stop
    if not used and total and width:
        line.add(_glyph("▏", "."), next(style for amount, style in items if amount))
        used = 1
    line.add(G.h * (width - used), "grid")
    return line


def _summary_tiles(today, yesterday, period, peak, days, n, width):
    """Use the same positions for labels, primary values and secondary figures."""
    dated = [(today, _ui("今日", "Today"), "ice"), (yesterday, _ui("昨日", "Yesterday"), "mint")]
    tiles = [(f"{label}  {item.date:%m/%d}", _cash(item),
              (f"{item.requests:,} " + _ui("次请求", "requests") if item.requests else _ui("无请求明细", "No request data")),
              color) for item, label, color in dated]
    if n > 1:
        tiles.append((_ui(f"近 {n} 天", f"Last {n}d"), _cash(period),
                      _ui(f"{days} 天有记录", f"{days} active days"), "iris"))
    if peak and n > 1 and width >= 82:
        tiles.append((_ui("单日最高", "Peak day"), _cash(peak), peak.date.strftime("%Y/%m/%d"), "gold"))
    if width >= 105:
        tiles.append((_ui("总用量", "Tokens"), num(period.tokens),
                      _ui("缓存命中 ", "Hit ") + _percent(period.cached, period.input), "ice"))
    if width < 56:
        lines = []
        for label, value, _, color in tiles:
            line = Line().add(G.gutter + " " + label, color)
            lines.append(line.pad(width - dwidth(value)).add(value, color))
        return lines
    lines = [Line() for _ in range(3)]
    for i, (label, value, note, color) in enumerate(tiles):
        left = i * (width + 2) // len(tiles)
        size = (i + 1) * (width + 2) // len(tiles) - left - 2
        for line, text, style in zip(lines, (label, value, note), ("tile_label", "tile_" + color, "tile_hint")):
            line.pad(left).add(G.gutter, color).add(" " + clipw(text, size - 2), style)
            line.pad(left + size, "tile_hint")
    return lines


def _day_list(days, selected, width, scale, offset, count):
    """Newest first. The full period shares a single dollar scale, including on page changes."""
    page = f"{offset + 1}-{offset + len(days)} / {count}" if count > len(days) else _ui("美元估算", "est. USD")
    result = [_section(_ui("每日开销", "Daily spend"), width, page)]
    price_w = max(12, max(dwidth(_cash(day)) for day in days) + 1)
    spend_x = 14 if width >= 52 else 10
    info_w = 21 if width >= 73 else (11 if width >= 57 else 0)
    bar_w = max(1, width - spend_x - price_w - info_w - 3)
    head = Line().add("  " + _ui("日期", "Date"), "muted")
    head.pad(spend_x + price_w - 3).add("USD", "muted")
    archived_op = any("opclaude" in day.providers for day in days)
    if bar_w >= (34 if archived_op else 25):
        head.add("   ")
        labels = [("codex", "Codex"), ("agy", "Agy"), ("reclaude", "ReClaude")]
        if archived_op:
            labels.append(("opclaude", "OpClaude"))
        for key, label in labels:
            head.add(G.dot, _SPEND_COLORS[key]).add(label + " ", "muted")
    if info_w:
        head.pad(width - info_w)
        if info_w > 11:
            fit_cell(head, _ui("请求", "Req"), 10, "right", "muted")
        fit_cell(head, "Tokens", 11, "right", "muted")
    result.append(head)
    for day in days:
        current = day.date == selected.date
        style = "cursor" if current else "num"
        date = day.date.strftime("%m/%d")
        line = Line().add((_glyph("▸ ", "> ") if current else "  ") + date + " ", style)
        if spend_x >= 14:
            day_name = _ui("周" + "一二三四五六日"[day.date.weekday()], day.date.strftime("%a"))
            line.add(day_name, "ice" if current else "muted")
        line.pad(spend_x)
        fit_cell(line, _cash(day), price_w, "right", "ice" if current else "num")
        line.add("   ")
        items = [(day.providers[k].usd, _SPEND_COLORS.get(k, "gold"))
                 for k in sorted(day.providers, key=lambda k: PROVIDER_ORDER.index(k) if k in PROVIDER_ORDER else 99)]
        _segments(line, items, bar_w, scale)
        if info_w > 11:
            fit_cell(line, f"{day.requests:,}" if day.requests else "-", 10, "right", "muted")
        if info_w:
            fit_cell(line, num(day.tokens) if day.tokens else "-", 11, "right", "num")
        result.append(line)
    return result


def _day_focus(day, width):
    result = [_section(_ui("当日明细", "Day detail"), width, day.date.isoformat(), "mint")]
    line = Line().add("  " + _cash(day), "mint")
    if day.tokens:
        note = f"{day.agents} agents   {num(day.tokens)} tokens"
        if line.width() + len(note) + 2 <= width:
            line.pad(width - len(note)).add(note, "num")
    result.append(line)
    if not day.tokens:
        return result + [Line().add("  " + _ui("此日没有用量记录", "No recorded usage"), "muted")]
    for key in (*PROVIDER_ORDER, *(("opclaude",) if "opclaude" in day.providers else ())):
        item = day.providers.get(key)
        value = _cash(item) if item else "-"
        color = _SPEND_COLORS[key]
        line = Line()
        fit_cell(line, "  " + {"codex":"Codex", "agy":"Antigravity", "reclaude":"ReClaude",
                               "opclaude":"OpClaude"}[key], 15, style=color)
        bar_w = max(1, width - 15 - 14 - (8 if width >= 46 else 0))
        _segments(line, [(item.usd if item else None, color)], bar_w, day.usd)
        if width >= 46:
            share = _percent(item.usd, day.usd) if item and item.usd is not None else "-"
            fit_cell(line, share, 8, "right", "muted")
        fit_cell(line, value, 14, "right", "num")
        result.append(line)
    info = ""
    if day.partial:
        info = _ui(f"  {num(day.unpriced_tokens)} tokens 未计价",
                   f"  {num(day.unpriced_tokens)} tokens unpriced")
    result.append(Line().add(info, "gold"))
    for label, value, style in (
            (_ui("输入 / 输出", "In / out"), f"{num(day.input)} / {num(day.output)}", "num"),
            (_ui("缓存命中率", "Cache hit"), _percent(day.cached, day.input), "mint"),
            (_ui("首笔 / 末笔", "First / last"), f"{clock(day.earliest_ts, '%H:%M')} / {clock(day.latest_ts, '%H:%M')}", "muted")):
        result.append(Line().add("  " + label, "muted").pad(width - len(value)).add(value, style))
    return result


def _hourly_grid(m, days, now, provider="", sessions=None):
    """Local wall-clock hours. Merge repeated DST hours, leave skipped hours blank."""
    grid = {d.date: [0] * 24 for d in days}
    cache = getattr(m, "_frame_cache", None) if sessions is None else None
    cache_key = ("hours", tuple(grid), now // 300, provider)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    sources = m.sessions.values() if sessions is None else sessions
    live = {f"{s.provider}:{s.id or s.path}": s for s in sources}
    saved = m.history.sessions
    begin = datetime.combine(min(grid), datetime.min.time()).timestamp() - 3600
    finish = datetime.combine(max(grid) + timedelta(days=1), datetime.min.time()).timestamp()
    for key in (live.keys() | saved.keys()) if sessions is None else live:
        if provider and not key.startswith(provider + ":"):
            continue
        sess = live.get(key)
        slots = sess.buckets if sess and sess.history_complete else (saved.get(key, {}).get("hourly") or {})
        for stamp, values in slots.items():
            try:
                stamp = int(stamp)
            except (ValueError, TypeError):
                continue
            if not begin <= stamp < finish or stamp > now:
                continue
            local = datetime.fromtimestamp(stamp)
            if local.date() in grid:
                grid[local.date()][local.hour] += sum(values) if isinstance(values, list) else values
    if cache is not None:
        cache[cache_key] = grid
    return grid


def _heatmap(days, grid, selected, now, width):
    max_value = max(max(v) for v in grid.values())
    result = [_section(_ui("活跃时段", "Activity"), width, _ui("每小时 Token 用量", "Tokens per hour"), "iris")]
    step = min(5, (width - 9) // 24)
    tick = 3 if step >= 2 else 4
    ticks = Line().pad(9)
    for x in range(0, 24, tick):
        ticks.add(f"{x:02d}".ljust(step * tick), "muted")
    result.append(ticks)
    local = datetime.fromtimestamp(now)
    for day in days:
        line = Line().add("  " + day.date.strftime("%m/%d") + "  ", "ice" if day.date == selected.date else "muted")
        for hour, value in enumerate(grid[day.date]):
            intensity = math.sqrt(value / max_value) if value and max_value else 0
            level = max(1, min(5, math.ceil(intensity * 5))) if value else 0
            future = day.date == local.date() and hour > local.hour
            glyph = " " if future else (_glyph("·", ".") if not value else _glyph(" ░▒▓██"[level], " .:o#@"[level]))
            line.add(glyph * max(1, step - 1) + (" " if step > 1 else ""), "heat" + str(level))
        result.append(line)
    return result


def _cost_mix(data, width, label):
    result = [_section(_ui("费用构成", "Spend mix"), width, label, "gold")]
    parts = list(zip((_ui("新输入", "New input"), _ui("缓存读取", "Cache read"),
                      _ui("缓存写入", "Cache write"), _ui("输出", "Output")),
                     ("ice", "mint", "gold", "iris"),
                     (max(0, data.input - data.cached - data.write), data.cached, data.write, data.output),
                     data.parts))
    result.append(Line())
    result.append(_segments(Line(), [(p[3], p[1]) for p in parts], width, data.usd))
    result.append(Line())
    token_w = 11 if width >= 52 else 0
    name_w = width - 22 - token_w
    for name, color, tokens, cost in parts:
        line = Line().add(G.dot + " ", color)
        fit_cell(line, name, name_w - 2, style="num")
        if token_w:
            fit_cell(line, num(tokens), token_w, "right", "muted")
        fit_cell(line, _percent(cost, data.usd), 8, "right", color)
        fit_cell(line, _money(cost) if data.usd is not None else "-", 14, "right", "num")
        result.append(line)
    return result


def _models(data, width, label):
    result = [_section(_ui("模型开销", "Model spend"), width, label)]
    choices = [(_ui("请求", "Req"), 10, "requests"), (_ui("新输入", "New input"), 12, "new"),
               (_ui("缓存读取", "Cache read"), 12, "cached"), (_ui("缓存写入", "Write"), 12, "write"),
               (_ui("输出", "Output"), 11, "output"), (_ui("命中率", "Hit"), 10, "hit")]
    if width < 109:
        choices = [c for c in choices if c[2] not in ("new", "write")]
    if width < 86:
        choices = [c for c in choices if c[2] in ("requests", "output")]
    if width < 65:
        choices = []
    share_w = 8 if width >= 52 else 0
    rest = width - 15 - share_w - sum(w for _, w, _ in choices)
    bar_w = max(0, rest - 36)
    name_w = rest - bar_w
    head = Line()
    fit_cell(head, "  " + _ui("模型", "Model"), name_w, style="muted")
    if bar_w:
        head.add(" " * bar_w)
    for title, w, _ in choices:
        fit_cell(head, title, w, "right", "muted")
    if share_w:
        fit_cell(head, _ui("占比", "Share"), 8, "right", "muted")
    result.append(head.add("USD".rjust(15), "muted"))
    models = {}
    for model, item in data.models.items():
        # Normalise the same model's CLI name and provider display name.
        name = price_key(model) if price_key(model).startswith("claude-") else model
        if name == "unknown" and not item.requests:
            name = _ui("历史记录无模型明细", "Legacy / no model")
        models.setdefault(name, DailyCost())._merge(item)
    order = sorted(models.items(), key=lambda kv: (-(kv[1].usd or 0), kv[0]))
    for i, (model, item) in enumerate(order):
        style = ("ice", "mint", "iris", "gold")[i % 4]
        line = Line().add(G.dot + " ", style)
        fit_cell(line, model, name_w - 2, style="num")
        if bar_w:
            _segments(line, [(item.usd, style)], bar_w, data.usd)
        fields = {"requests": f"{item.requests:,}" if item.requests else "-",
                  "new": num(max(0, item.input - item.cached - item.write)), "cached": num(item.cached),
                  "write": num(item.write), "output": num(item.output), "hit": _percent(item.cached, item.input)}
        for _, w, key in choices:
            fit_cell(line, fields[key], w, "right", "muted" if key != "output" else "num")
        if share_w:
            fit_cell(line, _percent(item.usd, data.usd) if item.usd is not None else "-", share_w, "right", "muted")
        fit_cell(line, _cash(item), 15, "right", "gold" if item.partial else "num")
        result.append(line)
    return result


def spend_body(m, now, width, sessions, span, cursor, drill, provider="", scoped=False):
    inner = width - 5
    n = max(1, span // 24)
    scope = sessions if scoped else None
    history = daily_costs(m, now, max(n, 2), provider=provider, sessions=scope)
    days = list(reversed(history[-n:]))
    selected = days[min(max(0, cursor), n - 1)]
    offset = min(max(0, cursor), n - 1) // 7 * 7
    page = days[offset:offset + 7]
    peak = max((day for day in days if day.usd is not None), key=lambda d: d.usd, default=None)
    total = sum_daily_costs(days)
    data = selected if drill else total
    title = selected.date.isoformat() if drill else _ui(f"近 {n} 天", f"Last {n}d") if n > 1 else _ui("今日", "Today")
    label = title + "  " + _cash(data)
    scope_label = _ui("筛选会话", "Filtered") if scoped else PROVIDER_LABEL.get(provider, _ui("全部来源", "All sources"))
    line = Line()
    for k in (1, 7, 30, 90):
        line.add(f"[{k}D]" if n == k else f" {k}D ", "cursor" if n == k else "muted").add(" ")
    line.add(" " + scope_label, "num")
    if drill:
        line.add("  " + selected.date.strftime("%m/%d"), "mint")
    period = _period_clock(days[-1].date, now, short=inner < 83)
    if dwidth(period) > inner:
        period = period.replace(" → ", "→").replace(" -> ", "->").replace("  UTC", " UTC")
    body = [line]
    if line.width() + len(period) + 2 <= inner:
        line.pad(inner - dwidth(period)).add(period, "muted")
    else:
        body.append(Line().add(period, "muted"))
    warnings = []
    if m.pending:
        warnings.append(_ui(f"载入 {m.pending} 个会话", f"Loading {m.pending} sessions"))
    archives = getattr(m, "archives", None)
    if archives and archives.remaining and not scoped:
        warnings.append(_ui(f"补读历史 {archives.total - archives.remaining}/{archives.total}",
                            f"Indexing archives {archives.total - archives.remaining}/{archives.total}"))
    if archives and archives.errors and not scoped:
        warnings.append(_ui(f"{len(archives.errors)} 份历史读取失败", f"{len(archives.errors)} unreadable archives"))
    if m.scan_error:
        warnings.append(m.scan_error)
    if warnings:
        body.append(Line().add("  ".join(warnings), "gold"))
    if total.partial or history[-2].partial:
        warning = Line().add("+? ", "gold").add(_ui("仅含已计价部分", "Priced subtotal only"), "muted")
        if total.partial:
            message = _ui(f"区间内 {num(total.unpriced_tokens)} tokens 缺少报价或明细",
                          f"{num(total.unpriced_tokens)} tokens lack pricing or usage details")
            if warning.width() + 5 + dwidth(message) <= inner:
                warning.add("  /  " + message, "muted")
        body.append(warning)
    if data.parent_model_usd:
        branch = Line().add(_ui("含分支估算 ", "Branch estimate "), "muted")
        branch.add(_money(data.parent_model_usd), "iris")
        note = _ui("  ·  采用分支发起时的父会话模型", "  /  Based on the parent model at fork time")
        if branch.width() + dwidth(note) <= inner:
            branch.add(note, "muted")
        body.append(branch)
    elif not (total.partial or history[-2].partial):
        body.append(Line())
    body.extend(_summary_tiles(history[-1], history[-2], total, peak, sum(bool(d.tokens) for d in days), n, inner))
    body.append(Line())
    body.extend(_paired(lambda w: _day_list(page, selected, w, peak.usd if peak else 0, offset, n),
                        lambda w: _day_focus(selected, w), inner, 0.60, 111))
    body.append(Line())
    grid = _hourly_grid(m, page, now, provider, scope)
    charts = _paired(lambda w: _heatmap(page, grid, selected, now, w),
                     lambda w: _cost_mix(data, w, label), inner, 0.60, 111)
    models = _models(data, inner, label)
    body.extend([*models, Line(), *charts] if drill else [*charts, Line(), *models])
    body.append(Line())
    text = _ui("按本机自然日汇总 · 标准 API 价格估算 · 空白日期无用量记录",
               "Local calendar days  /  Standard API price estimates  /  - means no recorded usage")
    body.append(Line().add(text, "muted"))
    return [panel_row(row, width) for row in body]


def activity_body(m: Monitor, now: float, width: int, sessions: list, span_hours: int = 720) -> list[Line]:
    """History, recent activity and per-session usage with independent time scopes."""
    inner = width - 5
    body: list[Line] = []
    cache = getattr(m, "_frame_cache", {})
    key = ("activity", now // 300, span_hours)
    if key not in cache:
        cache[key] = _stats_snapshot(m, now, list(m.sessions.values()), span_hours)
    hourly, recent, tools, calls = cache[key]
    rates = {id(s): safe_tps(s, now) for s in sessions}
    costs = {id(s): session_cost(s) for s in sessions}
    missing = {id(s) for s in sessions if cost_incomplete(s)}
    running = sum(s.running for s in sessions)
    by_provider = {}
    for s in sessions:
        by_provider.setdefault(s.provider, []).append(s)

    def emit(line: Line) -> None:
        body.append(panel_row(line, width))

    def heading(title, note="", size=inner):
        return _section(title, size, note, "iris")

    def columns(left, right, threshold, ratio=0.5):
        """Stack complete sections on small terminals instead of cropping columns."""
        emit(Line())
        for line in _paired(left, right, inner, ratio, threshold):
            emit(line)

    def plot(data, size, start, end, fmt, style):
        if not any(data):
            return [Line().add(_ui("这段时间没有用量记录", "No tokens recorded in this period"), "muted")]
        return _stats_plot(data, size, 4, start, end, fmt, style)

    def price(group):
        known = [costs[id(s)] for s in group if costs[id(s)] is not None]
        if not known:
            return "-"
        value = sum(known)
        label = f"${value:,.2f}" if value < 10000 else fmt_usd(value)
        return label + ("+?" if any(id(s) in missing for s in group) else "")

    def speed(group):
        values = [rates[id(s)] for s in group if rates[id(s)] is not None]
        return speed_cell(sum(values) if values else None, any(s.running for s in group))[0]

    def tokens(group, key):
        return sum((s.totals or {}).get(key) or 0 for s in group)

    def caption(items, size):
        line = Line()
        for label, value, style in items:
            if line.width() + dwidth(label) + dwidth(value) + (4 if line.spans else 1) > size:
                break
            if line.spans:
                line.add("   ")
            line.add(label + " ", "muted").add(value, style)
        return line

    note = _ui(f"{running} 运行中  /  {len(sessions)} 个会话", f"{running} running / {len(sessions)} in view")
    if missing:
        note += _ui(f"   {len(missing)} 未计价", f"   {len(missing)} unpriced")
    start = _scope_start(sessions)
    since = _ui(f"  {clock(start, '%Y/%m/%d')} 起", f" since {clock(start, '%Y-%m-%d')}") if start else ""
    emit(heading(_ui("会话累计", "Sessions") + since, note))
    metrics = [
        ("Lifetime USD", price(sessions), "", "gold" if missing else "iris"),
        (_ui("输出 tok/s", "Out tok/s"), speed(sessions), "", "ice"),
        (_ui("输入", "Input"), num(tokens(sessions, "input_tokens")), "", "ice"),
        (_ui("缓存命中", "Cache hit"), _percent(tokens(sessions, "cached_input_tokens"), tokens(sessions, "input_tokens")), "", "mint"),
        (_ui("输出", "Output"), num(tokens(sessions, "output_tokens")), "", "gold"),
    ]
    if inner < 67:
        metrics.pop(2)
    if inner < 52:
        metrics.pop(2)
    for line in _overview_tiles(metrics, inner):
        emit(line)

    # The history includes archived sessions. Only this chart follows the h key.
    emit(Line())
    span = f"{span_hours}h" if span_hours < 48 else f"{span_hours // 24}d"
    volumes = [sum(cell) for cell in hourly]
    out, cache, fresh, write = map(sum, zip(*hourly))
    emit(heading(_ui(f"全部来源  /  最近 {span}", f"All sources / rolling {span}"),
                 f"{num(sum(volumes))} tokens" + _ui("  /  按小时", "   hourly")))
    pending = m.pending
    if pending or m.scan_error:
        emit(Line().add(m.scan_error or _ui(f"正在读取 {pending} 个会话，合计会随之更新",
                                            f"Scanning {pending} sessions, totals may change"), "gold"))
    hour = int(now // 3600) * 3600
    for line in plot(volumes, inner, hour - (span_hours - 1) * 3600, hour, num, "ice"):
        emit(line)
    emit(caption([(_ui("缓存命中", "Cache hit"), _percent(cache, cache + fresh + write), "mint"), (_ui("输出", "Out"), num(out), "iris"),
                  (_ui("新输入", "New"), num(fresh), "num"), (_ui("缓存写入", "Write"), num(write), "gold"), (_ui("缓存读取", "Cache read"), num(cache), "mint"),
                  (_ui("每小时峰值", "Peak/h"), num(max(volumes)), "ice")], inner))

    def throughput(size):
        data = [cell[0] / 300 for cell in recent]
        end = int(now // 300) * 300
        result = [heading(_ui("输出速度  /  6h", "Output / 6h"), _ui("tok/s  /  每 5 分钟", "tok/s   full 5m intervals"), size)]
        result.extend(plot(data, size, end - 6 * 3600, end, lambda x: f"{x:.1f}", "iris"))
        result.append(caption([(_ui("近 5 分钟", "Last 5m"), f"{data[-1]:.1f}", "num"),
                               (_ui("1h 均值", "Avg 1h"), f"{sum(data[-12:]) / 12:.1f}", "ice"),
                               (_ui("峰值", "Peak"), f"{max(data):.1f}", "iris")], size))
        return result

    def mix(size):
        totals = list(map(sum, zip(*recent)))
        total = sum(totals)
        result = [heading(_ui("用量构成  /  6h", "Token mix / 6h"), f"{num(total)} tokens" + _ui("  /  每 5 分钟", "   full 5m intervals"), size)]
        for index, label, style in ((1, _ui("缓存读取", "Cache read"), "mint"),
                                    (2, _ui("新输入", "New input"), "ice"),
                                    (3, _ui("缓存写入", "Cache write"), "gold"),
                                    (0, _ui("输出", "Output"), "iris")):
            value = totals[index]
            bar_w = max(1, size - 30)
            line = Line().add(pad(label, 13), "muted")
            _segments(line, [(value, style)], bar_w, total).add(_percent(value, total).rjust(7), style)
            result.append(line.add(num(value).rjust(10), "num"))
        for exclude, label, style in ((False, _ui("累计用量", "Cumulative"), "ice"),
                                      (True, _ui("扣除缓存读取", "Excl. reads"), "iris")):
            values = []
            current = 0
            for cell in recent:
                current += sum(cell) - (cell[1] if exclude else 0)
                values.append(current)
            size_b = max(1, size - 23)
            # Sample the right edge of each column so the final total is visible.
            scale = (len(G.spark) - 1) / (current or 1)
            points = (values[((x + 1) * len(values) - 1) // size_b] for x in range(size_b))
            chart = "".join(G.spark[round(v * scale)] for v in points)
            line = Line().add(pad(label, 13), "muted").add(chart, style)
            result.append(line.add(num(current).rjust(10), "num"))
        return result

    columns(throughput, mix, 111)

    def table(name, name_style, fields, size):
        line = Line()
        fit_cell(line, name, size - sum(w for _, w, _ in fields), style=name_style)
        for value, col_w, style in fields:
            fit_cell(line, value, col_w, "right", style)
        return line

    def table_head(name, fields, size):
        labels = {"Agents": "会话", "Run": "活跃", "Tok/s": "tok/s", "Output": "输出", "Out": "输出",
                  "Est. cost": "预估费用", "Hit": "命中率", "Input": "输入", "Tools": "工具", "Ctx": "上下文"}
        return table(name, "muted", [(_ui(labels[key], key), w, "muted") for key, w in fields], size)

    if sessions:
        emit(Line())
        emit(heading(_ui("服务商", "Providers"), _ui("已载入会话", "loaded sessions")))
        fields = [("Agents", 7), ("Run", 5), ("Tok/s", 8), ("Output", 10), ("Est. cost", 13)]
        if inner < 55:
            fields = [("Run", 5), ("Tok/s", 8), ("Est. cost", 12)]
        if inner >= 68:
            fields.insert(-1, ("Hit", 9))
        if inner >= 80:
            fields.insert(3, ("Input", 11))
        if inner >= 90:
            fields.insert(-1, ("Tools", 9))
        # Use spare horizontal space for an output-share comparison.
        share_w = inner - 94 if inner >= 119 else 0
        field_w = inner - share_w
        total_out = tokens(sessions, "output_tokens")
        head = table_head(_ui("来源", "Provider"), fields, field_w)
        if share_w:
            head.add(_ui("    输出占比", "    Output share"), "muted")
        emit(head)
        for prov in sorted(by_provider, key=lambda p: PROVIDER_ORDER.index(p) if p in PROVIDER_ORDER else 99):
            group = by_provider[prov]
            values = {
                "Agents": (str(len(group)), "num"), "Run": (str(sum(s.running for s in group)), "mint"),
                "Tok/s": (speed(group), "ice"), "Input": (num(tokens(group, "input_tokens")), "num"),
                "Hit": (_percent(tokens(group, "cached_input_tokens"), tokens(group, "input_tokens")), "mint"),
                "Output": (num(tokens(group, "output_tokens")), "iris"),
                "Tools": (num(sum(calls[id(s)] for s in group)), "muted"), "Est. cost": (price(group), "num"),
            }
            style = _SPEND_COLORS.get(prov, "ice")
            line = table(PROVIDER_LABEL.get(prov, prov), style,
                         [(values[k][0], w, values[k][1]) for k, w in fields], field_w)
            if share_w:
                value = tokens(group, "output_tokens")
                bar_w = share_w - 12
                _segments(line.add("    "), [(value, style)], bar_w, total_out)
                line.add(_percent(value, total_out).rjust(8), "num")
            emit(line)

    def agents(size):
        result = [heading(_ui("会话输出排名", "Agents by output"), _ui("已载入会话  /  仅自身", "loaded / own usage"), size)]
        fields = [("Out", 10), ("Hit", 8), ("Est. cost", 13)]
        if size < 46:
            fields.pop(1)
        if size >= 60:
            fields.insert(-1, ("Ctx", 8))
        if size >= 70:
            fields.insert(-1, ("Tools", 8))
        result.append(table_head(_ui("会话", "Agent"), fields, size))
        for s in sorted(sessions, key=lambda a: (a.totals or {}).get("output_tokens") or 0, reverse=True)[:12]:
            hit, ctx = s.cache_pct(), s.ctx_pct()
            metrics = {"Out": (num((s.totals or {}).get("output_tokens") or 0), "iris"),
                       "Hit": (f"{hit:.0f}%" if hit is not None else "-", "mint"),
                       "Ctx": (f"{ctx:.0f}%" if ctx is not None else "-", "muted"),
                       "Tools": (num(calls[id(s)]), "muted"), "Est. cost": (price([s]), "num")}
            tag, style = PROVIDER_TAG.get(s.provider, (s.provider[:2], "ice"))
            name = tag + "  " + " ".join(s.name().split())
            result.append(table(name, style, [(metrics[k][0], w, metrics[k][1]) for k, w in fields], size))
        return result

    def tool_bars(size):
        total = sum(tools.values())
        result = [heading(_ui("工具调用  /  全部历史", "Tools / all time"), f"{total:,}" + _ui(" 次", " calls"), size)]
        if not total:
            return result + [Line().add(_ui("暂无调用记录", "No calls recorded"), "muted")]
        top = tools.most_common(10)
        name_w = min(26, size // 3)
        count_w = max(9, len(f"{top[0][1]:,}") + 1)
        bar_w = max(1, size - name_w - count_w - 8)
        for name, count in top:
            line = Line()
            fit_cell(line, name, name_w - 1, style="num")
            line.add(" ")
            _segments(line, [(count, "ice")], bar_w, top[0][1])
            line.add(_percent(count, total).rjust(8), "mint")
            result.append(line.add(f"{count:,}".rjust(count_w), "num"))
        return result

    if sessions:
        columns(agents, tool_bars, 111, 0.57)
    else:
        emit(Line())
        for line in tool_bars(inner):
            emit(line)
    return body


def _activity_bar(session, now, width, descendants=()):
    """Show ten minutes of recorded work, with the newest cell on the right."""
    since = now - 600
    palette = {
        "think": (G.t_think, "accent", _ui("思考", "thinking")),
        "tool": (G.t_exec, "ok", _ui("工具", "tool")),
        "msg": (G.t_msg, "warn", _ui("消息", "message")),
        "agent": (G.t_agent, "sub", _ui("子代理", "subagent")),
    }
    legend = Line()
    for symbol, style, label in palette.values():
        legend.add(f"  {symbol} {label}", style)
    line = Line().add(pad(_ui("轨迹", "history"), 8), "muted")
    line.add(clock(since, "%H:%M") + " ", "muted")
    end = " " + clock(now, "%H:%M")
    size = width - line.width() - len(end)
    show_legend = size - legend.width() >= 24
    if show_legend:
        size -= legend.width()
    size = max(1, size)
    cells = [None] * size

    def paint(s, child=False):
        for start, finish, kind in s.timeline:
            if (kind not in palette or not _event_epoch(start) or not _event_epoch(finish)
                    or finish <= since or start > now or finish < start):
                continue
            first = min(size - 1, int((max(start, since) - since) * size / 600))
            last = min(size - 1, int((min(finish, now) - since) * size / 600))
            cells[first:last + 1] = ["agent" if child else kind] * (last - first + 1)

    # Keep direct activity readable where multiple branches overlap.
    for child in descendants:
        if not child.last_event or child.last_event >= since:
            paint(child, child=True)
    paint(session)
    for kind, run in groupby(cells):
        symbol, style, _ = palette[kind] if kind else (G.h, "grid", "")
        line.add(symbol * sum(1 for _ in run), style)
    line.add(end, "muted")
    if show_legend:
        line.spans.extend(legend.spans)
    return line


def detail_body(m: Monitor, s, now: float, width: int, rows: list, family=None,
                child_limit=CHILD_BATCH) -> list[Line]:
    """Full, scrollable detail view for one agent."""
    body: list[Line] = []
    inner = width - 5
    proc = m.processes.get(s.id)
    pane = m.pane_for(s)
    _, pstyle = PROVIDER_TAG.get(getattr(s, "provider", "codex"), ("cx", "p_codex"))

    def row(content: Line) -> None:
        body.append(panel_row(content, width))

    def kv(label: str, build) -> None:
        content = Line()
        content.add(pad(label, 9), "dim")
        build(content)
        if content.width() > 9:
            row(content)

    level, icon, label = state_cell(s, now)
    def with_state(c: Line) -> None:
        c.add(f"{icon} ", level).add(label, level)
        if s.running and s.turn_start:
            c.add(f"   turn {short_age(now - s.turn_start)}", "dim")
        if _event_epoch(s.first_ts) is not None:
            c.add(f"   started {clock(s.first_ts, '%m-%d %H:%M')} ({short_age(now - s.first_ts)} ago)", "dim")
    kv("state", with_state)

    def with_where(c: Line) -> None:
        if pane:
            c.add(pane, "accent")
            if proc.get("tty_path"):
                c.add(f" · {proc['tty_path']}", "dim")
            if proc.get("pid"):
                c.add(f" · pid {proc['pid']}", "dim")
            c.add("   enter jumps here", "dim")
        elif proc.get("tty_path"):
            c.add(proc["tty_path"], "num")
            if proc.get("pid"):
                c.add(f" · pid {proc['pid']}", "dim")
            c.add("   outside tmux", "dim")
        else:
            c.add("no terminal", "dim")
            c.add("   headless / driven by another agent" if (getattr(s, "origin", "") or "") == "exec" else "   detached session", "dim")
    kv("where", with_where)

    def with_resume(c: Line) -> None:
        cmd = resume_hint(s)
        if getattr(s, "provider", "codex") != "codex" and s.cwd:
            cmd = f"cd {s.cwd} && {cmd}"
        c.add(clip(cmd, inner - 12), "accent")
    kv("resume", with_resume)

    def with_cwd(c: Line) -> None:
        c.add(clipw(s.cwd or "?", inner - 20), "num")
        if s.id:
            c.add("  " + s.id[:8], "dim")
    kv("cwd", with_cwd)

    def with_started(c: Line) -> None:
        if _event_epoch(s.first_ts) is not None:
            c.add(clock(s.first_ts, "%Y-%m-%d %H:%M"), "num")
            c.add(f" · {short_age(now - s.first_ts)} old", "dim")
        else:
            c.add("-", "dim")
    kv("started", with_started)

    def with_model(c: Line) -> None:
        c.add(display_model(s), "num")
        if s.effort:
            c.add(f" · {s.effort}", "accent")
        if s.ctx_tokens:
            pct = s.ctx_pct()
            c.add("   ctx ", "dim")
            if pct is None:
                c.add(f"{num(s.ctx_tokens)} (window unknown)", "num")
            else:
                bar, style = meter(pct, 14)
                c.add(bar, style)
                c.add(f" {num(s.ctx_tokens)}/{num(s.ctx_window)}", "num")
            note = getattr(s, "ctx_window_note", None)
            if note and s.ctx_pct() is not None:
                c.add(f" ({note})", "dim")
            peak = getattr(s, "peak_ctx", 0)
            if peak and s.ctx_window:
                c.add(f" · peak {num(peak)}", "dim")
    kv("model", with_model)

    tot = s.totals or {}

    def with_tokens(c: Line) -> None:
        if getattr(s, "provider", "codex") == "codex":
            c.add(f"in {num(tot.get('input_tokens'))}", "num")
            c.add(f" · cached {num(tot.get('cached_input_tokens'))}", "dim")
            c.add(f" · out {num(tot.get('output_tokens'))}", "num")
            c.add(f" · reasoning {num(tot.get('reasoning_output_tokens'))}", "dim")
        else:
            c.add(f"prompt {num(getattr(s, 'prompt_tokens', 0))}", "num")
            if getattr(s, "provider", "") != "agy":
                c.add(f" · cache read {num(getattr(s, 'cached_tokens', 0))}", "dim")
                c.add(f" · cache write {num(getattr(s, 'cache_write_tokens', 0))}", "dim")
            c.add(f" · out {num(tot.get('output_tokens'))}", "num")
    kv("tokens", with_tokens)
    kv("own cost", lambda c: add_cost_line(c, s))
    if family and family.count > 1:
        kv("tree", lambda c: add_family_line(c, family))

    def with_cache(c: Line) -> None:
        pct = s.cache_pct()
        if pct is None:
            c.add("no cache data yet", "dim")
            return
        style = "ok" if pct >= 80 else ("warn" if pct >= 50 else "bad")
        c.add(f"hit {pct:5.1f}%", style)
        c.add(f" · prompt {num(getattr(s, 'prompt_tokens', 0))}", "dim")
        c.add(f" · read {num(getattr(s, 'cached_tokens', 0))}", "num")
        if getattr(s, "cache_write_tokens", 0):
            c.add(f" · write {num(s.cache_write_tokens)}", "dim")
        if s.last_cache_pct is not None:
            c.add(f" · last step {s.last_cache_pct:.0f}%", "dim")
    kv("cache", with_cache)

    def with_work(c: Line) -> None:
        c.add(f"step {s.steps + getattr(s, 'bf_steps', 0)}", "num")
        c.add(f" · exec {s.tools}", "dim")
        c.add(f" · turns {s.turns}", "dim")
        if s.last_event:
            c.add(f" · last event {short_age(now - s.last_event)} ago", "dim")
        if s.errors:
            c.add(f" · errors {len(s.errors)}", "bad")
    kv("work", with_work)

    def with_policy(c: Line) -> None:
        if s.approval or s.sandbox:
            c.add(s.approval or "default", "num")
            c.add(" · sandbox ", "dim")
            c.add(s.sandbox or "default", "num")
        if s.network is not None:
            c.add(" · net ", "dim")
            c.add("on" if s.network else "off", "ok" if s.network else "dim")
        if s.reviewer:
            c.add(" · reviewer ", "dim")
            c.add(s.reviewer, "num")
    kv("policy", with_policy)

    speed, speed_stale = display_tps(s, now)
    def with_speed(c: Line) -> None:
        if speed and not speed_stale:
            c.add(f"{speed:5.1f}", "ok")
            c.add(" tok/s now", "dim")
        elif speed:
            c.add(f"{speed:5.1f}", "dim")
            c.add(f" tok/s (last, {short_age(now - s.last_tps_ts)} ago)", "dim")
        else:
            c.add("    -", "dim")
            c.add(" tok/s (waiting)" if s.running else " tok/s (idle)", "dim")
        if s.step_tps and speed:
            c.add(f" · step {s.step_tps:.1f}", "dim")
        if s.last_turn.get("tps"):
            c.add(f" · last turn {s.last_turn['tps']:.1f}", "dim")
        if s.bytes_per_s:
            c.add(f" · write {s.bytes_per_s / 1024:.1f} KB/s", "dim")
    kv("speed", with_speed)

    row(_activity_bar(s, now, inner))

    if s.last_prompt:
        row(Line().add(" "))
        row(Line().add(" ").add(pad("prompt", 9), "dim").add(clip(getattr(s, "last_prompt_ts") and clock(s.last_prompt_ts, "%H:%M") or "", 6), "dim"))
        for ln in wrapw(s.last_prompt, inner - 2, 10):
            row(Line().add(" ").add(ln, ""))
    if s.replies:
        ts, text = s.replies[-1]
        row(Line().add(" "))
        row(Line().add(" ").add(pad("reply", 9), "dim").add(clock(ts, "%H:%M"), "dim"))
        for ln in wrapw(text, inner - 2, 6):
            row(Line().add(" ").add(ln, ""))

    kids = [c for c in rows if c[1].parent == s.id]
    if kids:
        row(Line().add(" "))
        count = min(len(kids), child_limit)
        title = Line().add(" ").add(_ui("子代理", "Subagents"), "iris").add(f"  {count}/{len(kids)}", "muted")
        if count < len(kids):
            title.add("   ] ", "ice").add(_ui("再显示", "more"), "muted")
        if count > CHILD_BATCH:
            title.add("   [ ", "ice").add(_ui("收起一批", "fewer"), "muted")
        row(title)
        for _, kid, _p in kids[:count]:
            klevel, kicon, klabel = state_cell(kid, now)
            kt, speed_style = speed_cell(safe_tps(kid, now), kid.running)
            content = Line().add("   ")
            content.add(f"{kicon} ", klevel)
            content.add(pad(clip(kid.name(), 22), 23), "sub")
            content.add(pad(clip(klabel, 18), 19), klevel)
            content.add(f"{num((kid.totals or {}).get('output_tokens')):>7}", "num")
            content.add(" out", "dim")
            content.add(f"{kt:>7}", speed_style)
            content.add(" t/s", "dim")
            pct = kid.ctx_pct()
            if pct is not None:
                bar, style = meter(pct, 8)
                content.add("  ")
                content.add(bar, style)
                content.add(f" {pct:3.0f}%", "dim")
            row(content)

    if s.events:
        row(Line().add(" "))
        row(Line().add(" ").add(f"recent ({len(s.events)})", "dim"))
        for ts, glyph, text in list(s.events)[-40:]:
            name = ICON_NAME.get(glyph, "idle")
            icon2 = G.icons.get(name, ".")
            content = Line().add(" ")
            content.add(clock(ts) + " ", "dim")
            content.add(f"{icon2} ", "ok" if name == "tool" else "accent")
            content.add(clip(text, inner - 12), "dim")
            row(content)

    if s.errors:
        row(Line().add(" "))
        for ts, err in s.errors:
            row(Line().add(" ").add(f"! {clock(ts)} {clip(err, inner - 14)}", "bad"))

    return body


def _agent_preview(m, s, family, more, now, width, body_rows, activity):
    """A bounded preview below the list. The full transcript and metrics live in d."""
    style = PROVIDER_TAG.get(s.provider, ("cx", "p_codex"))[1]
    hint = _ui("d 详情", "d details")
    if width >= 64:
        kind = _ui("子代理", "subagent") if s.parent else _ui("根会话", "root")
        hint = kind + "  /  " + hint
    title = Line().add(G.gutter + " ", "iris").add(" ".join(s.name().split()), style)
    title_room = width - dwidth(hint) - 9
    if title.width() + dwidth(model_badge(s)) + 5 <= title_room:
        title.add("  /  " + model_badge(s), "muted")
    title.fit(title_room)
    card = [panel_top(title, hint, width)]

    def row(label):
        return Line().add(pad(label, 8), "muted")

    if family.count > 1:
        cost = row(_ui("树合计", "tree"))
        if width < 80:
            speed, color = speed_cell(family.tps, family.running)
            cost.add(family.cost_text(), "gold" if family.partial else "num")
            cost.add(f"  {speed} tok/s", color)
        else:
            add_family_line(cost, family)
            own = _money(session_cost(s), cost_incomplete(s))
            note = _ui(f"  /  自身 {own}", f"  /  own {own}")
            if cost.width() + dwidth(note) <= width - 5:
                cost.add(note, "muted")
    else:
        cost = row(_ui("自身", "own"))
        add_cost_line(cost, s)
    card.append(panel_row(cost, width))

    if more:
        progress = row(_ui("子代理", "agents"))
        progress.add(_ui(f"已显示 {more.limit}/{more.total}  ", f"{more.limit}/{more.total} shown  "), "ice")
        _segments(progress, [(more.limit, "mint")], min(32, width // 4), more.total)
        progress.add(_ui(f"  还剩 {more.total - more.limit} 个", f"  {more.total - more.limit} remaining"), "muted")
    else:
        level, icon, label = state_cell(s, now)
        progress = row(_ui("状态", "state")).add(f"{icon} {label}", level)
        if s.errors:
            progress.add(_ui(f"  /  错误 {len(s.errors)}", f"  /  errors {len(s.errors)}"), "bad")
        fields = [(_ui("步骤", "steps"), s.steps + getattr(s, "bf_steps", 0)),
                  (_ui("工具", "tools"), s.tools), (_ui("轮次", "turns"), s.turns)]
        if _event_epoch(s.first_ts) is not None:
            fields.append((_ui("开始", "started"), clock(s.first_ts, "%m-%d %H:%M")))
        for name, value in fields:
            field = f"  /  {name} {value}"
            if progress.width() + dwidth(field) > width - 5:
                break
            progress.add(field, "muted")
    card.append(panel_row(progress, width))
    card.append(panel_row(activity, width))

    if body_rows >= 3:
        where = row(_ui("终端", "where"))
        pane = m.pane_for(s)
        if pane:
            where.add(pane, "ice")
            if m.processes.get(s.id).get("guess"):
                where.add(_ui("  按目录匹配", "  matched by cwd"), "gold")
            if not more:
                where.add(_ui("  Enter 跳转", "  Enter to jump"), "muted")
        elif s.running or more:
            where.add(_ui("未连接终端", "no attached terminal"), "muted")
        else:
            where.add(_ui("Enter 恢复", "Enter to resume"), "ice")
        if s.id:
            where.add("  /  " + s.id[:8], "muted")
        if s.cwd:
            where.add("  /  " + s.cwd, "num")
        card.append(panel_row(where, width))

    if body_rows >= 4:
        if s.last_prompt:
            last = row(_ui("指令", "prompt")).add(clip(s.last_prompt[:2 * width], width - 13), "num")
        elif s.events:
            stamp, _, message = s.events[-1]
            last = row(_ui("最近", "latest")).add(clock(stamp) + "  ", "muted").add(clip(message, width - 23), "num")
        else:
            last = row(_ui("模型", "model")).add(display_model(s), "num")
            if s.effort:
                last.add("  /  " + s.effort, "ice")
        card.append(panel_row(last, width))
    card.append(panel_bottom(width))
    return card


def render(
    m: Monitor,
    now: float,
    width: int,
    height: int,
    selected: int,
    rows: list[tuple[int, Session, str]],
    paused: bool,
    interval: float = 1.5,
    flash: str = "",
    expand_all: bool = False,
    expand_ids: set[str] | None = None,
    frozen_at: float = 0.0,
    detail: bool = False,
    detail_scroll: int = 0,
    stats: bool = False,
    stats_scroll: int = 0,
    stats_span: int = 168,
    row_limit: int = 30,
    total_rows: int = 0,
    prov_filter: str = "",
    filter_text: str = "",
    focus_name: str = "",
    summary_rows: list | None = None,
    day_cursor: int = 0,
    day_drill: bool = False,
    activity: bool = False,
    *,
    shown: list | None = None,
    child_limits: dict[str, int] | None = None,
    list_scroll: int | None = None,
) -> tuple[list[Line], int, int]:
    if width < 40 or height < 10:
        return [Line().add("Resize to at least 40x10", "warn").fit(max(0, width - 1))], 0, 0
    out: list[Line] = []
    rows = rows or []
    if shown is None:
        shown = visible_rows(rows, expand_all, expand_ids, child_limits)
    if stats:
        all_sessions = [s for _, s, _ in (rows if summary_rows is None else summary_rows)]
        if activity:
            body = activity_body(m, now, width, all_sessions, stats_span)
        else:
            body = spend_body(m, now, width, all_sessions, stats_span, day_cursor, day_drill,
                              prov_filter, bool(filter_text or focus_name))
        view = max(3, height - 4)
        top = max(0, min(stats_scroll, max(0, len(body) - view)))
        status = (f"{top+1}-{min(top+view, len(body))}/{len(body)}  " if len(body) > view else "")
        status += f"{clock(now)}" + (f"  /  {HOST}" if width >= 70 else "")
        out = [_dashboard_top(2 if activity else 1, status, width, paused)]
        out.extend(body[top : top + view])
        out.append(panel_bottom(width))
        actions = [("s", _ui("返回", "back")), ("h", _ui("周期", "range"))]
        if not activity:
            actions += [(_glyph("↑↓", "Up/Dn"), _ui("选日", "day")),
                        ("Enter", _ui("区间汇总", "period") if day_drill else _ui("按日分析", "drill")),
                        ("[ ]", _ui("翻周", "week"))]
        actions += [("Tab", _ui("费用", "spend") if activity else _ui("活动", "activity")),
                    ("j/k", _ui("滚动", "scroll")), ("PgUp/Dn", _ui("翻页", "page")), ("q", _ui("退出", "quit"))]
        out.append(_key_legend(actions, width))
        return out, len(shown), top

    totals = subtree_totals(rows, now)
    current = shown[min(selected, len(shown) - 1)][1] if shown else None
    more = current if isinstance(current, MoreChildren) else None
    if more:
        current = next(s for _, s, _ in rows if row_id(s) == more.parent)
    if detail and shown:
        s = current
        _, pstyle = PROVIDER_TAG.get(getattr(s, "provider", "codex"), ("cx", "p_codex"))
        body = detail_body(m, s, now, width, rows, totals[row_id(s)],
                           (child_limits or {}).get(row_id(s), CHILD_BATCH))
        view = max(3, height - 4)
        top = max(0, min(detail_scroll, max(0, len(body) - view)))
        first = top + 1
        last = min(len(body), top + view)
        out = [
            panel_top(
                Line().add(s.name(), pstyle),
                f"detail {first}-{last}/{len(body)} · provider {getattr(s, 'provider', 'codex')}",
                width,
            )
        ]
        out.extend(body[top : top + view])
        out.append(panel_bottom(width))
        actions = [("d/Esc", _ui("返回", "back")), ("j/k", _ui("滚动", "scroll"))]
        if sum(kid.parent == s.id for _, kid, _ in rows) > CHILD_BATCH:
            actions.append(("[ ]", _ui("子代理收起/更多", "fewer/more agents")))
        actions.extend([("g/G", _ui("首尾", "top/bottom")), ("Enter", _ui("跳转/恢复", "jump/resume")),
                        ("q", _ui("退出", "quit"))])
        out.append(_key_legend(actions, width))
        return out, len(shown), top

    # Aggregates cover the whole current view (every provider/text filter result),
    # including subagents hidden by a collapsed root or the row budget.
    view = rows if summary_rows is None else summary_rows
    running = [s for _, s, _ in view if s.running]
    rates = [r for s in running if (r := safe_tps(s, now)) is not None]
    total_tps = sum(rates)

    # ---- header panel -----------------------------------------------------
    clock_at = frozen_at if (paused and frozen_at) else now
    stamp = clock(clock_at, "%m/%d %H:%M:%S" if width >= 80 else "%H:%M:%S")
    shown_roots = sum(1 for depth, _s, _p in shown if depth == 0)
    status = [f"{shown_roots}/{total_rows or shown_roots}" + _ui(" 根会话", " roots")]
    if prov_filter:
        status.append(PROVIDER_LABEL.get(prov_filter, prov_filter))
    if filter_text:
        status.append(f"/{filter_text}")
    if focus_name:
        status.append(_ui("聚焦 ", "focus ") + focus_name)
    status.append(stamp)
    if width >= 80:
        status.extend([f"{interval:.1f}s", HOST])
    out.append(_dashboard_top(0, "  /  ".join(status), width, paused))

    prompt_total = sum(getattr(s, "prompt_tokens", 0) for _, s, _ in view)
    cached_total = sum(getattr(s, "cached_tokens", 0) for _, s, _ in view)
    mix: dict[str, int] = {}
    for _, s, _ in view:
        mix[getattr(s, "provider", "codex")] = mix.get(getattr(s, "provider", "codex"), 0) + 1

    head = Line().add(f"{len(view)} ", "ice").add(_ui("个会话", "agents"), "muted")
    if not getattr(m, "catalog_ready", True):
        head.add(_ui("  扫描中", "  scanning"), "gold")
    elif getattr(m, "pending", 0) > 0:
        head.add(_ui(f"  载入中 {m.pending}", f"  loading {m.pending}"), "gold")
    speed_seg = Line().add(f"{len(running)} ", "mint").add(_ui("运行中", "running"), "muted")
    rate, style = speed_cell(total_tps or None, running)
    speed_seg.add(f"  {rate}", "ice" if total_tps else style).add(" tok/s", "muted")
    if width >= 68:
        speed_seg.add(_ui(" · 60 秒", " / 60s"), "muted")
    if len(rates) < len(running):
        speed_seg.add(f"  {len(running) - len(rates)}", "gold").add(_ui(" 等待采样", " pending"), "muted")
    summary_segs = [speed_seg, head]
    prov_seg = Line()
    for prov in PROVIDER_ORDER:
        cnt = mix.get(prov, 0)
        if not cnt:
            continue
        if prov_seg.width():
            prov_seg.add("  ", "")
        prov_seg.add(G.dot + " ", _SPEND_COLORS[prov])
        prov_seg.add(f"{prov} ", "muted")
        prov_seg.add(f"{cnt}", "num")
    if prov_seg.width():
        summary_segs.append(prov_seg)
    if prompt_total:
        cache_pct = 100.0 * cached_total / prompt_total
        cache_seg = Line().add(_ui("缓存命中 ", "Cache hit "), "muted")
        cache_seg.add(
            f"{cache_pct:.1f}%",
            "mint" if cache_pct >= 80 else ("gold" if cache_pct >= 50 else "bad"),
        )
        summary_segs.append(cache_seg)
    costs = [session_cost(s) for _, s, _ in view]
    missing = sum(cost_incomplete(s) for _, s, _ in view)
    priced = [v for v in costs if v is not None]
    # The visible trees can predate the activity window. Their lifetime total
    # must never be presented as the amount spent in the last seven days.
    sessions = [s for _, s, _ in view]
    scope = sessions if filter_text or focus_name else None
    dates = daily_costs(m, now, 7, provider=prov_filter, sessions=scope)
    start = _scope_start(sessions)
    lifetime = _money(sum(priced) if priced else None, bool(missing))
    since = ""
    if start is not None:
        since = _ui("  ", " since ") + clock(start, "%Y/%m/%d") + _ui(" 起", "")
    elif any(s.totals for s in sessions):
        since = _ui("  起点未知", "  undated")
    period = f"  {dates[0].date:%m/%d}" + _glyph("–", "-") + f"{dates[-1].date:%m/%d}"
    cards = [(_ui("今日", "Today"), _cash(dates[-1]), _ui("  00:00 起", "  from 00:00"), "ice"),
             (_ui("近7天", "7d"), _cash(sum_daily_costs(dates)), period, "mint"),
             (_ui("会话累计", "Lifetime"), lifetime, since, "iris")]
    if missing or any(date.partial for date in dates):
        summary_segs.append(Line().add(_ui("+? 已计价小计", "+? subtotal"), "gold"))
    cost_rows = _overview_tiles(cards, width - 5)
    summary_rows_ui = None
    # Align throughput, the provider mix and cache health with the three
    # amounts. Narrow panes retain the original wrapping of individual fields.
    if len(cost_rows) == 1:
        grouped = [speed_seg, Line(), Line()]
        for seg in summary_segs[1:]:
            group = grouped[1] if seg is head or seg is prov_seg else grouped[2]
            if group.spans:
                group.add("  ")
            group.spans.extend(seg.spans)
        stride = (width - 3) // 3
        if all(seg.width() + 3 <= stride for seg in grouped):
            summary = Line()
            for i, seg in enumerate(grouped):
                summary.pad(i * (width - 3) // 3 + 1)
                summary.spans.extend(seg.spans)
            summary_rows_ui = [summary]
    if summary_rows_ui is None:
        summary_rows_ui = pack_segments(summary_segs, width - 5)
    # Short panes always keep at least the current rate and the selected row.
    max_info = height - 9
    if len(cost_rows) >= max_info:
        cost_rows = []
    for line_row in (cost_rows + summary_rows_ui)[:max_info]:
        out.append(panel_row(line_row, width))

    rl = m.usage()
    primary = rl.get("primary") or {}
    win = primary.get("window_minutes") or 0
    used = primary.get("used_percent") or 0
    if win >= 7 * 1440:
        win_label = "wk"
    elif win >= 1440:
        win_label = f"{win // 1440}d"
    elif win >= 60:
        win_label = f"{win // 60}h"
    else:
        win_label = f"{win}m"

    accounts, families = [], []
    # The split depends only on terminal geometry. A change from "flat" to a
    # long forecast must never push the entire agent table down by two rows.
    split = round((width - 8) * 0.42) if width >= 168 else None
    family_width = width - 8 - split if split else width - 5

    def quota_label(provider, group=""):
        name = {"codex": "Codex", "agy": "Agy", "reclaude": "ReClaude"}[provider]
        line = Line().add(G.dot + " " + name, _SPEND_COLORS[provider])
        if group:
            # Even an unfamiliar family name must leave room for both limits.
            label_room = min(26, family_width - 2 * 7 - 2 - 1)
            line.add(" " + clipw(group, label_room - 1 - line.width()), "num")
        return line

    agy = m.probe.value
    groups = (agy or {}).get("groups") or []
    # Make both model families use the same resolution. Size the labels in
    # terminal cells and reserve a full three digits for each percentage.
    labels = [quota_label("agy", group.get("short", "")) for group in groups]
    account_label = quota_label("reclaude").width()
    name_width = max([account_label, *(label.width() for label in labels)])
    room = split - account_label - 1 if split else width - 5 - name_width - 1
    family_room = family_width - name_width - 1
    has_pair = any(group.get("weekly") is not None and group.get("5h") is not None for group in groups)
    slot = (family_room - 2) // 2 if has_pair else family_room
    reset_width = 14 if G.h != "-" else 15
    # A compact reset takes seven cells. Keep room for a five-cell track,
    # usage and a full hourly prediction before showing it.
    dates_fit = slot >= 5 + 8 + 7 + 17
    bar_room = slot - 8 - (reset_width if dates_fit else 0)
    # Size all six tracks together. In a paired slot the reset can give
    # seven of its cells back to the rate and projected result.
    if dates_fit:
        bars = min(16, max(5, bar_room - 10))
    else:
        bars = max(6, slot - 8 - 15) if slot >= 24 else 0
    forecast_room = slot - (7 + (bars + 1 if bars else 0)) - reset_width
    account_dates = room >= 7 + (bars + 1 if bars else 0) + reset_width + 23
    seg = Line()
    if primary:
        _quota_meter(seg, used, win_label, primary.get("resets_at"), bars, account_dates)
        credits = (rl.get("credits") or {}).get("balance")
        if credits is not None:
            try:
                _quota_note(seg, f"{float(credits):,.0f} cr", room, sep="  ")
            except (ValueError, TypeError):
                pass
        if rl.get("plan_type") and room - seg.width() >= 22 + dwidth(str(rl["plan_type"])):
            _quota_note(seg, str(rl["plan_type"]), room, sep="  ")
        reset_from = getattr(m, "usage_reset_from", 0.0)
        if reset_from:
            _quota_note(seg, "reset " + clock(reset_from, "%m-%d %H:%M"), room, sep="  ")
        else:
            burn = m.burn(now)
            _quota_forecast(seg, room, used, primary.get("resets_at"), win / 60,
                            m.usage_ts, burn[0] if burn else None, now)
    elif m.quota:
        ts_last, pct = sorted(m.quota.items())[-1]
        _quota_meter(seg, pct, "wk", None, bars, False)
        _quota_note(seg, "as of " + clock(ts_last, "%m-%d %H:%M"), room, sep="  ")
    else:
        seg.add(_ui("暂无额度数据", "No quota data"), "muted")
    accounts.append((quota_label("codex"), seg))

    if not agy and m.probe.checked:
        seg = Line().add(_ui("额度不可用（认证或网络）", "Quota unavailable (auth/network)"), "muted")
        families.append((quota_label("agy"), seg))
    for label, group in zip(labels, groups):
        seg = Line()
        resets = group.get("resets") or {}
        for window, period, hours in (("weekly", "wk", 168), ("5h", "5h", 5)):
            percent = group.get(window)
            if percent is None:
                continue
            if window == "5h" and has_pair:
                seg.pad(slot + 2)
            end = seg.width() + slot
            observed = agy.get("observed")
            rate = group.get("rates", {}).get(window)
            # The full date used to leave just ten cells for the forecast at
            # 187 columns. Choose a shorter reset before abbreviating %/h.
            compact_at = now if (observed or rate is not None) and forecast_room < 20 else None
            _quota_meter(seg, percent, period, resets.get(window), bars, dates_fit, compact_at=compact_at)
            _quota_forecast(seg, end, percent, resets.get(window), hours, observed, rate, now,
                            stale_after=600, prefer_rate=True)
        families.append((label, seg))

    rec = m.rec_probe.value
    if rec:
        seg = Line()
        _quota_meter(seg, rec["used"], "wk", rec.get("resets_at"), bars, account_dates)
        if rec.get("plan"):
            _quota_note(seg, str(rec["plan"]), room, sep="  ")
        if rec.get("reset"):
            _quota_note(seg, "reset", room, sep="  ")
        else:
            _quota_forecast(seg, room, rec["used"], rec.get("resets_at"), 168, rec.get("observed"),
                            rec.get("rates", {}).get("used"), now)
        accounts.append((quota_label("reclaude"), seg))

    if height >= 20:
        quota_budget = min(max(4, height // 7), max(0, height - len(out) - 8))
        for line_row in _quota_rows(accounts, families, split)[:quota_budget]:
            out.append(panel_row(line_row, width))
    out.append(panel_bottom(width))
    if height >= 28:
        out.append(Line())

    # ---- agent table (single scrolling viewport) --------------------------
    cols = columns(width)
    out.extend(table_header(cols, width))

    name_count: dict[str, int] = {}
    for depth, s, _prefix in shown:
        if depth == 0:
            name_count[s.name()] = name_count.get(s.name(), 0) + 1

    def row_tag(s: Session) -> str:
        pane = m.pane_for(s)
        if pane:
            return pane
        if name_count.get(s.name(), 0) > 1:
            if _event_epoch(s.first_ts) is not None:
                return clock(s.first_ts, "%m-%d %H:%M")
            if s.id:
                return "#" + s.id[:6]
        return ""

    # Keep the on-screen order identical to keyboard navigation. A whole
    # running tree belongs in LIVE, even if its parent has already finished.
    sections: dict[str, list] = {}
    for group in root_groups(rows):
        root = group[0][1]
        section = "live" if totals[row_id(root)].running else root.provider
        sections.setdefault(section, []).extend(group)
    items: list[tuple[str, object]] = []
    previous = None
    for i, (depth, s, prefix) in enumerate(shown):
        if depth == 0:
            section = "live" if totals[row_id(s)].running else s.provider
            if section != previous:
                items.append(("hdr", section))
                previous = section
        items.append(("row", (i, depth, s, prefix)))

    # Reserve space for a useful preview only when the terminal can afford it.
    # A fixed footer and selection highlight must survive a resize or scroll.
    if len(out) > height - 5:
        out = table_header(cols, width)
    available = max(1, height - len(out) - 2)
    # Keep the preview height independent of the selected session's history.
    # Leave compact panes entirely to the list and the d shortcut.
    preview_rows = min(4, available // 6) if available >= 12 else 0
    # Reuse the previous gap for the activity bar. Short panes get the bar
    # alone, leaving the selected row and keyboard hints visible.
    reserve = preview_rows + 3 if preview_rows else int(available >= 6 and bool(shown))
    table_h = available - reserve
    sel_pos = next((i for i, (kind, entry) in enumerate(items)
                    if kind == "row" and entry[0] == selected), 0)
    scroll = list_view_top(sel_pos, table_h, len(items), list_scroll)
    status = ""
    if len(items) > table_h:
        above = sum(1 for kind, _ in items[:scroll] if kind == "row")
        below = sum(1 for kind, _ in items[scroll + table_h:] if kind == "row")
        status = f"  {above + 1}-{len(shown) - below}/{len(shown)}" + _ui(" 行  ", " rows  ")
    legend = _ui("  ▸ 整棵树合计   ▾ 仅自身  ", "  > tree totals   v own usage  ")
    counts = _ui(" +N 子代理   ▶N 运行中  ", " +N sub   >N live sub  ")
    if width >= dwidth(legend + counts + status) + 8:
        legend += counts
    if width < dwidth(legend + status) + 8 or not any(t.count > 1 for t in totals.values()):
        legend = ""
    out[-1] = (Line().add(legend, "muted")
               .add(G.h * max(0, width - dwidth(legend + status) - 1), "grid").add(status, "ice"))

    for kind, payload in items[scroll : scroll + table_h]:
        if kind == "hdr":
            out.append(provider_section(payload, sections[payload], width))
        else:
            i, depth, s, prefix = payload
            if isinstance(s, MoreChildren):
                line = s.line(prefix, width - 1)
            else:
                line = agent_row(depth, s, prefix, cols, now, row_tag(s) if not depth else "",
                                 totals[row_id(s)], is_open(s, expand_all, expand_ids)).fit(width - 1)
            line.pad(width - 1)
            if i == selected:
                line = Line().add(line.text(), "sel")
            out.append(line)

    if not shown:
        if not getattr(m, "catalog_ready", True) and not m.pending:
            msg = _ui("正在扫描会话目录…", "Scanning session directories...")
        elif m.pending:
            msg = _ui(f"正在载入 {m.pending} 个会话…", f"Loading {m.pending} sessions...")
        elif filter_text or focus_name:
            msg = _ui("没有匹配的会话  /  按 Esc 清除筛选", "No matching agents  /  Esc clears filters")
        else:
            window = fmt_window(m.window / 60)
            msg = _ui(f"最近 {window} 内没有会话", f"No agents in the last {window}")
        out.append(Line().add("  " + msg, "muted").fit(width - 1))

    if shown and reserve:
        family = totals[row_id(current)]
        descendants = ()
        if family.count > 1 and not is_open(current, expand_all, expand_ids):
            # Preorder rows contain the entire subtree, including paged children.
            first = next(i for i, (_, agent, _) in enumerate(rows) if agent is current) + 1
            descendants = (agent for _, agent, _ in rows[first:first + family.count - 1])
        activity_line = _activity_bar(current, now, width - 5, descendants)
        if preview_rows:
            out.extend(_agent_preview(m, current, family, more, now, width, preview_rows, activity_line))
        else:
            out.append(panel_row(activity_line, width))

    # ---- footer -----------------------------------------------------------
    if flash:
        foot = Line().add(" ! ", "bad").add(flash, "gold")
    elif more:
        foot = _key_legend([(_glyph("Enter/→", "Enter/l"), _ui("再显示", "show more")),
                            (_glyph("←", "h"), _ui("父会话", "parent")), ("j/k", _ui("移动", "move")),
                            ("d", _ui("父会话详情", "parent details")), ("Z", _ui("展开全部", "expand all")),
                            ("s", _ui("统计", "stats")), ("q", _ui("退出", "quit"))], width)
    else:
        pairs = [
            ("s", _ui("统计", "stats")), ("d", _ui("详情", "detail")), ("+/-", _ui("根会话", "roots")),
            (_glyph("←/→", "h/l"), _ui("收起/展开", "tree")), ("q", _ui("退出", "quit")),
            ("z/Z", _ui("当前/全部", "fold/all")),
            ("j/k", _ui("移动", "move")), ("/", _ui("搜索", "filter")), ("f", _ui("聚焦", "focus")),
            ("t", _ui("来源", "provider")), ("Enter", _ui("跳转/恢复", "jump/resume")),
            ("o", _ui("新建", "new")), ("Space", _ui("暂停", "pause")), ("r", _ui("刷新", "refresh")),
        ]
        foot = _key_legend(pairs, width)
    out.append(foot.fit(width - 1))

    return out, len(shown), scroll


# --------------------------------------------------------------------------- text mode


def text_snapshot(m: Monitor, width: int, height: int, now: float) -> str:
    rows = m.roots_and_rows(now)
    lines, _, _ = render(m, now, width, height, 0, rows, False)
    return "\n".join(line.text() for line in lines)


# --------------------------------------------------------------------------- tmux jump


def tmux_format(fmt: str, target: str = "") -> str:
    cmd = ["tmux", "display-message", "-p"]
    if target:
        cmd += ["-t", target]
    cmd.append(fmt)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def tmux_prefix() -> str:
    try:
        out = subprocess.run(
            ["tmux", "show-options", "-g", "prefix"], capture_output=True, text=True, timeout=3
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "C-b"
    parts = out.split(None, 1)
    return parts[1] if len(parts) == 2 else "C-b"


def show_hint(client: str, text: str, ms: int = 6000) -> None:
    if not client:
        return
    try:
        subprocess.run(
            ["tmux", "display-message", "-c", client, "-d", str(ms), text],
            capture_output=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def focus_pane(pane: str, client: str = "") -> str | None:
    """Switch a tmux client (default: ours) to `pane` (session:window.pane). None == ok."""
    session, _, rest = pane.partition(":")
    window = rest.split(".")[0]
    if not client:
        client = tmux_format("#{client_tty}")

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=4)

    try:
        if window:
            run("select-window", "-t", f"{session}:{window}")
        run("select-pane", "-t", pane)
        cmd = ["switch-client"]
        if client:
            cmd += ["-c", client]
        cmd += ["-t", session]
        result = subprocess.run(["tmux", *cmd], capture_output=True, text=True, timeout=4)
        if result.returncode != 0:
            return (result.stderr or result.stdout or "switch-client failed").strip()[:80]
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)[:80]
    return None


def own_client() -> str:
    """The tmux client currently displaying this monitor's session."""
    pane = os.environ.get("TMUX_PANE", "")
    sess = tmux_format("#{session_name}", pane) if pane else tmux_format("#{session_name}")
    try:
        out = subprocess.run(
            ["tmux", "list-clients", "-F", "#{client_tty} #{client_session} #{client_activity}"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    best: tuple[int, str] | None = None
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        tty, csess = parts[0], parts[1]
        if sess and csess != sess:
            continue
        try:
            act = int(parts[2])
        except (IndexError, ValueError):
            act = 0
        if best is None or act > best[0]:
            best = (act, tty)
    return best[1] if best else ""


def fmt_window(minutes: float) -> str:
    m = int(minutes)
    if m < 120:
        return f"{m}m"
    if m < 2880:
        return f"{m / 60:.0f}h"
    return f"{m / 1440:.0f}d"


_BIN_CACHE: dict[str, str] = {}
_BIN_HINTS = {
    "codex": ("~/.nvm/versions/node/*/bin/codex", "~/.local/bin/codex", "/usr/local/bin/codex"),
    "agy": ("~/.local/bin/agy", "~/.local/agent-bin/agy"),
    "reclaude": ("~/.local/bin/reclaude",),
}


def resolve_bin(name: str) -> str:
    """Absolute path for a provider CLI, falling back to the bare name on PATH."""
    if name in _BIN_CACHE:
        return _BIN_CACHE[name]
    found = shutil.which(name)
    if not found:
        for pattern in _BIN_HINTS.get(name, ()):
            hits = sorted(glob.glob(os.path.expanduser(pattern)))
            if hits:
                found = hits[-1]
                break
    _BIN_CACHE[name] = found or name
    return _BIN_CACHE[name]


def resume_argv(s) -> list[str]:
    provider = getattr(s, "provider", "codex")
    sid = s.id or ""
    if provider == "codex":
        return [resolve_bin("codex"), "resume", sid]
    if provider == "agy":
        return [resolve_bin("agy"), "--conversation", sid]
    if provider == "reclaude":
        return [resolve_bin("reclaude"), "cli", "--resume", sid]
    return [resolve_bin("reclaude"), "cli", "--resume", sid]


def spawn_resume(s, client: str = "") -> tuple[str, str]:
    """Open the agent in a fresh tmux window (session `agents`) and run its resume command."""
    cwd = s.cwd if s.cwd and os.path.isdir(s.cwd) else os.path.expanduser("~")
    label = re.sub(r"[^A-Za-z0-9_.-]+", "-", (s.name() or "agent")).strip("-")[:24] or "agent"
    session = "agents"
    fmt = "#{session_name}:#{window_index}.#{pane_index}"
    try:
        exists = subprocess.run(
            ["tmux", "has-session", "-t", session], capture_output=True
        ).returncode == 0
        if exists:
            created = subprocess.run(
                ["tmux", "new-window", "-t", f"{session}:", "-n", label, "-c", cwd, "-P", "-F", fmt],
                capture_output=True,
                text=True,
                timeout=6,
            )
        else:
            created = subprocess.run(
                ["tmux", "new-session", "-d", "-s", session, "-n", label, "-c", cwd, "-P", "-F", fmt],
                capture_output=True,
                text=True,
                timeout=6,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return "", str(exc)
    if created.returncode != 0:
        return "", (created.stderr or "tmux could not open a window").strip()
    target = created.stdout.strip().splitlines()[-1] if created.stdout.strip() else ""
    if not target:
        return "", "tmux did not report the new window"
    command = " ".join(shlex.quote(a) for a in resume_argv(s))
    try:
        subprocess.run(["tmux", "send-keys", "-t", target, command, "Enter"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        return target, str(exc)
    return target, ""


def resume_hint(s) -> str:
    provider = getattr(s, "provider", "codex")
    sid = s.id or ""
    template = RESUME_CMD.get(provider, RESUME_CMD["codex"])
    return template.format(id=sid)


def own_pane() -> str:
    """The pane this monitor runs in, as session:window.pane."""
    return tmux_format("#{session_name}:#{window_index}.#{pane_index}", os.environ.get("TMUX_PANE", ""))


# --------------------------------------------------------------------------- curses app


def _read_key(stdscr, feed, interval):
    """Wake for a key immediately, for new data within 80ms, or for the clock."""
    deadline = time.monotonic() + max(0.2, min(interval, 2.0))
    while True:
        now = time.monotonic()
        remaining = deadline - now
        if feed is not None:
            if feed.job is None:
                remaining = min(remaining, feed.due - now)
            elif feed.job.done():
                remaining = 0
            else:
                remaining = min(remaining, 0.08)
        # Always drain available keypresses, even when a poll just completed.
        stdscr.timeout(max(0, math.ceil(remaining * 1000)))
        try:
            return stdscr.get_wch()
        except curses.error:
            if feed is None or remaining <= 0 or time.monotonic() >= deadline:
                return None


def _dashboard_key(stdscr, feed, interval, pending):
    """Discard terminal focus reports without consuming an ordinary Esc or its next key."""
    key = pending.popleft() if pending else _read_key(stdscr, feed, interval)
    if key != "\x1b":
        return key
    # With keypad mode on, curses has already buffered an unrecognized CSI
    # sequence when it returns Esc. A lone Esc must not wait a second time.
    stdscr.timeout(0)
    try:
        if not pending:
            pending.append(stdscr.get_wch())
        if pending[0] == "[":
            if len(pending) == 1:
                pending.append(stdscr.get_wch())
            if pending[1] in ("I", "O"):
                pending.clear()
                return None
    except curses.error:
        pass
    return key


def curses_main(stdscr, m: Monitor, interval: float, feed=None) -> bool:
    """Return True to restart after a background update."""
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    curses.set_escdelay(75)
    attrs = init_attrs()
    def remember(**values):
        if feed is None:
            save_ui_state(**values)
        else:
            feed.worker.submit(save_ui_state, **values)

    selected = 0
    list_scroll = 0
    list_anchor = None
    live_order = {}
    paused = False
    expand_all = False
    expand_ids: set[str] = set()
    child_limits: dict[str, int] = {}
    detail = False
    detail_scroll = 0
    ui_state = load_ui_state()
    stats = False
    # Only the tab and range survive a restart. Scroll offsets depend on
    # terminal dimensions and the selected day is relative to today.
    activity = ui_state.get("stats_tab") == "activity"
    stats_scrolls = {False: 0, True: 0}
    day_cursor = 0
    day_drill = False
    row_limit = int(ui_state.get("row_limit", 30) or 30)
    if row_limit not in ROW_STEPS:
        row_limit = min(ROW_STEPS, key=lambda v: abs(v - row_limit))
    prov_filter = str(ui_state.get("prov_filter", "") or "")
    search_state = None
    filter_text = ""
    filter_edit = False
    focus_id: str | None = None
    # No anchor means follow the first row, even as the initial scan fills
    # the list. Only explicit navigation or inspection should track an ID.
    selected_id: str | None = None
    pending_keys = deque()
    spans = [24, 168, 720, 2160]
    stats_span = int(ui_state.get("stats_span", 168))
    if stats_span not in spans:
        stats_span = 168
    flash = ""
    flash_until = 0.0
    frozen_at = 0.0
    rows: list = []
    shown: list = []

    while True:
        if _UPDATE_READY:
            return True
        now = time.time()
        if feed is not None and not paused:
            m = feed.tick()

        if filter_edit:
            flash = f"filter: {filter_text}"
            flash_until = now + 5
        height, width = stdscr.getmaxyx()
        frame_time = frozen_at if paused else now
        rows = m.roots_and_rows(frame_time, live_order=live_order)
        if prov_filter:
            rows = [r for r in rows if getattr(r[1], "provider", "codex") == prov_filter]
        summary_rows = apply_view(rows, filter_text, focus_id)
        total_rows = sum(d == 0 for d, _, _ in summary_rows)
        # Do not replace an open detail page with a different session when a
        # new live root enters the budget.
        rows = limit_roots(summary_rows, None if detail else row_limit, live_order)
        if filter_text and filter_edit:
            expand_all, expand_ids = True, set()
        shown = visible_rows(rows, expand_all, expand_ids, child_limits)
        positions = {row_id(s): pos for pos, (_, s, _) in enumerate(shown)}
        # If a branch just closed, select the nearest ancestor still visible.
        anchor = selected_id
        parents = {row_id(s): s.parent for _, s, _ in rows}
        if anchor and anchor not in positions and anchor.startswith("more:"):
            anchor = anchor[len("more:"):]
        # A new live sibling may push the selected agent past a page boundary.
        # Keep its branch and the detail pane anchored to the same session.
        if not expand_all and anchor in parents and anchor not in positions:
            if reveal_child(rows, anchor, expand_ids, child_limits):
                shown = visible_rows(rows, expand_all, expand_ids, child_limits)
                positions = {row_id(s): pos for pos, (_, s, _) in enumerate(shown)}
        while anchor not in positions and anchor in parents:
            anchor = parents.pop(anchor)
        # A session can leave the root budget during a refresh. Reusing its
        # old index would silently select another agent at the bottom.
        selected_id = anchor if anchor in positions else None
        selected = positions.get(selected_id, 0)
        if not stats and not detail:
            # When browsing below the top, compensate for agents inserted
            # above the cursor. At the top, let new live entries appear.
            if list_scroll and list_anchor and selected_id == list_anchor[0]:
                list_scroll += selected - list_anchor[1]
            list_anchor = (selected_id, selected)
        if not shown:
            detail = False
        if flash and now > flash_until:
            flash = ""
        focus_name = ""
        if focus_id:
            focus_name = next((x.name() for x in m.sessions.values() if x.id == focus_id), focus_id[:8])
        lines, _, effective_scroll = render(
            m, frame_time, width, height, selected, rows, paused, interval, flash,
            expand_all, expand_ids, frozen_at, detail, detail_scroll, stats, stats_scrolls[activity], stats_span,
            row_limit, total_rows, prov_filter, filter_text, focus_name, summary_rows,
            day_cursor, day_drill, activity, shown=shown, child_limits=child_limits,
            list_scroll=list_scroll,
        )
        if stats:
            stats_scrolls[activity] = effective_scroll
        elif detail:
            detail_scroll = effective_scroll
        else:
            list_scroll = effective_scroll

        stdscr.erase()
        for y, line in enumerate(lines[: height - 1]):
            x = 0
            is_sel = any(style == "sel" for _, style in line.spans)
            for text, style in line.spans:
                if x >= width - 1:
                    break
                attr = attrs.get("sel") if is_sel else attrs.get(style, curses.A_NORMAL)
                try:
                    stdscr.addnstr(y, x, text, max(0, width - 1 - x), attr)
                except curses.error:
                    pass
                x += dwidth(text)
        try:
            stdscr.refresh()
        except curses.error:
            pass

        key = _dashboard_key(stdscr, None if paused else feed, interval, pending_keys)
        if key is None:
            continue
        ch = ord(key) if isinstance(key, str) else key
        if ch == curses.KEY_RESIZE:
            continue
        if filter_edit:
            if ch in (10, 13, 27, curses.KEY_ENTER):
                filter_edit = False
                flash = ""
                if ch == 27:
                    filter_text = ""
            elif ch in (8, 127, curses.KEY_BACKSPACE):
                filter_text = filter_text[:-1]
            elif isinstance(key, str) and key.isprintable():
                filter_text += key
            if not filter_text and search_state is not None:
                expand_all, expand_ids = search_state
                if not filter_edit:
                    search_state = None
            selected, selected_id = 0, None
            continue

        if ch in (ord("q"), 3):
            return False
        if ch == 27:
            if stats:
                stats = False
            elif detail:
                detail, detail_scroll = False, 0
            else:
                filter_text, focus_id, flash = "", None, ""
                if search_state is not None:
                    expand_all, expand_ids = search_state
                    search_state = None
            continue
        if ch in (ord("s"), ord("S")):
            stats = not stats
            detail = False
            continue
        target = shown[selected][1] if shown else None
        if not stats and isinstance(target, MoreChildren):
            if ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT, ord("l"), ord("z")):
                selected_id = tree_move(rows, shown, selected, "right", expand_all, expand_ids, child_limits)
                continue
            if ch in (ord("o"), ord("O")):
                continue
        if ch in (ord("d"), ord("D")) and not stats and shown:
            selected_id = target.parent if isinstance(target, MoreChildren) else row_id(target)
            detail, detail_scroll = not detail, 0
            continue
        if stats or detail:
            pos = stats_scrolls[activity] if stats else detail_scroll
            if detail and ch in (ord("["), ord("]")):
                limit = child_limits.get(selected_id, CHILD_BATCH)
                if ch == ord("["):
                    child_limits[selected_id] = max(CHILD_BATCH, limit - CHILD_BATCH)
                elif sum(s.parent == selected_id for _, s, _ in rows) > limit:
                    child_limits[selected_id] = limit + CHILD_BATCH
                continue
            if stats and ch == 9:
                activity = not activity
                remember(stats_tab="activity" if activity else "spend")
                pos = stats_scrolls[activity]
            elif stats and ch in (ord("h"), ord("H"), curses.KEY_LEFT, curses.KEY_RIGHT):
                direction = -1 if ch in (curses.KEY_LEFT, ord("H")) else 1
                stats_span = spans[(spans.index(stats_span) + direction) % len(spans)]
                remember(stats_span=stats_span)
                day_cursor, day_drill = 0, False
                stats_scrolls = {False: 0, True: 0}
                pos = 0
            elif stats and not activity and ch in (curses.KEY_UP, curses.KEY_DOWN, ord("["), ord("]")):
                move = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, ord("["): 7, ord("]"): -7}
                day_cursor = max(0, min(stats_span // 24 - 1, day_cursor + move[ch]))
                pos = max(0, 12 + day_cursor % 7 - (height - 4))
            elif stats and not activity and ch in (10, 13, curses.KEY_ENTER):
                day_drill = not day_drill
                pos = 0
            elif ch in (ord("j"), curses.KEY_DOWN):
                pos += 1
            elif ch in (ord("k"), curses.KEY_UP):
                pos -= 1
            elif ch in (curses.KEY_NPAGE, ord("J")):
                pos += max(1, height - 5)
            elif ch in (curses.KEY_PPAGE, ord("K")):
                pos -= max(1, height - 5)
            elif ch in (ord("g"), curses.KEY_HOME):
                pos = 0
            elif ch in (ord("G"), curses.KEY_END):
                pos = 10 ** 6
            if stats:
                stats_scrolls[activity] = max(0, pos)
            else:
                detail_scroll = max(0, pos)
            if stats or ch not in (10, 13, curses.KEY_ENTER):
                continue

        if ch in (ord("+"), ord("="), ord("-"), ord("_")):
            direction = 1 if ch in (ord("+"), ord("=")) else -1
            new_limit = step_limit(row_limit, total_rows, direction)
            if new_limit != row_limit:
                row_limit = new_limit
                remember(row_limit=row_limit)
            n = min(row_limit, total_rows)
            flash = f"{n}/{total_rows} roots" + ("  ·  all shown" if n == total_rows else "  ·  + to show more")
            flash_until = time.time() + 1.5
            continue
        if ch in (ord("t"), ord("T")):
            order = [""] + list(PROVIDER_ORDER)
            prov_filter = order[(order.index(prov_filter) + 1) % len(order)] if prov_filter in order else ""
            remember(prov_filter=prov_filter)
            selected, selected_id, focus_id = 0, None, None
            flash = PROVIDER_LABEL.get(prov_filter, "all providers")
            flash_until = time.time() + 2
            continue
        if ch == ord("/"):
            if search_state is None:
                search_state = expand_all, expand_ids.copy()
            filter_edit, filter_text = True, ""
            continue
        if ch in (ord("f"), ord("F")):
            if focus_id:
                focus_id = None
            elif shown:
                root = next(s for d, s, _ in reversed(shown[:selected+1]) if d == 0)
                focus_id = row_id(root)
                if not is_open(root, expand_all, expand_ids):
                    expand_ids.symmetric_difference_update({focus_id})
            continue
        if ch in (curses.KEY_RIGHT, ord("l"), curses.KEY_LEFT, ord("h"), ord("z")):
            if shown:
                action = "right" if ch in (curses.KEY_RIGHT, ord("l")) else (
                    "toggle" if ch == ord("z") else "left")
                selected_id = tree_move(rows, shown, selected, action, expand_all, expand_ids, child_limits)
            continue
        if ch == ord("Z"):
            expand_all = not expand_all
            expand_ids.clear()
            child_limits.clear()
            continue
        if ch in (ord("o"), ord("O")):
            if shown:
                target = shown[min(selected, len(shown) - 1)][1]
                if target.running and not m.pane_for(target):
                    flash, flash_until = "agent is still running outside tmux", time.time() + 4
                else:
                    root = target
                    seen_o: set[str] = set()
                    while getattr(root, "parent", None) in m.by_id and root.parent not in seen_o:
                        seen_o.add(root.parent)
                        root = m.by_id[root.parent]
                    client = own_client()
                    opened, err = spawn_resume(root, client)
                    if err or not opened:
                        flash, flash_until = f"resume failed: {err or 'unknown error'}", time.time() + 6
                    else:
                        show_hint(client, f"agent-monitor -> resumed {opened}")
                        focus_pane(opened, client)
                        stdscr.clear()
                        curses.doupdate()
            continue
        if ch in (ord("b"), ord("B")):
            mine = own_pane()
            if mine:
                err = focus_pane(mine, own_client())
                if err:
                    flash, flash_until = f"switch back failed: {err}", time.time() + 4
                stdscr.clear()
                curses.doupdate()
            continue
        if ch in (10, 13, curses.KEY_ENTER):
            if shown:
                target = shown[min(selected, len(shown) - 1)][1]
                pane = m.pane_for(target)
                info = m.processes.get(target.id) or {}
                if not pane:
                    if target.running:
                        origin = (getattr(target, "origin", "") or "").lower()
                        if origin == "exec":
                            flash = f"headless codex exec - nothing to attach; resume when done: {resume_hint(target)}"
                        elif info.get("tty_path"):
                            flash = f"running on {info['tty_path']} outside tmux - attach to that terminal"
                        else:
                            flash = "running without a terminal (driven by another agent) - nothing to attach"
                        flash_until = time.time() + 6
                        continue
                    root = target
                    seen_roots: set[str] = set()
                    while getattr(root, "parent", None) in m.by_id and root.parent not in seen_roots:
                        seen_roots.add(root.parent)
                        root = m.by_id[root.parent]
                    client = own_client()
                    opened, spawn_err = spawn_resume(root, client)
                    if spawn_err or not opened:
                        flash = f"resume failed: {spawn_err or 'unknown error'}"
                        flash_until = time.time() + 6
                        continue
                    prefix = tmux_prefix()
                    show_hint(
                        client,
                        f"agent-monitor -> resumed {opened}   return: {prefix} then Shift-Tab (switch-client -l)",
                    )
                    switch_err = focus_pane(opened, client)
                    if switch_err:
                        flash = f"opened {opened} but switch failed: {switch_err}"
                        flash_until = time.time() + 6
                    stdscr.clear()
                    curses.doupdate()
                    continue
                client = own_client()
                err = focus_pane(pane, client)
                if err:
                    flash, flash_until = f"jump failed: {err}", time.time() + 4
                else:
                    prefix = tmux_prefix()
                    show_hint(
                        client,
                        f"agent-monitor -> {pane}   return: {prefix} then Shift-Tab (switch-client -l)   or {prefix} s",
                    )
                stdscr.clear()
                curses.doupdate()
            continue
        if ch in (ord("r"), ord("R")):
            live_order.clear()
            if feed is not None:
                feed.request(force=True)
            if paused:
                paused = False
                frozen_at = 0.0
                flash, flash_until = "resumed", time.time() + 2
            continue
        if ch == ord("p"):
            if feed is not None:
                feed.request(processes=True)
            continue
        if ch == ord(" "):
            paused = not paused
            if paused:
                frozen_at = time.time()
                flash, flash_until = "paused - data frozen, space resumes", time.time() + 3
            else:
                frozen_at = 0.0
                flash, flash_until = "resumed", time.time() + 2
            continue
        if ch in (curses.KEY_NPAGE, ord("J")):
            selected = min(selected + 10, max(0, len(shown) - 1))
        elif ch in (curses.KEY_PPAGE, ord("K")):
            selected = max(selected - 10, 0)
        elif ch in (ord("j"), curses.KEY_DOWN):
            selected = min(selected + 1, max(0, len(shown) - 1))
        elif ch in (ord("k"), curses.KEY_UP):
            selected = max(selected - 1, 0)
        elif ch in (ord("g"), curses.KEY_HOME):
            selected = 0
        elif ch in (ord("G"), curses.KEY_END):
            selected = max(0, len(shown) - 1)
        else:
            continue
        selected_id = row_id(shown[selected][1]) if selected else None


# --------------------------------------------------------------------------- update

UPDATE_API = "https://api.github.com/repos/Edgarrrrrr/agent-monitor/commits?path=agent-monitor.py&per_page=1"
UPDATE_URL = "https://raw.githubusercontent.com/Edgarrrrrr/agent-monitor/main/agent-monitor.py"
UPDATE_EVERY = 6 * 3600
# Bumped on every change to this file (the sync helper sets it): a fetched copy
# with a lower BUILD is a stale CDN/API answer and must not be installed.
BUILD = 20261227114719
_UPDATE_READY = ""  # content stamp of a freshly installed version, awaiting restart


def source_stamp(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:8]


def fetch_latest_source(timeout: float = 20.0) -> str | None:
    """Download the published script; None when offline or when it looks wrong.

    Ask the GitHub API for the newest commit touching the file, then fetch the raw
    file at that commit.  The plain .../main/... URL is CDN-cached and can still
    serve the previous revision for minutes after a push -- installing that would
    roll the script backwards.
    """
    import urllib.request

    env = provider_env()
    proxies: dict[str, str] = {}
    for key, value in env.items():
        if not value:
            continue
        lower = key.lower()
        if lower == "http_proxy":
            proxies.setdefault("http", value)
        elif lower == "https_proxy":
            proxies.setdefault("https", value)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))

    def get(url: str) -> bytes | None:
        request = urllib.request.Request(
            url, headers={"User-Agent": "agent-monitor updater", "Cache-Control": "no-cache"}
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                return response.read(4 * 1024 * 1024)
        except Exception:
            return None

    api = get(UPDATE_API)
    if not api:
        return None
    try:
        sha = str(json.loads(api)[0]["sha"])
    except (ValueError, TypeError, KeyError, IndexError):
        return None
    raw = get(f"https://raw.githubusercontent.com/Edgarrrrrr/agent-monitor/{sha}/agent-monitor.py")
    if not raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "def main(" not in text or "HISTORY_PATH" not in text:
        return None
    build = re.search(r"^BUILD = (\d+)", text, re.M)
    if not build or int(build.group(1)) < BUILD:
        return None  # an older cached copy: never roll the script backwards
    try:
        compile(text, "agent-monitor.py", "exec")
    except SyntaxError:
        return None
    return text


def install_source(text: str, path: str | None = None) -> str:
    """Replace the running script with *text*: 'same', 'updated' or 'error: ...'."""
    path = path or os.path.realpath(__file__)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() == text:
                return "same"
        mode = os.stat(path).st_mode & 0o7777
        tmp = path + ".update"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return "updated"
    except OSError as exc:
        return f"error: {exc}"


def update_once() -> tuple[str, str]:
    """(status, message) for the --update flag; status is same/updated/failed."""
    text = fetch_latest_source()
    if text is None:
        return "failed", "could not fetch a newer agent-monitor.py from GitHub (offline, or GitHub is still serving an older revision; try again shortly)"
    result = install_source(text)
    if result == "same":
        return "same", f"agent-monitor is up to date ({source_stamp(text)})"
    if result == "updated":
        return "updated", f"updated to {source_stamp(text)} - restart the monitor to use it"
    return "failed", result


def update_worker() -> None:
    """Background check for new code: once shortly after start, then every 6 hours."""
    global _UPDATE_READY
    time.sleep(8.0)
    while True:
        text = fetch_latest_source()
        if text is not None and install_source(text) == "updated":
            _UPDATE_READY = source_stamp(text)
        time.sleep(UPDATE_EVERY)


# --------------------------------------------------------------------------- main


def main() -> int:
    global G, UI_LANG
    ap = argparse.ArgumentParser(
        description="Live terminal dashboard for local AI coding agents (Codex, Antigravity, ReClaude)"
    )
    ap.add_argument("--once", action="store_true", help="print one snapshot and exit")
    ap.add_argument("--json", action="store_true", help="emit a JSON snapshot and exit")
    ap.add_argument("--window", type=float, default=None, help="minutes of history to load (default 10080 = 7 days)")
    ap.add_argument("--interval", type=float, default=1.5, help="refresh seconds (default 1.5)")
    ap.add_argument("--width", type=int, default=0, help="width for --once (default 150)")
    ap.add_argument("--height", type=int, default=0, help="height for --once (default 46)")
    ap.add_argument("--ascii", action="store_true", help="force ASCII glyphs and English labels")
    ap.add_argument("--lang", choices=("en", "zh"), help="dashboard language (default: English, Chinese in zh locales)")
    ap.add_argument("--settle", type=float, default=0.0, help="extra seconds to wait before --once snapshot")
    ap.add_argument("--update", action="store_true", help="fetch the latest version from GitHub and replace this script")
    args = ap.parse_args()

    if args.update:
        status, message = update_once()
        print(message)
        return 0 if status in ("same", "updated") else 1

    G = Glyphs(not args.ascii and detect_unicode(sys.stdout))
    locale = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG", "")
    UI_LANG = args.lang or ("zh" if locale.lower().startswith("zh") else "en")

    window_min = args.window if args.window is not None else 10080.0
    m = Monitor(window_min, interactive=not (args.once or args.json))
    if args.once or args.json:
        m.poll(time.time())
        deadline = time.time() + args.settle
        while time.time() < deadline:
            time.sleep(0.5)
            m.poll(time.time())
        if args.json:
            now = time.time()
            rows = m.roots_and_rows(now)
            tree = subtree_totals(rows, now)
            payload = []
            for depth, s, _ in rows:
                family = tree[row_id(s)]
                own = session_cost(s)
                payload.append(
                    {
                        "id": s.id,
                        "parent": s.parent,
                        "kind": s.kind,
                        "name": s.name(),
                        "agent_path": s.agent_path,
                        "cwd": s.cwd,
                        "model": s.model,
                        "parent_model_estimate": getattr(s, "parent_estimate", None),
                        "effort": s.effort,
                        "running": s.running,
                        "state": s.status(time.time())[2],
                        "ctx_pct": s.ctx_pct(),
                        "tokens": s.totals,
                        "cost_usd": None if own is None else round(own, 4),
                        "cost_partial": cost_incomplete(s),
                        "tok_per_s": safe_tps(s, now),
                        "tree_agents": family.count,
                        "tree_cost_usd": None if family.usd is None else round(family.usd, 4),
                        "tree_cost_partial": family.partial,
                        "tree_tok_per_s": family.tps,
                        "step_tok_per_s": s.step_tps,
                        "last_turn": s.last_turn,
                        "subagents": {sid: info for sid, info in s.subs.items()
                                      if not is_auto_review(m.by_id.get(sid))},
                        "pane": m.processes.get(s.id).get("pane"),
                        "path": s.path,
                    }
                )
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(text_snapshot(m, args.width or 150, args.height or 46, time.time()))
        return 0

    if not os.environ.get("AGENT_MONITOR_NO_UPDATE"):
        threading.Thread(target=update_worker, name="update", daemon=True).start()
    feed = MonitorFeed(m, args.interval)
    restart = False
    try:
        restart = curses.wrapper(curses_main, feed.current, args.interval, feed)
    except KeyboardInterrupt:
        pass
    except curses.error as exc:
        print(f"curses error: {exc}", file=sys.stderr)
        return 1
    finally:
        # Only the collector owns the writable history. Drain it before exec.
        feed.close()
    if restart:
        try:
            with open(os.path.join(os.path.dirname(HISTORY_PATH), "update.log"), "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} updated to {_UPDATE_READY}, restarting\n")
        except OSError:
            pass
        os.execv(sys.executable, [sys.executable] + sys.argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
