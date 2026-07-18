#!/usr/bin/env python3
"""Claude Code statusline: colorful usage bars + context segments, single row.

Data (freshest wins):
  1. stdin JSON - piped each render: rate_limits, context_window, model,
     workspace, cost, transcript_path.
  2. ~/.claude.json `cachedUsageUtilization` - fallback for Session/Week.
     Parsed only when its mtime changes; extract cached in
     ~/.claude/.statusline-cache.json {mtime, limits}.

Segments (order/enable via config): model badge, Session, Week, Ctx,
git branch+dirty, lines +/-, active sub-agents, bare indicator,
monitor waiting-count (off by default). No cost/USD segment by design.

Config (all optional, defaults = classic look): ~/.claude/statusline.json,
shallow-merged with <cwd>/.claude/statusline.json (project wins). Env
CLAUDE_STATUSLINE_CONFIG overrides the global path. Invalid config is
silently ignored. Keys: segments, bar_width, glyphs{fill,track},
thresholds{warn,critical}, labels{...}, separator, theme, palette,
layout(full|compact), monitor(bool), agents(bool), git_dirty(bool).
Defaults: `lines` segment and the git `+-N` dirty count are OFF (opt-in);
sub-agent count is always shown (even 0) when `agents` is on.

Burn rate: session % history appended to ~/.claude/.statusline-history.jsonl
(cap 200 rows); ETA-to-cap shown when trend is positive over >=15 min.

Fully local except the opt-in monitor probe (127.0.0.1, 0.05s, fail-silent).
Always prints a line and exits 0 (statusline blanks on non-zero exit).

Color = usage level: green (low) -> amber (warning) -> orange -> red
(critical). Theme: --theme {dark,light,auto} (or env CLAUDE_STATUSLINE_THEME);
'auto' parses COLORFGBG, else dark. 24-bit when COLORTERM=truecolor, else 256.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

RESET = "\033[0m"
BOLD = "\033[1m"
UTC = timezone.utc
_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def vis_len(s):
    """Visible column length of a string, ignoring ANSI color codes."""
    return len(_ANSI_RE.sub("", s))


def detect_width(stdin_data):
    """Best-effort terminal column count: stdin hint -> COLUMNS -> tty size -> 0.
    Returns 0 when unknown (caller then skips responsive shrinking)."""
    d = stdin_data or {}
    for k in ("terminal_width", "width", "cols", "columns"):
        v = d.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    t = d.get("terminal")
    if isinstance(t, dict):
        for k in ("width", "cols", "columns"):
            v = t.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                return v
    try:
        c = int(os.environ.get("COLUMNS", ""))
        if c > 0:
            return c
    except (ValueError, TypeError):
        pass
    try:
        import shutil
        c = shutil.get_terminal_size(fallback=(0, 0)).columns
        if c > 0:
            return c
    except Exception:
        pass
    return 0


TRUECOLOR = os.environ.get("COLORTERM", "") in ("truecolor", "24bit")

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(HOME, ".claude")
CACHE_PATH = os.path.join(CLAUDE_DIR, ".statusline-cache.json")
HISTORY_PATH = os.path.join(CLAUDE_DIR, ".statusline-history.jsonl")
BARE_PATH = os.path.join(CLAUDE_DIR, ".bare-active")
BARE_DIR = os.path.join(CLAUDE_DIR, "bare")
BARE_SKILL = os.path.join(CLAUDE_DIR, "skills", "bare", "SKILL.md")
MONITOR_URL = "http://127.0.0.1:8787/api/telemetry/live"
CTX_CRIT = 85  # Ctx >= this % gets critical styling
HISTORY_CAP = 200
HISTORY_MIN_SPAN = 900  # seconds of history required before showing ETA
AGENT_ACTIVE_SECS = 90  # subagent transcript touched within this window = active

# ramp = gradient anchors (low->high usage) for the filled bar; levels = the
# %-color band (green/amber/orange/red); accents = per-segment label color.
PALETTES = {
    "dark": {
        "ramp": [(74, 222, 128), (163, 230, 53), (251, 191, 36), (251, 146, 60), (248, 113, 113)],
        "accents": [(34, 211, 238), (167, 139, 250), (148, 163, 184)],
        "track": (63, 63, 70),
        "reset": (113, 113, 122),
        "levels": [(74, 222, 128), (251, 191, 36), (251, 146, 60), (248, 113, 113)],
    },
    "light": {
        "ramp": [(22, 163, 74), (101, 163, 13), (217, 119, 6), (234, 88, 12), (220, 38, 38)],
        "accents": [(8, 145, 178), (124, 58, 237), (100, 116, 139)],
        "track": (212, 212, 216),
        "reset": (161, 161, 170),
        "levels": [(22, 163, 74), (217, 119, 6), (234, 88, 12), (220, 38, 38)],
    },
}

SEGMENT_NAMES = ("model", "session", "week", "ctx", "git", "lines", "agents", "bare", "monitor")

# "lines" is opt-in (default off) - add it to `segments` in config to show it.
DEFAULT_SEGMENTS = ("model", "session", "week", "ctx", "git", "agents", "bare", "monitor")

DEFAULTS = {
    "segments": list(DEFAULT_SEGMENTS),
    "bar_width": 5,
    "glyphs": {"fill": "▬", "track": "▭"},
    "thresholds": {"warn": 50, "critical": 80},
    "labels": {"session": "Session", "week": "Week", "ctx": "Ctx", "agents": "agents"},
    "separator": "|",
    "theme": "auto",
    "palette": {},
    "layout": "auto",  # auto: compact when the terminal is narrow, else full
    "monitor": False,
    "agents": True,
    "git_dirty": False,  # show the +-N dirty-file count in the git segment
    "compact_width": 100,  # auto-layout switches to compact below this many columns
}

# When the rendered line still overflows the terminal, drop segments from the
# front of this list first (least important) until it fits. session is kept.
DROP_ORDER = ("lines", "monitor", "bare", "model", "git", "agents", "ctx", "week")

# --------------------------------------------------------------- color/bars

def fg(rgb):
    r, g, b = rgb
    if TRUECOLOR:
        return f"\033[38;2;{r};{g};{b}m"
    q = lambda x: int(round(x / 255 * 5))
    return f"\033[38;5;{16 + 36 * q(r) + 6 * q(g) + q(b)}m"


def ramp_color(anchors, t):
    if t <= 0:
        return anchors[0]
    if t >= 1:
        return anchors[-1]
    seg = t * (len(anchors) - 1)
    i = int(seg)
    f = seg - i
    a, b = anchors[i], anchors[i + 1]
    return tuple(int(round(a[k] + (b[k] - a[k]) * f)) for k in range(3))


def level_color(pct, pal, warn, critical):
    lv = pal["levels"]
    if pct >= 100:
        return lv[3]
    if pct >= critical:
        return lv[2]
    if pct >= warn:
        return lv[1]
    return lv[0]


def bar(pct, pal, width, fill, track):
    """Filled cells follow the ramp UP TO the current usage level, so a fuller
    bar shifts warmer (green->amber->red)."""
    n = max(0, min(width, round(pct / 100 * width)))
    out = []
    for i in range(width):
        if i < n:
            t = (pct / 100) * (i / (width - 1) if width > 1 else 0)
            out.append(fg(ramp_color(pal["ramp"], t)) + fill)
        else:
            out.append(fg(pal["track"]) + track)
    return "".join(out) + RESET

# --------------------------------------------------------------------- small

def parse_resets(v):
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            sec = v / 1000 if v > 1e12 else v
            return datetime.fromtimestamp(sec, tz=UTC)
        return datetime.fromisoformat(str(v)).astimezone(UTC)
    except (ValueError, TypeError, OSError):
        return None


def fmt_secs(secs):
    secs = int(secs)
    if secs <= 0:
        return "now"
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d >= 1:
        return f"{d}d {h}h"
    if h >= 1:
        return f"{h}h {m}m"
    return f"{m}m"


def fmt_delta(dt, now):
    if dt is None:
        return ""
    return fmt_secs((dt - now).total_seconds())


def to_pct(v):
    try:
        return max(0, min(100, int(round(float(v)))))
    except (ValueError, TypeError):
        return 0


def read_json_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_json_atomic(path, obj):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except Exception:
        pass

# ------------------------------------------------------------------- config

def load_config(cwd):
    cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
    global_path = os.environ.get("CLAUDE_STATUSLINE_CONFIG") or os.path.join(CLAUDE_DIR, "statusline.json")
    layers = [read_json_file(global_path)]
    if cwd:
        layers.append(read_json_file(os.path.join(cwd, ".claude", "statusline.json")))
    for layer in layers:  # project layer applied last -> wins
        if not isinstance(layer, dict):
            continue
        for k, v in layer.items():
            if k not in DEFAULTS:
                continue
            if isinstance(DEFAULTS[k], dict) and isinstance(v, dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return sanitize_config(cfg)


def sanitize_config(cfg):
    out = json.loads(json.dumps(DEFAULTS))
    try:
        segs = cfg.get("segments")
        if isinstance(segs, list):
            keep = [s for s in segs if isinstance(s, str) and s in SEGMENT_NAMES]
            if keep:
                out["segments"] = keep
        bw = cfg.get("bar_width")
        if isinstance(bw, int) and not isinstance(bw, bool) and 1 <= bw <= 40:
            out["bar_width"] = bw
        g = cfg.get("glyphs")
        if isinstance(g, dict):
            for k in ("fill", "track"):
                v = g.get(k)
                if isinstance(v, str) and len(v) == 1:
                    out["glyphs"][k] = v
        th = cfg.get("thresholds")
        if isinstance(th, dict):
            w, c = th.get("warn"), th.get("critical")
            if (isinstance(w, int) and isinstance(c, int)
                    and not isinstance(w, bool) and not isinstance(c, bool)
                    and 1 <= w < c <= 100):
                out["thresholds"] = {"warn": w, "critical": c}
        lb = cfg.get("labels")
        if isinstance(lb, dict):
            for k, v in lb.items():
                if isinstance(k, str) and isinstance(v, str) and v:
                    out["labels"][k] = v
        sep = cfg.get("separator")
        if isinstance(sep, str) and 1 <= len(sep) <= 3:
            out["separator"] = sep
        if cfg.get("theme") in ("dark", "light", "auto"):
            out["theme"] = cfg["theme"]
        if isinstance(cfg.get("palette"), dict):
            out["palette"] = cfg["palette"]
        if cfg.get("layout") in ("full", "compact", "auto"):
            out["layout"] = cfg["layout"]
        cw = cfg.get("compact_width")
        if isinstance(cw, int) and not isinstance(cw, bool) and 20 <= cw <= 400:
            out["compact_width"] = cw
        if isinstance(cfg.get("monitor"), bool):
            out["monitor"] = cfg["monitor"]
        if isinstance(cfg.get("agents"), bool):
            out["agents"] = cfg["agents"]
        if isinstance(cfg.get("git_dirty"), bool):
            out["git_dirty"] = cfg["git_dirty"]
    except Exception:
        return json.loads(json.dumps(DEFAULTS))
    return out


def apply_palette_override(pal, ov):
    if not isinstance(ov, dict) or not ov:
        return pal
    pal = dict(pal)

    def rgb(x):
        if (isinstance(x, (list, tuple)) and len(x) == 3
                and all(isinstance(c, (int, float)) and not isinstance(c, bool) and 0 <= c <= 255 for c in x)):
            return tuple(int(c) for c in x)
        return None

    try:
        for key, minlen in (("ramp", 2), ("accents", 1), ("levels", 4)):
            if isinstance(ov.get(key), list):
                vals = [rgb(v) for v in ov[key]]
                if len(vals) >= minlen and all(v is not None for v in vals):
                    pal[key] = vals if key != "levels" else vals[:4]
        for key in ("track", "reset"):
            c = rgb(ov.get(key))
            if c:
                pal[key] = c
    except Exception:
        pass
    return pal

# ------------------------------------------------------ ~/.claude.json extract cache

def cached_limits():
    """Session/week limits from ~/.claude.json, reparsed only on mtime change.
    Extract kept in a tiny sidecar so the big file isn't parsed every render."""
    src = os.path.join(HOME, ".claude.json")
    try:
        mtime = os.stat(src).st_mtime
    except OSError:
        return []
    cache = read_json_file(CACHE_PATH)
    if cache.get("mtime") == mtime and isinstance(cache.get("limits"), list):
        return cache["limits"]
    try:
        with open(src, encoding="utf-8") as f:
            data = json.load(f)
        limits = ((data.get("cachedUsageUtilization") or {}).get("utilization") or {}).get("limits") or []
        if not isinstance(limits, list):
            limits = []
    except Exception:
        return []
    write_json_atomic(CACHE_PATH, {"mtime": mtime, "limits": limits})
    return limits


