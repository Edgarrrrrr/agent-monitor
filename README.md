# agent-monitor

A single-file, read-only terminal dashboard for every AI coding agent running on your machine. `agent-monitor` watches the transcripts and logs that Codex CLI, Google Antigravity (`agy`), and ReClaude already write, and renders every root session and subagent on one screen: live state, tokens/s, context usage, cache hit rate, token burn, tool calls, and quota — plus one-key jump into the agent's tmux pane or resume in a new window. It uses only the Python standard library and never modifies agent state. The only network access is the optional self-updater, which fetches the latest single-file script from this repository.

```text
 AGENTS  macbook · 14:03:22 · 1.5s · show 5/23          codex 42%/7d · agy 18%/5h 61%/wk · reclaude 37%/wk
 AGENT                  STATE              MODEL                 CACHE  CONTEXT          OUT    TOK/S  TREND       AGE
 ── codex ───────────────────────────────────────────────────── 3 agents · 2 running · cache 81%
 ▸ api-refactor         > working 2m01s    gpt-5.2-codex/med      84%  ██████████  36%   1.2M    41.3  ▁▃▅▆▅▃     2m
   └─ test-fixer        * thinking 12s     gpt-5.2-codex/med      76%  ████▌       18%   220k     9.8  ▂▃▂▁       12s
 ▸ docs-sweep           + done 8m ago      gpt-5.2-codex/low      91%  ██▌          9%   640k       -  ·          8m
 ── antigravity ──────────────────────────────────────────────── 1 agent · 1 running · cache 63%
 ▸ billing-migration    > working 41s      Gemini 3 Pro/high      63%  █████▌      29%    98k    22.4  ▁▂▄▆▇▅     41s
 ── reclaude ─────────────────────────────────────────────────── 1 agent · 0 running · cache 88%
 ▸ release-notes        + done 3m ago      Claude Opus 4.5        88%  ███████▌    51%   410k       -  ·          3m
 38.2 tok/s now · 6h cache 81% · 14.6k tok/min burn · 1,204 tool calls · 3 providers
 enter jump · o resume new · z subagents · / filter · t provider · +/- rows · space pause · q quit
```

*Illustrative screen only — the real dashboard is colourised and adapts its columns to the terminal width.*

## Features

### Monitoring

- **One screen, every provider.** Codex, Antigravity (`agy`), and ReClaude get their own section with agent count, running count, and aggregate cache hit rate.
- **Per-agent rows.** Name or working directory, live state (`working`, `thinking`, `tool`, `quiet`, `done`, `idle`), model (with reasoning effort where the provider reports it), cache hit rate, context meter, cumulative output tokens, live tokens/s (only for running agents; finished ones show `-`), a 5-minute trend sparkline, and age. The header's totals (running count, tok/s, cache, cost and provider mix) cover every agent in the current filter view, including subagents hidden by a collapsed root or the row budget.
- **Estimated cost.** A `COST` column converts each session's cumulative tokens (uncached input, cache read, cache write, output) into USD with official list prices: gpt-6.3-astra / gpt-6.2-astra ($8 / $0.40 cached / $10 cache write / $40 output per 1M, standard short-context tier), Gemini 4 Neon ($3 / $0.15 / $15) and Gemini Helium ($1.50 / $0.075 / $7.50), Claude Opus 5.5 ($4 / $0.20 cache read / $5 5-minute or $8 1-hour cache write / $20 output). Claude cache writes are split by TTL from the transcript. The detail view shows the breakdown, the header shows the total of the shown rows, and `--json` includes `cost_usd`. Models without a price entry show `-`.
- **Subagent trees.** Child agents are nested under their root and collapsed by default with a `+N` badge; expand one tree or all of them.
- **Quota and burn.** Every provider shows the same shape: label, usage bar, used percentage, window and reset time. Codex adds credits/plan, recent burn rate (`%/h`) and projected time to cap; Antigravity shows its 5-hour and weekly windows **per model family** (Gemini Models and Claude and GPT models are independent quotas, both shown); ReClaude's weekly usage comes from `reclaude org` plus its reset time from the local usage cache. The header rows wrap onto extra lines on narrow terminals instead of truncating, and the table shrinks to match.
- **Adaptive polling.** Running or recently active sessions are polled about every 1.5 seconds, idle sessions every 15 seconds, and the process/tmux map every 20 seconds.
- **Pause and snapshot.** Freeze the display with `space`, or render a single plain-text or JSON snapshot for SSH, logs, or scripts.

