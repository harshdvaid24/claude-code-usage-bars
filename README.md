# claude-code-usage-bars

A colorful, configurable [Claude Code](https://claude.com/claude-code) statusline — one row below the prompt showing your 5-hour session, weekly, and context-window usage as bars, plus optional model, git, sub-agent, burn-rate, and bare-mode segments.

Fully local. It reads the data Claude Code already hands the statusline on stdin (`rate_limits`, `context_window`, `model`, `workspace`, `cost`), with a mtime-cached `~/.claude.json` fallback for session/weekly. No OAuth token, no API call, no network (except one opt-in localhost probe, off by default).

![screenshot](./screenshot.png)

## Segments

Order and visibility are configurable via `segments`; the default set is `model, session, week, ctx, git, agents, bare, monitor`. Segments with no data hide themselves.

- **model** — model display name + effort, from stdin `model`.
- **Session / Week** — 5-hour + 7-day usage bars, colored by level (green → amber → orange → red), relative reset time (local tz).
- **Ctx** — context-window fill; switches to critical styling at ≥85%.
- **git** — current branch for the workspace dir; skipped on non-repos (150ms timeout). The `±N` dirty-file count is off by default — enable with `"git_dirty": true`.
- **lines** — session lines added/removed, from stdin `cost`. Off by default — opt in by adding `"lines"` to `segments`.
- **agents** — active sub-agents of the current session — counts `agent-*.jsonl` transcripts touched in the last 90s. Always shown (even at 0) while enabled; disable with `"agents": false`.
- **bare** — indicator shown when a `bare` toolkit (`~/.claude/bare/` or a `bare` skill) is installed and active; hidden otherwise.
- **burn-rate ETA** — projected time to hit the session cap, shown when the trend is positive over ≥15 min (history in `~/.claude/.statusline-history.jsonl`, capped at 200 rows).
- **monitor** — `⚑N waiting` sessions from a local probe (`127.0.0.1:8787`, 0.05s timeout, fail-silent). Off by default — enable with `"monitor": true`.

## Install

### macOS / Linux

```bash
mkdir -p ~/.claude
curl -fsSL https://raw.githubusercontent.com/harshdvaid24/claude-code-usage-bars/main/statusline-usage.py -o ~/.claude/statusline-usage.py
chmod +x ~/.claude/statusline-usage.py
```

Add to `~/.claude/settings.json` (merge, don't clobber):

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 ~/.claude/statusline-usage.py --theme auto",
    "padding": 2
  }
}
```

Verify: `echo '{}' | python3 ~/.claude/statusline-usage.py` should print one line (never a traceback). Start a new Claude Code session to see it.

### Windows

Claude Code runs the `statusLine` command through **Git Bash** on Windows, so `~` and forward slashes work — but the interpreter is usually `python` (or `py -3`), **not** `python3`.

1. Install Python 3 from [python.org](https://www.python.org/downloads/windows/) and tick **"Add python.exe to PATH"**.
2. In Git Bash:
   ```bash
   mkdir -p ~/.claude
   curl -fsSL https://raw.githubusercontent.com/harshdvaid24/claude-code-usage-bars/main/statusline-usage.py -o ~/.claude/statusline-usage.py
   ```
3. Add to `~/.claude/settings.json`:
   ```json
   {
     "statusLine": {
       "type": "command",
       "command": "python ~/.claude/statusline-usage.py --theme auto",
       "padding": 2
     }
   }
   ```
4. Verify: `echo '{}' | python ~/.claude/statusline-usage.py` prints one line, never a traceback.

## Configuration

All optional — defaults reproduce the look above. Global config at `~/.claude/statusline.json`, shallow-merged with a per-project `<cwd>/.claude/statusline.json` (project wins). `CLAUDE_STATUSLINE_CONFIG` env var overrides the global path. Invalid config is silently ignored. See [statusline.example.json](./statusline.example.json) for a full example.

**Responsive:** the line adapts to terminal width. `auto` layout (default) uses full labels when wide and compact 1-char labels when narrow (`< compact_width`, default 100 cols). If the line still overflows, the least-important segments are dropped in order (`lines → monitor → bare → model → git → agents → ctx → week`) so Session always survives. Width comes from the statusline stdin, then `COLUMNS`, then the tty size.

| Key | Meaning |
|---|---|
| `segments` | Ordered list of enabled segment names. Add `"lines"` to show the session +/- line-count segment (off by default) |
| `git_dirty` | `true` to append the `±N` dirty-file count to the git segment (default `false`) |
| `agents` | `false` to hide the sub-agent count segment (shown by default, always renders a count even at `0`) |
| `bar_width` | Bar cell count (default 5) |
| `glyphs` | Bar glyphs, default `{ "fill": "▬", "track": "▭" }` (small/short). Use `{ "fill": "▮", "track": "▯" }` for tall full-height bars |
| `thresholds` | `{ "warn": 50, "critical": 80 }` percent bands |
| `labels` | Per-segment label overrides |
| `separator` | Segment separator string |
| `theme` | `dark` \| `light` (else `--theme`/env/auto) |
| `palette` | Per-theme RGB override |
| `layout` | `auto` (default), `full`, or `compact`. `auto` renders full when the terminal is wide and switches to compact (1-char labels, no countdowns) when it is narrow |
| `compact_width` | Column threshold below which `auto` uses compact (default `100`) |
| `monitor` | `true` to enable the localhost waiting-count probe |

## Theme

`--theme dark | light | auto` (default `auto` → parses `COLORFGBG`, else `dark`), or env `CLAUDE_STATUSLINE_THEME`, or `theme` in config. Set explicitly if `auto` guesses wrong.

## Requirements & notes

- **Python 3** on PATH (standard library only — nothing to install).
- Usage windows (`rate_limits`) are provided only for Claude.ai **Pro/Max/Team** plans after the first API response. Before then, session/week fall back to the cached `~/.claude.json` values — but that cache only refreshes after an API response, so at session start it can be stale. A fallback whose window has **already reset** (reset time in the past) is **omitted** rather than shown, so you never see a confidently-wrong number at startup; the bars appear once the first live `rate_limits` arrive.
- No **cost/USD** segment by design.
- Always prints a line and exits 0 (statusline blanks on non-zero exit), so a bad config or missing data never breaks your prompt.
- `statusLine` runs a shell command → requires workspace trust; disabled if `disableAllHooks: true`.

## License

MIT — see [LICENSE](./LICENSE).
