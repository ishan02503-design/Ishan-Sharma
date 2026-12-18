"""Profit and loss projection for the Day Trader app. Standard library only.

Projects what a position (or a few) could be worth over the next days, from
the stocks' own recent daily moves. You decide what to do with it: it never
says buy or sell, and it never places an order.

    python3 app/projection.py TSLA=8                        # 8 shares at the last close, 20 days
    python3 app/projection.py TSLA=8@364.18 --days 5 --stop 358.32 --target 370.04
    python3 app/projection.py TSLA=8 NVDA=10 MSFT=3 --days 60 --json
    python3 app/projection.py TSLA=8 --offline tests/fixtures/trader-scanner/daily-spark-2026-10-19.json

How it works (a bootstrap, the same idea as the Time Machine but with days):
  1. Daily closes for the last year (Yahoo chart, range=1y interval=1d; one
     request per ticker, with the tools' query2/query1 fallback). Only dates
     every ticker traded are kept, so a day's moves stay together.
  2. One path: for each of --days future days, pick one past day at random
     and apply THAT day's move to every holding. Picking whole days keeps
     the way the stocks move together (a bad day for one is often a bad day
     for all).
  3. --paths paths (default 10,000) with --seed (default 19): same inputs,
     same numbers on any machine.
  4. With one holding, --stop and --target end a path at the first daily
     close at or past them, counted at the stop or target price. A gap can
     fill worse, and moves inside a day are not seen.

What it prints: the five cases (worst = 5th percentile, bad = 25th, likely =
the median, good = 75th, best = 95th) in dollars and percent, the chance of
a profit, the average, how often the stop or the target came first, and the
spread over time (for the app's charts).

Each stock's moves are centered on no trend first, so a run-up in the past
year is not projected forward as if it must go on (--keep-trend keeps it).

A projection from the last year is not a prediction: earnings, news and the
market can do what that year never did. Not financial advice.

--offline FILE reads a saved Yahoo spark JSON (daily closes for many tickers)
or a folder of <TICKER>.json chart files instead of the network.
Exit codes: 0 = a projection, 1 = an error (one plain line on stderr).
"""

import argparse
import datetime
import gzip
import importlib.util
import json
import math
import os
import random
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PCTS = (5, 25, 50, 75, 95)
CASES = (("worst", 5), ("bad", 25), ("likely", 50), ("good", 75), ("best", 95))
MAX_STEPS = 4000000     # paths x days x holdings: keeps a run to a few seconds


class ProjectionError(Exception):
    pass


# ---------------------------------------------------------------- data