### Navigation

- **Vim-style movement.** `j`/`k` or arrow keys, `g`/`G`, and `PgUp`/`PgDn` (also `J`/`K`).
- **Filtering without leaving the screen.** `/` opens an inline text filter over name, working directory, model, provider, and session id; `t` cycles the provider filter; `f` focuses the selected root's tree; `Esc` clears either.
- **Collapsible hierarchy.** `z` toggles the selected root's subagents, `Z` toggles all; `←`/`h` and `→`/`l` collapse and expand.
- **Configurable row budget.** `+`/`=` and `-`/`_` step through 10, 20, 30, 50, 80, 120, 200, 320, or all root rows.
- **Detail and stats views.** `d` opens a full scrollable card for the selected agent; `s` opens the stats dashboard.

### Stats

- **Overview** — agent counts, running agents, 6-hour tokens, cache hit percentage, new input, cache write, and output.
- **Throughput** — a 6-hour chart in 5-minute buckets, with now / last 5 minutes / 1-hour average / peak tokens/s.
- **Token burn** — a cumulative 6-hour chart split into cache reads, new input, cache writes, and output, plus a "non-cache" zoom of the same data.
- **Long-term history** — hourly series for 24 hours, 7 days, 30 days, or 90 days, persisted across runs.
- **Tool mix and breakdowns** — all-time top tools, a per-provider table, and the top agents by output tokens.
- **Span control** — `h` in the stats view cycles the history span; `j`/`k`, page keys, and `g`/`G` scroll.

### Integration

- **tmux jump.** `Enter` jumps to the agent's mapped pane; `b` switches back to the monitor's pane. The status hint shows the prefix and `Shift-Tab` return sequence.
- **Resume in a new window.** `o` opens the root agent in a fresh tmux window (session `agents`) in its recorded working directory, using the provider's own resume command (`codex resume <id>`, `agy --conversation <id>`, or `reclaude cli --resume <id>`).
- **Headless-aware.** Agents running without a pane (`codex exec`, detached sessions, or agents driven by another agent) are labelled as such; the monitor shows the resume command instead of pretending it can attach.
- **Scriptable snapshots.** `--once` prints a width/height-controlled text dashboard, `--json` emits a machine-readable array, and `--ascii` replaces Unicode glyphs for limited terminals.
- **Self-update.** `--update` fetches the latest `agent-monitor.py` from GitHub (via the same proxy settings as the quota probes) and replaces the running script atomically. In the interactive dashboard the check also runs in the background ~8 seconds after start and then every 6 hours: a new version is written in place and the dashboard re-execs itself automatically. Set `AGENT_MONITOR_NO_UPDATE=1` to disable the background check.

## Supported providers