def limit_entry(limits, kind):
    for e in limits:
        if isinstance(e, dict) and e.get("kind") == kind:
            return e
    return None

# --------------------------------------------------------------- burn-rate ETA

def burn_eta(session_pct):
    """Append session % to history (cap 200) and return ETA-to-cap seconds
    when the trend is positive over at least 15 minutes, else None."""
    now = time.time()
    rows = []
    try:
        with open(HISTORY_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if (isinstance(r, dict) and isinstance(r.get("ts"), (int, float))
                            and isinstance(r.get("session_pct"), (int, float))):
                        rows.append(r)
                except Exception:
                    pass
    except OSError:
        pass
    # Throttle appends so 200 rows cover a useful span (statusline renders often).
    if not rows or now - rows[-1]["ts"] >= 10 or rows[-1]["session_pct"] != session_pct:
        rows.append({"ts": now, "session_pct": session_pct})
        rows = rows[-HISTORY_CAP:]
        try:
            tmp = HISTORY_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            os.replace(tmp, HISTORY_PATH)
        except Exception:
            pass
    first, last = rows[0], rows[-1]
    span = last["ts"] - first["ts"]
    dpct = last["session_pct"] - first["session_pct"]
    if span >= HISTORY_MIN_SPAN and dpct > 0 and last["session_pct"] < 100:
        eta = (100 - last["session_pct"]) / (dpct / span)
        if eta <= 7 * 86400:
            return eta
    return None

# ------------------------------------------------------------------ segments

def usage_values(stdin_data, kind):
    """(pct, resets_dt) for kind in {session, week} from stdin, else file cache."""
    rl = (stdin_data or {}).get("rate_limits") or {}
    key = "five_hour" if kind == "session" else "seven_day"
    if isinstance(rl.get(key), dict):
        e = rl[key]
        return to_pct(e.get("used_percentage")), parse_resets(e.get("resets_at"))
    # File fallback (~/.claude.json cachedUsageUtilization) is only refreshed after
    # an API response, so at session start it can be hours stale and its window may
    # already have reset - showing that % is wrong. Use it only while its reset time
    # is still in the future; otherwise omit (better than a confidently-wrong bar).
    e = limit_entry(cached_limits(), "session" if kind == "session" else "weekly_all")
    if e:
        rd = parse_resets(e.get("resets_at"))
        if rd is not None and rd <= datetime.now(tz=UTC):
            return None
        return to_pct(e.get("percent")), rd
    return None


def render_usage(label, pct, resets_dt, acc, pal, cfg, critical=False, eta=None):
    compact = cfg["layout"] == "compact"
    th = cfg["thresholds"]
    lbl = label[:1] if compact else label
    lvl = pal["levels"][3] if critical else level_color(pct, pal, th["warn"], th["critical"])
    label_col = pal["levels"][3] if critical else acc
    tail = ""
    if not compact:
        now = datetime.now(tz=UTC)
        rel = fmt_delta(resets_dt, now)
        if rel:
            tail += f" {fg(pal['reset'])}⟳ {rel}{RESET}"
        if eta is not None:
            tail += f" {fg(pal['levels'][2])}↗cap {fmt_secs(eta)}{RESET}"
    b = bar(pct, pal, cfg["bar_width"], cfg["glyphs"]["fill"], cfg["glyphs"]["track"])
    return f"{fg(label_col)}{BOLD}{lbl}{RESET} {b} {fg(lvl)}{BOLD}{pct}%{RESET}{tail}"


def seg_model(stdin_data, pal, cfg):
    m = (stdin_data or {}).get("model") or {}
    name = m.get("display_name") or m.get("id")
    if not name or not isinstance(name, str):
        return None
    effort = None
    for src in (m, stdin_data or {}):
        for k in ("effortLevel", "effort_level", "effort"):
            v = src.get(k)
            if isinstance(v, str) and v:
                effort = v
                break
        if effort:
            break
    out = f"{fg(pal['accents'][0])}{BOLD}⚙ {name}{RESET}"
    if effort:
        out += f"{fg(pal['reset'])}·{effort}{RESET}"
    return out


def seg_session(stdin_data, pal, cfg):
    v = usage_values(stdin_data, "session")
    if v is None:
        return None
    pct, resets = v
    eta = None
    try:
        eta = burn_eta(pct)
    except Exception:
        eta = None
    label = cfg["labels"].get("session", "Session")
    return render_usage(label, pct, resets, pal["accents"][0], pal, cfg, eta=eta)


def seg_week(stdin_data, pal, cfg):
    v = usage_values(stdin_data, "week")
    if v is None:
        return None
    pct, resets = v
    label = cfg["labels"].get("week", "Week")
    return render_usage(label, pct, resets, pal["accents"][1], pal, cfg)


def seg_ctx(stdin_data, pal, cfg):
    cw = (stdin_data or {}).get("context_window") or {}
    if cw.get("used_percentage") is None:
        return None
    pct = to_pct(cw.get("used_percentage"))
    label = cfg["labels"].get("ctx", "Ctx")
    return render_usage(label, pct, None, pal["accents"][2], pal, cfg, critical=pct >= CTX_CRIT)


def seg_git(stdin_data, pal, cfg):
    cwd = ((stdin_data or {}).get("workspace") or {}).get("current_dir")
    if not cwd or not isinstance(cwd, str) or not os.path.isdir(cwd):
        return None
    try:
        p = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain=v1", "--branch"],
            capture_output=True, text=True, timeout=0.15,
        )
    except Exception:
        return None
    if p.returncode != 0:
        return None
    lines = p.stdout.splitlines()
    if not lines or not lines[0].startswith("##"):
        return None
    head = lines[0][3:].split("...")[0].strip()
    if head.startswith("No commits yet on "):
        head = head[len("No commits yet on "):]
    if head == "HEAD (no branch)":
        head = "detached"
    if not head:
        return None
    dirty = len(lines) - 1
    out = f"{fg(pal['accents'][1])}⎇ {head}{RESET}"
    if cfg.get("git_dirty") and dirty > 0:
        out += f" {fg(pal['levels'][1])}±{dirty}{RESET}"
    return out


