#!/usr/bin/env python3
"""Repair legacy agent-monitor history. The input and provider logs are read-only."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time


def _load_monitor():
    """Load the sibling script without invoking its CLI or requiring installation."""
    path = Path(__file__).resolve().with_name("agent-monitor.py")
    spec = importlib.util.spec_from_file_location("agent_monitor", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


monitor = _load_monitor()


# Match only the CLI's structured completion line. Do not parse question text.
_SIDE_END = re.compile(
    rb"^I(\d{4} \d\d:\d\d:\d\d\.\d+)\s+\d+\s+btw_manager\.go:\d+\] "
    rb"btw side question ([0-9a-f-]{36}) ended after (\S+) and (\d+) tool calls?"
)


def side_questions(log_dir):
    questions = {}
    for path in sorted(Path(log_dir).glob("cli-*.log")):
        try:
            with path.open("rb") as stream:
                for line in stream:
                    if b"btw side question " not in line:
                        continue
                    match = _SIDE_END.match(line)
                    if not match:
                        continue
                    timestamp, sid, elapsed, calls = (x.decode("ascii") for x in match.groups())
                    pieces = re.findall(r"(\d+(?:\.\d+)?)(ms|[hms])", elapsed)
                    if not pieces or "".join(n + unit for n, unit in pieces) != elapsed:
                        continue
                    started = datetime.strptime(path.stem[4:], "%Y%m%d_%H%M%S")
                    year = started.year + int(started.month == 12 and timestamp.startswith("01"))
                    end = datetime.strptime(str(year) + timestamp, "%Y%m%d %H:%M:%S.%f")
                    seconds = sum(float(n) * {"ms": .001, "s": 1, "m": 60, "h": 3600}[unit]
                                  for n, unit in pieces)
                    questions[sid] = (end.timestamp() - seconds, int(calls))
        except (OSError, ValueError):
            continue
    return questions


def source_steps(path):
    """Read metering metadata in step order. Never open step text or prompts."""
    db = monitor._agy_connect(str(path))
    try:
        rows = []
        for (meta,) in db.execute("SELECT metadata FROM steps ORDER BY idx"):
            created, end, usage, _ = monitor.agy_step_usage(meta or b"")
            if usage and (end or created):
                rows.append((end or created, *(usage.get(i, 0) for i in (2, 3, 4, 5))))
        return rows
    finally:
        db.close()


def replay(rows, legacy):
    """Reproduce the exact historic counter to identify a copied prefix only.

    Older monitors interpreted cache reads as total context and discarded
    concurrent events in one second. Never use these values to reprice a model.
    """
    by_hour = defaultdict(list)
    last = 0
    for stamp, fresh, output, write, read in rows:
        if legacy:
            if stamp <= last or not (fresh or output):
                continue
            last = stamp
            read, write = max(0, read - fresh), 0
        hour = str(int(stamp // 3600) * 3600)
        by_hour[hour].append((stamp, (output, read, fresh, write)))
    return by_hour


def vector(events):
    parts = [0] * 4
    for _, cell in events:
        for i, n in enumerate(cell):
            parts[i] += n
    return tuple(parts)


def reconcile_forks(history, questions, sources):
    """Require an unambiguous source and a matching initial hour in all four fields."""
    pending = {key: e for key, e in history.sessions.items()
               if key.startswith("agy:") and "daily_usage" not in e
               and not e.get("reconciliation") and e.get("hourly")
               and all(isinstance(v, list) and len(v) == 4 and all(isinstance(n, int) and n >= 0 for n in v)
                       for v in e["hourly"].values())}
    if not pending:
        return 0
    index = defaultdict(set)
    streams = {}
    first = set()
    for entry in pending.values():
        hour = min(entry["hourly"], key=int)
        first.add((hour, tuple(entry["hourly"][hour])))
    for sid, records in sources:
        if not records or not history.sessions.get("agy:" + sid, {}).get("daily_usage"):
            continue
        for legacy in (False, True):
            hours = replay(records, legacy)
            if not hours:
                continue
            start = min(hours, key=int)
            if (start, vector(hours[start])) not in first:
                continue
            streams[sid, legacy] = hours
            for h, events in hours.items():
                index[h, vector(events)].add((sid, legacy))
    repaired = 0
    for key, entry in pending.items():
        sid = key.partition(":")[2]
        original = entry["hourly"]
        hours = sorted(original, key=int)
        matches = Counter(source for h in hours for source in index.get((h, tuple(original[h])), ()))
        if not matches:
            continue
        best, score = matches.most_common(1)[0]
        if (sum(n == score for n in matches.values()) != 1
                or best not in index[hours[0], tuple(original[hours[0]])]):
            continue
        parent, legacy = best
        start, calls = questions.get(sid, (None, None))
        # Without an independent /btw event, require a sustained identical
        # sequence and retain every nonmatching hour (including the tail).
        if start is None and (score < 3 or any(best not in index[h, tuple(original[h])] for h in hours[:3])):
            continue
        if start is not None and int(hours[0]) + 3600 > start and score < 3:
            continue
        remaining = {}
        copied = {}
        for h in hours:
            raw = original[h]
            events = streams[best].get(h, ())
            if start is not None and int(h) + 3600 <= start:
                # A temporary side question cannot incur costs before it exists.
                before = tuple(raw)
            elif start is None:
                before = tuple(raw) if best in index[h, tuple(raw)] else (0,) * 4
            else:
                # The duration is rounded. Leave coincident boundary steps
                # unresolved and never subtract more than any logged component.
                before = vector(event for event in events if event[0] < start - 1)
                if any(a > b for a, b in zip(before, raw)):
                    before = (0,) * 4
            rest = [b - a for a, b in zip(before, raw)]
            if any(rest):
                remaining[h] = rest
            if any(before):
                copied[h] = list(before)
        if not copied:
            continue
        # Keep original readings for audit and rollback. Resolve the parent
        # model separately, after isolating the branch's own residual.
        proof = {"parent": parent, "matched_hours": score, "original_hourly": original,
                 "original_tools": entry.get("tools", {}), "original_out": entry.get("out", 0),
                 "copied": copied, "counter": "legacy" if legacy else "current"}
        if start is not None:
            proof["started"] = start
            proof["tool_calls"] = calls
        tools = {"/btw (unclassified)": calls} if calls else {}
        entry.update(hourly=remaining, out=sum(v[0] for v in remaining.values()), tools=tools,
                     reconciliation=proof)
        repaired += 1
    history.dirty |= bool(repaired)
    return repaired


def repair(history):
    """Fill exact archives before looking for old side-question copies."""
    changes = []
    owners = {}
    for provider, files in (("opclaude", monitor.opclaude_archives(history)),
                            ("agy", monitor.discover_agy_transcripts())):
        for stamp, path, sid, parent in files:
            key = f"{provider}:{sid}"
            if provider == "agy":
                session = monitor.load_agy_transcript(path)
            else:
                session = monitor.ClaudeSession(path, provider, parent, 0, owners=owners)
            if not session.history_complete or session.id != sid or not session.daily_usage:
                continue
            prev = history.sessions.get(key, {})
            history.record_session(session)
            record = history.sessions[key]
            record["archive_revision"] = [stamp, os.environ.get("TZ") or str(time.tzname)]
            if prev != record:
                history.dirty = True
                changes.append(key)
    def sources():
        for path in Path(monitor.AGY_CONVERSATIONS).glob("*.db"):
            try:
                yield path.stem, source_steps(path)
            except (OSError, sqlite3.Error):
                continue
    n = reconcile_forks(history, side_questions(Path(monitor.AGY_ROOT, "log")), sources())
    return {"replayed": dict(Counter(k.partition(":")[0] for k in changes)), "reconciled": n,
            "parent_estimates": monitor.estimate_agy_branches(history)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, default=Path(monitor.HISTORY_PATH),
                        help="Read an existing history file (defaults to the monitor's history).")
    parser.add_argument("--output", type=Path, help="New path for the repaired snapshot. Omit for a dry run.")
    args = parser.parse_args()
    try:
        raw = json.loads(args.history.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        parser.error(f"Cannot read history from {args.history} ({exc})")
    if not isinstance(raw, dict) or not isinstance(raw.get("sessions"), dict) or not raw["sessions"]:
        parser.error("Invalid source history")
    history = monitor.HistoryStore(os.devnull)
    history.sessions = raw["sessions"]
    changes = repair(history)
    changes["removed_copies"] = sum(sum(cell) for entry in history.sessions.values()
                                     for cell in entry.get("reconciliation", {}).get("copied", {}).values())
    if args.output:
        try:
            with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
                json.dump(raw, stream, separators=(",", ":"))
        except OSError as exc:
            parser.error(f"Cannot write snapshot to {args.output} ({exc})")
    print(json.dumps(changes))


if __name__ == "__main__":
    main()