| Provider | Data source | What is parsed |
| --- | --- | --- |
| **Codex CLI** | `$CODEX_HOME/sessions/**/rollout-*.jsonl` (default `~/.codex`), plus `archived_sessions/**/rollout-*.jsonl` | `session_meta` (session id, parent thread, agent path, cwd), `turn_context` (model, effort, sandbox, approval policy), `token_usage_record` (thread and turn token usage), and `event_msg` records: `task_started`/`task_complete`, `token_count` (total/last usage, `model_context_window`, `rate_limits`), `item_completed` (commands, tool calls, reasoning, replies, subagent activity) |
| **Google Antigravity** (`agy`) | `~/.gemini/antigravity-cli/conversations/*.db` and `conversation_summaries.db`, opened read-only | `steps` rows (`step_type`, protobuf `metadata`, protobuf `step_payload`, status, errors), including user/model/tool/checkpoint steps; token counts and timestamps from the protobuf metadata; conversation title, cwd, parent, and nesting depth from `conversation_summaries`; model from `gen_metadata`; running state from an open conversation database (Linux) or very recent writes |
| **ReClaude** | `~/.rec/claude/accounts/*/config/projects/**/*.jsonl` (also `~/.rec/*/config`), Claude Code transcript format | `assistant` message `usage` blocks (`input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, `output_tokens`), `tool_use` blocks, `ai-title` / `agent-name` / `last-prompt` metadata, and subagent `.meta.json` plus the `/subagents/` path convention for parent links |

Quota is sourced separately from the transcripts: Codex's newest `rate_limits` snapshot comes from a rollout; `agy usage --output-format json` and `reclaude org` are invoked periodically for the other two providers.

## Install & run

### Requirements

- **Python 3.9+** with the standard library (`curses`, `sqlite3`, and friends). There is nothing to `pip install`.
- **Linux or macOS**, with a UTF-8 terminal. A wide terminal (roughly 100+ columns) gives the best layout; the UI clamps to a minimum width.
- At least one supported provider installed and already writing its transcript/log files.
- **tmux is optional** — needed only for `Enter` jump and `o` resume. Everything else works without it.
- `ps` for process discovery. Pane correlation additionally reads `/proc` on Linux (see [Caveats](#caveats-and-limitations)).

### Install

From a clone:

```bash
git clone https://github.com/Edgarrrrrr/agent-monitor.git
cd agent-monitor
chmod +x agent-monitor.py
mkdir -p ~/.local/bin
install -m 755 agent-monitor.py ~/.local/bin/agent-monitor
```

Or as a single downloaded file:

```bash
mkdir -p ~/.local/bin
curl -fsSLo ~/.local/bin/agent-monitor \
  https://raw.githubusercontent.com/Edgarrrrrr/agent-monitor/main/agent-monitor.py
chmod +x ~/.local/bin/agent-monitor
```

If `~/.local/bin` is not on your `PATH`, add it:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

You can also run it in place with `./agent-monitor.py` or `python3 agent-monitor.py`.

### Run

```bash
agent-monitor                 # interactive curses dashboard
agent-monitor --once          # one plain-text snapshot
agent-monitor --json          # one JSON snapshot
agent-monitor --window 90     # only consider sessions touched in the last 90 minutes
```

On a busy machine the first snapshot may be incomplete while the background scanner catches up; pass `--settle 2` to keep polling for a couple of seconds first.

## Key bindings

| Key | Action |
| --- | --- |
| `j` / `k`, `↓` / `↑` | Move selection down / up |
| `g` / `G` | Jump to the first / last row |
| `PgDn` / `PgUp`, `J` / `K` | Page down / up |
| `Enter` | Jump to the agent's tmux pane; if it has no pane and is not running, resume it in a new window |
| `b` | Switch back to the pane running `agent-monitor` |
| `o` | Resume the selected root agent in a new tmux window (`agents` session) |
| `d` | Toggle the detail card for the selected agent (`d` or `Esc` to close) |
| `s` | Toggle the stats dashboard (`s` or `Esc` to close) |
| `z` / `Z` | Expand/collapse subagents for the selected root / for all roots |
| `→` / `l`, `←` / `h` | Expand / collapse the selected root's subagents |
| `+` / `=`, `-` / `_` | Show more / fewer root rows |
| `t` | Cycle the provider filter: all → codex → antigravity → reclaude |
| `/` | Inline text filter; `Enter` applies, `Esc` clears |
| `f` | Focus the selected root (hide the others); press again or `Esc` to clear |
| `Esc` | Clear filter/focus, or close the stats/detail view |
| `p` | Refresh the process and tmux pane map now |
| `r` | Force a transcript refresh and quota probes; also unpauses |
| `space` | Pause / resume data refresh |
| `q`, `Ctrl-C` | Quit |

In the stats view, `j`/`k` (or page keys) and `g`/`G` scroll, and `h` cycles the history span (24h → 7d → 30d → 90d). The detail view scrolls with `j`/`k`, `J`/`K`, and `g`/`G`; return with `d` or `Esc`. While the filter editor is open, printable keys are typed into the filter rather than treated as commands.

## CLI flags

| Flag | Description |
| --- | --- |
| `--once` | Print one text snapshot and exit (useful over SSH or in logs). |
| `--json` | Emit a JSON array instead of text. Implies snapshot mode; can be used with `--once`. |
| `--window MINUTES` | How far back to look for sessions, in minutes. Default `10080` (7 days); at least 6 hours of files are loaded regardless. |
| `--interval SECONDS` | Refresh cadence for the interactive dashboard. Default `1.5`. |
| `--width N` | Snapshot width in columns (text mode only). Default `150`. |
| `--height N` | Snapshot height in rows (text mode only). Default `46`. |
| `--ascii` | Force ASCII glyphs instead of Unicode (otherwise auto-detected). |
| `--settle SECONDS` | Keep polling for this long before printing a snapshot. Default `0`. |
| `--update` | Fetch the latest `agent-monitor.py` from GitHub, replace this script, and exit (0 = up to date or updated). |
| `-h`, `--help` | Show usage. |

## How it works

Every refresh, the monitor discovers Codex rollout files, ReClaude JSONL transcripts, and Antigravity conversation databases whose modification time is inside the lookback window. The text sources get an incremental `Tail` that reads only complete lines appended since the last poll, seeded from the last ~1.5 MB of a file (~192 KB for files untouched for 30 minutes); Antigravity reads new `steps` rows above its last-seen index through a read-only SQLite connection. A background `history-scan` thread walks the older bytes of Codex and ReClaude transcripts in chunks and folds historical token buckets and tool counts into totals; ReClaude additionally backfills pre-tail usage into its running totals, while Antigravity's step table needs no backfill. Per-session scan offsets are saved with the history so a restart does not re-count scanned bytes. Sessions that are active are polled roughly every 1.5 seconds; quiet ones back off to every 15 seconds.

Parsing is per provider. Codex is JSONL events (`token_usage_record`, `token_count`, `item_completed`, `session_meta`); ReClaude is Claude Code JSONL, where assistant `usage` blocks are deduplicated by message id because the same message is appended repeatedly while streaming, and subagents are linked by the `/subagents/` directory convention plus `.meta.json`. Antigravity is a small protobuf walker over the `steps` table's `metadata` and `step_payload` columns, with title/cwd/parent metadata from `conversation_summaries`. In-memory 5-minute token buckets drive the throughput charts and token burn; a rolling sample of cumulative output tokens drives the per-row sparkline and tokens/s. Cache hit rate is cached tokens divided by prompt tokens; context usage is the latest prompt size against the reported or inferred window. `HistoryStore` aggregates per-session hourly buckets and tool counts and writes them atomically to `~/.local/state/agent-monitor/history.json` (at most every 20 seconds and once on exit, so a crash loses little). Next to the hourly totals it saves the scan position, the cumulative token counters, the recent 5-minute buckets, the tail boundary and a per-message watermark, so a restart resumes exactly where the previous run stopped: the replayed tail is not counted twice, earlier hours are not overwritten, and the first read of a long log seeds its counters from the last usage record before the tail window. `~/.local/state/agent-monitor/ui.json` remembers the row budget, provider filter, and stats span between runs.

## Privacy

`agent-monitor` is read-only with respect to your agents. It opens rollout files and transcripts for reading and opens Antigravity's SQLite databases with SQLite's `mode=ro` URI flag; it never writes into `~/.codex`, `~/.gemini`, `~/.rec`, or any agent's state. Its only writes are its own `history.json`, `ui.json` and `update.log` (and temporary files) under `~/.local/state/agent-monitor/`, plus the script itself when `--update` (or the background check) installs a new version.

The only network request the monitor makes itself is the optional self-update download of `agent-monitor.py` from `raw.githubusercontent.com` (the same URL you would `curl` to install it); nothing is uploaded. Everything else stays local. The only shell-outs are local helpers: `ps` for process discovery, `tmux` for pane mapping and the jump/resume actions you trigger, and each provider's own CLI for quota — `agy usage --output-format json` and `reclaude org`. Those CLI commands may contact the provider's service (that is how they know the quota), but the monitor only runs the commands the provider ships and parses their output. Pressing `Enter`/`o` spawns the provider's own resume command in tmux; nothing runs unattended against an agent's session.

## Caveats and limitations

- **Context windows are estimates.** Codex records a `model_context_window` when available. Claude Code only exposes a configured compaction window in `settings.json`; without it the monitor assumes 200k and infers a stable tier (200k / 400k / 800k / 1M / 2M) from observed peaks. Antigravity's window is assumed. The detail card labels these `auto-compact`, `inferred`, or `assumed` — treat context percentages as approximate.
- **Antigravity parsing is best effort.** Its step metadata is undocumented protobuf and the parser is a heuristic: some steps carry no usage data, model detection scans metadata blobs, and a `agy` update can shift field numbers or step types. Cache/token totals may be incomplete rather than wrong-but-precise.
- **Provider-specific fields can be unavailable.** Codex parent/subagent links depend on metadata present in the transcript; older or forked transcripts can appear as roots. Some Claude records omit cache-write or usage fields entirely. Missing values render as `-`, not zero.
- **Quota probes need the same network access as the CLIs.** `agy` and `reclaude` are queried by running their own commands. Proxy variables (`http_proxy`, `https_proxy`, `all_proxy`, `no_proxy`, upper- or lowercase) are taken from the monitor's environment first, then from `~/.config/agent-monitor/env` (`KEY=VALUE` lines), then from tmux's global environment, and finally borrowed from a running `agy`/`claude`/`codex`/`node` process via `/proc` on Linux. Without any of these, a probe that needs the network shows `quota n/a (auth/network)`.
- **Quota can be stale.** Codex quota is the newest `rate_limits` snapshot embedded in a rollout and is explicitly marked "as of" once it is over an hour old. If that snapshot's window has already reset (`resets_at` in the past), the bar is rolled forward to 0% with the next reset time and marked `(reset …)` until a newer rollout rewrites it. `agy` and `reclaude` values are only as fresh as their CLI output, which may itself be cached; if the command is unavailable or you are logged out, the display shows `no data` or `quota n/a (auth/network)`.
- **tmux pane mapping is inferred.** Codex TUIs do not keep the rollout file open, so panes are paired to sessions by working directory and provider family, oldest process first. Ambiguous matches are marked "matched by cwd". The check uses `/proc/<pid>/cwd`, which is Linux-only; on macOS the jump target can be missing even though the dashboard works. Without tmux there is no jump or resume.
- **Headless agents cannot be attached.** `codex exec`, detached sessions, and agents driven by another agent have no pane; `Enter` explains why and shows the resume command instead, and `o` refuses to duplicate an agent that is running without a pane.
- **Throughput is approximate.** Tokens/s is derived from sampled output-token deltas. Values outside a plausible 0–120 range are suppressed, stale values are marked with `~`, and a long tool call can temporarily show the last measurement.
- **Formats are not contracts.** Provider CLIs change their JSONL, SQLite schemas, and quota output without notice. Unrecognised records are ignored so the dashboard keeps running, but a major format change can silently reduce the information shown.
- **Long histories take time to scan.** The background scanner shows a `~` marker on cache percentages until backfill finishes; very large transcripts on slow or network filesystems will take longer to reach full totals.
- **Linux and macOS only.** The UI depends on `curses` and Unix process tools; Windows is not supported.

## License

MIT License

Copyright (c) 2025 Edgarrrrrr

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