def seg_lines(stdin_data, pal, cfg):
    cost = (stdin_data or {}).get("cost") or {}
    try:
        a = int(cost.get("total_lines_added") or 0)
        r = int(cost.get("total_lines_removed") or 0)
    except (TypeError, ValueError):
        return None
    if a <= 0 and r <= 0:
        return None
    return f"{fg(pal['levels'][0])}+{a}{RESET}{fg(pal['reset'])}/{RESET}{fg(pal['levels'][3])}-{r}{RESET}"


def seg_agents(stdin_data, pal, cfg):
    """Active sub-agents of THIS session: agent-*.jsonl transcripts under the
    session dir touched within the last AGENT_ACTIVE_SECS."""
    if not cfg.get("agents", True):
        return None
    tp = (stdin_data or {}).get("transcript_path")
    if not tp or not isinstance(tp, str) or not tp.endswith(".jsonl"):
        return None
    sub_dir = os.path.join(tp[:-len(".jsonl")], "subagents")
    n = 0
    try:
        cutoff = time.time() - AGENT_ACTIVE_SECS
        with os.scandir(sub_dir) as it:
            for de in it:
                if (de.name.startswith("agent-") and de.name.endswith(".jsonl")
                        and de.is_file() and de.stat().st_mtime >= cutoff):
                    n += 1
    except OSError:
        n = 0  # subagents dir not created yet - count is simply zero
    # Always shown (even at 0) so the count is a stable, glanceable fixture.
    label = cfg["labels"].get("agents", "agents")
    if cfg["layout"] == "compact":
        return f"{fg(pal['accents'][0])}{BOLD}⇄{n}{RESET}"
    return f"{fg(pal['accents'][0])}{BOLD}⇄{n}{RESET} {fg(pal['reset'])}{label}{RESET}"


