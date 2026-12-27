# agent-monitor

A single-file terminal dashboard for Codex CLI, Google Antigravity (`agy`), and ReClaude. See which agents are working, how much their subagents cost, and when each quota might run out. Press `d` for recent events, `s` for daily spend, or `Enter` to jump to a tmux pane.

```text
 4 agents   2 running   31.2 tok/s / 60s   Cache hit 81%
 Today $3.84 from 00:00     7d $18.20 06/01-06/07     Lifetime $24.15 since 2026/05/29
 Codex       ████████░░░░░░░ 54%   7d   avg 1.0%/h → 46h
 Agy Gemini  ██████░░░░░░░░░ 40%   5h   +2.0%/h → 46%

 AGENT                      STATE       MODEL             OUT      COST    TOK/S   TREND
 ▸ api-refactor +2 ▶1       working     gpt-6.3-astra    320k    $20.05     31.2   ▁▃▅▆▅▃
   docs-sweep               done        Gemini 4 Neon     76k     $4.10        -   ▁▁▂▁
 history  13:53 ────░░░░███──▚▚▚▚▚──▓────░░░░████──▓ 14:03
```

*Illustrative data. The dashboard adapts to the terminal width and height.*

## Install & run

### Requirements

- **Python 3.9+** with the standard library (`curses`, `sqlite3`, and friends). There is nothing to `pip install`.
- **Linux or macOS**, with a UTF-8 terminal. A wide terminal (roughly 100+ columns) gives the best layout.
- Local logs from at least one supported provider. Install the optional `zstd` command to read compressed Codex `.jsonl.zst` archives.
- **tmux is optional** — needed only for `Enter` jump and `o` resume. Everything else works without it.
- `ps` for process discovery. Pane correlation additionally reads `/proc` on Linux (see [Caveats](#caveats-and-limitations)).

### Install

Install from a clone with Git.

```bash
git clone https://github.com/Edgarrrrrr/agent-monitor.git
cd agent-monitor
chmod +x agent-monitor.py
mkdir -p ~/.local/bin
install -m 755 agent-monitor.py ~/.local/bin/agent-monitor
```

Or download just the script.

```bash
mkdir -p ~/.local/bin
curl -fsSLo ~/.local/bin/agent-monitor \
  https://raw.githubusercontent.com/Edgarrrrrr/agent-monitor/main/agent-monitor.py
chmod +x ~/.local/bin/agent-monitor
```

Add `~/.local/bin` to your `PATH` if needed.

```bash
export PATH="$HOME/.local/bin:$PATH"
```

You can also run it in place with `./agent-monitor.py` or `python3 agent-monitor.py`.

### Run

```bash
agent-monitor                 # interactive curses dashboard
agent-monitor --once          # one plain-text snapshot
agent-monitor --json          # one JSON snapshot
agent-monitor --window 90     # trees active in the last 90 minutes
agent-monitor --lang zh       # Chinese labels with Unicode symbols
```

The dashboard uses English by default and Chinese for a Chinese locale. It checks `LC_ALL`, `LC_MESSAGES`, then `LANG`. Use `--lang en` or `--lang zh` to override the locale. `--ascii` always uses English.

## Main view

### Agent trees and activity

Each row shows the agent's name or working directory, state, model and reasoning effort, cache hit rate, context usage, output tokens, estimated cost, live output rate, five-minute trend and age as space permits. A running descendant puts its entire tree in **LIVE**. Running trees keep their relative order as new ones become active. Press `r` to refresh and sort by recent activity.

| Indicator | Meaning |
| --- | --- |
| `▸` collapsed | Output, cost, tok/s and trend include the agent and every descendant. |
| `▾` expanded | The row shows the agent's own usage. Each child has its own row. |
| `+N` / `▶N` | Total descendants / running descendants. A collapsed idle parent can show `N sub live` in the state column. |
| `5/12` | Five of twelve direct children are visible. |
| `…` / `-` in tok/s | Running without a recent sample / no live rate. |

The highlight follows the top row by default. Move down, open a branch or inspect details to follow a specific agent across refreshes. Press `g` or `Home`, or move back up to the first row, to follow the top again. If the selected agent leaves the list, the highlight returns to the top.

Press `→` to open a branch. The first five direct children appear, active branches first. Move down to **Show more** and press `Enter` or `→` for five more. The cursor moves to the first newly visible child. Collapsing the branch resets the page. Search and `Z` can reveal the full tree. Use `+` and `-` to change the root count independently. Header totals include hidden descendants and matching trees beyond the row limit.

The **activity strip** below the list covers the last ten minutes for the selected agent. Read it from left to right, with the newest events on the right. `░` marks thinking, `█` a tool call, `▓` a message, `▚` subagent activity and `─` a gap in the log. On a collapsed row, descendants fill gaps in the agent's own timeline. Expand the row to isolate its own activity. Taller terminals also show a preview with session details below the list. Press `d` to inspect the timeline, recent events, prompts, tool output and token costs.

**Live tok/s** uses logged output over the past 60 seconds divided by elapsed time. A newer turn uses its shorter elapsed time. Usage often arrives when a request finishes, so a busy agent may still be waiting for a sample. The header sums measured rates only. Finished and stale sessions contribute no live rate.

### Estimated spend

All dates and times use the machine's local time zone.

| Header | Coverage |
| --- | --- |
| Today | Midnight through now |
| 7d | The previous six calendar days and today so far |
| Lifetime | All recorded usage of the matching trees, with their earliest known usage date |

`--window` selects recently active trees for the list. Lifetime can include older usage in those trees. Today and 7d draw on dated history, including archived sessions. A provider filter limits these totals to that provider. Search or focus narrows them to matching sessions. Undated usage counts only toward Lifetime.

The monitor estimates USD costs using the standard API rates embedded in `agent-monitor.py`. It separates uncached input, cache reads, cache writes and output. The calculation uses model changes, dated prices, per-request long-context rates and Claude cache-write lifetimes where available. Reasoning tokens already count toward output. Actual charges depend on your plan.

- `+?` marks a priced subtotal. Some records still need scanning or lack a model price or usage breakdown. Token totals retain those records. A dash can mean no recorded usage or no available price.
- `codex-auto-review` requests and tokens appear in Spend at $0. The agent list, running counts and live rates exclude these reviews.
- Antigravity `/btw` uses the branch model when known. Otherwise the monitor uses the latest parent request that had started when the branch opened. **Branch estimate** shows the amount included on this basis. A later record of the branch's own model takes precedence.

### Quota forecasts

Meters show the percentage used, window and local reset time. Codex includes plan and credits when available. Antigravity tracks the five-hour and weekly limits separately for each model family. ReClaude reports weekly usage.

| Example | Meaning |
| --- | --- |
| `+2.0%/h → 81%` | Usage is rising by two percentage points per hour. At that pace, 81% will be used by reset. |
| `avg 0.8%/h → 46h` | At the average rate since the period began, the quota will run out in about 46 hours, before reset. |
| `≈`, `↻20:28`, `↻2d05h` | Compact labels for `avg`, the next 20:28 local time, or a reset in about two days and five hours. |

Each forecast uses readings at least nine minutes apart over the last 45 minutes to four hours. With too few recent observations, the monitor can use the period average. The two-column layout shortens Agy reset labels to keep the rate and forecast visible.

Codex uses the latest rollout quota snapshot. After a reset, the meter can show 0% until a new snapshot arrives. ReClaude can return cached readings. The monitor counts repeated timestamps once. It flags stale readings after an hour for Codex and ReClaude, or ten minutes for Agy. Quota commands may need a network connection and a signed-in account.

## Stats

Press `s` to open **Spend**. Select a day and press `Enter` to see its model and provider breakdown. The overview includes daily totals, a peak day, an hourly heatmap and the split between input, cache reads, cache writes and output. The date range follows local calendar days.

Press `Tab` for **Activity**. Session totals, provider comparisons and the agents ranked by output reflect loaded sessions in view. The hourly chart uses a rolling range across all sources. Throughput and token mix use the last six hours in complete five-minute intervals. Tool counts cover all stored history.

| Key | Action |
| --- | --- |
| `Tab` | Switch between Spend and Activity |
| `h` / `→`, `H` / `←` | Cycle forward or back through 1, 7, 30 and 90 days |
| `↑` / `↓` | Select a day in Spend |
| `[` / `]` | Move seven days backward / forward in Spend |
| `Enter` | Switch between the selected day and the full period in Spend |
| `j` / `k`, `PgDn` / `PgUp`, `g` / `G` | Scroll by line, page or to either end |
| `s` or `Esc` | Return to the main view |

Reopening stats returns to the last tab. Each tab retains its scroll position, and Spend retains the selected day and breakdown until the range changes. The last tab and range persist across restarts.

## Key bindings

| Main view | Action |
| --- | --- |
| `j` / `k`, `↓` / `↑` | Move selection down / up |
| `g` / `G`, `Home` / `End` | Jump to the first / last row |
| `PgDn` / `PgUp`, `J` / `K` | Page down / up |
| `→` / `l` | Open a branch, move into its first child, or reveal the next batch on **Show more** |
| `←` / `h` | Close a branch or return to its parent |
| `z` / `Z` | Toggle the selected branch / all branches |
| `+` / `=`, `-` / `_` | Show more / fewer roots, from one to all (default 30) |
| `/` | Search trees by name, directory, model, provider, session ID or agent path. `Enter` applies and `Esc` clears. |
| `t` | Cycle through all providers, Codex, Antigravity and ReClaude |
| `f` | Toggle focus on the selected root and its descendants |
| `d` | Open details. Use `[` / `]` for fewer / more children and the stats scroll keys to move. |
| `s` | Open [stats](#stats) |
| `Esc` | Close details or stats, or clear focus and search |
| `Enter` | Jump to the agent's tmux pane, resume an inactive agent with no pane, or activate **Show more** |
| `o` | Resume the selected root in a new tmux window in the `agents` session |
| `b` | Switch back to the monitor's pane |
| `p` | Refresh process and tmux pane mappings |
| `r` | Refresh transcripts and quotas, sort by recent activity and resume if paused |
| `Space` | Freeze / resume the display |
| `q`, `Ctrl-C` | Quit |

Resume uses the root's recorded working directory and the provider's own command (`codex resume <id>`, `agy --conversation <id>` or `reclaude cli --resume <id>`). A running headless agent has no pane to attach to. The monitor avoids opening a second copy.

## CLI flags

| Flag | Description |
| --- | --- |
| `--once` | Print one text snapshot and exit (useful over SSH or in logs). |
| `--json` | Emit a JSON array instead of text. Also works with `--once`. |
| `--window MINUTES` | Activity window for the session list. Default `10080` (7 days). |
| `--interval SECONDS` | Refresh cadence for the interactive dashboard. Default `1.5`. |
| `--width N` | Snapshot width in columns (text mode only). Default `150`. |
| `--height N` | Snapshot height in rows (text mode only). Default `46`. |
| `--lang en`, `--lang zh` | Choose English or Chinese labels. Defaults to the locale. |
| `--ascii` | Force ASCII glyphs and English labels. |
| `--settle SECONDS` | Keep polling for this long before printing a snapshot. Default `0`. |
| `--update` | Fetch the latest `agent-monitor.py` from GitHub, replace this script, and exit (0 = up to date or updated). |
| `-h`, `--help` | Show usage. |

`--json` includes the agent's own `cost_usd`, `cost_partial` and `tok_per_s` alongside `tree_agents`, `tree_cost_usd`, `tree_cost_partial` and `tree_tok_per_s`. Tree totals include the agent itself. Summing nested tree totals would count children twice. Unavailable costs and rates are `null`. `parent_model_estimate` identifies branch estimates.

## Supported providers

| Provider | Data source | What is parsed |
| --- | --- | --- |
| **Codex CLI** | `$CODEX_HOME/sessions/**/rollout-*.jsonl` (default `~/.codex`), plus `archived_sessions/**/rollout-*.jsonl` | `session_meta` (session id, parent thread, agent path, cwd), `turn_context` (model, effort, sandbox, approval policy), `token_usage_record` (thread and turn token usage), and `event_msg` records including `task_started`/`task_complete`, `token_count` (total/last usage, `model_context_window`, `rate_limits`), `item_completed` (commands, tool calls, reasoning, replies, subagent activity) |
| **Google Antigravity** (`agy`) | `~/.gemini/antigravity-cli/conversations/*.db` and `conversation_summaries.db`, opened read-only | `steps` rows (`step_type`, protobuf `metadata`, protobuf `step_payload`, status, errors), including user/model/tool/checkpoint steps, token counts and timestamps from the protobuf metadata, conversation title, cwd, parent, and nesting depth from `conversation_summaries`, model from `gen_metadata`, running state from an open conversation database (Linux) or very recent writes |
| **ReClaude** | `~/.rec/claude/accounts/*/config/projects/**/*.jsonl` (also `~/.rec/*/config`), Claude Code transcript format | `assistant` message `usage` blocks (`input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, `output_tokens`), `tool_use` blocks, `ai-title` / `agent-name` / `last-prompt` metadata, and subagent `.meta.json` plus the `/subagents/` path convention for parent links |

For quotas, the monitor reads Codex `rate_limits` from rollouts and periodically runs `agy usage --output-format json` and `reclaude org` in interactive mode. The ReClaude reset time comes from the local usage cache.

## History and recovery

Interactive mode loads recent sessions first and scans older logs in the background for the last 90 calendar days. Spend shows indexing progress and unreadable archives. Totals update as records load. A `~` before a cache percentage means the scan is still in progress. The dashboard reads complete appended transcript lines and new SQLite steps. Active sessions are polled about every 1.5 seconds and quiet sessions about every 15 seconds. Repeated streaming records are deduplicated by message ID where available.

The monitor keeps its files in `~/.local/state/agent-monitor/`.

| File | Contents |
| --- | --- |
| `history.json` | Session counters, hourly usage, daily token counts by model, tool counts and scan positions |
| `ui.json` | Root limit, provider filter, stats tab and range |
| `quotas.json` | Recent Antigravity and ReClaude samples for forecasting |
| `update.log` | Self-update messages |

### Repair older history

If an older history contains hourly counts without prices, run the optional `reconcile_agent_history.py` from a clone alongside `agent-monitor.py`. The first command performs a dry run. The second writes a separate file and requires an unused output path. Both preserve the source logs and original history.

```bash
python3 -B reconcile_agent_history.py
python3 -B reconcile_agent_history.py --history ~/.local/state/agent-monitor/history.json --output repaired.json
```

The monitor can use Antigravity `transcript_full.jsonl` when the SQLite steps table is missing. OpClaude replay is limited to sessions already in history and their children. Older `/btw` records may include copied parent usage. The repair tool checks for a unique source and corroborating timing or matching hourly counts. It records original counters and deductions under `reconciliation`. Unresolved usage stays unpriced.

Before replacing history, quit the monitor, back up the latest `history.json`, then regenerate and verify the repaired file from that backup. This preserves requests logged since the first dry run.

## Privacy and updates

The monitor reads local logs and opens Antigravity databases in read-only mode. Details can show prompts and tool output. Snapshots can include local paths, session names and IDs. Review them before sharing. Provider quota commands may contact the provider's service. Jump and resume actions run only when you request them.

`--update` checks GitHub for the latest `agent-monitor.py` and replaces the installed script atomically. Interactive mode checks in the background about eight seconds after startup and every six hours thereafter. When an update is installed, the dashboard restarts automatically. Set `AGENT_MONITOR_NO_UPDATE=1` to disable background updates, especially when running a modified script. The updater downloads the script from GitHub without uploading session data.

## Caveats and limitations

- **Context windows are estimates.** Codex records a `model_context_window` when available. Claude Code only exposes a configured compaction window in `settings.json`. Without it the monitor assumes 200k and infers a stable tier (200k / 400k / 800k / 1M / 2M) from observed peaks. Antigravity's window is assumed. The detail card labels these `auto-compact`, `inferred`, or `assumed` — treat context percentages as approximate.
- **Antigravity parsing is best effort.** Its step metadata is undocumented protobuf and the parser uses heuristics. Some steps carry no usage data, model detection scans metadata blobs, and an `agy` update can shift field numbers or step types. Token and cache totals can be incomplete.
- **Provider-specific fields can be unavailable.** Codex parent/subagent links depend on metadata present in the transcript. Older or forked transcripts can appear as roots. Some Claude records omit cache-write or usage fields entirely. Missing values render as `-`.
- **Quota probes need the same network access as the CLIs.** `agy` and `reclaude` are queried by running their own commands. Proxy variables (`http_proxy`, `https_proxy`, `all_proxy`, `no_proxy`, upper- or lowercase) are taken from the monitor's environment first, then from `~/.config/agent-monitor/env` (`KEY=VALUE` lines), then from tmux's global environment, and finally borrowed from a running `agy`/`claude`/`codex`/`node` process via `/proc` on Linux. Check authentication and these settings if a quota is unavailable.
- **tmux pane mapping is inferred.** Codex TUIs do not keep the rollout file open, so panes are paired to sessions by working directory and provider family, oldest process first. Ambiguous matches are marked "matched by cwd". The check uses `/proc/<pid>/cwd`, which is Linux-only. On macOS the jump target can be missing even though the dashboard works. Without tmux there is no jump or resume.
- **Provider updates can affect parsing.** Provider CLIs change their JSONL, SQLite schemas, and quota output without notice. Unrecognised records are ignored so the dashboard keeps running, but a major format change can silently reduce the information shown.

## Tests

Run the standard-library tests from the repository root.

```bash
python3 -B -m unittest discover -s tests
```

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
