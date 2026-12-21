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
import sys
import unicodedata
import time
from collections import Counter, deque
from datetime import datetime, timezone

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


class Tail:
    """Incrementally read complete lines appended to a file."""

    def __init__(self, path: str, seed: int = SEED_BYTES):
        self.path = path
        self.offset = 0
        self.last_size = 0
        try:
            size = os.path.getsize(path)
            self.last_size = size
            self.offset = max(0, size - seed)
        except OSError:
            pass

    def poll(self) -> tuple[list[bytes], float]:
        """Return new complete lines and the byte growth since last poll."""
        try:
            size = os.path.getsize(self.path)
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return [], 0.0
        growth = max(0, size - self.last_size)
        self.last_size = size
        if not chunk:
            return [], growth
        cut = chunk.rfind(b"\n")
        if cut < 0:
            self.offset += len(chunk)  # keep memory bounded on pathological lines
            return [], growth
        data = chunk[: cut + 1]
        self.offset += len(data)
        return data.splitlines(), growth


# --------------------------------------------------------------------------- time


def rec_ts(rec: dict) -> float | None:
    ts = rec.get("timestamp")
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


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


def clock(epoch: float | None, fmt: str = "%H:%M:%S") -> str:
    if not epoch:
        return "-"
    return datetime.fromtimestamp(epoch).strftime(fmt)


def num(n) -> str:
    if n is None:
        return "-"
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.1f}k"
    return str(n)


def dwidth(text: str) -> int:
    w = 0
    for ch in text:
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - dwidth(text))