def seg_bare(stdin_data, pal, cfg):
    # Only show when the bare toolkit is actually installed.
    if not (os.path.isdir(BARE_DIR) or os.path.isfile(BARE_SKILL)):
        return None
    try:
        with open(BARE_PATH, encoding="utf-8") as f:
            lvl = f.read().strip()
    except OSError:
        return None
    if not lvl or lvl.lower() == "off":
        return None
    label = cfg["labels"].get("bare", "bare")
    return (f"{fg(pal['levels'][1])}●{RESET} "
            f"{fg(pal['accents'][2])}{BOLD}{label}{RESET}"
            f"{fg(pal['reset'])}:{lvl}{RESET}")


def seg_monitor(stdin_data, pal, cfg):
    if not cfg.get("monitor"):
        return None
    try:
        import urllib.request
        with urllib.request.urlopen(MONITOR_URL, timeout=0.05) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    n = None
    if isinstance(data, dict):
        for k in ("waiting", "waiting_count", "waitingCount"):
            if isinstance(data.get(k), int):
                n = data[k]
                break
        if n is None and isinstance(data.get("sessions"), list):
            n = sum(
                1 for s in data["sessions"]
                if isinstance(s, dict)
                and (s.get("waiting") is True
                     or str(s.get("state") or s.get("status") or "").startswith("waiting"))
            )
    if not n:
        return None
    return f"{fg(pal['levels'][2])}{BOLD}⚑{n}{RESET} {fg(pal['reset'])}waiting{RESET}"


