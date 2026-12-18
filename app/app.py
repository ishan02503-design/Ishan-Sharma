"""Point-and-click app for the Day Trader skill. Standard library only.

It opens a page in your web browser. The first screen is a dashboard: the
market clock, the big index funds, your positions with profit and loss, your
plan, alerts that rang, and a candlestick chart (or TradingView's chart, live).
A projection screen charts the best, likely and worst profit or loss of a
position over the next days (app/projection.py does the math).
Then one screen per step of a trade
(scanner, news, entry, exit, time machine, budget, risk, broker, alerts) plus
the analyst, the Pelosi tracker and your settings. Each button runs the same
Python tool you would run by hand, and the page shows that command and what
it printed.

    python3 app/app.py                   # opens http://127.0.0.1:8765
    python3 app/app.py --port 9000       # another port
    python3 app/app.py --no-browser      # do not open a browser tab
    python3 app/app.py --dir ~/trading   # keep the trader/ files there

Two modes, switched at the top of the page:
  demo   the reel's Tesla trade, Monday October 19 2026, from the saved data
         in tests/fixtures. No internet needed, works on any day. Its files
         live in a throwaway folder that is deleted when the app stops.
  live   today's real data (Yahoo, Nasdaq Trader, SEC, House Clerk). The
         files go to trader/ in --dir (default: the folder you start it in).

What the app will never do: place an order. It has no broker button. The
broker screen shows the ticket; to place it you ask Claude (/trader-broker)
and type yes for that one order. Paper trading stays the default.

Safety of the app itself: it listens on 127.0.0.1 only (this computer), runs
only the listed actions (never a command you type), and every request must
carry the random key that was put in the page when the app started.

Stop it with Ctrl+C in the window where it runs.
"""

import argparse
import atexit
import datetime
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FIX = os.path.join(ROOT, "tests", "fixtures")
EXAMPLE_CONFIG = os.path.join(ROOT, "trader-budget", "config.example.json")

# the reel's clock and saved data, used in demo mode
DEMO_NOW = "2026-10-19 10:15"
DEMO = {
    "daily": os.path.join(FIX, "trader-scanner", "daily-spark-2026-10-19.json"),
    "wall": os.path.join(FIX, "trader-scanner", "wall5m-2026-10-19.json.gz"),
    "news": os.path.join(FIX, "trader-news"),
    "tsla5m": os.path.join(FIX, "trader-entry", "TSLA-2026-10-19-5m.json"),
    "tsla60d": os.path.join(FIX, "trader-timemachine", "TSLA-60d5m.json.gz"),
    "alerts": os.path.join(FIX, "trader-alerts"),
    "analyst": os.path.join(FIX, "trader-analyst"),
    "pelosi": os.path.join(FIX, "trader-pelosi", "2026FD.zip"),
}

SCRIPTS = {
    "scanner": "trader-scanner/scan.py",
    "news": "trader-news/news.py",
    "entry": "trader-entry/entry.py",
    "exit": "trader-exit/exit.py",
    "timemachine": "trader-timemachine/timemachine.py",
    "budget": "trader-budget/size.py",
    "risk": "trader-risk/check.py",
    "broker": "trader-broker/ticket.py",
    "alerts": "trader-alerts/alerts.py",
    "analyst": "trader-analyst/facts.py",
    "pelosi": "trader-pelosi/ptr.py",
}

# settings the app lets you change; paper, shorting, margin and options are not among them
SETTINGS = {
    "budget": "money", "max_loss_per_trade_usd": "money", "max_daily_loss_usd": "money",
    "max_trades_per_day": "count", "min_reward_risk": "ratio",
    "no_entries_before": "time", "no_entries_after": "time", "flat_by": "time",
    "sec_user_agent": "text",
}
LOCKED = ("paper", "allow_short", "allow_margin", "allow_options", "require_stop")

TIMEOUT = 900  # seconds; a live universe or 200-chart scan takes a few minutes


class Refused(ValueError):
    """A field the app will not pass on, with a plain reason."""


# ---------------------------------------------------------------- fields