def clipw(text: str, width: int) -> str:
    """Clip to a display width, keeping CJK alignment."""
    out = []
    used = 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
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

    def __init__(self, path: str, seed: int = SEED_BYTES):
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
        self.buckets: dict[int, int] = {}
        self.scan_pos = 0
        self.scan_end = 0
        self.scan_buckets: dict[int, int] = {}
        self.scan_tools: Counter = Counter()
        self.scan_last_out = 0
        self.last_in = 0
        self.last_cached = 0
        self.last_write = 0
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
        try:
            self.mtime = os.path.getmtime(path)
        except OSError:
            pass
        self.scan_end = self.tail.offset
        self.tail_start = self.tail.offset
        self.bucket_floor = 0.0
        # The tail starts mid-file on long logs: seed the cumulative counters from
        # the last usage record before the window so the first delta is not the
        # whole history.
        self._seed_counters(self.tail.offset)
        # identity and model live near the top of the file, outside the tail window
        try:
            with open(path, "rb") as fh:
                head = fh.read(HEAD_BYTES)
            for raw in head.split(b"\n")[:-1]:
                if b'"session_meta"' not in raw and b'"turn_context"' not in raw:
                    continue
                try:
                    self.apply(json.loads(raw))
                except (ValueError, json.JSONDecodeError):
                    continue
        except OSError:
            return
        if self.last_prompt is None:
            for raw in head.split(b"\n")[:-1]:
                if b'"UserMessage"' not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except (ValueError, json.JSONDecodeError):
                    continue
                payload = rec.get("payload") or {}
                item = payload.get("item") or {}
                if payload.get("type") != "item_completed" or item.get("type") != "UserMessage":
                    continue
                body = ""
                for c in item.get("content") or []:
                    if isinstance(c, dict) and c.get("type") in ("text", "Text", "input_text"):
                        body = c.get("text") or body
                if body:
                    self.last_prompt = body
                    self.last_prompt_ts = rec_ts(rec)
                    break

    # -- ingest ------------------------------------------------------------
    def poll(self) -> None:
        lines, growth = self.tail.poll()
        try:
            self.mtime = os.path.getmtime(self.path)
        except OSError:
            pass
        # exponential moving average of write rate
        inst = growth
        self.bytes_per_s = inst if not self.bytes_per_s else 0.6 * self.bytes_per_s + 0.4 * inst
        for raw in lines:
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            self.apply(rec)
        tps_now = self.window_tps()
        if tps_now and 0 < tps_now < 400:
            self.last_tps, self.last_tps_ts = tps_now, time.time()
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

    def apply(self, rec: dict) -> None:
        ts = rec_ts(rec)
        if ts:
            self.last_event = ts
            if self.first_ts is None:
                self.first_ts = ts
        typ = rec.get("type")
        p = rec.get("payload") or {}

        if typ == "session_meta":
            if self.meta_done:  # forked threads embed the parent meta right after their own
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
                sub = (src.get("subagent") or {}).get("thread_spawn") or {}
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
            self.records += 1
            self.steps += 1
            tu = p.get("turn_token_usage") or {}
            th = p.get("thread_token_usage") or {}
            if tu:
                self.turn_usage = tu
            if th:
                self.totals = th
                out = th.get("output_tokens") or 0
                now = ts or time.time()
                if self.prev_sample and out >= self.prev_sample[1]:
                    d_out = out - self.prev_sample[1]
                    d_t = now - self.prev_sample[0]
                    if d_t >= 1.5:
                        self.step_tps = d_out / d_t
                self.prev_sample = (now, out)
                inp = th.get("input_tokens") or 0
                cached = th.get("cached_input_tokens") or 0
                write = th.get("cache_write_input_tokens") or 0
                d_in = max(0, inp - self.last_in)
                d_cached = max(0, cached - self.last_cached)
                d_write = max(0, write - self.last_write)
                self.last_in, self.last_cached, self.last_write = inp, cached, write
                self.cache_write_tokens = write
                if out > self.out_cum:
                    self.add_bucket(
                        now,
                        out=out - self.out_cum,
                        cached=d_cached,
                        uncached=max(0, d_in - d_cached),
                        write=d_write,
                    )
                self.out_cum = max(self.out_cum, out)
                self.samples.append((now, out))
            return

        if typ == "event_msg":
            ptype = p.get("type")
            if ptype == "task_started":
                self.running = True
                self.turn_marker = "started"
                self.steps = 0
                self.tools = 0
                self.turns += 1
                self.turn_start = p.get("started_at") or ts
                self.ctx_window = p.get("model_context_window") or self.ctx_window
                self.awaiting_tool = False
                self.push(ts, ">", "turn started")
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
                self.totals = info.get("total_token_usage") or self.totals
                last = info.get("last_token_usage") or {}
                tot = self.totals or {}
                self.prompt_tokens = tot.get("input_tokens") or 0
                self.cached_tokens = tot.get("cached_input_tokens") or 0
                if last.get("input_tokens"):
                    self.last_cache_pct = 100.0 * (last.get("cached_input_tokens") or 0) / last["input_tokens"]
                self.ctx_tokens = last.get("input_tokens") or self.ctx_tokens
                self.ctx_window = info.get("model_context_window") or self.ctx_window
                self.rate = p.get("rate_limits") or self.rate
                if ts:
                    self.rate_ts = ts
                self.awaiting_tool = False
            elif ptype == "item_completed":
                item = p.get("item") or {}
                kind = item.get("type") or "?"
                glyph, text = describe_item(item)
                start_ms = p.get("started_at_ms")
                end_ms = p.get("completed_at_ms")
                if isinstance(start_ms, (int, float)) and isinstance(end_ms, (int, float)):
                    slot = {
                        "Reasoning": "think",
                        "CommandExecution": "tool",
                        "LocalShellCall": "tool",
                        "AgentMessage": "msg",
                        "SubAgentActivity": "agent",
                    }.get(kind)
                    if slot:
                        self.timeline.append((start_ms / 1000.0, max(end_ms, start_ms) / 1000.0, slot))
                if kind == "UserMessage":
                    body = ""
                    for c in item.get("content") or []:
                        if isinstance(c, dict) and c.get("type") in ("text", "Text", "input_text"):
                            body = c.get("text") or body
                    if body:
                        self.last_prompt, self.last_prompt_ts = body, ts
                elif kind in ("CommandExecution", "LocalShellCall"):
                    self.tools += 1
                    self.tool_counts["exec"] += 1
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
            if ptype == "reasoning":
                self.last_kind, self.last_kind_ts = "Reasoning", ts
            elif ptype in ("custom_tool_call", "function_call", "local_shell_call"):
                name = p.get("name") or p.get("tool_name") or "tool"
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
    def window_tps(self, window: float = 60.0) -> float | None:
        if self.samples and time.time() - self.samples[-1][0] > 150:
            return None
        if len(self.samples) < 2:
            return self.step_tps or self.last_turn.get("tps")
        now = self.samples[-1][0]
        base = None
        for t, c in self.samples:
            if now - t <= window:
                base = (t, c)
                break
        if not base:
            base = (self.samples[0][0], self.samples[0][1])
        dt = max(0.001, self.samples[-1][0] - base[0])
        d_out = self.samples[-1][1] - base[1]
        if dt < 1.0 or d_out <= 0:
            return self.step_tps
        return d_out / dt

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
        if self.last_turn:
            return "dim", ICONS["done"], f"done {short_age(now - (self.last_turn.get('end') or now))} ago"
        return "dim", ICONS["idle"], f"idle {short_age(idle_for)}"

    def _seed_counters(self, offset: int) -> None:
        """Initialise cumulative token counters from the last usage record before *offset*."""
        if offset <= 0:
            return
        chunk_size = 512 * 1024
        floor = max(0, offset - 8 * 1024 * 1024)
        end = offset
        try:
            with open(self.path, "rb") as fh:
                while end > floor:
                    start = max(floor, end - chunk_size)
                    fh.seek(start)
                    chunk = fh.read(end - start)
                    for raw in reversed(chunk.splitlines()):
                        if b'"token_usage_record"' not in raw:
                            continue
                        try:
                            rec = json.loads(raw)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        thread = ((rec.get("payload") or {}).get("thread_token_usage")) or {}
                        if not isinstance(thread, dict) or not thread:
                            continue
                        self.out_cum = int(thread.get("output_tokens") or 0)
                        self.last_in = int(thread.get("input_tokens") or 0)
                        self.last_cached = int(thread.get("cached_input_tokens") or 0)
                        self.last_write = int(thread.get("cache_write_input_tokens") or 0)
                        return
                    end = start
        except OSError:
            return

    def scan_chunk(self, budget: int = 2_000_000) -> bool:
        """Extract historical buckets/tools from the part of the journal before the tail window."""
        if self.scan_pos >= self.scan_end:
            return False
        end = min(self.scan_end, self.scan_pos + budget)
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.scan_pos)
                chunk = fh.read(end - self.scan_pos)
        except OSError:
            self.scan_pos = self.scan_end
            return False
        cut = chunk.rfind(b"\n")
        if cut < 0:
            self.scan_pos += len(chunk)
            return self.scan_pos < self.scan_end
        for raw in chunk[: cut + 1].splitlines():
            if b'"token_usage_record"' in raw:
                try:
                    rec = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                ts = rec_ts(rec) or 0.0
                thread = (rec.get("payload") or {}).get("thread_token_usage") or {}
                out = thread.get("output_tokens") or 0
                inp = thread.get("input_tokens") or 0
                cached = thread.get("cached_input_tokens") or 0
                write = thread.get("cache_write_input_tokens") or 0
                if ts:
                    d_out = max(0, out - self.scan_last_out)
                    d_in = max(0, inp - getattr(self, "scan_last_in", 0))
                    d_cached = max(0, cached - getattr(self, "scan_last_cached", 0))
                    d_write = max(0, write - getattr(self, "scan_last_write", 0))
                    if d_out or d_in or d_cached or d_write:
                        bucket_add(
                            self.scan_buckets,
                            int(ts // 300 * 300),
                            out=d_out,
                            cached=d_cached,
                            uncached=max(0, d_in - d_cached),
                            write=d_write,
                        )
                self.scan_last_out = max(self.scan_last_out, out)
                self.scan_last_in = max(getattr(self, "scan_last_in", 0), inp)
                self.scan_last_cached = max(getattr(self, "scan_last_cached", 0), cached)
                self.scan_last_write = max(getattr(self, "scan_last_write", 0), write)
            elif b'"item_completed"' in raw:
                try:
                    rec = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                item = (rec.get("payload") or {}).get("item") or {}
                kind = item.get("type")
                if kind in ("CommandExecution", "LocalShellCall"):
                    self.scan_tools["exec"] += 1
                elif kind in ("CustomToolCall", "FunctionCall", "McpToolCall"):
                    self.scan_tools[str(item.get("name") or kind)[:24]] += 1
                elif kind == "SubAgentActivity":
                    self.scan_tools["subagent"] += 1
        self.scan_pos += cut + 1
        return self.scan_pos < self.scan_end

    def add_bucket(
        self, ts: float, out: int = 0, cached: int = 0, uncached: int = 0, write: int = 0
    ) -> None:
        if not (out or cached or uncached or write):
            return
        slot = int(ts // 300 * 300)
        cell = self.buckets.get(slot)
        if cell is None:
            cell = [0, 0, 0, 0]
            self.buckets[slot] = cell
        cell[0] += out
        cell[1] += cached
        cell[2] += uncached
        cell[3] += write
        cutoff = ts - 7 * 86400
        for key in [k for k in self.buckets if k < cutoff]:
            del self.buckets[key]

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

    def tick(self, now: float) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                if now - self.started > self.timeout:
                    try:
                        self.proc.kill()
                        self.proc.wait(timeout=2)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    self.proc = None
                    self.checked = now
                    self.next_at = now + 60.0
                return
            try:
                out = self.proc.stdout.read() or ""
            except (OSError, ValueError):
                out = ""
            self.proc = None
            try:
                parsed = self.parse(out)
                if parsed is not None:
                    self.value = parsed
            except Exception:  # noqa: BLE001 - probe must never break the ui
                parsed = None
            self.checked = now
            self.next_at = now + self.every
            return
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


def iso_epoch(value) -> float | None:
    """ISO-8601 timestamp -> epoch seconds (tolerates a trailing Z)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def reclaude_reset_epoch() -> float | None:
    """Weekly reset timestamp from ReClaude's own usage cache (CLI does not print it)."""
    try:
        with open(os.path.expanduser("~/.rec/claude/current"), "r", encoding="utf-8") as fh:
            account = fh.read().strip()
        if not account:
            return None
        path = os.path.expanduser(f"~/.rec/claude/accounts/{account}/usage.json")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    usage = data.get("usage") or {}
    week = usage.get("seven_day") or {}
    epoch = iso_epoch(week.get("resets_at"))
    if epoch:
        return epoch
    for limit in usage.get("limits") or []:
        if limit.get("kind") == "weekly_all":
            epoch = iso_epoch(limit.get("resets_at"))
            if epoch:
                return epoch
    return None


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
            current.add(sep, "dim")
            current.spans.extend(seg.spans)
    if current is not None:
        rows.append(current)
    return rows


def parse_reclaude(text: str):
    """`reclaude org` prints: <org> <email> <plan> <owner>  7d NN%  bound"""
    import re

    best = None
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
        if best is None or value > best["used"]:
            best = {"used": value, "plan": plan, "account": account, "reset": bool(reset)}
    if best is not None:
        epoch = reclaude_reset_epoch()
        if epoch:
            best["resets_at"] = epoch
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
            window = "weekly" if bucket.get("window") == "weekly" else "5h"
            remaining = bucket.get("remaining_fraction")
            if remaining is None:
                continue
            windows[window] = max(0.0, min(100.0, (1.0 - float(remaining)) * 100.0))
            reset = iso_epoch(bucket.get("reset_time"))
            if reset:
                resets[window] = reset
        if not windows:
            continue
        name = str(group.get("name") or "models")
        short = name.replace(" Models", "").replace(" and ", "/").replace(" models", "")
        out.append({"name": name, "short": short, **windows, "resets": resets})
    return {"groups": out} if out else None


# --------------------------------------------------------------------------- claude


AGY_ROOT = os.path.expanduser("~/.gemini/antigravity-cli")
AGY_CONVERSATIONS = os.path.join(AGY_ROOT, "conversations")
AGY_SUMMARIES = os.path.join(AGY_ROOT, "conversation_summaries.db")
AGY_PRESENCE = os.path.join(AGY_ROOT, "presence")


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


AGY_MODEL_RE = re.compile(
    rb"(?:gemini-[0-9][a-z0-9.\-]*|claude-(?:opus|sonnet|haiku)[a-z0-9.\-]*|gpt-[0-9][a-z0-9.\-]*)"
)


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
        conn = sqlite3.connect(f"file:{AGY_SUMMARIES}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return out
    try:
        rows = conn.execute(
            "select conversation_id, title, step_count, last_modified_time, workspace_uris, status, "
            "parent_conversation_id, nesting_depth from conversation_summaries"
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    for conv_id, title, steps, modified, workspace, status, parent, depth in rows:
        cwd = ""
        try:
            uris = json.loads(workspace or "[]")
            if uris:
                cwd = str(uris[0]).replace("file://", "")
        except ValueError:
            pass
        mtime = 0.0
        try:
            mtime = datetime.fromisoformat(str(modified)).timestamp()
        except (ValueError, TypeError):
            pass
        out[str(conv_id)] = {
            "title": (title or "").strip(),
            "steps": int(steps or 0),
            "cwd": cwd,
            "status": status or "",
            "parent": parent or None,
            "depth": int(depth or 0),
            "mtime": mtime,
        }
    return out


_AGY_LIVE = {"at": 0.0, "ids": set()}


def agy_active_ids() -> set[str]:
    """Conversations whose SQLite db is held open by a live agy process."""
    now = time.time()
    if now - _AGY_LIVE["at"] < 4.0:
        return _AGY_LIVE["ids"]
    live: set[str] = set()
    try:
        pids = [pid for pid in os.listdir("/proc") if pid.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as fh:
                if fh.read().strip() != "agy":
                    continue
            for fd in os.listdir(f"/proc/{pid}/fd"):
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
                if "/antigravity-cli/conversations/" in target and target.endswith(".db"):
                    live.add(os.path.basename(target)[: -len(".db")])
        except OSError:
            continue
    _AGY_LIVE["at"] = now
    _AGY_LIVE["ids"] = live
    return live


def agy_step_usage(meta: bytes) -> tuple[float, float, int, int, int, int]:
    """(start, end, new input, output, context size, cached input) from a step metadata blob.

    Field 1 is when the model request was created; fields 6/7/8/32 carry the
    completion timestamp of the step.
    """
    ts = 0.0
    completed = 0.0
    tokens_in = 0
    tokens_out = 0
    context = 0
    for field, value in pb_fields(meta):
        if not isinstance(value, bytes):
            continue
        if field == 1:
            for sub, inner in pb_fields(value):
                if sub == 1 and isinstance(inner, int):
                    ts = float(inner)
        elif field in (6, 7, 8, 32):
            for sub, inner in pb_fields(value):
                if sub == 1 and isinstance(inner, int) and inner > completed:
                    completed = float(inner)
        elif field == 9:
            numbers: dict[int, int] = {}
            for sub, inner in pb_fields(value):
                if isinstance(inner, int):
                    numbers[sub] = inner
            tokens_in = numbers.get(2, 0) or tokens_in
            tokens_out = numbers.get(3, 0) or tokens_out
            context = numbers.get(5, 0) or context
    if context < tokens_in:
        context = tokens_in
    if completed and ts and completed < ts:
        completed = ts
    return ts, completed, tokens_in, tokens_out, context, max(0, context - tokens_in)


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
        self.last_event: float | None = summary.get("mtime") or None
        self.next_poll = 0.0
        self.last_tps: float | None = None
        self.last_tps_ts = 0.0
        self.mtime = 0.0
        self.seen_idx = -1
        self.status_text = summary.get("status") or ""
        self.rate: dict = {}
        self.rate_ts = 0.0
        self.plan = ""
        self.effort = ""
        self.sandbox = ""
        self.approval = ""
        self.reviewer = ""
        self.instructions = ""
        self.created = summary.get("mtime") or 0.0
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
        self.network = ""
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
            if self.awaiting_tool and self.last_kind == "exec":
                label = (self.tool_label or "tool").split(" ")[0][:18]
                return 2, "#", f"tool {label} {short_age(age)}"
            if self.last_kind == "msg":
                return 2, "*", f"thinking {short_age(age)}" if age > 2 else "thinking"
            return 2, ">", f"working {short_age(age)}" if age > 2 else "working"
        if self.last_event:
            return 0, "+", f"done {short_age(age)} ago"
        return 0, ".", "idle"

    def window_tps(self, window: float = 60.0) -> float | None:
        samples = list(self.samples)
        if len(samples) < 2:
            return self.step_tps
        end = samples[-1][0]
        if time.time() - end > 150:
            return None
        base = None
        for t, c in samples:
            if end - t <= window:
                base = (t, c)
                break
        if base is None:
            base = samples[0]
        span = end - base[0]
        delta = samples[-1][1] - base[1]
        if span < 3 or delta <= 0:
            return self.step_tps
        return delta / span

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
        try:
            rows = conn.execute("select data from gen_metadata order by idx desc limit 5").fetchall()
        except sqlite3.Error:
            return
        for (data,) in rows:
            if not data:
                continue
            # field 28 = model actually used for this generation (with its effort tier)
            for match in re.finditer(rb"\xe2\x01(.)", data, re.S):
                length = match.group(1)[0]
                raw = data[match.end() : match.end() + length].decode("utf-8", "ignore")
                if re.fullmatch(r"[a-z0-9][a-z0-9.\-]+", raw or ""):
                    self._apply_model(raw)
                    return
            ids = {m.decode("utf-8", "ignore") for m in AGY_MODEL_RE.findall(data)}
            if len(ids) == 1:
                self._apply_model(ids.pop())
                return

    # ---- polling ------------------------------------------------------
    def poll(self) -> None:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return
        if mtime == self.mtime and self.last_event:
            return
        self.mtime = mtime
        try:
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=1.0)
        except sqlite3.Error:
            return
        count = self.steps
        new_rows: list = []
        try:
            self._read_model(conn)
            row = conn.execute("select max(idx), count(*) from steps").fetchone()
            if not row:
                return
            max_idx, count = row
            max_idx = -1 if max_idx is None else int(max_idx)
            if max_idx <= self.seen_idx:
                self.steps = int(count or 0)
                return
            new_rows = conn.execute(
                "select idx, step_type, metadata, step_payload, status, error_details from steps "
                "where idx > ? order by idx",
                (self.seen_idx,),
            ).fetchall()
        except sqlite3.Error:
            new_rows = []
        finally:
            conn.close()
        self.steps = int(count or 0)
        for idx, step_type, meta, payload, step_status, error_detail in new_rows:
            self.seen_idx = max(self.seen_idx, int(idx))
            ts, completed, tokens_in, tokens_out, context, cached = agy_step_usage(meta or b"")
            step_int = int(step_type or 0)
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
            when = completed or ts or time.time()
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
            self.last_step_ts = when
            if tokens_in or tokens_out:
                self.totals["input_tokens"] += context
                self.totals["cached_input_tokens"] += cached
                self.totals["output_tokens"] += tokens_out
                self.prompt_tokens += context
                self.cached_tokens += cached
                self.ctx_tokens = context
                self.peak_ctx = max(self.peak_ctx, context)
                self.last_cache_pct = (100.0 * cached / context) if context else None
                if when > getattr(self, "bucket_floor", 0.0):
                    bucket_add(
                        self.buckets, int(when // 300 * 300), out=tokens_out, cached=cached, uncached=tokens_in
                    )
                    self.bucket_floor = when
                self.samples.append((when, self.totals["output_tokens"]))
            if not self.first_ts:
                self.first_ts = when
            self.last_event = max(self.last_event or 0, when)

        if self.first_ts is None:
            self.first_ts = self.last_event
        tps_now = self.window_tps()
        if tps_now and 0 < tps_now < 400:
            self.last_tps, self.last_tps_ts = tps_now, time.time()


class ClaudeSession:
    """A ReClaude (Claude Code) session, read from its JSONL transcript."""

    def __init__(
        self,
        path: str,
        provider: str,
        parent: str | None = None,
        seed: int = SEED_BYTES,
        ctx_window: int | None = None,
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
        self.tail_prompt = 0
        self.tail_cached = 0
        self.tail_write = 0
        self.tail_write_1h = 0
        self.tail_out = 0
        self.bf_prompt = 0
        self.bf_cached = 0
        self.bf_write = 0
        self.bf_write_1h = 0
        self.bf_out = 0
        self.bf_steps = 0
        self.cache_write_1h_tokens = 0
        self.msg_seen: dict[str, tuple[int, int, int, int, int]] = {}
        self.msg_done: set[str] = set()
        self.backfill_pos = 0
        self.backfill_end = max(0, self.tail.offset)
        self.backfill_done = self.backfill_end == 0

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
        self.buckets: dict[int, int] = {}
        self.scan_pos = 0
        self.scan_end = 0
        self.scan_buckets: dict[int, int] = {}
        self.scan_tools: Counter = Counter()
        self.scan_ids: set[str] = set()
        self.last_in = 0
        self.last_cached = 0
        self.last_write = 0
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
        self.scan_end = self.tail.offset
        self.tail_start = self.tail.offset
        self.bucket_floor = 0.0
        self.mtime = 0.0
        try:
            self.mtime = os.path.getmtime(path)
        except OSError:
            pass

    # -- ingest ------------------------------------------------------------
    def poll(self) -> None:
        lines, growth = self.tail.poll()
        try:
            self.mtime = os.path.getmtime(self.path)
        except OSError:
            pass
        self.bytes_per_s = growth if not self.bytes_per_s else 0.6 * self.bytes_per_s + 0.4 * growth
        for raw in lines:
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            self.apply(rec)
        if self.last_event:
            self.running = (time.time() - self.last_event) < 150
        tps_now = self.window_tps()
        if tps_now and 0 < tps_now < 400:
            self.last_tps, self.last_tps_ts = tps_now, time.time()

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
            kinds = {b.get("type") for b in blocks}
            model = msg.get("model")
            if model and model != "<synthetic>":
                self.model = model
            mid = msg.get("id") or rec.get("uuid") or ""
            if usage:
                d_prompt, d_cached, d_write, d_out, d_write_1h, fresh = self._accumulate(mid, usage)
                self.tail_prompt += d_prompt
                self.tail_cached += d_cached
                self.tail_write += d_write
                self.tail_write_1h += d_write_1h
                self.tail_out += d_out
                self.prompt_tokens = self.bf_prompt + self.tail_prompt
                self.cached_tokens = self.bf_cached + self.tail_cached
                self.cache_write_tokens = self.bf_write + self.tail_write
                self.cache_write_1h_tokens = self.bf_write_1h + self.tail_write_1h
                out = usage.get("output_tokens") or 0
                prompt = (
                    (usage.get("input_tokens") or 0)
                    + (usage.get("cache_read_input_tokens") or 0)
                    + (usage.get("cache_creation_input_tokens") or 0)
                )
                if prompt:
                    self.last_cache_pct = 100.0 * (usage.get("cache_read_input_tokens") or 0) / prompt
                if fresh:
                    stamp = ts or time.time()
                    if stamp > getattr(self, "bucket_floor", 0.0):
                        self.add_bucket(
                            stamp,
                            out=out,
                            cached=usage.get("cache_read_input_tokens") or 0,
                            uncached=usage.get("input_tokens") or 0,
                            write=usage.get("cache_creation_input_tokens") or 0,
                        )
                        self.bucket_floor = stamp
                    self.out_cum += out
                    self.ctx_tokens = prompt
                    if prompt > self.peak_ctx:
                        self.peak_ctx = prompt
                    now = ts or time.time()
                    if self.prev_sample and self.out_cum >= self.prev_sample[1]:
                        d_gap = now - self.prev_sample[0]
                        d_delta = self.out_cum - self.prev_sample[1]
                        if d_gap >= 1.5:
                            self.step_tps = d_delta / d_gap
                    self.prev_sample = (now, self.out_cum)
                    self.samples.append((now, self.out_cum))
                else:
                    self.out_cum += d_out
                    self.ctx_tokens = prompt or self.ctx_tokens
                self.totals = self._merged_totals()
            if not mid or mid in self.msg_done:
                return
            self.msg_done.add(mid)
            self.steps += 1
            self.records += 1
            if "tool_use" in kinds:
                n = sum(1 for b in blocks if b.get("type") == "tool_use")
                self.tools += n
                for b in blocks:
                    if b.get("type") == "tool_use":
                        self.tool_counts[str(b.get("name") or "tool")[:24]] += 1
                names = [b.get("name") for b in blocks if b.get("type") == "tool_use"]
                self.awaiting_tool = True
                self.tool_state_ts = ts
                self.tool_label = ",".join(n for n in names if n)[:20]
                self.last_kind = "tool_use"
                self.last_kind_ts = ts
                self.timeline.append((self._seg_start(ts), ts or 0, "tool"))
                self.push(ts, ICONS["tool"], "tool " + self.tool_label)
            else:
                self.awaiting_tool = False
                self.last_kind = "text" if "text" in kinds else "thinking" if "thinking" in kinds else "assistant"
                self.last_kind_ts = ts
                text = " ".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
                if text:
                    self.replies.append((ts or 0, text))
                    self.push(ts, ICONS["msg"], "reply: " + clip(text, 80))
                self.timeline.append((self._seg_start(ts), ts or 0, "think"))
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
                self.push(ts, ICONS["run"], "prompt: " + clip(text, 70))
            return

    def _accumulate(self, mid: str, usage: dict) -> tuple[int, int, int, int, int, bool]:
        """Claude logs the same message several times while streaming: count only growth."""
        inp = usage.get("input_tokens") or 0
        read = usage.get("cache_read_input_tokens") or 0
        write = usage.get("cache_creation_input_tokens") or 0
        out = usage.get("output_tokens") or 0
        prompt = inp + read + write
        create = usage.get("cache_creation") or {}
        write_1h = create.get("ephemeral_1h_input_tokens") or 0
        prev = self.msg_seen.get(mid)
        if prev is None:
            if len(self.msg_seen) > 20000:
                self.msg_seen.clear()
                self.msg_done.clear()
            self.msg_seen[mid] = (prompt, read, write, out, write_1h)
            return prompt, read, write, out, write_1h, True
        d = (
            max(0, prompt - prev[0]),
            max(0, read - prev[1]),
            max(0, write - prev[2]),
            max(0, out - prev[3]),
            max(0, write_1h - prev[4]),
        )
        self.msg_seen[mid] = (
            max(prev[0], prompt),
            max(prev[1], read),
            max(prev[2], write),
            max(prev[3], out),
            max(prev[4], write_1h),
        )
        return d[0], d[1], d[2], d[3], d[4], False

    def _merged_totals(self) -> dict:
        out = self.bf_out + self.tail_out
        return {
            "input_tokens": self.prompt_tokens,
            "cached_input_tokens": self.cached_tokens,
            "output_tokens": out,
            "total_tokens": self.prompt_tokens + out,
        }

    def backfill(self, budget: int = 2_000_000) -> None:
        """Fold the part of the transcript that predates the tail window into the totals."""
        if self.backfill_done:
            return
        remaining = self.backfill_end - self.backfill_pos
        if remaining <= 0:
            self.backfill_done = True
            return
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.backfill_pos)
                chunk = fh.read(min(budget, remaining))
        except OSError:
            self.backfill_done = True
            return
        cut = chunk.rfind(b"\n")
        if cut < 0:
            self.backfill_pos += len(chunk)
            return
        added = 0
        for raw in chunk[: cut + 1].splitlines():
            if b'"usage"' not in raw:
                continue
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if rec.get("type") != "assistant":
                continue
            msg = rec.get("message") or {}
            usage = msg.get("usage") or {}
            if not usage:
                continue
            mid = msg.get("id") or rec.get("uuid") or ""
            d_prompt, d_cached, d_write, d_out, d_write_1h, fresh = self._accumulate(mid, usage)
            self.bf_prompt += d_prompt
            self.bf_cached += d_cached
            self.bf_write += d_write
            self.bf_write_1h += d_write_1h
            self.bf_out += d_out
            if fresh:
                self.bf_steps += 1
            added += 1
        _ = added
        self.backfill_pos += cut + 1
        self.prompt_tokens = self.bf_prompt + self.tail_prompt
        self.cached_tokens = self.bf_cached + self.tail_cached
        self.cache_write_tokens = self.bf_write + self.tail_write
        self.cache_write_1h_tokens = self.bf_write_1h + self.tail_write_1h
        self.totals = self._merged_totals()
        if self.backfill_pos >= self.backfill_end:
            self.backfill_done = True

    def _seg_start(self, ts: float | None) -> float:
        t = ts or time.time()
        start = getattr(self, "_last_ts", None) or t - 3.0
        self._last_ts = t
        return min(start, t)

    def push(self, ts: float | None, glyph: str, text: str) -> None:
        self.events.append((ts or time.time(), glyph, text))

    # -- derived -----------------------------------------------------------
    def window_tps(self, window: float = 60.0) -> float | None:
        if self.samples and time.time() - self.samples[-1][0] > 150:
            return None
        if len(self.samples) < 3:
            return None
        now = self.samples[-1][0]
        base = None
        for t, c in self.samples:
            if now - t <= window:
                base = (t, c)
                break
        if not base:
            base = (self.samples[0][0], self.samples[0][1])
        dt = max(0.001, self.samples[-1][0] - base[0])
        d_out = self.samples[-1][1] - base[1]
        if dt < 8.0 or d_out <= 0:
            return None
        return d_out / dt

    def scan_chunk(self, budget: int = 2_000_000) -> bool:
        """Walk the historical part of the transcript for per-bucket tokens and tool usage."""
        if self.scan_pos >= self.scan_end:
            return False
        end = min(self.scan_end, self.scan_pos + budget)
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.scan_pos)
                chunk = fh.read(end - self.scan_pos)
        except OSError:
            self.scan_pos = self.scan_end
            return False
        cut = chunk.rfind(b"\n")
        if cut < 0:
            self.scan_pos += len(chunk)
            return self.scan_pos < self.scan_end
        for raw in chunk[: cut + 1].splitlines():
            if b'"assistant"' not in raw or b'"usage"' not in raw:
                continue
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if rec.get("type") != "assistant":
                continue
            msg = rec.get("message") or {}
            mid = msg.get("id") or ""
            if mid and mid in self.scan_ids:
                continue
            usage = msg.get("usage") or {}
            if not usage:
                continue
            if mid:
                if len(self.scan_ids) > 50000:
                    self.scan_ids.clear()
                self.scan_ids.add(mid)
            ts = rec_ts(rec) or 0.0
            out = usage.get("output_tokens") or 0
            if ts:
                bucket_add(
                    self.scan_buckets,
                    int(ts // 300 * 300),
                    out=out,
                    cached=usage.get("cache_read_input_tokens") or 0,
                    uncached=usage.get("input_tokens") or 0,
                    write=usage.get("cache_creation_input_tokens") or 0,
                )
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    self.scan_tools[str(block.get("name") or "tool")[:24]] += 1
        self.scan_pos += cut + 1
        return self.scan_pos < self.scan_end

    def add_bucket(
        self, ts: float, out: int = 0, cached: int = 0, uncached: int = 0, write: int = 0
    ) -> None:
        if not (out or cached or uncached or write):
            return
        slot = int(ts // 300 * 300)
        cell = self.buckets.get(slot)
        if cell is None:
            cell = [0, 0, 0, 0]
            self.buckets[slot] = cell
        cell[0] += out
        cell[1] += cached
        cell[2] += uncached
        cell[3] += write
        cutoff = ts - 7 * 86400
        for key in [k for k in self.buckets if k < cutoff]:
            del self.buckets[key]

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


def rollout_files() -> list[str]:
    pats = [
        os.path.join(CODEX_HOME, "sessions", "**", "rollout-*.jsonl"),
        os.path.join(CODEX_HOME, "archived_sessions", "**", "rollout-*.jsonl"),
    ]
    out: list[str] = []
    for pat in pats:
        out.extend(glob.glob(pat, recursive=True))
    return out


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


def cached_lists(now: float):
    """Globbing and stat-ing a few hundred files is expensive on NFS: refresh every 15s."""
    if now - _LIST_CACHE["at"] > 15.0:
        codex = []
        for path in rollout_files():
            try:
                codex.append((path, os.path.getmtime(path)))
            except OSError:
                continue
        claude = []
        for provider, path, parent in claude_files():
            try:
                claude.append((provider, path, parent, os.path.getmtime(path)))
            except OSError:
                continue
        _LIST_CACHE["codex"] = codex
        _LIST_CACHE["claude"] = claude
        _LIST_CACHE["at"] = now
    return _LIST_CACHE["codex"], _LIST_CACHE["claude"]


CLAUDE_ROOTS: list[tuple[str, str]] = []  # only reclaude is monitored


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
        for path in glob.glob(os.path.join(root, "projects", "**", "*.jsonl"), recursive=True):
            parent = None
            if "/subagents/" in path.replace(os.sep, "/"):
                parent = os.path.basename(os.path.dirname(os.path.dirname(path)))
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
    for line in ps.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, tty, etimes, pcpu, args = parts
        if "codex-agents" in args:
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
            return json.load(fh) or {}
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
    """Long-term per-session stats: hourly output tokens and tool counts."""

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

    def record(self, key: str, buckets: dict, tools: Counter, scanned: int, out_total: int,
               extra: dict | None = None) -> None:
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
        # Keep history that the current run could not see (old scans, older hours)
        # and only raise, never lower, buckets that are recomputed from memory.
        merged_hourly: dict[str, list[int]] = {}
        for hour, cell in (entry.get("hourly") or {}).items():
            if isinstance(cell, (int, float)):
                cell = [int(cell), 0, 0, 0]
            merged_hourly[hour] = [int(v) for v in cell][:4]
        for hour, cell in hourly.items():
            old = merged_hourly.get(hour)
            if old is None:
                merged_hourly[hour] = cell
            else:
                merged_hourly[hour] = [max(a, b) for a, b in zip(old, cell)]
        merged_tools = {k: int(v) for k, v in (entry.get("tools") or {}).items()}
        for name, count in tools.items():
            merged_tools[name] = max(merged_tools.get(name, 0), int(count))
        record = {
            "hourly": merged_hourly,
            "tools": merged_tools,
            "scanned": scanned,
            "out": out_total,
        }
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
        self.dirty = False
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "sessions": self.sessions}, fh, separators=(",", ":"))
            os.replace(tmp, self.path)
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


class Monitor:
    def __init__(self, window_min: float, max_new: int = 6):
        self.window = window_min * 60
        self.max_new = max_new
        self.sessions: dict[str, Session] = {}
        self.by_id: dict[str, Session] = {}
        self.quota: dict[float, float] = {}
        self.usage_ts = 0.0
        self.seed_rl: dict | None = None
        self.seed_rl_ts = 0.0
        self.processes = ProcessMap()
        self.pending = 0
        self.history = HistoryStore()
        self.history_at = 0.0
        self.history_lock = threading.Lock()
        self.scanning = True
        self.scan_error = ""
        worker = threading.Thread(target=self._scan_loop, daemon=True, name="history-scan")
        worker.start()
        self.focus_path = ""
        self.probe = Probe(
            [resolve_bin("agy"), "usage", "--output-format", "json"], parse_agy_usage, 180.0
        )
        self.probe.timeout = 60.0
        self.rec_probe = Probe([os.path.expanduser("~/.local/bin/reclaude"), "org"], parse_reclaude, 60.0)
        self.processes.refresh()

    def discover(self, now: float) -> None:
        created = 0
        pending = 0
        load_window = max(self.window, 6 * 3600)
        codex_list, claude_list = cached_lists(now)
        for path, mtime in codex_list:
            if now - mtime > load_window:
                continue
            if path not in self.sessions:
                pending += 1
                if created >= self.max_new:
                    continue
                seed = SEED_BYTES if now - mtime < OLD_AFTER else SEED_OLD_BYTES
                session = Session(path, seed)
                self._resume_scan(session)
                self.sessions[path] = session
                created += 1
        for provider, path, parent, mtime in claude_list:
            if now - mtime > load_window:
                continue
            if path not in self.sessions:
                pending += 1
                if created >= self.max_new * 2:
                    continue
                seed = SEED_BYTES if now - mtime < OLD_AFTER else SEED_OLD_BYTES
                root = path.split(os.sep + "projects" + os.sep)[0]
                session = ClaudeSession(path, provider, parent, seed, claude_ctx_window(root))
                self._resume_scan(session)
                self.sessions[path] = session
                created += 1
        agy_sum = agy_summaries()
        agy_active = agy_active_ids()
        try:
            agy_paths = glob.glob(os.path.join(AGY_CONVERSATIONS, "*.db"))
        except OSError:
            agy_paths = []
        for path in agy_paths:
            if path in self.sessions:
                session = self.sessions[path]
            else:
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                if now - mtime > load_window:
                    continue
                pending += 1
                if created >= self.max_new * 2:
                    continue
                conv_id = os.path.basename(path).rsplit(".", 1)[0]
                session = AgySession(path, agy_sum.get(conv_id, {}))
                self._resume_scan(session)
                session.running = conv_id in agy_active
                self.sessions[path] = session
                created += 1
            conv_id = os.path.basename(path).rsplit(".", 1)[0]
            try:
                fresh = now - os.path.getmtime(path) < 45
            except OSError:
                fresh = False
            session.running = conv_id in agy_active or fresh

        self.pending = pending
        for key in [k for k in self.sessions if not os.path.exists(k)]:
            del self.sessions[key]

        if len(self.sessions) > 600:
            order = sorted(self.sessions.items(), key=lambda kv: kv[1].last_event or kv[1].mtime or 0)
            for key, _ in order[: len(self.sessions) - 600]:
                self.sessions.pop(key, None)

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
                except Exception:  # noqa: BLE001 - one bad transcript must not kill the panel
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
                if s.kind == "subagent" and not s.finished:
                    meta_path = s.path[: -len(".jsonl")] + ".meta.json"
                    try:
                        with open(meta_path, "r", encoding="utf-8") as fh:
                            s.finished = bool(json.load(fh).get("finished"))
                    except (OSError, ValueError):
                        pass
        if self.seed_rl is None:
            self._scan_quota()
        self.probe.tick(now)
        self.rec_probe.tick(now)


        self._refresh_ctx_windows()
        todo = [
            s
            for s in self.sessions.values()
            if getattr(s, "provider", "codex") != "codex" and not getattr(s, "backfill_done", True)
        ]
        if todo:
            todo.sort(key=lambda s: (s.path != self.focus_path, -(s.last_event or 0)))
            budget = 2_500_000 if todo[0].path == self.focus_path else 1_200_000
            for s in todo[:2 if todo[0].path != self.focus_path else 1]:
                s.backfill(budget)

# page keys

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
        for span in (2700.0, 5400.0, 7200.0, 14400.0):
            pts = sorted((t, v) for t, v in self.quota.items() if now - t < span)
            if len(pts) < 2:
                continue
            (t0, p0), (t1, p1) = pts[0], pts[-1]
            hours = (t1 - t0) / 3600.0
            if hours < 0.15:
                continue
            return (p1 - p0) / hours, p1, t1
        return None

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

    def roots_and_rows(self, now: float) -> list[tuple[int, Session, str]]:
        """(depth, session, tree-prefix) in display order."""
        by_parent: dict[str | None, list[Session]] = {}
        def fresh(s: Session) -> bool:
            if s.running:
                return True
            activity = s.last_event or s.mtime
            return (now - activity) <= self.window

        live = [
            s
            for s in self.sessions.values()
            if fresh(s)
            and not (getattr(s, "provider", "codex") != "codex" and s.steps == 0 and now - s.mtime > 600)
        ]
        # keep parents of visible children so the tree stays intact
        visible_ids = {s.id for s in live if s.id}
        changed = True
        known = {s.id: s for s in self.sessions.values() if s.id}
        while changed:
            changed = False
            for s in list(live):
                if s.parent and s.parent in known and s.parent not in visible_ids:
                    parent = known[s.parent]
                    live.append(parent)
                    visible_ids.add(s.parent)
                    changed = True
        ids = {s.id for s in live if s.id}
        for s in live:
            parent = s.parent if s.parent in ids and s.parent != s.id else None
            by_parent.setdefault(parent, []).append(s)

        def key(s: Session):
            return (0 if s.running else 1, -(s.last_event or s.mtime or 0))

        rows: list[tuple[int, Session, str]] = []
        seen: set[str] = set()

        def walk(s: Session, flags: list[bool]) -> None:
            if s.id in seen:
                return
            seen.add(s.id)
            depth = len(flags)
            if depth == 0:
                prefix = ""
            else:
                prefix = "".join("   " if f else G.ve for f in flags[:-1])
                prefix += G.le if flags[-1] else G.te
            rows.append((depth, s, prefix))
            kids = sorted(by_parent.get(s.id, []), key=key)
            for i, child in enumerate(kids):
                walk(child, flags + [i == len(kids) - 1])

        for root in sorted(by_parent.get(None, []), key=key):
            walk(root, [])
        # orphans (parent outside window)
        for s in sorted(live, key=key):
            if s.id not in seen:
                rows.append((0, s, ""))
        order = {p: i for i, p in enumerate(PROVIDER_ORDER)}
        rows.sort(key=lambda r: order.get(getattr(r[1], "provider", "codex"), len(order)))
        return rows

    def _record_history(self) -> None:
        with self.history_lock:
            cutoff = time.time() - 2 * 86400
            for sess in list(self.sessions.values()):
                key = "%s:%s" % (getattr(sess, "provider", "codex"), sess.id or sess.path)
                merged: dict[int, list[int]] = {}
                for source in (getattr(sess, "scan_buckets", {}), getattr(sess, "buckets", {})):
                    for slot, cell in source.items():
                        if isinstance(cell, (int, float)):
                            cell = [int(cell), 0, 0, 0]
                        agg = merged.setdefault(slot, [0, 0, 0, 0])
                        for i in range(4):
                            agg[i] += int(cell[i])
                tools = Counter(getattr(sess, "scan_tools", Counter()))
                tools.update(getattr(sess, "tool_counts", {}))
                # Everything needed to resume without re-counting or losing data:
                # scan position, cumulative counters, recent 5-minute buckets,
                # tail boundaries and the per-message watermark.
                recent = {str(slot): [int(v) for v in cell] for slot, cell in merged.items() if slot >= cutoff}
                counters: dict[str, int] = {}
                for name in (
                    "out_cum", "last_in", "last_cached", "last_write",
                    "scan_last_out", "scan_last_in", "scan_last_cached", "scan_last_write",
                ):
                    if hasattr(sess, name):
                        counters[name] = int(getattr(sess, name) or 0)
                bounds: dict[str, int] = {}
                tail = getattr(sess, "tail", None)
                if tail is not None:
                    start = getattr(sess, "tail_start", None)
                    if start is None:
                        start = getattr(sess, "scan_end", 0)
                    bounds = {"tail_start": int(start or 0), "end": int(getattr(tail, "offset", 0) or 0)}
                extra = {
                    "buckets": recent,
                    "counters": counters,
                    "bounds": bounds,
                    "watermark": float(getattr(sess, "bucket_floor", 0.0) or 0.0),
                }
                self.history.record(key, merged, tools, getattr(sess, "scan_pos", 0),
                                    (sess.totals or {}).get("output_tokens", 0), extra)
            self.history.save()

    def _scan_loop(self) -> None:
        """Scan historical bytes off the UI thread (transcripts may live on a slow filesystem)."""
        while True:
            try:
                pending = [
                    sess
                    for sess in list(self.sessions.values())
                    if getattr(sess, "scan_pos", 1) < getattr(sess, "scan_end", 0)
                ]
                if pending:
                    pending.sort(key=lambda sess: -(sess.last_event or 0))
                    pending[0].scan_chunk(1_500_000)
                if time.time() - self.history_at > 5:
                    self.history_at = time.time()
                    self._record_history()
                    self.scan_error = ""
            except Exception as exc:  # noqa: BLE001 - the worker must survive everything
                self.scan_error = f"{type(exc).__name__}: {exc}"[:80]
            time.sleep(0.5)

    def _resume_scan(self, session) -> None:
        """Restore persisted history state so a restart neither re-counts nor loses data."""
        key = "%s:%s" % (getattr(session, "provider", "codex"), session.id or session.path)
        with self.history_lock:
            entry = dict(self.history.sessions.get(key) or {})
        if not entry:
            return
        # Recent 5-minute buckets: keeps the 6h charts and lets _record_history
        # rebuild the current hours without dropping older history.
        for slot, cell in (entry.get("buckets") or {}).items():
            try:
                slot_i = int(slot)
                vals = [int(v) for v in cell]
            except (TypeError, ValueError):
                continue
            if len(vals) != 4:
                continue
            existing = session.buckets.get(slot_i)
            if existing is None:
                session.buckets[slot_i] = vals
            else:
                for i in range(4):
                    existing[i] = max(existing[i], vals[i])
        # Cumulative counters let the tail replay continue from the right baseline.
        for name, value in (entry.get("counters") or {}).items():
            if hasattr(session, name) and isinstance(value, (int, float)):
                setattr(session, name, int(value))
        # Per-message / per-step providers dedupe the replayed tail by timestamp.
        watermark = entry.get("watermark")
        if watermark:
            session.bucket_floor = max(float(watermark), float(getattr(session, "bucket_floor", 0.0) or 0.0))
        bounds = entry.get("bounds") or {}
        tail = getattr(session, "tail", None)
        if tail is not None:
            end = bounds.get("end")
            if end:
                try:
                    size = os.path.getsize(session.path)
                except OSError:
                    size = int(end)
                tail.offset = min(int(tail.offset), int(end), size)
                tail.last_size = size
            tail_start = bounds.get("tail_start")
            if tail_start:
                session.tail_start = int(tail_start)
                session.scan_end = min(int(tail_start), int(getattr(session, "scan_end", tail_start) or tail_start))
        done = int(entry.get("scanned") or 0)
        if done > 0 and hasattr(session, "scan_pos"):
            session.scan_pos = min(done, getattr(session, "scan_end", 0))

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
        try:
            files = sorted(rollout_files(), key=os.path.getmtime, reverse=True)[:10]
        except OSError:
            return
        for path in files:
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
                w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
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


def sparkline(s: Session, width: int = 12, window: float = 300.0) -> str:
    """Continuous throughput history: token deltas distributed across their time span."""
    samples = list(s.samples)
    if len(samples) < 2 or width <= 0:
        return ""
    end = s.samples[-1][0] if s.samples else time.time()
    start = end - window
    step = window / width
    buckets = [0.0] * width
    for (t1, c1), (t2, c2) in zip(samples, samples[1:]):
        delta = c2 - c1
        if delta <= 0 or t2 <= t1:
            continue
        a, b = max(t1, start), min(t2, end)
        if b <= a:
            continue
        span = t2 - t1
        first = max(0, int((a - start) / step))
        last = min(width - 1, int((b - start) / step))
        for i in range(first, last + 1):
            seg_a = max(a, start + i * step)
            seg_b = min(b, start + (i + 1) * step)
            if seg_b > seg_a:
                buckets[i] += delta * (seg_b - seg_a) / span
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
    name = ICON_NAME.get(glyph, "idle")
    icon = G.icons.get(name, ".")
    return level, icon, label


# --------------------------------------------------------------------------- widgets


def meter(pct: float, width: int = 10) -> tuple[str, str]:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    text = G.block * filled + G.shade * (width - filled)
    style = "bar_ok" if pct < 60 else ("bar_warn" if pct < 85 else "bar_bad")
    return text, style


def state_cell(s: Session, now: float) -> tuple[str, str, str]:
    level, glyph, label = s.status(now)
    name = ICON_NAME.get(glyph, "idle")
    return level, G.icons.get(name, "."), label


SHORT_EFFORT = {"medium": "med", "xhigh": "xh", "auto-review": "auto"}

WINDOW_STEPS = (5, 15, 30, 45, 120, 360, 720, 1440, 4320, 10080)
WINDOW_PRESETS = (5, 15, 45, 120, 360, 720, 1440, 4320, 10080)
ROW_STEPS = (10, 20, 30, 50, 80, 120, 200, 320, 10 ** 6)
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


def model_badge(s: Session) -> str:
    model = s.model or "-"
    for prefix in ("gpt-", "openai/", "codex-"):
        if model.startswith(prefix):
            model = model[len(prefix):]
    if s.effort:
        model += "/" + SHORT_EFFORT.get(s.effort, s.effort)
    return model


# Official list prices in USD per 1M tokens:
#   (uncached input, cached input, cache write, output[, 1-hour cache write]).
# Sources: OpenAI API pricing (gpt-6.3-astra / gpt-6.2-astra, standard tier;
# codex's 258,400 context window stays below the 272K long-context threshold),
# Google AI Studio pricing (Gemini 4 Neon, Gemini Helium - implicit caching),
# Anthropic pricing (Claude Opus 5.5, 1-hour cache writes are 2x input).
PRICES = {
    "gpt-6-3-astra": (8.0, 0.40, 10.0, 40.0),
    "gpt-6-2-astra": (8.0, 0.40, 10.0, 40.0),
    "gpt-astra-6-3": (8.0, 0.40, 10.0, 40.0),
    "gemini-4-neon": (3.0, 0.15, 0.0, 15.0),
    "gemini-helium": (1.5, 0.075, 0.0, 7.5),
    "claude-opus-5-5": (4.0, 0.20, 5.0, 20.0, 8.0),
}


def price_key(model: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (model or "").lower()).strip("-")


def cost_parts(s) -> tuple[float, float, float, float, float] | None:
    """(total, input, cache-read, cache-write, output) USD at official list prices."""
    price = PRICES.get(price_key(getattr(s, "model", "") or ""))
    if price is None:
        return None
    tot = s.totals or {}
    provider = getattr(s, "provider", "codex")
    out = int(tot.get("output_tokens") or 0)
    w1h = 0
    if provider == "reclaude":
        prompt = int(getattr(s, "prompt_tokens", 0) or tot.get("input_tokens") or 0)
        cached = int(getattr(s, "cached_tokens", 0) or 0)
        write = int(getattr(s, "cache_write_tokens", 0) or 0)
        uncached = max(0, prompt - cached - write)
        w1h = min(write, int(getattr(s, "cache_write_1h_tokens", 0) or 0))
    elif provider == "agy":
        raw_in = int(tot.get("input_tokens") or 0)
        cached = int(tot.get("cached_input_tokens") or 0)
        uncached = max(0, raw_in - cached)
        write = 0
    else:
        raw_in = int(tot.get("input_tokens") or 0)
        cached = int(tot.get("cached_input_tokens") or 0)
        write = int(tot.get("cache_write_input_tokens") or 0)
        uncached = max(0, raw_in - cached - write)
    w5m = max(0, write - w1h)
    p_in, p_cached, p_write, p_out = price[:4]
    p_write_1h = price[4] if len(price) > 4 else p_write
    in_cost = uncached * p_in / 1e6
    cached_cost = cached * p_cached / 1e6
    write_cost = (w5m * p_write + w1h * p_write_1h) / 1e6
    out_cost = out * p_out / 1e6
    return in_cost + cached_cost + write_cost + out_cost, in_cost, cached_cost, write_cost, out_cost


def session_cost(s) -> float | None:
    parts = cost_parts(s)
    return parts[0] if parts else None


def fmt_usd(v: float) -> str:
    if v >= 1000:
        return f"${v / 1000:.1f}k"
    if v >= 100:
        return f"${v:.0f}"
    return f"${v:.2f}"


def add_cost_line(c: Line, s) -> None:
    """Append the estimated cost and its token-class breakdown to a detail row."""
    parts = cost_parts(s)
    if parts is None:
        c.add(f"no official price for {s.model or 'this model'}", "dim")
        return
    total, in_cost, cached_cost, write_cost, out_cost = parts
    c.add(f"≈ ${total:,.2f}", "num")
    c.add(f" · in ${in_cost:,.2f}", "dim")
    if cached_cost:
        c.add(f" · cache read ${cached_cost:,.2f}", "dim")
    if write_cost:
        c.add(f" · cache write ${write_cost:,.2f}", "dim")
    c.add(f" · out ${out_cost:,.2f}", "dim")


def safe_tps(s: Session, now: float | None = None) -> float | None:
    """Plausible live tok/s.  Only running agents have a "now" number; a finished
    agent keeps history in OUT and the trend sparkline, not a live rate."""
    if not s.running:
        return None
    tps = s.window_tps()
    limit = 400 if getattr(s, "provider", "") == "agy" else 120
    if tps is None or not (0 < tps < limit):
        return None
    return tps


def display_tps(s: Session, now: float) -> tuple[float | None, bool]:
    """(tok/s, stale) - falls back to the last measurement while a long step is running."""
    tps = safe_tps(s, now)
    if tps is not None:
        return tps, False
    last = getattr(s, "last_tps", None)
    last_ts = getattr(s, "last_tps_ts", 0.0)
    if last and s.running and now - last_ts < 1800:
        return last, True
    return None, False


# --------------------------------------------------------------------------- layout


def panel_top(title: Line, right: str, width: int) -> Line:
    """╭─ title ─────── right ─╮ stretched to exactly width-1 cells."""
    line = Line().add(f"{G.tl}{G.h} ", "dim")
    used_title = title.width()
    line.spans.extend(title.spans)
    right = clipw(right, max(0, width - 20))
    fill = width - 1 - 3 - used_title - 1 - dwidth(right) - 3
    line.add(" " * max(1, fill), "dim")
    line.add(f" {right} ", "dim")
    line.add(f"{G.h}{G.tr}", "dim")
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
    cols: list[tuple[str, int, str]] = [
        ("name", 26, "left"),
        ("state", 20, "left"),
        ("model", 19, "left"),
        ("cache", 6, "right"),
        ("ctx", 17, "left"),
        ("out", 7, "right"),
        ("cost", 8, "right"),
        ("tps", 6, "right"),
        ("trend", 13, "left"),
        ("age", 7, "right"),
    ]

    def total(cs):
        return 2 + sum(c[1] for c in cs) + 2 * (len(cs) - 1)

    for drop in ("trend", "model", "ctx", "cost"):
        if total(cols) <= width - 2:
            break
        cols = [c for c in cols if c[0] != drop] or cols
    spare = width - 2 - total(cols)
    if spare > 0 and cols:
        take_name = int(spare * 0.6)
        cols[0] = (cols[0][0], cols[0][1] + take_name, cols[0][2])
        if len(cols) > 1:
            cols[1] = (cols[1][0], cols[1][1] + (spare - take_name), cols[1][2])
    return cols


def table_header(cols, width: int) -> list[Line]:
    names = {"name": "AGENT", "state": "STATE", "model": "MODEL", "cache": "CACHE",
             "ctx": "CONTEXT", "out": "OUT", "cost": "COST", "tps": "TOK/S",
             "trend": "TREND", "age": "AGE"}
    line = Line().add("  ", "")
    for i, (key, cw, align) in enumerate(cols):
        if i:
            line.add("  ", "")
        fit_cell(line, names[key], cw, align, "dim")
    rule = Line().add("  ", "").add(G.h * (sum(c[1] for c in cols) + 2 * (len(cols) - 1)), "dim")
    return [line.fit(width - 1).pad(width - 1, "dim"), rule.fit(width - 1)]


def provider_section(prov: str, items, width: int) -> Line:
    """Coloured divider that groups one provider's agents."""
    _, style = PROVIDER_TAG.get(prov, ("cx", "p_codex"))
    label = PROVIDER_LABEL.get(prov, prov)
    running = sum(1 for _, _, s, _ in items if s.running)
    prompt = sum(getattr(s, "prompt_tokens", 0) for _, _, s, _ in items)
    cached = sum(getattr(s, "cached_tokens", 0) for _, _, s, _ in items)
    stats = f"{len(items)} agent{'s' if len(items) != 1 else ''} · {running} running"
    if prompt:
        stats += f" · cache {100.0 * cached / prompt:.0f}%"
    line = Line().add(f"{G.h * 2} ", style).add(label, style).add(" ", style)
    right = f" {stats} {G.h * 2}"
    fill = width - 2 - line.width() - dwidth(right)
    line.add(G.h * max(1, fill), "dim")
    line.add(right, "dim")
    return line.fit(width - 1)


def _by_id(rows) -> dict:
    return {getattr(s, "id", None): s for _, s, _ in rows if getattr(s, "id", None)}


def visible_rows(rows, expand_all: bool = False, expand_ids: set[str] | None = None):
    """Roots always; a child only when every ancestor is expanded."""
    if expand_all:
        return rows
    expand_ids = expand_ids or set()
    index = _by_id(rows)
    out = []
    for depth, s, prefix in rows:
        if depth == 0:
            out.append((depth, s, prefix))
            continue
        ok = True
        cursor = s
        seen: set[str] = set()
        while getattr(cursor, "parent", None) in index and cursor.parent not in seen:
            seen.add(cursor.parent)
            if cursor.parent not in expand_ids:
                ok = False
                break
            cursor = index[cursor.parent]
        if ok:
            out.append((depth, s, prefix))
    return out


def apply_view(rows, text: str = "", focus: str | None = None):
    """Filter by search text and/or focus on one root's subtree."""
    if focus:
        by_id = {getattr(s, "id", None): s for _, s, _ in rows}
        keep = {focus}
        changed = True
        while changed:
            changed = False
            for _, s, _ in rows:
                if getattr(s, "parent", None) in keep and getattr(s, "id", None) not in keep:
                    keep.add(getattr(s, "id", None))
                    changed = True
        rows = [r for r in rows if getattr(r[1], "id", None) in keep]
    if text:
        needle = text.lower()
        by_id = {getattr(s, "id", None): s for _, s, _ in rows}
        hits: set[str | None] = set()
        for _, s, _ in rows:
            hay = " ".join(
                str(part)
                for part in (
                    s.name(),
                    getattr(s, "cwd", ""),
                    getattr(s, "model", ""),
                    getattr(s, "provider", ""),
                    getattr(s, "id", ""),
                )
            ).lower()
            if needle in hay:
                hits.add(getattr(s, "id", None))
        keep = set(hits)
        for sid in list(hits):
            cursor = by_id.get(sid)
            guard = 0
            while cursor is not None and getattr(cursor, "parent", None) in by_id and guard < 20:
                keep.add(cursor.parent)
                cursor = by_id[cursor.parent]
                guard += 1
        rows = [r for r in rows if getattr(r[1], "id", None) in keep]
    return rows


def child_counts(rows) -> dict[str, int]:
    """Number of descendants per root agent."""
    index = _by_id(rows)
    counts: dict[str, int] = {getattr(s, "id", None): 0 for depth, s, _ in rows if depth == 0}
    for depth, s, _ in rows:
        if depth == 0:
            continue
        cursor = s
        seen: set[str] = set()
        while getattr(cursor, "parent", None) in index and cursor.parent not in seen:
            seen.add(cursor.parent)
            cursor = index[cursor.parent]
        if getattr(cursor, "id", None) in counts:
            counts[cursor.id] += 1
    return counts


def agent_row(depth: int, s: Session, prefix: str, cols, now: float, tag: str = "", kids: int = 0) -> Line:
    level, icon, label = state_cell(s, now)
    line = Line()
    _, pstyle = PROVIDER_TAG.get(getattr(s, "provider", "codex"), ("cx", "p_codex"))
    if depth == 0:
        line.add(G.gutter + " ", pstyle)
    else:
        line.add("  ", "")

    for ci, (key, cw, align) in enumerate(cols):
        if ci:
            line.add("  ", "")
        if key == "name":
            _, pstyle = PROVIDER_TAG.get(getattr(s, "provider", "codex"), ("cx", "p_codex"))
            kid_txt = f" +{kids}" if kids else ""
            tag_txt = f" · {tag}" if (depth == 0 and tag) else ""
            while True:
                reserved = dwidth(prefix) + dwidth(kid_txt) + dwidth(tag_txt)
                if cw - reserved >= 8 or not (tag_txt or kid_txt):
                    break
                if tag_txt:
                    tag_txt = ""
                else:
                    kid_txt = ""
            room = max(1, cw - dwidth(prefix) - dwidth(kid_txt) - dwidth(tag_txt))
            name = clipw(s.name(), room)
            line.add(prefix, "dim")
            line.add(name, pstyle)
            if kid_txt:
                line.add(kid_txt, "dim")
            if tag_txt:
                line.add(tag_txt, "dim")
            used = dwidth(prefix) + dwidth(name) + dwidth(kid_txt) + dwidth(tag_txt)
            line.add(" " * max(0, cw - used), "")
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
            fit_cell(line, num((s.totals or {}).get("output_tokens")), cw, "right", "num")
        elif key == "cost":
            value = session_cost(s)
            fit_cell(line, fmt_usd(value) if value is not None else "-", cw, "right",
                     "num" if value is not None else "dim")
        elif key == "tps":
            tps, stale = display_tps(s, now)
            if tps is None:
                fit_cell(line, "-", cw, "right", "dim")
            elif stale:
                fit_cell(line, f"{tps:.1f}~", cw, "right", "dim")
            else:
                fit_cell(line, f"{tps:.1f}", cw, "right", "ok")
        elif key == "trend":
            trend = sparkline(s, max(4, cw - 1)) if (s.running or now - (s.last_event or 0) < 300) else ""
            fit_cell(line, trend or "·", cw, "left", "accent" if trend else "dim")
        elif key == "age":
            if s.running and s.turn_start:
                age = now - s.turn_start
            elif s.last_turn.get("end"):
                age = now - s.last_turn["end"]
            else:
                age = now - (s.last_event or now)
            fit_cell(line, short_age(age), cw, "right", "dim")
    return line


# --------------------------------------------------------------------------- render


BRAILLE_BITS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))


def braille_chart(values: list[float], width: int, height: int) -> list[str]:
    """Area chart at 2x4 sub-cell resolution per character."""
    if not values or width <= 0 or height <= 0:
        return []
    cols, rows = width * 2, height * 4
    n = len(values)
    if n > cols:
        step = n / cols
        reduced = [
            max(values[int(i * step) : max(int((i + 1) * step), int(i * step) + 1)] or [0])
            for i in range(cols)
        ]
    else:
        reduced = list(values) + [0.0] * (cols - n)
    top = max(reduced) or 1.0
    grid = [[0] * cols for _ in range(rows)]
    for x, value in enumerate(reduced):
        filled = int(round(value / top * rows))
        for y in range(rows - filled, rows):
            if 0 <= y < rows:
                grid[y][x] = 1
    lines = []
    for r in range(height):
        out = []
        for c in range(width):
            bits = 0
            for dx in range(2):
                for dy in range(4):
                    if grid[r * 4 + dy][c * 2 + dx]:
                        bits |= BRAILLE_BITS[dx][dy]
            out.append(" " if bits == 0 else chr(0x2800 + bits))
        lines.append("".join(out))
    return lines


def stats_body(m: Monitor, now: float, width: int, sessions: list, span_hours: int = 720) -> list[Line]:
    """Card dashboard: throughput, token burn, history, tools, agents."""
    body: list[Line] = []
    card_w = width - 5
    inner = card_w - 4

    sessions = [s for s in sessions if getattr(s, "buckets", None) or getattr(s, "scan_buckets", None)]
    if not sessions:
        return [panel_row(Line().add(" no sessions loaded", "dim"), width)]

    span = 6 * 3600
    step = 300
    slots = [int((now - span) // step * step) + i * step for i in range(span // step + 1)]
    merged: dict[int, list[int]] = {}
    tools: Counter = Counter()
    for sess in sessions:
        for slot, cell in getattr(sess, "buckets", {}).items():
            if isinstance(cell, (int, float)):
                cell = [int(cell), 0, 0, 0]
            agg = merged.setdefault(slot, [0, 0, 0, 0])
            for i in range(4):
                agg[i] += int(cell[i])
        tools.update(getattr(sess, "tool_counts", {}))

    cells = [merged.get(slot, [0, 0, 0, 0]) for slot in slots]
    out_series = [c[0] for c in cells]
    part_totals = [sum(c[i] for c in cells) for i in range(4)]
    total_burn = sum(part_totals)
    tps_series = [v / step for v in out_series]
    peak = max(tps_series) if tps_series else 0
    avg = sum(tps_series[-12:]) / 12 if tps_series else 0
    current = 0.0
    for x in sessions:
        if getattr(x, "running", False):
            value, _stale = display_tps(x, now)
            if value:
                current += value
    last_bucket = tps_series[-2] if len(tps_series) > 1 else 0

    def row(content: Line) -> None:
        body.append(panel_row(content, width))

    def card_top(title: str, right: str = "") -> None:
        line = Line().add(G.tl + G.h + " ", "dim")
        line.add(title.upper(), "title")
        line.add(" ", "")
        right_txt = (" " + right + " ") if right else ""
        fill = card_w - 6 - dwidth(title.upper()) - dwidth(right_txt)
        line.add(G.h * max(2, fill), "dim")
        if right_txt:
            line.add(right_txt, "dim")
        line.add(G.h + G.tr, "dim")
        row(line)

    def card_bottom() -> None:
        row(Line().add(G.bl + G.h * (card_w - 2) + G.br, "dim"))
        body.append(Line())

    def card_line(content: Line) -> None:
        line = Line().add(G.v + " ", "dim")
        content = content.fit(inner)
        line.spans.extend(content.spans)
        line.add(" " * max(0, inner - content.width()), "")
        line.add(" " + G.v, "dim")
        row(line)

    def blank() -> None:
        card_line(Line())

    def kpi(pairs: list[tuple[str, str, str]]) -> None:
        line = Line().add(" ")
        for i, (label, value, style) in enumerate(pairs):
            if i:
                line.add("   ", "")
                line.add(G.v, "dim")
                line.add("  ", "")
            line.add(f"{label} ", "dim")
            line.add(value, style)
        card_line(line)

    def chart(values: list[float], height: int, fill: str, edge: str, fmt, start_ts: float) -> None:
        gutter = 7
        chart_w = max(12, inner - gutter - 3)
        n = len(values)
        if n >= chart_w:
            bucket = n / chart_w
            cols = [
                max(values[int(i * bucket) : max(int((i + 1) * bucket), int(i * bucket) + 1)] or [0])
                for i in range(chart_w)
            ]
        else:
            cols = [values[min(n - 1, int(i * n / chart_w))] for i in range(chart_w)]
        top = max(cols) or 1.0
        ramp = "▁▂▃▄▅▆▇█"
        for r in range(height):
            content = Line().add(" ")
            if r == 0:
                content.add(fmt(top).rjust(gutter), "dim")
            elif r == height - 1:
                content.add("0".rjust(gutter), "dim")
            else:
                content.add(" " * gutter, "")
            content.add((G.lt if r == 0 else (G.bl if r == height - 1 else G.v)) + " ", "dim")
            below = height - 1 - r
            for value in cols:
                fill_units = (value / top) * height
                if fill_units >= below + 1:
                    content.add(G.block, fill)
                elif fill_units > below:
                    idx = max(1, min(7, int(round((fill_units - below) * 7))))
                    content.add(ramp[idx], edge)
                else:
                    content.add(" ", "")
            card_line(content)
        chart_x = gutter + 3
        card_line(Line().add(" " + " " * gutter + G.h * (chart_w + 2), "dim"))
        long_span = (now - start_ts) >= 24 * 3600
        start_lbl = clock(start_ts, "%m-%d %H:%M") if long_span else clock(start_ts, "%H:%M")
        end_lbl = clock(now, "%m-%d %H:%M") if long_span else clock(now, "%H:%M")
        mid = clock(start_ts + (now - start_ts) / 2, "%m-%d %H:%M" if long_span else "%H:%M")
        ticks = Line().add(" " + " " * gutter)
        ticks.add(start_lbl, "dim")
        mid_col = chart_x + max(0, (chart_w - dwidth(mid)) // 2)
        if ticks.width() < mid_col:
            ticks.pad(mid_col)
            ticks.add(mid, "dim")
        end_col = chart_x + max(0, chart_w - dwidth(end_lbl))
        if ticks.width() < end_col:
            ticks.pad(end_col)
            ticks.add(end_lbl, "dim")
        card_line(ticks)

    def chart_layers(cum_layers: list[list[float]], height: int, colors: list[str], fmt, start_ts: float) -> None:
        gutter = 7
        chart_w = max(12, inner - gutter - 3)
        n = len(cum_layers[0])
        idx = [
            min(n - 1, int(i * n / chart_w)) if n < chart_w else min(n - 1, int(i * (n / chart_w)))
            for i in range(chart_w)
        ]
        cols = [[layer[i] for i in idx] for layer in cum_layers]
        total = cols[-1]
        top = max(total) or 1.0
        ramp = "▁▂▃▄▅▆▇█"

        def layer_at(value: float, col: int) -> int:
            for li in range(len(cols)):
                if value <= cols[li][col] + 1e-9:
                    return li
            return len(cols) - 1

        for r in range(height):
            content = Line().add(" ")
            if r == 0:
                content.add(fmt(top).rjust(gutter), "dim")
            elif r == height - 1:
                content.add("0".rjust(gutter), "dim")
            else:
                content.add(" " * gutter, "")
            content.add((G.lt if r == 0 else (G.bl if r == height - 1 else G.v)) + " ", "dim")
            below = height - 1 - r
            for c in range(chart_w):
                fill_units = total[c] / top * height
                if fill_units <= below:
                    content.add(" ", "")
                elif fill_units < below + 1:
                    value = (below + 0.5) / height * top
                    idxc = max(1, min(7, int(round((fill_units - below) * 7))))
                    content.add(ramp[idxc], colors[layer_at(value, c)])
                else:
                    value = (below + 0.5) / height * top
                    content.add(G.block, colors[layer_at(value, c)])
            card_line(content)
        chart_x = gutter + 3
        card_line(Line().add(" " + " " * gutter + G.h * (chart_w + 2), "dim"))
        long_span = (now - start_ts) >= 24 * 3600
        start_lbl = clock(start_ts, "%m-%d %H:%M") if long_span else clock(start_ts, "%H:%M")
        end_lbl = clock(now, "%m-%d %H:%M") if long_span else clock(now, "%H:%M")
        mid = clock(start_ts + (now - start_ts) / 2, "%m-%d %H:%M" if long_span else "%H:%M")
        ticks = Line().add(" " + " " * gutter)
        ticks.add(start_lbl, "dim")
        mid_col = chart_x + max(0, (chart_w - dwidth(mid)) // 2)
        if ticks.width() < mid_col:
            ticks.pad(mid_col)
            ticks.add(mid, "dim")
        end_col = chart_x + max(0, chart_w - dwidth(end_lbl))
        if ticks.width() < end_col:
            ticks.pad(end_col)
            ticks.add(end_lbl, "dim")
        card_line(ticks)

    # ---------------------------------------------------------------- summary
    running = sum(1 for x in sessions if getattr(x, "running", False))
    card_top("overview", clock(now, "%H:%M:%S"))
    by_provider = Counter(getattr(x, "provider", "codex") for x in sessions)
    chips = Line().add(" ")
    chips.add(f"{len(sessions)} agents", "title")
    chips.add("   ", "")
    for provider in PROVIDER_ORDER:
        count = by_provider.get(provider)
        if not count:
            continue
        tag = PROVIDER_TAG.get(provider, (provider, ""))[0]
        chips.add(f"{G.dot} {tag} {count}   ", PROVIDER_TAG.get(provider, ("", "accent"))[1])
    card_line(chips)
    kpi(
        [
            ("running", f"{running}", "ok" if running else "dim"),
            ("6h tokens", num(total_burn), "num"),
            ("cache", f"{part_totals[1] * 100 / (total_burn or 1):.1f}%", "ok"),
            ("read new", num(part_totals[2]), "ok"),
            ("write", num(part_totals[3]), "warn"),
            ("out", num(part_totals[0]), "num"),
        ]
    )
    card_bottom()
    # ---------------------------------------------------------------- providers
    per: dict[str, dict] = {}
    for sess in sessions:
        prov = getattr(sess, "provider", "codex")
        slot = per.setdefault(
            prov, {"n": 0, "run": 0, "out": 0, "prompt": 0, "cached": 0, "tools": 0, "tps": 0.0}
        )
        slot["n"] += 1
        slot["run"] += 1 if getattr(sess, "running", False) else 0
        if getattr(sess, "running", False):
            value, _stale = display_tps(sess, now)
            if value:
                slot["tps"] += value
        slot["out"] += (sess.totals or {}).get("output_tokens", 0)
        slot["prompt"] += getattr(sess, "prompt_tokens", 0) or 0
        slot["cached"] += getattr(sess, "cached_tokens", 0) or 0
        slot["tools"] += sum(getattr(sess, "tool_counts", Counter()).values())
    card_top("by provider", "loaded sessions")
    head = Line().add(" ")
    head.add(pad("provider", 16), "dim")
    head.add("agents".rjust(8), "dim")
    head.add("run".rjust(5), "dim")
    head.add("tok/s".rjust(9), "dim")
    head.add("out".rjust(10), "dim")
    head.add("cache".rjust(8), "dim")
    head.add("tools".rjust(8), "dim")
    card_line(head)
    order = {p: i for i, p in enumerate(PROVIDER_ORDER)}
    for prov in sorted(per, key=lambda x: order.get(x, 99)):
        slot = per[prov]
        _, style = PROVIDER_TAG.get(prov, ("cx", "p_codex"))
        content = Line().add(" ")
        content.add(pad(PROVIDER_LABEL.get(prov, prov), 16), style)
        content.add(f"{slot['n']:>8}", "num")
        content.add(f"{slot['run']:>5}", "ok" if slot["run"] else "dim")
        content.add(f"{slot['tps']:>9.1f}", "accent" if slot["tps"] else "dim")
        content.add(f"{num(slot['out']):>10}", "num")
        pct = 100.0 * slot["cached"] / slot["prompt"] if slot["prompt"] else None
        content.add(f"{(f'{pct:.0f}%' if pct is not None else '-'):>8}", "ok" if pct and pct >= 80 else "dim")
        content.add(f"{slot['tools']:>8}", "dim")
        card_line(content)
    card_bottom()


    # ---------------------------------------------------------------- throughput
    card_top("throughput", f"6h {G.dot} 5m buckets")
    chart(tps_series, 5, "accent", "edge_cyan", lambda v: f"{v:.0f}", slots[0])
    kpi(
        [
            ("now", f"{current:.1f} tok/s", "accent"),
            ("last 5m", f"{last_bucket:.1f}", "num"),
            ("avg/1h", f"{avg:.1f}", "num"),
            ("peak", f"{peak:.1f}", "ok"),
        ]
    )
    card_bottom()

    # ---------------------------------------------------------------- token burn
    cum_layers = [[], [], [], []]
    run = [0, 0, 0, 0]
    for cell in cells:
        for i in range(4):
            run[i] += cell[i]
        cum_layers[0].append(run[0])
        cum_layers[1].append(run[0] + run[1])
        cum_layers[2].append(run[0] + run[1] + run[2])
        cum_layers[3].append(run[0] + run[1] + run[2] + run[3])
    card_top("token burn", f"6h cumulative {G.dot} {num(total_burn)}")
    chart_layers(cum_layers, 4, ["accent", "ok", "warn", "num"], lambda v: num(v), slots[0])
    kpi(
        [
            ("read cache", num(part_totals[1]), "accent"),
            ("read new", num(part_totals[2]), "ok"),
            ("write", num(part_totals[3]), "warn"),
            ("out", num(part_totals[0]), "num"),
        ]
    )
    nr = [0, 0, 0]
    bounds2 = [[], [], []]
    for cell in cells:
        nr[0] += cell[2]
        nr[1] += cell[3]
        nr[2] += cell[0]
        bounds2[0].append(nr[0])
        bounds2[1].append(nr[0] + nr[1])
        bounds2[2].append(nr[0] + nr[1] + nr[2])
    blank()
    sub = Line().add(" ")
    sub.add("non-cache", "title")
    sub.add("  read new ", "dim").add(G.block * 3, "ok")
    sub.add("  write ", "dim").add(G.block * 3, "warn")
    sub.add("  out ", "dim").add(G.block * 3, "num")
    sub.add(f"   {num(nr[0] + nr[1] + nr[2])} tokens, own scale", "dim")
    card_line(sub)
    chart_layers(bounds2, 3, ["ok", "warn", "num"], lambda v: num(v), slots[0])
    card_bottom()

    # ---------------------------------------------------------------- history
    with m.history_lock:
        hist = m.history.hourly_series(now, span_hours)
    span_label = f"{span_hours}h" if span_hours < 48 else f"{span_hours // 24}d"
    pending = sum(1 for s in sessions if getattr(s, "scan_pos", 1) < getattr(s, "scan_end", 0))
    hist_totals = [sum(cell) for cell in hist]
    hist_parts = [sum(cell[i] for cell in hist) for i in range(4)]
    right = f"{span_label} {G.dot} {num(sum(hist_totals))} tokens"
    if pending:
        right += f" {G.dot} scanning {pending}"
    if getattr(m, "scan_error", ""):
        right += f" {G.dot} {m.scan_error}"
    card_top("history", right)
    chart(hist_totals, 4, "accent", "edge_cyan", lambda v: num(v), now - span_hours * 3600)
    hist_total = sum(hist_totals) or 1
    kpi(
        [
            ("peak/h", num(max(hist_totals) if hist_totals else 0), "num"),
            ("cache", f"{hist_parts[1] * 100 / hist_total:.1f}%", "accent"),
            ("new", num(hist_parts[2]), "ok"),
            ("write", num(hist_parts[3]), "warn"),
            ("out", num(hist_parts[0]), "num"),
        ]
    )
    card_bottom()

    # ---------------------------------------------------------------- tools
    with m.history_lock:
        st_tools = m.history.tool_totals()
    st_tools.update(tools)
    total_all = sum(st_tools.values()) or 1
    card_top("tools", f"all time {G.dot} {total_all} calls")
    top_tools = st_tools.most_common(10)
    if top_tools:
        worst = top_tools[0][1]
        bar_w = max(12, inner // 3)
        name_w = 14
        for i, (name, count) in enumerate(top_tools):
            content = Line().add(" ")
            content.add(pad(clipw(name, name_w - 1), name_w), "sub")
            width_b = max(1, int(round(count / worst * bar_w)))
            content.add(G.block * width_b, "ok" if i == 0 else "accent")
            content.add(" " * (bar_w - width_b), "")
            content.add(f"{count / total_all * 100:6.1f}%", "num")
            content.add(f"{count:>7}", "dim")
            card_line(content)
    else:
        card_line(Line().add("  no tool calls recorded yet", "dim"))
    card_bottom()

    # ---------------------------------------------------------------- agents
    ranked = sorted(sessions, key=lambda x: x.totals.get("output_tokens", 0), reverse=True)[:12]
    card_top("agents by output", "loaded history")
    head = Line().add(" ")
    head.add(pad("prov", 6), "dim")
    head.add(pad("agent", 30), "dim")
    head.add("out".rjust(9), "dim")
    head.add("cache".rjust(8), "dim")
    head.add("ctx".rjust(7), "dim")
    head.add("tools".rjust(7), "dim")
    card_line(head)
    for sess in ranked:
        content = Line().add(" ")
        prov = getattr(sess, "provider", "codex")
        _, pstyle = PROVIDER_TAG.get(prov, ("cx", "p_codex"))
        content.add(pad(PROVIDER_TAG.get(prov, (prov[:2], ""))[0], 6), pstyle)
        content.add(pad(clipw(sess.name(), 29), 30), "sub" if sess.parent else "title")
        content.add(f"{num(sess.totals.get('output_tokens')):>9}", "num")
        pct = sess.cache_pct()
        content.add(f"{(f'{pct:.0f}%' if pct else '-'):>8}", "ok" if pct and pct >= 80 else "dim")
        ctx = sess.ctx_pct()
        content.add(f"{(f'{ctx:.0f}%' if ctx else '-'):>7}", "dim")
        content.add(f"{sum(getattr(sess, 'tool_counts', Counter()).values()):>7}", "dim")
        card_line(content)
    card_bottom()

    return body


def detail_body(m: Monitor, s, now: float, width: int, rows: list) -> list[Line]:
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
        if s.first_ts:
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
        if s.first_ts:
            c.add(clock(s.first_ts, "%Y-%m-%d %H:%M"), "num")
            c.add(f" · {short_age(now - s.first_ts)} old", "dim")
        else:
            c.add("-", "dim")
    kv("started", with_started)

    def with_model(c: Line) -> None:
        c.add(s.model or "-", "num")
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
    kv("cost", lambda c: add_cost_line(c, s))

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

    # timeline
    segs = [seg for seg in s.timeline if seg[1] > now - 600]
    if segs:
        cells = [" "] * inner
        span = 600.0
        for start_t, end_t, kind in segs:
            a = max(0, min(inner - 1, int((start_t - (now - span)) / span * inner)))
            b = max(a, min(inner - 1, int((end_t - (now - span)) / span * inner)))
            for i in range(a, b + 1):
                cells[i] = kind
        strip = Line().add(" ")
        strip.add(pad("history", 9), "dim")
        for kind in cells:
            if kind == "think":
                strip.add(G.t_think, "accent")
            elif kind == "tool":
                strip.add(G.t_exec, "ok")
            elif kind == "msg":
                strip.add(G.t_msg, "warn")
            elif kind == "agent":
                strip.add(G.t_agent, "sub")
            else:
                strip.add(G.h, "dim")
        row(strip)
        legend = Line().add(" ")
        legend.add(pad("", 9), "dim")
        legend.add(f"{G.t_think} thinking  ", "accent")
        legend.add(f"{G.t_exec} exec  ", "ok")
        legend.add(f"{G.t_msg} reply  ", "warn")
        legend.add(f"{G.t_agent} subagent  ", "sub")
        legend.add(f"{clock(now - 600, '%H:%M')} -> now", "dim")
        row(legend)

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
        row(Line().add(" ").add(f"subagents ({len(kids)})", "dim"))
        for _, kid, _p in kids:
            klevel, kicon, klabel = state_cell(kid, now)
            kt = safe_tps(kid, now)
            content = Line().add("   ")
            content.add(f"{kicon} ", klevel)
            content.add(pad(clip(kid.name(), 22), 23), "sub")
            content.add(pad(clip(klabel, 18), 19), klevel)
            content.add(f"{num((kid.totals or {}).get('output_tokens')):>7}", "num")
            content.add(" out", "dim")
            content.add(f"{(f'{kt:.1f}' if kt else '-'):>7}", "ok" if kt else "dim")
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
) -> tuple[list[Line], int]:
    width = max(60, width)
    out: list[Line] = []
    rows = rows or []
    shown = visible_rows(rows, expand_all, expand_ids)
    counts = child_counts(rows)
    if stats:
        all_sessions = list(m.sessions.values())
        stat_n = len([x for x in all_sessions if getattr(x, "buckets", None) or getattr(x, "scan_buckets", None)])
        body = stats_body(m, now, width, all_sessions, stats_span)
        view = max(3, height - 4)
        top = max(0, min(stats_scroll, max(0, len(body) - view)))
        out = [
            panel_top(
                Line().add("STATS", "title"),
                f"{HOST} · {datetime.fromtimestamp(now).strftime('%m-%d %H:%M')} · {stat_n} agents",
                width,
            )
        ]
        out.extend(body[top : top + view])
        out.append(panel_bottom(width))
        foot = Line().add(" ")
        for i, (key, what) in enumerate((("s/esc", "back"), ("h", "span"), ("j/k", "scroll"), ("q", "quit"))):
            if i:
                foot.add("  ·  ", "dim")
            foot.add(key, "accent").add(f" {what}", "dim")
        out.append(foot.fit(width - 1))
        return out, len(shown), top

    if detail and shown:
        s = shown[min(selected, len(shown) - 1)][1]
        _, pstyle = PROVIDER_TAG.get(getattr(s, "provider", "codex"), ("cx", "p_codex"))
        body = detail_body(m, s, now, width, rows)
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
        foot = Line().add(" ")
        for i, (key, what) in enumerate((("d/esc", "back"), ("j/k", "scroll"), ("g/G", "top/bottom"), ("enter", "jump/resume"), ("q", "quit"))):
            if i:
                foot.add("  ·  ", "dim")
            foot.add(key, "accent").add(f" {what}", "dim")
        out.append(foot.fit(width - 1))
        return out, len(shown), top

    # Aggregates cover the whole current view (every provider/text filter result),
    # including subagents hidden by a collapsed root or the row budget.
    view = rows
    running = [s for _, s, _ in view if s.running]
    total_tps = 0.0
    for _depth, _s, _prefix in view:
        value, _stale = display_tps(_s, now)
        if value:
            total_tps += value

    # ---- header panel -----------------------------------------------------
    clock_at = frozen_at if (paused and frozen_at) else time.time()
    stamp = datetime.fromtimestamp(clock_at).strftime("%m-%d %H:%M:%S")
    tag = "PAUSED " if paused else ""
    shown_roots = sum(1 for depth, _s, _p in shown if depth == 0)
    hidden = max(0, (total_rows or shown_roots) - shown_roots)
    show_txt = f"show {shown_roots}" + (f"/{total_rows}" if total_rows else "")
    if hidden:
        show_txt += f" (+{hidden})"
    extra = ""
    if prov_filter:
        extra += f" · {PROVIDER_LABEL.get(prov_filter, prov_filter)}"
    if filter_text:
        extra += f" · /{filter_text}"
    if focus_name:
        extra += f" · focus {focus_name}"
    out.append(
        panel_top(
            Line().add("AGENTS", "title"),
            f"{HOST} · {tag}{stamp} · {interval:.1f}s · {show_txt}{extra}",
            width,
        )
    )

    prompt_total = sum(getattr(s, "prompt_tokens", 0) for _, s, _ in view)
    cached_total = sum(getattr(s, "cached_tokens", 0) for _, s, _ in view)
    mix: dict[str, int] = {}
    for _, s, _ in view:
        mix[getattr(s, "provider", "codex")] = mix.get(getattr(s, "provider", "codex"), 0) + 1

    summary_segs: list = []
    if paused:
        summary_segs.append(Line().add(" PAUSED ", "warn"))
    head = Line()
    head.add(f"{len(shown):3d} ", "accent").add("agents", "dim")
    if len(rows) > len(shown):
        head.add(f" +{len(rows) - len(shown)}", "dim")
    if getattr(m, "pending", 0) > 0:
        head.add(f"  loading {m.pending}", "warn")
    summary_segs.append(head)
    prov_seg = Line()
    for prov in PROVIDER_ORDER:
        cnt = mix.get(prov, 0)
        if not cnt:
            continue
        if prov_seg.width():
            prov_seg.add("  ", "")
        _, style = PROVIDER_TAG[prov]
        prov_seg.add("● ", style)
        prov_seg.add(f"{prov} ", style)
        prov_seg.add(f"{cnt}", "num")
    if prov_seg.width():
        summary_segs.append(prov_seg)
    speed_seg = Line()
    speed_seg.add(f"{len(running)} ", "ok").add("running", "dim")
    if total_tps > 0:
        speed_seg.add(f"  {total_tps:5.1f}", "num").add(" tok/s", "dim")
    else:
        speed_seg.add("   -.-", "dim").add(" tok/s", "dim")
    summary_segs.append(speed_seg)
    if prompt_total:
        cache_pct = 100.0 * cached_total / prompt_total
        cache_seg = Line()
        cache_seg.add("cache ", "dim")
        cache_seg.add(
            f"{cache_pct:.1f}%",
            "ok" if cache_pct >= 80 else ("warn" if cache_pct >= 50 else "bad"),
        )
        summary_segs.append(cache_seg)
    total_cost = 0.0
    priced = 0
    for _depth, _s, _prefix in view:
        _value = session_cost(_s)
        if _value is not None:
            total_cost += _value
            priced += 1
    if priced:
        cost_seg = Line()
        cost_seg.add("cost ", "dim")
        cost_seg.add(f"${total_cost:,.2f}", "num")
        summary_segs.append(cost_seg)
    for line_row in pack_segments(summary_segs, width - 5):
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

    def reset_badge(epoch) -> str:
        return f" ⇢{clock(epoch, '%m-%d %H:%M')}" if epoch else ""

    quota_segs: list = []

    seg = Line()
    seg.add(" codex ", "p_codex")
    if primary:
        bar, style = meter(used, 8)
        seg.add(bar, style)
        seg.add(f" {used:.0f}%/{win_label}", "num")
        seg.add(reset_badge(primary.get("resets_at")), "dim")
        credits = (rl.get("credits") or {}).get("balance")
        if credits:
            seg.add(f" · {float(credits):,.0f} cr", "dim")
        if rl.get("plan_type"):
            seg.add(f" · {rl['plan_type']}", "dim")
        age = now - (m.usage_ts or 0)
        reset_from = getattr(m, "usage_reset_from", 0.0)
        if reset_from:
            seg.add(f" (reset {clock(reset_from, '%m-%d %H:%M')})", "dim")
        elif m.usage_ts and age > 3600:
            seg.add(f" (as of {clock(m.usage_ts, '%m-%d %H:%M')})", "dim")
        burn = None if reset_from else m.burn(now)
        if burn and burn[0] > 0.2:
            rate, pct, _ = burn
            eta = (100.0 - pct) / rate if rate > 0 else 0
            seg.add(f"  +{rate:.1f}%/h", "warn")
            seg.add(f" cap in {eta:.1f}h", "bad" if eta < 12 else "warn")
        elif burn:
            seg.add("  flat", "ok")
    elif m.quota:
        ts_last, pct = sorted(m.quota.items())[-1]
        seg.add(f"{pct:.0f}%/wk", "num")
        seg.add(f" (as of {clock(ts_last, '%m-%d %H:%M')})", "dim")
    else:
        seg.add("no data", "dim")
    quota_segs.append(seg)

    agy = m.probe.value
    if not agy and m.probe.checked:
        seg = Line()
        seg.add(" agy ", "p_agy")
        seg.add("quota n/a (auth/network)", "dim")
        quota_segs.append(seg)
    if agy:
        for group in agy.get("groups") or []:
            seg = Line()
            seg.add(" agy ", "p_agy")
            seg.add(f"{group.get('short', '')} ", "dim")
            resets = group.get("resets") or {}
            week = group.get("weekly")
            five = group.get("5h")
            if week is not None:
                bar, style = meter(week, 8)
                seg.add(bar, style)
                seg.add(f" {week:.0f}%/wk", "num")
                seg.add(reset_badge(resets.get("weekly")), "dim")
            if five is not None:
                seg.add("  ", "")
                bar, style = meter(five, 8)
                seg.add(bar, style)
                seg.add(f" {five:.0f}%/5h", "num")
                seg.add(reset_badge(resets.get("5h")), "dim")
            quota_segs.append(seg)

    rec = m.rec_probe.value
    if rec:
        seg = Line()
        seg.add(" reclaude ", "p_reclaude")
        bar, style = meter(rec["used"], 8)
        seg.add(bar, style)
        seg.add(f" {rec['used']:.0f}%/wk", "num")
        seg.add(reset_badge(rec.get("resets_at")), "dim")
        if rec.get("plan"):
            seg.add(f" · {rec['plan']}", "dim")
        quota_segs.append(seg)

    for line_row in pack_segments(quota_segs, width - 5):
        out.append(panel_row(line_row, width))
    out.append(panel_bottom(width))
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
            if s.first_ts:
                return clock(s.first_ts, "%m-%d %H:%M")
            if s.id:
                return "#" + s.id[:6]
        return ""

    groups: dict[str, list] = {}
    for i, (depth, s, prefix) in enumerate(shown):
        groups.setdefault(getattr(s, "provider", "codex"), []).append((i, depth, s, prefix))
    present = [p for p in PROVIDER_ORDER if p in groups] + [p for p in groups if p not in PROVIDER_ORDER]

    items: list[tuple[str, object]] = []
    for prov in present:
        items.append(("hdr", prov))
        for entry in groups[prov]:
            items.append(("row", entry))

    header_extra = max(0, len(out) - 7)
    table_h = max(5, height - 29 - header_extra)
    sel_pos = 0
    for pos, (kind, payload) in enumerate(items):
        if kind == "row" and payload[0] == selected:
            sel_pos = pos
            break
    scroll = 0
    if len(items) > table_h:
        scroll = max(0, min(sel_pos - table_h + 1, len(items) - table_h))

    above = sum(1 for kind, _ in items[:scroll] if kind == "row")
    if above:
        out.append(Line().add(f"   ↑ {above} above", "dim"))

    for kind, payload in items[scroll : scroll + table_h]:
        if kind == "hdr":
            out.append(provider_section(payload, groups[payload], width))
        else:
            i, depth, s, prefix = payload
            has_open = expand_all or getattr(s, "id", None) in (expand_ids or set())
            kids = counts.get(getattr(s, "id", ""), 0) if (depth == 0 and not has_open) else 0
            line = agent_row(depth, s, prefix, cols, now, row_tag(s) if depth == 0 else "", kids).fit(width - 1)
            line.pad(width - 1, "sel" if i == selected else "")
            out.append(line)

    below = sum(1 for kind, _ in items[scroll + table_h :] if kind == "row")
    if below:
        out.append(Line().add(f"   ↓ {below} below", "dim"))

    if not shown:
        out.append(Line().add(f"  no agents in the last {fmt_window(m.window / 60)}", "dim"))
    out.append(Line())

    # ---- detail card ------------------------------------------------------
    if shown:
        s = shown[min(selected, len(shown) - 1)][1]
        proc = m.processes.get(s.id)
        pane = m.pane_for(s)
        bits = ["root" if not s.parent else "subagent"]
        if s.origin:
            bits.append(s.origin)
        if s.cli:
            bits.append(f"cli {s.cli}")
        _, pstyle = PROVIDER_TAG.get(getattr(s, "provider", "codex"), ("cx", "p_codex"))
        out.append(panel_top(Line().add(s.name(), pstyle), " · ".join(bits), width))

        card: list[Line] = []

        def kv(label: str, build) -> None:
            content = Line()
            content.add(pad(label, 8), "dim")
            build(content)
            if content.width() > 8:
                card.append(panel_row(content, width))

        def with_state(c: Line) -> None:
            level, icon, label = state_cell(s, now)
            c.add(f"{icon} ", level)
            c.add(label, level)
            if s.running and s.turn_start:
                c.add(f"   turn {short_age(now - s.turn_start)}", "dim")
            elif s.last_turn.get("tps"):
                c.add(f"   last turn {s.last_turn['tps']:.1f} tok/s · {num(s.last_turn.get('out'))} out", "dim")

        kv("state", with_state)

        def with_where(c: Line) -> None:
            if pane:
                c.add(pane, "accent")
                if proc.get("tty_path"):
                    c.add(f" · {proc['tty_path']}", "dim")
                if proc.get("pid"):
                    c.add(f" · pid {proc['pid']}", "dim")
                if proc.get("guess"):
                    c.add("   enter jumps here · matched by cwd", "warn" if not s.running else "dim")
                else:
                    c.add("   enter jumps here", "dim")
            elif proc.get("tty_path") or proc.get("pid"):
                c.add(proc.get("tty_path") or "?", "num")
                if proc.get("pid"):
                    c.add(f" · pid {proc['pid']}", "dim")
                c.add("   not in tmux — no jump target", "warn")
            else:
                c.add("not attached to a terminal", "dim")
                if not s.running:
                    c.add("   enter resumes in a new tmux window", "dim")
                elif (getattr(s, "origin", "") or "") == "exec":
                    c.add("   headless codex exec - nothing to attach", "dim")
                else:
                    c.add("   (vscode / detached session)", "dim")

        kv("where", with_where)

        if not s.running:
            def with_resume(c: Line) -> None:
                cmd = resume_hint(s)
                if getattr(s, "provider", "codex") != "codex" and s.cwd:
                    cmd = f"cd {s.cwd} && {cmd}"
                c.add(clip(cmd, width - 14), "accent")

            kv("resume", with_resume)

        def with_cwd(c: Line) -> None:
            c.add(clipw(s.cwd or "?", width - 26), "num")
            if s.id:
                c.add("  " + s.id[:8], "dim")

        kv("cwd", with_cwd)

        if s.first_ts:
            def with_started(c: Line) -> None:
                c.add(clock(s.first_ts, "%m-%d %H:%M"), "num")
                c.add(f" · {short_age(now - s.first_ts)} old", "dim")

            kv("started", with_started)

        def with_model(c: Line) -> None:
            c.add(s.model or "-", "num")
            if s.effort:
                c.add(f" · {s.effort}", "accent")
            if s.ctx_tokens:
                pct = s.ctx_pct()
                c.add("   ctx ", "dim")
                if pct is None:
                    c.add(f"{num(s.ctx_tokens)} (window unknown)", "num")
                else:
                    bar, style = meter(pct, 12)
                    c.add(bar, style)
                    c.add(f" {num(s.ctx_tokens)}/{num(s.ctx_window)}", "num")
                    note = getattr(s, "ctx_window_note", None)
                    if note:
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
                c.add(f"prompt {num(s.prompt_tokens)}", "num")
                if getattr(s, "provider", "") != "agy":
                    c.add(f" · cache read {num(s.cached_tokens)}", "dim")
                    c.add(f" · cache write {num(s.cache_write_tokens)}", "dim")
                c.add(f" · out {num((s.totals or {}).get('output_tokens'))}", "num")

        kv("tokens", with_tokens)
        kv("cost", lambda c: add_cost_line(c, s))

        def with_cache(c: Line) -> None:
            pct = s.cache_pct()
            if pct is None:
                c.add("no cache data yet", "dim")
                return
            style = "ok" if pct >= 80 else ("warn" if pct >= 50 else "bad")
            c.add(f"hit {pct:5.1f}%", style)
            c.add(f" · prompt {num(s.prompt_tokens)}", "dim")
            c.add(f" · read {num(s.cached_tokens)}", "num")
            if getattr(s, "cache_write_tokens", 0):
                c.add(f" · write {num(s.cache_write_tokens)}", "dim")
            if s.last_cache_pct is not None:
                c.add(f" · last step {s.last_cache_pct:.0f}%", "dim")
            if not getattr(s, "backfill_done", True) and getattr(s, "backfill_end", 0):
                pct = 100.0 * s.backfill_pos / s.backfill_end
                c.add(f" · scanning history {pct:.0f}%", "warn")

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

        if s.last_prompt:
            def with_prompt(c: Line) -> None:
                if s.last_prompt_ts:
                    c.add(clock(s.last_prompt_ts, "%H:%M") + "  ", "dim")
                c.add(clip(s.last_prompt, width - 26), "")

            kv("prompt", with_prompt)

        def with_speed(c: Line) -> None:
            tps, stale = display_tps(s, now)
            if tps and not stale:
                c.add(f"{tps:5.1f}", "ok")
                c.add(" tok/s now", "dim")
            elif tps:
                c.add(f"{tps:5.1f}", "dim")
                c.add(f" tok/s (last, {short_age(now - s.last_tps_ts)} ago - step still running)", "dim")
            else:
                c.add("    -", "dim")
                c.add(" tok/s (waiting)" if s.running else " tok/s (idle)", "dim")
            if s.step_tps and tps:
                c.add(f" · step {s.step_tps:.1f}", "dim")
            if s.last_turn.get("tps"):
                c.add(f" · last turn {s.last_turn['tps']:.1f}", "dim")
            if s.bytes_per_s:
                if s.bytes_per_s:
                    c.add(f" · write {s.bytes_per_s / 1024:.1f} KB/s", "dim")

        kv("speed", with_speed)

        # timeline strip: last 10 minutes of reasoning / exec / replies
        segs = [seg for seg in s.timeline if seg[1] > now - 600]
        if segs:
            span = 600.0
            inner = width - 5
            cells = [" "] * inner
            for start_t, end_t, kind in segs:
                a = int((start_t - (now - span)) / span * inner)
                b = int((end_t - (now - span)) / span * inner)
                a = max(0, min(inner - 1, a))
                b = max(a, min(inner - 1, b))
                for i in range(a, b + 1):
                    cells[i] = kind
            strip = Line().add(" ")
            strip.add(pad("history", 8), "dim")
            for kind in cells:
                if kind == "think":
                    strip.add(G.t_think, "accent")
                elif kind == "tool":
                    strip.add(G.t_exec, "ok")
                elif kind == "msg":
                    strip.add(G.t_msg, "warn")
                elif kind == "agent":
                    strip.add(G.t_agent, "sub")
                else:
                    strip.add(G.h, "dim")
            card.append(panel_row(strip, width))
            legend = Line().add(" ")
            legend.add(pad("", 8), "dim")
            legend.add(f"{G.t_think} thinking  ", "accent")
            legend.add(f"{G.t_exec} exec  ", "ok")
            legend.add(f"{G.t_msg} reply  ", "warn")
            legend.add(f"{G.t_agent} subagent  ", "sub")
            legend.add(f"{clock(now - 600, '%H:%M')} -> now", "dim")
            card.append(panel_row(legend, width))

        kids = [c for c in rows if c[1].parent == s.id]
        if kids:
            card.append(panel_mid(width, f"subagents ({len(kids)})"))
            for _, kid, _p in kids[:8]:
                level, icon, label = state_cell(kid, now)
                kt = safe_tps(kid, now)
                content = Line().add(" ")
                content.add(f"{icon} ", level)
                content.add(pad(clip(kid.name(), 16), 17), "sub")
                content.add(pad(clip(label, 18), 19), level)
                content.add(f"{num((kid.totals or {}).get('output_tokens')):>6}", "num")
                content.add(" out", "dim")
                content.add(f"{(f'{kt:.1f}' if kt else '-'):>7}", "ok" if kt else "dim")
                content.add(" t/s", "dim")
                pct = kid.ctx_pct()
                if pct is not None:
                    bar, style = meter(pct, 8)
                    content.add("  ")
                    content.add(bar, style)
                    content.add(f" {pct:3.0f}%", "dim")
                card.append(panel_row(content, width))

        if s.events:
            card.append(panel_mid(width, "recent"))
            for ts, glyph, text in list(s.events)[-12:]:
                name = ICON_NAME.get(glyph, "idle")
                icon = G.icons.get(name, ".")
                content = Line().add(" ")
                content.add(clock(ts) + " ", "dim")
                content.add(f"{icon} ", "ok" if name == "tool" else "accent")
                content.add(clip(text, width - 18), "dim")
                card.append(panel_row(content, width))

        room = height - len(out) - 3
        out.extend(card[: max(0, room)])
        out.append(panel_bottom(width))

    # ---- footer -----------------------------------------------------------
    foot = Line().add(" ")
    if flash:
        foot.add("! ", "bad").add(flash, "warn")
    else:
        pairs = [
            ("enter", "jump/resume"),
            ("d", "detail"),
            ("s", "stats"),
            ("o", "resume new"),
            ("j/k", "move"),
            ("+/-", "show more/less"),
            ("t", "provider"),
            ("/", "filter"),
            ("f", "focus"),
            ("->/<-", "open/close"),
            ("p", "procs"),
            ("r", "refresh"),
            ("space", "pause"),
            ("q", "quit"),
        ]
        for i, (key, what) in enumerate(pairs):
            if i:
                foot.add("  ·  ", "dim")
            foot.add(key, "accent").add(f" {what}", "dim")
    out.append(foot.fit(width - 1))

    return out, len(shown), 0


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


def curses_main(stdscr, m: Monitor, interval: float) -> None:
    curses.curs_set(0)
    stdscr.timeout(int(max(0.2, min(2.0, interval)) * 1000))
    attrs = init_attrs()

    selected = 0
    paused = False
    expand_all = False
    expand_ids: set[str] = set()
    detail = False
    detail_scroll = 0
    stats = False
    stats_scroll = 0
    row_limit = int(load_ui_state().get("row_limit", 30) or 30)
    if row_limit not in ROW_STEPS:
        row_limit = min(ROW_STEPS, key=lambda v: abs(v - row_limit))
    prov_filter = str(load_ui_state().get("prov_filter", "") or "")
    last_key = 0.0
    last_key_ch = 0
    filter_text = ""
    filter_edit = False
    focus_id: str | None = None
    selected_id: str | None = None
    spans = [24, 168, 720, 2160]
    stats_span = int(load_ui_state().get("stats_span", 168))
    if stats_span not in spans:
        stats_span = 168
    last_poll = 0.0
    last_proc = 0.0
    flash = ""
    flash_until = 0.0
    frozen_at = 0.0
    rows: list = []
    shown: list = []

    if not os.environ.get("AGENT_MONITOR_NO_UPDATE"):
        threading.Thread(target=update_worker, name="update", daemon=True).start()

    while True:
        now = time.time()
        if _UPDATE_READY:
            # a new version was fetched in the background: flush state and re-exec
            try:
                m._record_history()
            except Exception:
                pass
            try:
                with open(os.path.join(os.path.dirname(HISTORY_PATH), "update.log"), "a", encoding="utf-8") as fh:
                    fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} updated to {_UPDATE_READY}, restarting\n")
            except OSError:
                pass
            try:
                curses.endwin()
            except Exception:
                pass
            os.execv(sys.executable, [sys.executable] + sys.argv)
        if shown:
            m.focus_path = shown[min(selected, len(shown) - 1)][1].path
        if not paused and now - last_poll >= interval:
            m.poll(now)
            last_poll = now
        if now - last_proc > 20:
            m.processes.refresh()
            last_proc = now

        if filter_edit:
            flash = f"filter: {filter_text}"
            flash_until = now + 5
        height, width = stdscr.getmaxyx()
        rows = m.roots_and_rows(now)
        if prov_filter:
            rows = [r for r in rows if getattr(r[1], "provider", "codex") == prov_filter]
        root_ids = [getattr(r[1], "id", None) for r in rows if r[0] == 0]
        total_rows = len(root_ids)
        if row_limit and total_rows > row_limit:
            # spread the budget evenly so no provider disappears entirely
            present = []
            for r in rows:
                if r[0] == 0:
                    prov = getattr(r[1], "provider", "codex")
                    if prov not in present:
                        present.append(prov)
            quota = max(1, row_limit // max(1, len(present)))
            counts: dict[str, int] = {}
            kept = []
            skip = False
            for item in rows:
                if item[0] == 0:
                    prov = getattr(item[1], "provider", "codex")
                    counts[prov] = counts.get(prov, 0) + 1
                    skip = counts[prov] > quota
                if not skip:
                    kept.append(item)
            rows = kept
        rows = apply_view(rows, filter_text, focus_id)
        shown = visible_rows(rows, expand_all or bool(filter_text or focus_id), expand_ids)
        if selected_id:
            for pos, (_depth, cand, _prefix) in enumerate(shown):
                if getattr(cand, "id", None) == selected_id:
                    selected = pos
                    break
        if selected >= len(shown):
            selected = max(0, len(shown) - 1)
        if flash and now > flash_until:
            flash = ""
        focus_name = ""
        if focus_id:
            focus_name = next((x.name() for x in m.sessions.values() if x.id == focus_id), focus_id[:8])
        lines, _, effective_scroll = render(
            m, now, width, height, selected, rows, paused, interval, flash,
            expand_all, expand_ids, frozen_at, detail, detail_scroll, stats, stats_scroll, stats_span,
            row_limit, total_rows, prov_filter, filter_text, focus_name,
        )
        if stats:
            stats_scroll = effective_scroll
        elif detail:
            detail_scroll = effective_scroll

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

        ch = stdscr.getch()
        if ch == -1:
            continue
        last_key, last_key_ch = now, ch
        # ---- inline text filter -----------------------------------------
        if filter_edit:
            if ch in (10, 13):
                filter_edit = False
            elif ch == 27:
                filter_edit = False
                filter_text = ""
            elif ch in (8, 127, curses.KEY_BACKSPACE):
                filter_text = filter_text[:-1]
            elif 32 <= ch < 127:
                filter_text += chr(ch)
            else:
                filter_edit = False
            selected = 0
            stdscr.clear()
            continue

        if ch in (ord("+"), ord("="), ord("-"), ord("_")) and not stats and not detail:
            steps = list(ROW_STEPS)
            current = row_limit if row_limit in steps else steps[-1]
            idx = steps.index(current)
            idx = min(len(steps) - 1, idx + 1) if ch in (ord("+"), ord("=")) else max(0, idx - 1)
            row_limit = steps[idx]
            save_ui_state(row_limit=row_limit)
            flash = f"show {row_limit if row_limit < 10 ** 6 else 'all'} agents"
            flash_until = time.time() + 2
            stdscr.clear()
            continue
        if ch in (ord("t"), ord("T")) and not stats and not detail:
            order = [""] + list(PROVIDER_ORDER)
            try:
                nxt = order[(order.index(prov_filter) + 1) % len(order)]
            except ValueError:
                nxt = ""
            prov_filter = nxt
            save_ui_state(prov_filter=prov_filter)
            selected = 0
            flash = "all providers" if not prov_filter else PROVIDER_LABEL.get(prov_filter, prov_filter)
            flash_until = time.time() + 2
            stdscr.clear()
            continue
        if ch == ord("/") and not stats and not detail:
            filter_edit = True
            filter_text = ""
            stdscr.clear()
            continue
        if ch in (ord("f"), ord("F")) and not stats and not detail:
            if shown:
                cur = shown[min(selected, len(shown) - 1)][1]
                root = cur
                guard = 0
                while getattr(root, "parent", None) in m.by_id and guard < 20:
                    root = m.by_id[root.parent]
                    guard += 1
                rid = getattr(root, "id", None)
                focus_id = None if focus_id == rid else rid
                selected = 0
                flash = "focus off" if focus_id is None else f"focus {root.name()}"
                flash_until = time.time() + 2
            stdscr.clear()
            continue
        if ch in (curses.KEY_RIGHT, ord("l"), curses.KEY_LEFT, ord("h")):
            if shown and not detail and not stats:
                cur = shown[min(selected, len(shown) - 1)][1]
                root = cur
                guard = 0
                while getattr(root, "parent", None) in m.by_id and guard < 20:
                    root = m.by_id[root.parent]
                    guard += 1
                rid = getattr(root, "id", None)
                if rid:
                    if ch in (curses.KEY_RIGHT, ord("l")):
                        expand_ids.add(rid)
                        flash = f"opened {root.name()}"
                    else:
                        expand_ids.discard(rid)
                        flash = f"closed {root.name()}"
                    flash_until = time.time() + 2
            stdscr.clear()
            continue
        if ch == ord("Z"):
            expand_all = not expand_all
            expand_ids.clear()
            flash = "all subagents shown" if expand_all else "all subagents collapsed"
            flash_until = time.time() + 2
            selected = 0 if not shown else min(selected, len(visible_rows(rows, expand_all, expand_ids)) - 1)
            stdscr.clear()
            continue
        if ch == ord("z"):
            if shown:
                current = shown[min(selected, len(shown) - 1)][1]
                root = current
                seen_ids: set[str] = set()
                while getattr(root, "parent", None) in m.by_id and root.parent not in seen_ids:
                    seen_ids.add(root.parent)
                    root = m.by_id[root.parent]
                rid = getattr(root, "id", None)
                if rid:
                    if rid in expand_ids:
                        expand_ids.discard(rid)
                        flash = f"collapsed {root.name()}"
                    else:
                        expand_ids.add(rid)
                        flash = f"expanded {root.name()}"
                    flash_until = time.time() + 2
                    fresh = visible_rows(rows, expand_all, expand_ids)
                    for pos, (depth, cand, _p) in enumerate(fresh):
                        if depth == 0 and getattr(cand, "id", None) == rid:
                            selected = pos
                            break
                    selected = max(0, min(selected, len(fresh) - 1))
            stdscr.clear()
            continue
        if ch in (ord("q"), 3):
            return
        if ch == 27:
            if filter_text or focus_id or filter_edit:
                filter_text = ""
                focus_id = None
                filter_edit = False
                selected = 0
                stdscr.clear()
                continue
            if stats:
                stats = False
                stats_scroll = 0
                stdscr.clear()
                continue
            if detail:
                detail = False
                detail_scroll = 0
                stdscr.clear()
                continue
            continue
        if ch in (ord("s"), ord("S")):
            stats = not stats
            stats_scroll = 0
            if stats:
                detail = False
            stdscr.clear()
            continue
        if stats:
            if ch in (ord("h"), ord("H")):
                idx = (spans.index(stats_span) + 1) % len(spans) if stats_span in spans else 0
                stats_span = spans[idx]
                save_ui_state(stats_span=stats_span)
                stats_scroll = 0
                stdscr.clear()
            elif ch in (ord("j"), curses.KEY_DOWN):
                stats_scroll += 1
                stdscr.clear()
            elif ch in (ord("k"), curses.KEY_UP):
                stats_scroll = max(0, stats_scroll - 1)
                stdscr.clear()
            elif ch in (curses.KEY_NPAGE,):
                stats_scroll += 10
                stdscr.clear()
            elif ch in (curses.KEY_PPAGE,):
                stats_scroll = max(0, stats_scroll - 10)
                stdscr.clear()
            elif ch == ord("g"):
                stats_scroll = 0
                stdscr.clear()
            elif ch in (ord("G"), curses.KEY_END):
                stats_scroll = 10 ** 6
                stdscr.clear()
            continue
        if ch in (ord("d"), ord("D")):
            detail = not detail
            detail_scroll = 0
            stdscr.clear()
            continue
        if detail:
            if ch in (ord("j"), curses.KEY_DOWN):
                detail_scroll += 1
                stdscr.clear()
            elif ch in (ord("k"), curses.KEY_UP):
                detail_scroll = max(0, detail_scroll - 1)
                stdscr.clear()
            elif ch in (curses.KEY_NPAGE, ord("J")):
                detail_scroll += 10
                stdscr.clear()
            elif ch in (curses.KEY_PPAGE, ord("K")):
                detail_scroll = max(0, detail_scroll - 10)
                stdscr.clear()
            elif ch == ord("g"):
                detail_scroll = 0
                stdscr.clear()
            elif ch in (ord("G"), curses.KEY_END):
                detail_scroll = 10 ** 6
                stdscr.clear()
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
                        show_hint(client, f"codex-agents -> resumed {opened}")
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
                        f"codex-agents -> resumed {opened}   return: {prefix} then Shift-Tab (switch-client -l)",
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
                        f"codex-agents -> {pane}   return: {prefix} then Shift-Tab (switch-client -l)   or {prefix} s",
                    )
                stdscr.clear()
                curses.doupdate()
            continue
        if ch in (curses.KEY_NPAGE, ord("J")):
            selected = min(selected + 10, max(0, len(shown) - 1))
        elif ch in (curses.KEY_PPAGE, ord("K")):
            selected = max(selected - 10, 0)
        elif ch in (ord("j"), curses.KEY_DOWN):
            selected = min(selected + 1, max(0, len(shown) - 1))
        elif ch in (ord("k"), curses.KEY_UP):
            selected = max(selected - 1, 0)
        elif ch == ord("g"):
            selected = 0
        elif ch in (ord("G"), curses.KEY_END):
            selected = max(0, len(shown) - 1)
        elif ch in (ord("r"), ord("R")):
            m.poll(time.time())
            m.probe.force()
            m.rec_probe.force()
            last_poll = time.time()
            if paused:
                paused = False
                frozen_at = 0.0
                flash, flash_until = "resumed", time.time() + 2
        elif ch == ord("p"):
            m.processes.refresh()
            last_proc = time.time()
        elif ch == ord(" "):
            paused = not paused
            if paused:
                frozen_at = time.time()
                flash, flash_until = "paused - data frozen, space resumes", time.time() + 3
            else:
                frozen_at = 0.0
                flash, flash_until = "resumed", time.time() + 2
        if shown and not stats and not detail:
            selected_id = getattr(shown[min(selected, len(shown) - 1)][1], "id", None)


# --------------------------------------------------------------------------- update

UPDATE_API = "https://api.github.com/repos/Edgarrrrrr/agent-monitor/commits?path=agent-monitor.py&per_page=1"
UPDATE_URL = "https://raw.githubusercontent.com/Edgarrrrrr/agent-monitor/main/agent-monitor.py"
UPDATE_EVERY = 6 * 3600
# Bumped on every change to this file (the sync helper sets it): a fetched copy
# with a lower BUILD is a stale CDN/API answer and must not be installed.
BUILD = 20261221230119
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
    global G
    ap = argparse.ArgumentParser(
        description="Live terminal dashboard for local AI coding agents (Codex, Antigravity, ReClaude)"
    )
    ap.add_argument("--once", action="store_true", help="print one snapshot and exit")
    ap.add_argument("--json", action="store_true", help="emit a JSON snapshot and exit")
    ap.add_argument("--window", type=float, default=None, help="minutes of history to load (default 10080 = 7 days)")
    ap.add_argument("--interval", type=float, default=1.5, help="refresh seconds (default 1.5)")
    ap.add_argument("--width", type=int, default=0, help="width for --once (default 150)")
    ap.add_argument("--height", type=int, default=0, help="height for --once (default 46)")
    ap.add_argument("--ascii", action="store_true", help="force ASCII glyphs")
    ap.add_argument("--settle", type=float, default=0.0, help="extra seconds to wait before --once snapshot")
    ap.add_argument("--update", action="store_true", help="fetch the latest version from GitHub and replace this script")
    args = ap.parse_args()

    if args.update:
        status, message = update_once()
        print(message)
        return 0 if status in ("same", "updated") else 1

    G = Glyphs(not args.ascii and detect_unicode(sys.stdout))

    ui = load_ui_state()
    window_min = args.window if args.window is not None else 10080.0
    m = Monitor(window_min, max_new=10_000 if (args.once or args.json) else 6)
    now = time.time()
    m.poll(now)
    if args.settle:
        deadline = time.time() + args.settle
        while time.time() < deadline:
            time.sleep(0.5)
            m.poll(time.time())
    if args.once or args.json:
        if args.json:
            rows = m.roots_and_rows(now)
            payload = []
            for depth, s, _ in rows:
                payload.append(
                    {
                        "id": s.id,
                        "parent": s.parent,
                        "kind": s.kind,
                        "name": s.name(),
                        "agent_path": s.agent_path,
                        "cwd": s.cwd,
                        "model": s.model,
                        "effort": s.effort,
                        "running": s.running,
                        "state": s.status(time.time())[2],
                        "ctx_pct": s.ctx_pct(),
                        "tokens": s.totals,
                        "cost_usd": None if session_cost(s) is None else round(session_cost(s), 4),
                        "tok_per_s": s.window_tps(),
                        "step_tok_per_s": s.step_tps,
                        "last_turn": s.last_turn,
                        "subagents": s.subs,
                        "pane": m.processes.get(s.id).get("pane"),
                        "path": s.path,
                    }
                )
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(text_snapshot(m, args.width or 150, args.height or 46, time.time()))
        return 0

    try:
        curses.wrapper(curses_main, m, args.interval)
    except KeyboardInterrupt:
        pass
    except curses.error as exc:
        print(f"curses error: {exc}", file=sys.stderr)
        return 1
    finally:
        m.history.save(force=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