SEGMENT_BUILDERS = {
    "model": seg_model,
    "session": seg_session,
    "week": seg_week,
    "ctx": seg_ctx,
    "git": seg_git,
    "lines": seg_lines,
    "agents": seg_agents,
    "bare": seg_bare,
    "monitor": seg_monitor,
}

# ------------------------------------------------------------------- theme

def detect_theme():
    cfbg = os.environ.get("COLORFGBG", "")
    if ";" in cfbg:
        try:
            bg = int(cfbg.split(";")[-1])
            return "light" if 7 <= bg <= 15 and bg != 8 else "dark"
        except ValueError:
            pass
    return "dark"


def resolve_theme(argv, cfg):
    t = None
    for i, a in enumerate(argv):
        if a == "--theme" and i + 1 < len(argv):
            t = argv[i + 1]
        elif a.startswith("--theme="):
            t = a.split("=", 1)[1]
    if not t:
        t = os.environ.get("CLAUDE_STATUSLINE_THEME")
    if not t:
        t = cfg.get("theme")
    if not t or t == "auto":
        t = detect_theme()
    return t if t in ("dark", "light") else "dark"

# --------------------------------------------------------------------- main

def main():
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    stdin_data = {}
    if raw.strip():
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                stdin_data = d
        except Exception:
            stdin_data = {}

    cwd = ((stdin_data.get("workspace") or {}).get("current_dir")
           or stdin_data.get("cwd") or "")
    cfg = load_config(cwd if isinstance(cwd, str) else "")
    pal = apply_palette_override(PALETTES[resolve_theme(sys.argv[1:], cfg)], cfg.get("palette"))

    # Resolve responsive layout before building segments (they read cfg["layout"]).
    width = detect_width(stdin_data)
    if cfg["layout"] == "auto":
        cfg["layout"] = "compact" if (width and width < cfg["compact_width"]) else "full"

    sep = f" {fg(pal['reset'])}{cfg['separator']}{RESET} "
    sep_vis = vis_len(sep)
    # Build (name, rendered) pairs so overflow trimming can drop by priority.
    built = []
    for name in cfg["segments"]:
        fn = SEGMENT_BUILDERS.get(name)
        if not fn:
            continue
        try:
            s = fn(stdin_data, pal, cfg)
        except Exception:
            s = None
        if s:
            built.append((name, s))

    # If the line overflows the terminal, drop least-important segments until it fits.
    if width:
        def total_vis(items):
            if not items:
                return 0
            return sum(vis_len(s) for _, s in items) + sep_vis * (len(items) - 1)
        budget = width - 1  # leave a column of slack
        for drop in DROP_ORDER:
            if total_vis(built) <= budget:
                break
            built = [(n, s) for (n, s) in built if n != drop]

    parts = [s for _, s in built]
    line = sep.join(parts) if parts else f"{fg(pal['reset'])}usage: n/a{RESET}"
    sys.stdout.write(line + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stdout.write("usage: n/a\n")
    sys.exit(0)