def _entry_tool():
    spec = importlib.util.spec_from_file_location("proj_entry", os.path.join(ROOT, "trader-entry", "entry.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _day(ts):
    """A Yahoo daily timestamp (the 9:30 open, New York) -> its date."""
    utc = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return (utc - datetime.timedelta(hours=5)).date().isoformat()


def closes_from_chart(doc, sym):
    """{date: close} from a Yahoo v8 chart or one spark entry."""
    res = doc["chart"]["result"][0] if "chart" in doc else doc
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    ts, cl = res.get("timestamp") or [], q.get("close") or []
    out = {}
    for t, c in zip(ts, cl):
        if t is not None and c is not None and c > 0:
            out[_day(t)] = float(c)
    if len(out) < 20:
        raise ProjectionError("only %d days of prices for %s: too few to project" % (len(out), sym))
    return out


def load_closes(symbols, offline=None):
    """{SYM: {date: close}}."""
    out = {}
    if offline and os.path.isfile(offline):
        opener = gzip.open if offline.endswith(".gz") else open
        with opener(offline, "rt", encoding="utf-8") as fh:
            doc = json.load(fh)
        if "spark" in doc:
            found = dict((r["symbol"].upper(), r["response"][0]) for r in doc["spark"]["result"] if r.get("response"))
        else:
            res = doc["chart"]["result"][0]
            found = {str(res["meta"]["symbol"]).upper(): res}
        for s in symbols:
            if s not in found:
                raise ProjectionError("no saved prices for %s in %s (it has %s)"
                                      % (s, os.path.basename(offline), ", ".join(sorted(found))))
            out[s] = closes_from_chart(found[s], s)
        return out
    entry = _entry_tool()
    for s in symbols:
        if offline:
            path = os.path.join(offline, s + ".json")
            if not os.path.exists(path):
                raise ProjectionError("no offline file %s" % path)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        else:
            try:
                text = entry.yahoo_get(entry.chart_path(s, "1y", "1d"))
            except entry.EntryError as e:
                raise ProjectionError(str(e))
        try:
            doc = json.loads(text)
        except ValueError:
            raise ProjectionError("Yahoo returned something unexpected for %s" % s)
        if not (doc.get("chart") or {}).get("result"):
            raise ProjectionError("Yahoo has no prices for %s" % s)
        out[s] = closes_from_chart(doc, s)
    return out


# ---------------------------------------------------------------- the math

def pct(sorted_vals, q):
    """The q-th percentile, the Time Machine's way: sorted[int(q/100 * n)]."""
    n = len(sorted_vals)
    return sorted_vals[min(n - 1, int(q / 100.0 * n))]


def parse_holding(text):
    m = re.match(r"^([A-Za-z]{1,5}(?:\.[A-Za-z])?)=(\d+(?:\.\d+)?)(?:@(\d+(?:\.\d+)?))?$", text.strip())
    if not m:
        raise ProjectionError("a holding looks like TSLA=8 or TSLA=8@364.18 (shares, then your price)")
    shares = float(m.group(2))
    if shares <= 0:
        raise ProjectionError("%s: shares must be more than 0" % text)
    return {"symbol": m.group(1).upper(), "shares": shares, "price": float(m.group(3)) if m.group(3) else None}


def project(holdings, closes, days=20, paths=10000, seed=19, stop=None, target=None, keep_trend=False):
    if not holdings:
        raise ProjectionError("give at least one holding")
    if not 1 <= days <= 252:
        raise ProjectionError("--days between 1 and 252 (a year of trading days)")
    if (stop is not None or target is not None) and len(holdings) != 1:
        raise ProjectionError("a stop and a target work with one holding only")
    note = None
    if paths * days * len(holdings) > MAX_STEPS:
        paths = max(500, MAX_STEPS // (days * len(holdings)))
        note = "%s paths (fewer, so the run stays quick for %d days x %d holdings)" % (format(paths, ","), days, len(holdings))
    syms = [h["symbol"] for h in holdings]
    dates = sorted(set.intersection(*[set(closes[s]) for s in syms]))
    if len(dates) < 21:
        raise ProjectionError("only %d days that every ticker traded: too few" % len(dates))
    moves = [[closes[s][dates[i]] / closes[s][dates[i - 1]] for s in syms] for i in range(1, len(dates))]
    last = [closes[s][dates[-1]] for s in syms]
    # the portfolio's own daily move, for the "typical daily move" line
    w = [h["shares"] * last[k] for k, h in enumerate(holdings)]
    daily = [math.log(sum(w[k] * m[k] for k in range(len(w))) / sum(w)) for m in moves]
    trend = sum(daily) / len(daily)
    if not keep_trend:
        # center each stock's moves on no drift, so a run-up (or a slide) in the
        # history is not projected forward as if it were sure to go on
        drift = [sum(math.log(m[k]) for m in moves) / len(moves) for k in range(len(syms))]
        moves = [[m[k] * math.exp(-drift[k]) for k in range(len(syms))] for m in moves]
    cost_each = [h["shares"] * (h["price"] if h["price"] is not None else last[k]) for k, h in enumerate(holdings)]
    cost = sum(cost_each)
    start_value = sum(h["shares"] * last[k] for k, h in enumerate(holdings))
    sh = [h["shares"] for h in holdings]
    if stop is not None and stop >= last[0] and stop >= (holdings[0]["price"] or last[0]):
        raise ProjectionError("the stop %.2f is not under the price %.2f" % (stop, last[0]))
    if target is not None and target <= last[0]:
        raise ProjectionError("the target %.2f is not over the price %.2f" % (target, last[0]))

    rng = random.Random(seed)
    nm = len(moves)
    by_day = [[] for _ in range(days)]
    finals, hits = [], {"stop": 0, "target": 0, "neither": 0}
    for _ in range(paths):
        px = list(last)
        done = None
        for d in range(days):
            if done is None:
                m = moves[rng.randrange(nm)]
                px = [px[k] * m[k] for k in range(len(px))]
                if stop is not None and px[0] <= stop:
                    done, px = "stop", [stop]
                elif target is not None and px[0] >= target:
                    done, px = "target", [target]
            else:
                rng.randrange(nm)   # keep the draws in step, so a stop does not change other paths
            by_day[d].append(sum(sh[k] * px[k] for k in range(len(px))) - cost)
        finals.append(by_day[-1][-1])
        hits[done or "neither"] += 1

    finals_sorted = sorted(finals)
    fan = []
    for d in range(days):
        v = sorted(by_day[d])
        fan.append(dict(("p%d" % q, round(pct(v, q), 2)) for q in PCTS))
    lo, hi = pct(finals_sorted, 1), pct(finals_sorted, 99)
    bins = 30
    width = (hi - lo) / bins or 1.0
    hist = [0] * bins
    for x in finals:
        if lo <= x <= hi:
            hist[min(bins - 1, int((x - lo) / width))] += 1
    vol = math.sqrt(sum((x - trend) ** 2 for x in daily) / max(1, len(daily) - 1))
    return {
        "holdings": [{"symbol": h["symbol"], "shares": h["shares"], "last_close": round(last[k], 2),
                      "your_price": round(cost_each[k] / h["shares"], 2)} for k, h in enumerate(holdings)],
        "history": {"from": dates[0], "to": dates[-1], "days": len(moves),
                    "daily_vol_pct": round(vol * 100, 2), "yearly_vol_pct": round(vol * math.sqrt(252) * 100, 1),
                    "trend_pct_a_day": round((math.exp(trend) - 1) * 100, 3)},
        "keep_trend": bool(keep_trend), "days": days, "paths": paths, "seed": seed, "note": note, "stop": stop, "target": target,
        "cost": round(cost, 2), "value_now": round(start_value, 2), "pnl_now": round(start_value - cost, 2),
        "cases": dict((name, {"pnl": round(pct(finals_sorted, q), 2),
                              "pct": round(pct(finals_sorted, q) / cost * 100, 2)}) for name, q in CASES),
        "average": round(sum(finals) / len(finals), 2),
        "chance_profit_pct": round(sum(1 for x in finals if x > 0) / float(len(finals)) * 100, 1),
        "chance_loss_over_5pct": round(sum(1 for x in finals if x < -0.05 * cost) / float(len(finals)) * 100, 1),
        "exits": dict((k, round(v / float(paths) * 100, 1)) for k, v in hits.items()) if (stop or target) else None,
        "fan": fan,
        "histogram": {"from": round(lo, 2), "width": round(width, 4), "counts": hist},
    }


# ---------------------------------------------------------------- output

def money(x):
    return ("-$" if x < 0 else "$") + format(abs(x), ",.2f")


def signed(x):
    return ("+" if x > 0 else "-" if x < 0 else "") + money(abs(x))


def describe(r):
    held = ", ".join("%s %s at %.2f" % (h["symbol"], format(h["shares"], "g"), h["your_price"]) for h in r["holdings"])
    h = r["history"]
    lines = ["Projection: %s. Cost %s, worth %s at the last close (%s)." % (held, money(r["cost"]), money(r["value_now"]), h["to"]),
             "%s paths of the next %d trading days, each day drawn whole from the %d trading days %s to %s, seed %d."
             % (format(r["paths"], ","), r["days"], h["days"], h["from"], h["to"], r["seed"])]
    if r["note"]:
        lines.append("Note: %s." % r["note"])
    if r["stop"] is not None or r["target"] is not None:
        lines.append("Exits at the first close past the stop %s / target %s." % (
            "%.2f" % r["stop"] if r["stop"] is not None else "-", "%.2f" % r["target"] if r["target"] is not None else "-"))
    lines.append("")
    lines.append("Profit or loss after %d days:" % r["days"])
    labels = {"worst": "worst (1 in 20 is worse)", "bad": "bad (1 in 4 is worse)", "likely": "likely (the middle)",
              "good": "good (1 in 4 is better)", "best": "best (1 in 20 is better)"}
    for name, _ in CASES:
        c = r["cases"][name]
        lines.append("  %-26s %12s  %+6.2f%%" % (labels[name], signed(c["pnl"]), c["pct"]))
    lines.append("")
    lines.append("Chance of a profit: %.1f %%. Chance of losing more than 5 %%: %.1f %%. Average: %s."
                 % (r["chance_profit_pct"], r["chance_loss_over_5pct"], signed(r["average"])))
    if r["exits"]:
        e = r["exits"]
        lines.append("Stop first %.1f %%, target first %.1f %%, neither by day %d %.1f %%."
                     % (e["stop"], e["target"], r["days"], e["neither"]))
    lines.append("Typical daily move in that history: %.2f %% (about %.0f %% a year)." % (h["daily_vol_pct"], h["yearly_vol_pct"]))
    if r["keep_trend"]:
        lines.append("The history's trend (%+.3f %% a day) is kept: a run-up is projected to go on." % h["trend_pct_a_day"])
    else:
        lines.append("The history's trend (%+.3f %% a day) is taken out, so only the size of the moves counts"
                     " (--keep-trend keeps it)." % h["trend_pct_a_day"])
    lines.append("")
    lines.append("A projection from past prices, not a prediction: earnings, news and the market can do what")
    lines.append("those days never did. You decide what to do. Not financial advice. Nothing was placed.")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Project the profit or loss of a position from its own past daily moves.")
    ap.add_argument("holdings", nargs="+", help="TSLA=8 or TSLA=8@364.18 (shares, optional price you paid)")
    ap.add_argument("--days", type=int, default=20, help="trading days ahead (default 20, about a month)")
    ap.add_argument("--paths", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=19)
    ap.add_argument("--stop", type=float, help="one holding only: out at the first close at or under this")
    ap.add_argument("--target", type=float, help="one holding only: out at the first close at or over this")
    ap.add_argument("--keep-trend", action="store_true", help="keep the history's up or down trend in the moves")
    ap.add_argument("--offline", metavar="PATH", help="a saved spark JSON or a folder of <TICKER>.json charts")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        if not 100 <= a.paths <= 50000:
            raise ProjectionError("--paths between 100 and 50,000")
        holdings = [parse_holding(h) for h in a.holdings]
        if len(set(h["symbol"] for h in holdings)) != len(holdings):
            raise ProjectionError("each ticker once, please")
        closes = load_closes([h["symbol"] for h in holdings], a.offline)
        r = project(holdings, closes, a.days, a.paths, a.seed, a.stop, a.target, a.keep_trend)
    except ProjectionError as e:
        print("projection: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(r) if a.json else describe(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