def ticker(v, label="ticker"):
    v = str(v or "").strip().upper()
    if not re.match(r"^[A-Z]{1,5}(\.[A-Z])?$", v):
        raise Refused("%s: type a stock symbol like TSLA" % label)
    return v


def tickers(v):
    parts = [p for p in re.split(r"[\s,]+", str(v or "").strip()) if p]
    if not parts:
        raise Refused("tickers: type at least one, like TSLA or TSLA, NVDA")
    if len(parts) > 25:
        raise Refused("tickers: 25 at most")
    return [ticker(p) for p in parts]


def number(v, label, lo, hi, whole=False):
    try:
        x = float(str(v).strip())
    except (TypeError, ValueError):
        raise Refused("%s: type a number" % label)
    if not lo <= x <= hi:
        raise Refused("%s: between %s and %s" % (label, lo, hi))
    if whole:
        if x != int(x):
            raise Refused("%s: a whole number" % label)
        return str(int(x))
    return ("%f" % x).rstrip("0").rstrip(".")


def hhmm(v, label):
    v = str(v or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", v)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise Refused("%s: a time like 10:15 (New York time)" % label)
    return "%02d:%s" % (int(m.group(1)), m.group(2))


def stop_rule(v):
    v = str(v or "").strip().lower()
    if v in ("or-mid", "or-low"):
        return v
    m = re.match(r"^(price|pct|atr):(\d+(\.\d+)?)$", v)
    if not m:
        raise Refused("stop: or-mid, or-low, price:358.32, pct:1 or atr:1.5")
    return v


def target_rule(v):
    v = str(v or "").strip()
    if re.match(r"^\d+(\.\d+)?[Rr]$", v):
        return v.upper()
    if re.match(r"^price:\d+(\.\d+)?$", v.lower()):
        return v.lower()
    raise Refused("target: 1R, 2R, 1.5R or price:370.04")


def yes(v):
    return v is True or str(v).lower() in ("1", "true", "on", "yes")


# ---------------------------------------------------------------- actions
# Each action: (tool, builder). A builder takes the form fields and the mode
# and returns the tool's arguments. Nothing else ever reaches a command line.

def a_scan_orb(f, demo):
    if demo:
        return ["orb", "--offline", DEMO["wall"], "--now", DEMO_NOW, "--min-price", "0"]
    args = ["orb"]
    if f.get("at"):
        args += ["--at", hhmm(f["at"], "at")]
    return args


def a_scan_daily(f, demo):
    if demo:
        raise Refused("The daily scan needs today's data. Switch to Live to run it.")
    args = ["daily"]
    if str(f.get("symbols") or "").strip():
        args += ["--symbols", ",".join(tickers(f["symbols"]))]
    elif f.get("limit"):
        args += ["--limit", number(f["limit"], "limit", 1, 10000, whole=True)]
    return args


def a_scan_universe(f, demo):
    if demo:
        raise Refused("The universe download needs the internet. Switch to Live to run it.")
    return ["universe"]


def a_news(f, demo):
    if demo:
        return ["--tickers", "TSLA", "--all", "--no-sec", "--offline", DEMO["news"],
                "--now", "2026-10-19T10:15:00-04:00"]
    args = []
    if str(f.get("tickers") or "").strip():
        args += ["--tickers"] + tickers(f["tickers"])
    args += ["--hours", number(f.get("hours") or 24, "hours", 1, 720)]
    if yes(f.get("all")):
        args.append("--all")
    return args


def a_entry(f, demo):
    sym = "TSLA" if demo else ticker(f.get("symbol"))
    args = ["check", sym, "--write"]
    if f.get("setup") == "level":
        args += ["--setup", "level", "--level", number(f.get("level"), "level", 0.01, 1000000)]
    if demo:
        args += ["--offline", DEMO["tsla5m"], "--now", DEMO_NOW]
    return args


def a_exit(f, demo):
    stop = stop_rule(f.get("stop") or "or-mid")
    args = ["plan", "--stop", stop, "--target", target_rule(f.get("target") or "2R"), "--write"]
    if demo:
        args += ["--now", "2026-10-19 10:16"]
        if stop.startswith("atr:"):
            args += ["--offline", DEMO["tsla5m"]]
    return args


def a_exit_show(f, demo):
    return ["show"] + (["--now", "2026-10-19 10:16"] if demo else [])


def a_tm_run(f, demo):
    args = ["run", "--write",
            "--replays", number(f.get("replays") or 10000, "replays", 100, 50000, whole=True),
            "--seed", number(f.get("seed") or 19, "seed", 0, 1000000, whole=True)]
    if demo:
        args += ["--offline", DEMO["tsla60d"], "--now", DEMO_NOW]
    return args


def a_tm_chart(f, demo):
    return ["chart", "--from"]


def a_budget(f, demo):
    args = ["--write"]
    if yes(f.get("limit")):
        args.append("--limit")
    if demo:
        args += ["--now", DEMO_NOW]
    return args


def a_risk(f, demo):
    return ["--now", DEMO_NOW] if demo else []


def a_ticket_show(f, demo):
    return ["show"] + (["--now", DEMO_NOW] if demo else [])


def a_ticket_log(f, demo):
    return ["log"] + (["--now", DEMO_NOW] if demo else [])


def a_alerts_plan(f, demo):
    return ["add", "--from-plan"]


def a_alerts_list(f, demo):
    return ["list"]


def a_alerts_clock(f, demo):
    return ["clock"] + (["--now", DEMO_NOW] if demo else [])


def a_alerts_check(f, demo):
    if demo:
        return ["check", "--now", "2026-10-19 15:55", "--offline", DEMO["alerts"]]
    return ["check"]


def a_analyst(f, demo):
    syms = tickers(f.get("tickers") or ("AAPL" if demo else ""))
    args = syms + ["--quarters", number(f.get("quarters") or 6, "quarters", 1, 20, whole=True)]
    if demo:
        bad = [s for s in syms if s not in ("AAPL", "KO")]
        if bad:
            raise Refused("The demo has saved data for AAPL and KO only. Switch to Live for %s." % ", ".join(bad))
        args += ["--offline", DEMO["analyst"], "--no-filings"]
    return args


def a_pelosi(f, demo):
    member = str(f.get("member") or "pelosi").strip().lower()
    if not re.match(r"^[a-z][a-z' -]{1,40}$", member):
        raise Refused("member: a last name, like pelosi")
    args = ["index", "--member", member]
    if demo:
        args += ["--offline", DEMO["pelosi"], "--year", "2026"]
    return args


ACTIONS = {
    "scan_orb": ("scanner", a_scan_orb),
    "scan_daily": ("scanner", a_scan_daily),
    "scan_universe": ("scanner", a_scan_universe),
    "news": ("news", a_news),
    "entry": ("entry", a_entry),
    "exit": ("exit", a_exit),
    "exit_show": ("exit", a_exit_show),
    "tm_run": ("timemachine", a_tm_run),
    "tm_chart": ("timemachine", a_tm_chart),
    "budget": ("budget", a_budget),
    "risk": ("risk", a_risk),
    "ticket_show": ("broker", a_ticket_show),
    "ticket_log": ("broker", a_ticket_log),
    "alerts_plan": ("alerts", a_alerts_plan),
    "alerts_list": ("alerts", a_alerts_list),
    "alerts_clock": ("alerts", a_alerts_clock),
    "alerts_check": ("alerts", a_alerts_check),
    "analyst": ("analyst", a_analyst),
    "pelosi": ("pelosi", a_pelosi),
}



# ---------------------------------------------------------------- dashboard
# The dashboard reads quotes and bars with the tools' own fetch code (alerts.py
# and entry.py), so it keeps their Yahoo host fallback and 429 back-off.

INDEXES = [("SPY", "S&P 500"), ("QQQ", "Nasdaq 100"), ("DIA", "Dow"), ("IWM", "Russell 2000")]
DEMO_DASH_NOW = "2026-10-19 10:55"   # the saved TSLA bars and quote end here
DEMO_WATCH = ["TSLA", "AAPL", "GOOGL", "KO", "AXP", "BAC"]   # the saved quotes
_TOOLS = {}


def tool(folder, name):
    """Import a tool as a module (the folder names have hyphens)."""
    key = folder + "/" + name
    if key not in _TOOLS:
        spec = importlib.util.spec_from_file_location("app_" + name, os.path.join(ROOT, folder, name + ".py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _TOOLS[key] = mod
    return _TOOLS[key]


def positions(pf, quotes):
    """trader/portfolio.json rows with the average cost, the last price and the P&L."""
    rows, value, cost_all = [], 0.0, 0.0
    for p in (pf or {}).get("positions", []):
        sym = str(p.get("ticker") or p.get("symbol") or "").upper()
        try:
            shares = float(p.get("shares", p.get("qty")) or 0)
        except (TypeError, ValueError):
            continue
        if not sym or shares <= 0:
            continue
        lots = p.get("lots") or []
        cost = sum(float(l.get("cost") or 0) for l in lots) if lots else None
        avg = round(cost / shares, 4) if cost else None
        q = quotes.get(sym) or {}
        last = q.get("price")
        row = {"symbol": sym, "shares": shares, "avg_cost": avg, "last": last,
               "prev_close": q.get("prev_close"), "value": None, "pnl": None, "pnl_pct": None, "day_pct": None}
        if last is not None:
            row["value"] = round(shares * last, 2)
            value += row["value"]
            if q.get("prev_close"):
                row["day_pct"] = round((last / q["prev_close"] - 1) * 100, 2)
            if cost:
                row["pnl"] = round(shares * last - cost, 2)
                row["pnl_pct"] = round((shares * last / cost - 1) * 100, 2)
                cost_all += cost
        rows.append(row)
    cash = (pf or {}).get("cash")
    total = {"value": round(value, 2), "cash": cash,
             "equity": round(value + float(cash), 2) if cash is not None else None,
             "pnl": round(sum(r["pnl"] or 0 for r in rows), 2)}
    return rows, total


def quote_list(quotes, symbols, names=None):
    out = []
    for sym in symbols:
        q = quotes.get(sym)
        if not q:
            continue
        chg = round((q["price"] / q["prev_close"] - 1) * 100, 2) if q.get("prev_close") else None
        out.append({"symbol": sym, "name": (names or {}).get(sym, ""), "price": q["price"],
                    "prev_close": q.get("prev_close"), "change_pct": chg, "time": q.get("time")})
    return out


def bars_for(symbol, span, demo):
    """Candles for the chart: {"bars": [{t, o, h, l, c, v}], "interval", "note"}."""
    entry = tool("trader-entry", "entry")
    if demo:
        if symbol != "TSLA" or span != "day":
            raise Refused("The demo has saved candles for TSLA today only. Switch to Live for more.")
        ch = entry.get_chart("TSLA", "5m", offline=DEMO["tsla5m"])
        return {"bars": ch["bars"], "interval": "5m", "prev_close": ch["prev_close"]}
    if span == "day":
        ch = entry.parse_chart(entry.yahoo_get(entry.chart_path(symbol, "5d", "5m")), symbol)
        bars = ch["bars"]
        if bars:   # keep the last session only, on the 5-minute grid
            last_day = entry.to_eastern(entry.utc_of(bars[-1]["t"])).date()
            bars = [b for b in bars if entry.to_eastern(entry.utc_of(b["t"])).date() == last_day and b["t"] % 300 == 0]
        return {"bars": bars, "interval": "5m", "prev_close": ch["prev_close"]}
    ch = entry.parse_chart(entry.yahoo_get(entry.chart_path(symbol, "6mo", "1d")), symbol)
    return {"bars": ch["bars"], "interval": "1d", "prev_close": None}


# ---------------------------------------------------------------- the app

class App(object):
    def __init__(self, live_dir):
        self.live_dir = os.path.abspath(live_dir)
        self.demo_dir = None
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.reset_demo()
        atexit.register(self.cleanup)

    def cleanup(self):
        if self.demo_dir and os.path.isdir(self.demo_dir):
            shutil.rmtree(self.demo_dir, ignore_errors=True)

    def reset_demo(self):
        """A fresh, empty demo folder with the example settings."""
        with self.lock:
            self.cleanup()
            self.demo_dir = tempfile.mkdtemp(prefix="trader-demo-")
            ensure_config(self.demo_dir)

    def folder(self, mode):
        if mode == "demo":
            return self.demo_dir
        if mode == "live":
            ensure_config(self.live_dir)
            return self.live_dir
        raise Refused("mode: demo or live")

    def run(self, mode, action, fields):
        if action not in ACTIONS:
            raise Refused("unknown action: %s" % action)
        if not isinstance(fields, dict):
            raise Refused("fields must be an object")
        demo = mode == "demo"
        cwd = self.folder(mode)
        tool, build = ACTIONS[action]
        args = build(fields, demo)
        argv = [sys.executable, os.path.join(ROOT, SCRIPTS[tool])] + args
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        try:
            p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=TIMEOUT, env=env)
            code, out, err = p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            code, out, err = 1, "", "Stopped after %d minutes with no answer." % (TIMEOUT // 60)
        return {"code": code, "out": out, "err": err, "command": shown(tool, args), "files": files(cwd)}

    def settings(self, mode):
        cfg = read_json(os.path.join(self.folder(mode), "trader", "config.json")) or {}
        return {"editable": dict((k, cfg.get(k)) for k in SETTINGS),
                "locked": dict((k, cfg.get(k)) for k in LOCKED)}

    def save_settings(self, mode, new):
        if not isinstance(new, dict):
            raise Refused("settings must be an object")
        path = os.path.join(self.folder(mode), "trader", "config.json")
        cfg = read_json(path) or {}
        for k, v in new.items():
            kind = SETTINGS.get(k)
            if kind is None:
                raise Refused("%s cannot be changed here" % k)
            if kind == "money":
                cfg[k] = float(number(v, k, 1, 100000000))
            elif kind == "count":
                cfg[k] = int(number(v, k, 1, 1000, whole=True))
            elif kind == "ratio":
                cfg[k] = float(number(v, k, 0.1, 20))
            elif kind == "time":
                cfg[k] = hhmm(v, k)
            else:
                v = str(v or "").strip()
                if len(v) > 200 or "\n" in v:
                    raise Refused("%s: one short line" % k)
                cfg[k] = v
        for k in ("budget", "max_loss_per_trade_usd", "max_daily_loss_usd"):
            if isinstance(cfg.get(k), float) and cfg[k] == int(cfg[k]):
                cfg[k] = int(cfg[k])
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
        return self.settings(mode)

    def dashboard(self, mode):
        """Everything the first screen shows, in one call."""
        demo = mode == "demo"
        cwd = self.folder(mode)
        alerts = tool("trader-alerts", "alerts")
        now = alerts.parse_now(DEMO_DASH_NOW if demo else None)
        clock = alerts.market_status(now)
        T = lambda name: read_json(os.path.join(cwd, "trader", name))
        pf, plan, watch = T("portfolio.json"), T("plan.json"), T("watchlist.json")
        held = [str(p.get("ticker") or p.get("symbol") or "").upper() for p in (pf or {}).get("positions", [])]
        mine = [x for x in held + ([str(plan["symbol"]).upper()] if plan and plan.get("symbol") else []) if x]
        hits = [str(h.get("symbol", "")).upper() for h in (watch or {}).get("hits", []) if isinstance(h, dict)]
        errors = []
        if demo:
            idx = []
            wanted = unique(mine + DEMO_WATCH)
            quotes, errs = alerts.get_quotes(wanted, offline=DEMO["alerts"])
            errors += [e for e in errs if "no offline quote file" not in e]
        else:
            wanted = unique([i[0] for i in INDEXES] + mine + hits[:6])
            quotes, errs = alerts.get_quotes(wanted, pause=0.2)
            errors += errs
            idx = quote_list(quotes, [i[0] for i in INDEXES], dict(INDEXES))
        rows, total = positions(pf, quotes)
        watch_syms = unique(mine + (DEMO_WATCH if demo else hits[:6]))
        rang = None
        if T("alerts.json"):
            r = self.run(mode, "alerts_check", {})
            rang = r["out"]
        orders = T("orders.json")
        return {"mode": mode, "clock": clock, "indexes": idx, "watch": quote_list(quotes, watch_syms),
                "positions": rows, "total": total, "has_portfolio": pf is not None,
                "plan": plan, "orders": (orders or {}).get("orders", []), "alerts": rang,
                "chart_symbol": (mine or watch_syms or ["SPY"])[0], "errors": errors,
                "files": files(cwd)}

    def bars(self, mode, symbol, span):
        sym = ticker(symbol)
        if span not in ("day", "6mo"):
            raise Refused("span: day or 6mo")
        try:
            out = bars_for(sym, span, mode == "demo")
        except Exception as e:  # the tools' own errors say what went wrong in one line
            if isinstance(e, Refused):
                raise
            raise Refused(str(e))
        plan = read_json(os.path.join(self.folder(mode), "trader", "plan.json")) or {}
        out["symbol"] = sym
        out["plan"] = plan if str(plan.get("symbol", "")).upper() == sym and span == "day" else None
        return out

    def demo_fill(self):
        """Demo only: pretend the reel's order filled, so the positions panel has a row."""
        r = subprocess.run([sys.executable, os.path.join(ROOT, SCRIPTS["broker"]), "fill", "--symbol", "TSLA",
                            "--side", "buy", "--qty", "8", "--price", "364.18", "--now", DEMO_NOW],
                           cwd=self.demo_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return {"code": r.returncode, "out": r.stdout.decode("utf-8", "replace"),
                "err": r.stderr.decode("utf-8", "replace")}

    def projection(self, mode, req):
        """The projection screen: numbers for the charts, the text, and the command."""
        demo = mode == "demo"
        proj = tool("app", "projection")
        rows = req.get("holdings") or []
        if not isinstance(rows, list) or not rows:
            raise Refused("add at least one stock and a number of shares")
        if len(rows) > 10:
            raise Refused("10 stocks at most")
        holdings, spec = [], []
        for r in rows:
            if not isinstance(r, dict):
                raise Refused("each holding needs a ticker and shares")
            sym = ticker(r.get("symbol"))
            shares = float(number(r.get("shares"), "shares", 0.0001, 10000000))
            price = r.get("price")
            price = float(number(price, "price paid", 0.01, 1000000)) if str(price or "").strip() else None
            holdings.append({"symbol": sym, "shares": shares, "price": price})
            spec.append("%s=%s%s" % (sym, format(shares, "g"), "@%s" % format(price, "g") if price else ""))
        if len(set(h["symbol"] for h in holdings)) != len(holdings):
            raise Refused("each ticker once, please")
        days = int(number(req.get("days") or 20, "days", 1, 252, whole=True))
        paths = int(number(req.get("paths") or 10000, "paths", 100, 50000, whole=True))
        seed = int(number(req.get("seed") or 19, "seed", 0, 1000000, whole=True))
        stop = float(number(req["stop"], "stop", 0.01, 1000000)) if str(req.get("stop") or "").strip() else None
        target = float(number(req["target"], "target", 0.01, 1000000)) if str(req.get("target") or "").strip() else None
        keep = yes(req.get("keep_trend"))
        try:
            closes = proj.load_closes([h["symbol"] for h in holdings], DEMO["daily"] if demo else None)
            r = proj.project(holdings, closes, days, paths, seed, stop, target, keep)
        except proj.ProjectionError as e:
            msg = str(e)
            if demo and "no saved prices" in msg:
                msg += ". Switch to Live for any US stock."
            raise Refused(msg)
        args = spec + ["--days", str(days)]
        if paths != 10000:
            args += ["--paths", str(paths)]
        if seed != 19:
            args += ["--seed", str(seed)]
        if stop is not None:
            args += ["--stop", format(stop, "g")]
        if target is not None:
            args += ["--target", format(target, "g")]
        if keep:
            args.append("--keep-trend")
        if demo:
            args += ["--offline", DEMO["daily"]]
        cmd = ["python3", "app/projection.py"] + [os.path.relpath(a, ROOT) if a.startswith(ROOT + os.sep) else a for a in args]
        r["text"] = proj.describe(r)
        r["command"] = " ".join(cmd)
        return r

    def status(self, mode):
        cwd = self.folder(mode)
        return {"mode": mode, "folder": cwd, "files": files(cwd),
                "plan": read_json(os.path.join(cwd, "trader", "plan.json"))}


def ensure_config(folder):
    path = os.path.join(folder, "trader", "config.json")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        shutil.copyfile(EXAMPLE_CONFIG, path)


def unique(items):
    seen, out = set(), []
    for x in items:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def files(cwd):
    base = os.path.join(cwd, "trader")
    return sorted(f for f in os.listdir(base) if f.endswith(".json")) if os.path.isdir(base) else []


def shown(tool, args):
    """The command as you would type it from the repo folder."""
    out = ["python3", SCRIPTS[tool]]
    for a in args:
        if a.startswith(ROOT + os.sep):
            a = os.path.relpath(a, ROOT)
        out.append('"%s"' % a if " " in a or not a else a)
    return " ".join(out)


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    app = None
    server_version = "DayTraderApp"

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    def host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        port = self.server.server_address[1]
        return host in ("127.0.0.1:%d" % port, "localhost:%d" % port)

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline' https://s3.tradingview.com; "
                         "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                         "frame-src https://*.tradingview.com https://www.tradingview-widget.com; "
                         "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, {"error": "open the app at http://127.0.0.1:%d" % self.server.server_address[1]})
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), encoding="utf-8") as fh:
                page = fh.read().replace("__APP_TOKEN__", self.app.token)
            return self.send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if not self.host_ok() or not secrets.compare_digest(self.headers.get("X-App-Token") or "", self.app.token):
            return self.send(403, {"error": "this page is out of date: reload it"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100000:
                raise Refused("request too large")
            req = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if not isinstance(req, dict):
                raise Refused("send a JSON object")
            mode = req.get("mode", "demo")
            if self.path == "/api/run":
                return self.send(200, self.app.run(mode, req.get("action"), req.get("fields") or {}))
            if self.path == "/api/status":
                return self.send(200, self.app.status(mode))
            if self.path == "/api/settings":
                return self.send(200, self.app.settings(mode))
            if self.path == "/api/settings/save":
                return self.send(200, self.app.save_settings(mode, req.get("settings")))
            if self.path == "/api/dashboard":
                return self.send(200, self.app.dashboard(mode))
            if self.path == "/api/bars":
                return self.send(200, self.app.bars(mode, req.get("symbol"), req.get("span", "day")))
            if self.path == "/api/projection":
                return self.send(200, self.app.projection(mode, req))
            if self.path == "/api/demo/fill":
                return self.send(200, self.app.demo_fill())
            if self.path == "/api/demo/reset":
                self.app.reset_demo()
                return self.send(200, self.app.status("demo"))
            return self.send(404, {"error": "not found"})
        except Refused as e:
            return self.send(400, {"error": str(e)})
        except ValueError:
            return self.send(400, {"error": "the request was not valid JSON"})


def serve(app, port):
    handler = type("BoundHandler", (Handler,), {"app": app})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Point-and-click app for the Day Trader skill.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--dir", default=".", help="live mode keeps its trader/ files here (default: this folder)")
    ap.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    a = ap.parse_args(argv)
    if not os.path.isdir(a.dir):
        print("No such folder: %s" % a.dir, file=sys.stderr)
        return 1
    app = App(a.dir)
    try:
        httpd = serve(app, a.port)
    except OSError:
        print("Port %d is busy. Try: python3 app/app.py --port %d" % (a.port, a.port + 1), file=sys.stderr)
        return 1
    url = "http://127.0.0.1:%d" % httpd.server_address[1]
    print("The Day Trader app is running at %s" % url)
    print("Live files go to %s" % os.path.join(app.live_dir, "trader"))
    print("Press Ctrl+C here to stop it. Not financial advice. The app never places an order.")
    if not a.no_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
        app.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
