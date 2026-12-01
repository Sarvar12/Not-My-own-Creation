"""5-minute Opening Range Breakout (ORB) bot, after Zarattini & Aziz,
"Can Day Trading Really Be Profitable?" (SSRN 4416622).

Rules (paper p.4-6, 13):
  * First 5-min candle 9:30-9:35 ET sets direction: green -> long, red -> short, doji -> no trade.
  * Enter at the open of the second candle (9:35).
  * Stop: first candle's low (long) / high (short)   -- or, variant, 5% of 14-day ATR.
  * Target: 10R, else flat at the close               -- or, variant, close only.
  * Size: int(min(A*1% / R, 4*A / P)), commission $0.0005/share per side.

Stdlib only. Usage:
  python orb.py fetch-yahoo QQQ                         # last ~60 days of 5-min bars, no key
  python orb.py fetch-alpaca QQQ 2016-01-01 2023-02-18  # full history, needs APCA_API_KEY_ID / APCA_API_SECRET_KEY
  python orb.py backtest data/QQQ_5min.csv [--atr-stop 0.05] [--target 10|eod]
  python orb.py signal QQQ --equity 25000               # today's order, printed only (never sent)

Not financial advice. Backtests assume no slippage, like the paper.
"""
import argparse
import csv
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

COMMISSION = 0.0005
RISK = 0.01
MAX_LEV = 4.0


# ---------- time ----------
def utc_to_et(dt):
    """UTC datetime -> naive US/Eastern datetime.
    shortcut: hardcodes the post-2007 US DST rule, because Windows Python has no tz database without the tzdata package."""
    y = dt.year
    start = datetime(y, 3, 8 + (6 - date(y, 3, 8).weekday()) % 7, 7, tzinfo=timezone.utc)  # 2nd Sun Mar, 2:00 EST
    end = datetime(y, 11, 1 + (6 - date(y, 11, 1).weekday()) % 7, 6, tzinfo=timezone.utc)  # 1st Sun Nov, 2:00 EDT
    off = -4 if start <= dt < end else -5
    return (dt + timedelta(hours=off)).replace(tzinfo=None)


# ---------- data ----------
def _get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch_yahoo(symbol, rng="60d"):
    q = urllib.parse.urlencode({"interval": "5m", "range": rng, "includePrePost": "false"})
    res = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{q}")["chart"]["result"][0]
    quote = res["indicators"]["quote"][0]
    rows = []
    for i, ts in enumerate(res.get("timestamp") or []):
        o, h, l, c, v = (quote[k][i] for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c):
            continue
        rows.append((utc_to_et(datetime.fromtimestamp(ts, timezone.utc)), o, h, l, c, v or 0))
    return rows


def fetch_alpaca(symbol, start, end):
    key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY (free Alpaca account) first.")
    hdr = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    params = {"symbols": symbol, "timeframe": "5Min", "start": start, "end": end,
              "limit": 10000, "adjustment": "raw", "feed": "sip"}  # raw: day trades never span a split, and adjusted prices would inflate share counts and commissions
    rows, token = [], None
    while True:
        if token:
            params["page_token"] = token
        data = _get("https://data.alpaca.markets/v2/stocks/bars?" + urllib.parse.urlencode(params), hdr)
        for b in (data.get("bars") or {}).get(symbol, []):
            t = utc_to_et(datetime.fromisoformat(b["t"].replace("Z", "+00:00")))
            if (9, 30) <= (t.hour, t.minute) < (16, 0):  # Alpaca includes extended hours
                rows.append((t, b["o"], b["h"], b["l"], b["c"], b["v"]))
        token = data.get("next_page_token")
        print(f"  {len(rows)} bars...", end="\r")
        if not token:
            return rows


def save_csv(rows, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_et", "open", "high", "low", "close", "volume"])
        for t, *v in rows:
            w.writerow([t.strftime("%Y-%m-%d %H:%M"), *v])
    print(f"wrote {len(rows)} bars to {path}")


def load_days(path):
    """CSV -> {date: [(datetime, o, h, l, c), ...]} for regular hours only, sorted."""
    days = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            t = datetime.strptime(r["time_et"], "%Y-%m-%d %H:%M")
            if (9, 30) <= (t.hour, t.minute) < (16, 0):
                days.setdefault(t.date(), []).append((t, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])))
    return {d: sorted(b) for d, b in sorted(days.items())}


# ---------- strategy ----------
def atr_by_day(days, n=14):
    """ATR known at the open of each day, from the n previous days only (simple mean of true range)."""
    out, trs, prev_close = {}, [], None
    for d, bars in days.items():
        if prev_close and not 0.6 < bars[0][1] / prev_close < 1.6:
            trs, prev_close = [], None  # split in raw prices: ATR window is in old units, re-warm
            print(f"  ATR reset on {d} (split?)", file=sys.stderr)
        if len(trs) >= n:
            out[d] = sum(trs[-n:]) / n
        hi, lo, cl = max(b[2] for b in bars), min(b[3] for b in bars), bars[-1][4]
        trs.append(hi - lo if prev_close is None else max(hi, prev_close) - min(lo, prev_close))
        prev_close = cl
    return out


def plan_trade(first, entry, equity, atr=None, atr_stop=None, target_r=10.0):
    """Order for the day from the first candle, or None. Returns (dir, shares, stop, target)."""
    o, h, l, c = first[1:5]
    if c == o:
        return None  # doji
    d = 1 if c > o else -1
    stop = entry - d * atr_stop * atr if atr_stop else (l if d == 1 else h)
    r = (entry - stop) * d
    if r <= 0:
        return None  # second candle opened beyond the stop: no defined risk
    shares = int(min(equity * RISK / r, MAX_LEV * equity / entry))
    if shares <= 0:
        return None
    target = entry + d * target_r * r if target_r else None
    return d, shares, stop, target


def simulate_day(bars, equity, atr=None, atr_stop=None, target_r=10.0):
    """One day. Returns trade dict or None."""
    if len(bars) < 2 or bars[0][0].time().strftime("%H:%M") != "09:30" or bars[1][0].time().strftime("%H:%M") != "09:35":
        return None  # missing opening candles
    if atr_stop and atr is None:
        return None  # not enough history for ATR yet
    entry = bars[1][1]
    p = plan_trade(bars[0], entry, equity, atr, atr_stop, target_r)
    if not p:
        return None
    d, shares, stop, target = p
    exit_px, reason = bars[-1][4], "eod"
    for _, o, h, l, c in bars[1:]:
        # Stop checked first: if a bar touches both, assume the loss (conservative).
        if (l <= stop) if d == 1 else (h >= stop):
            exit_px = min(o, stop) if d == 1 else max(o, stop)  # gap through stop fills at the open
            reason = "stop"
            break
        if target is not None and ((h >= target) if d == 1 else (l <= target)):
            exit_px, reason = target, "target"
            break
    pnl = d * shares * (exit_px - entry) - 2 * shares * COMMISSION
    return {"dir": d, "shares": shares, "entry": entry, "stop": stop, "exit": exit_px,
            "reason": reason, "pnl": pnl, "pnl_r": pnl / (equity * RISK)}


def backtest(days, equity=25_000.0, atr_stop=None, target_r=10.0):
    atrs = atr_by_day(days) if atr_stop else {}
    curve, trades = [], []
    for d, bars in days.items():
        t = simulate_day(bars, equity, atrs.get(d), atr_stop, target_r)
        if t:
            t["date"] = d
            trades.append(t)
            equity += t["pnl"]
        curve.append((d, equity))
    return curve, trades


# ---------- stats ----------
def stats(curve, start_equity):
    eq = [start_equity] + [e for _, e in curve]
    rets = [b / a - 1 for a, b in zip(eq, eq[1:])]
    years = max(len(rets) / 252, 1e-9)
    peak, mdd = eq[0], 0.0
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak)
    sd = statistics.pstdev(rets) if len(rets) > 1 else 0.0
    return {"total": eq[-1] / eq[0] - 1, "cagr": (eq[-1] / eq[0]) ** (1 / years) - 1,
            "vol": sd * math.sqrt(252), "sharpe": statistics.mean(rets) / sd * math.sqrt(252) if sd else 0.0,
            "mdd": mdd, "final": eq[-1]}


def buy_hold(days, start_equity):
    """Buy & hold chained from daily returns so raw-price splits don't show up as crashes."""
    bh, prev, out = start_equity, None, []
    for d, b in days.items():
        ref = b[0][1] if prev is None else prev
        if prev and not 0.6 < b[0][1] / prev < 1.6:
            ref = prev / round(prev / b[0][1])  # split: restate yesterday's close in new shares
        bh *= b[-1][4] / ref
        prev = b[-1][4]
        out.append((d, bh))
    return out


def report(days, curve, trades, start_equity):
    s = stats(curve, start_equity)
    bh_curve = buy_hold(days, start_equity)
    bh = bh_curve[-1][1]
    b = stats(bh_curve, start_equity)
    wins = [t for t in trades if t["pnl"] > 0]
    n = len(trades) or 1
    print(f"Period      {curve[0][0]} .. {curve[-1][0]}  ({len(curve)} days, {len(trades)} trades)")
    print(f"             {'ORB':>12} {'Buy&Hold':>12}")
    print(f"Final $      {s['final']:>12,.0f} {bh:>12,.0f}")
    for k, lbl in (("total", "Total"), ("cagr", "CAGR"), ("vol", "Volatility"), ("mdd", "Max DD")):
        print(f"{lbl:<12} {s[k]:>12.1%} {b[k]:>12.1%}")
    print(f"Sharpe       {s['sharpe']:>12.2f} {b['sharpe']:>12.2f}")
    print(f"Win rate     {len(wins) / n:.1%}   avg PnL {sum(t['pnl_r'] for t in trades) / n:+.3f}R   "
          f"long {sum(t['dir'] == 1 for t in trades) / n:.0%}   "
          f"exits: " + ", ".join(f"{r} {sum(t['reason'] == r for t in trades)}" for r in ("stop", "target", "eod")))


# ---------- live signal ----------
def signal(symbol, equity, atr_stop=None, target_r=10.0):
    """Print today's order. Never sends it anywhere."""
    days = load_days_from_rows(fetch_yahoo(symbol, "1mo"))
    now = utc_to_et(datetime.now(timezone.utc))
    today = max(days)
    bars = days[today]
    if today != now.date() or len(bars) < 2:
        print(f"{now:%Y-%m-%d %H:%M} ET: no session today yet (opening candles complete after 9:35 ET, run ~9:36).")
        return
    if (now.hour, now.minute) > (9, 45):
        print(f"WARNING: it is {now:%H:%M} ET, the 9:35 entry below is stale.")
    atr = atr_by_day(days).get(today) if atr_stop else None
    p = plan_trade(bars[0], bars[1][1], equity, atr, atr_stop, target_r)
    if not p:
        print(f"{today} {symbol}: no trade (doji or undefined risk).")
        return
    d, shares, stop, target = p
    side = "BUY" if d == 1 else "SELL SHORT"
    print(f"{today} {symbol}: {side} {shares} @ ~{bars[1][1]:.2f} (9:35 open)")
    print(f"  stop   {stop:.2f}   risk/share {(bars[1][1] - stop) * d:.2f}")
    print(f"  target {target:.2f}" if target else "  target none")
    if any((b[3] <= stop) if d == 1 else (b[2] >= stop) for b in bars[1:]):
        print("  NOTE: price has already touched the stop today, the trade is done.")
    print("  flatten any open position at 15:59 ET.  Signal only, no order was sent.")


# ---------- paper trading (Alpaca) ----------
PAPER = "https://paper-api.alpaca.markets"  # hard-coded on purpose: this bot never touches a live account
DATA = "https://data.alpaca.markets"
LOG = "logs/paper_log.csv"


def _api(method, url, body=None):
    hdr = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
           "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read()
            return json.loads(txt) if txt else None
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url} -> {e.code} {e.read().decode(errors='replace')}") from None


def log(event, symbol, **kw):
    os.makedirs("logs", exist_ok=True)
    cols = ["time_et", "event", "symbol", "side", "qty", "price", "stop", "target", "equity", "note"]
    new = not os.path.exists(LOG)
    with open(LOG, "a", newline="") as f:
        w = csv.DictWriter(f, cols)
        if new:
            w.writeheader()
        w.writerow({"time_et": f"{utc_to_et(datetime.now(timezone.utc)):%Y-%m-%d %H:%M:%S}", "event": event, "symbol": symbol, **kw})
    print(event, symbol, kw, flush=True)


def bracket(first, entry, equity, buying_power):
    """Order for a live account: prices on whole cents, size capped by buying power. Returns (dir, qty, stop, target) or None."""
    p = plan_trade(first, entry, equity)
    if not p:
        return None
    d, _, stop, _ = p
    cents = round(stop * 100, 6)
    stop = (math.floor(cents) if d == 1 else math.ceil(cents)) / 100  # round away from entry
    r = (entry - stop) * d
    if r <= 0:
        return None
    qty = int(min(equity * RISK / r, MAX_LEV * equity / entry, 0.95 * buying_power / entry))
    return (d, qty, stop, round(entry + d * 10 * r, 2)) if qty > 0 else None


def sleep_until_et(h, m, s=0):
    while True:
        now = utc_to_et(datetime.now(timezone.utc))
        left = (now.replace(hour=h, minute=m, second=s, microsecond=0) - now).total_seconds()
        if left <= 0:
            return
        time.sleep(min(left, 60))


def today_session():
    """(date, close 'HH:MM') for today's US session, or None on a holiday/weekend."""
    today = utc_to_et(datetime.now(timezone.utc)).date()
    cal = _api("GET", f"{PAPER}/v2/calendar?start={today}&end={today}")
    return (today, cal[0]["close"]) if cal and cal[0]["date"] == str(today) else None


def flatten_all(symbol, why):
    if _api("GET", f"{PAPER}/v2/positions") or _api("GET", f"{PAPER}/v2/orders?status=open"):
        _api("DELETE", f"{PAPER}/v2/positions?cancel_orders=true")
        log("flatten", symbol, note=why)


def paper_trade(symbol, dry_run=False, now=False):
    """Run at/before 9:35 ET: place today's ORB bracket order on the PAPER account."""
    s = today_session()
    if not s:
        return log("skip", symbol, note="market closed today")
    today, _ = s
    flatten_all(symbol, "leftover from an earlier run")  # never carry a position into a new day
    if not now:
        if utc_to_et(datetime.now(timezone.utc)).time() > datetime(2000, 1, 1, 9, 40).time():
            return log("skip", symbol, note="started after 9:40 ET (PC off or asleep?), signal is stale")
        sleep_until_et(9, 35, 3)
    t0, first = time.time(), None
    while first is None and time.time() - t0 < 300:
        bars = _api("GET", f"{DATA}/v2/stocks/bars?symbols={symbol}&timeframe=5Min&feed=iex&limit=100"
                           f"&start={today}T13:00:00Z").get("bars", {}).get(symbol, [])  # from 8-9 ET; 9:30 bar picked by timestamp
        b = next((x for x in bars if utc_to_et(datetime.fromisoformat(x["t"].replace("Z", "+00:00"))).strftime("%H:%M") == "09:30"), None)
        if b:
            first = (None, b["o"], b["h"], b["l"], b["c"])
        else:
            time.sleep(10)
    if not first:
        return log("skip", symbol, note="no 9:30 bar by 9:40")
    entry = _api("GET", f"{DATA}/v2/stocks/{symbol}/trades/latest?feed=iex")["trade"]["p"]
    acct = _api("GET", f"{PAPER}/v2/account")
    equity, bp = float(acct["equity"]), float(acct["buying_power"])
    o = bracket(first, entry, equity, bp)
    if not o:
        return log("skip", symbol, price=entry, equity=equity, note="doji or no defined risk")
    d, qty, stop, target = o
    side = "buy" if d == 1 else "sell"
    if dry_run:
        return log("dry-run", symbol, side=side, qty=qty, price=entry, stop=stop, target=target, equity=equity)
    _api("POST", f"{PAPER}/v2/orders", {
        "symbol": symbol, "qty": str(qty), "side": side, "type": "market", "time_in_force": "gtc",
        "order_class": "bracket", "client_order_id": f"orb-{symbol}-{today}",  # duplicate trigger -> rejected
        "take_profit": {"limit_price": f"{target:.2f}"}, "stop_loss": {"stop_price": f"{stop:.2f}"}})
    log("entry", symbol, side=side, qty=qty, price=entry, stop=stop, target=target, equity=equity, note="planned price; see fill at exit")


def paper_flatten(symbol, now=False):
    """Run in the afternoon: close everything 3 min before today's close and log fills and P&L."""
    s = today_session()
    if not s:
        return
    today, close = s
    if not now:
        h, m = map(int, close.split(":"))
        sleep_until_et(h, m - 3) if m >= 3 else sleep_until_et(h - 1, m + 57)
    flatten_all(symbol, "end of day")
    time.sleep(5)
    orders = _api("GET", f"{PAPER}/v2/orders?status=closed&nested=true&after={today}T13:00:00Z&symbols={symbol}&limit=50")
    fills = [x for o in orders for x in [o] + (o.get("legs") or []) if x.get("filled_at")]
    entry = next((x for x in fills if x.get("client_order_id") == f"orb-{symbol}-{today}"), None)
    exit_ = next((x for x in fills if entry and x["side"] != entry["side"]), None)
    eq = float(_api("GET", f"{PAPER}/v2/account")["equity"])
    if entry and exit_:
        d, q = (1 if entry["side"] == "buy" else -1), float(entry["filled_qty"])
        pnl = d * q * (float(exit_["filled_avg_price"]) - float(entry["filled_avg_price"]))
        log("exit", symbol, side=exit_["side"], qty=q, price=exit_["filled_avg_price"], equity=eq,
            note=f"entry fill {entry['filled_avg_price']}, exit via {exit_.get('type')}, pnl {pnl:+.2f}")
    else:
        log("day-end", symbol, equity=eq, note="no trade today")


def load_days_from_rows(rows):
    days = {}
    for t, o, h, l, c, _ in rows:
        days.setdefault(t.date(), []).append((t, o, h, l, c))
    return {d: sorted(b) for d, b in sorted(days.items())}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    fy = sub.add_parser("fetch-yahoo"); fy.add_argument("symbol")
    fa = sub.add_parser("fetch-alpaca"); fa.add_argument("symbol"); fa.add_argument("start"); fa.add_argument("end")
    pt = sub.add_parser("paper-trade", help="place today's order on the Alpaca PAPER account")
    pf = sub.add_parser("paper-flatten", help="close the PAPER position before the close and log P&L")
    for p in (pt, pf):
        p.add_argument("symbol"); p.add_argument("--now", action="store_true", help="don't wait for the scheduled time")
    pt.add_argument("--dry-run", action="store_true", help="print the order, don't send it")
    for p in (sub.add_parser("backtest"), sub.add_parser("signal")):
        p.add_argument("source", help="CSV path (backtest) or symbol (signal)")
        p.add_argument("--equity", type=float, default=25_000.0)
        p.add_argument("--atr-stop", type=float, help="stop = this fraction of 14-day ATR (paper variant: 0.05)")
        p.add_argument("--target", default="10", help="profit target in R, or 'eod'")
        p.add_argument("--start", type=date.fromisoformat, help="backtest: first day (YYYY-MM-DD)")
        p.add_argument("--end", type=date.fromisoformat, help="backtest: last day (YYYY-MM-DD)")
    a = ap.parse_args()
    if a.cmd == "fetch-yahoo":
        save_csv(fetch_yahoo(a.symbol), f"data/{a.symbol}_5min_yahoo.csv")
    elif a.cmd == "paper-trade":
        paper_trade(a.symbol, a.dry_run, a.now)
    elif a.cmd == "paper-flatten":
        paper_flatten(a.symbol, a.now)
    elif a.cmd == "fetch-alpaca":
        save_csv(fetch_alpaca(a.symbol, a.start, a.end), f"data/{a.symbol}_5min.csv")
    else:
        tr = None if a.target == "eod" else float(a.target)
        if a.cmd == "backtest":
            days = load_days(a.source)
            curve, trades = backtest(days, a.equity, a.atr_stop, tr)
            if a.start or a.end:  # filter after the run so the ATR window still warms up on earlier days
                keep = lambda d: (not a.start or d >= a.start) and (not a.end or d <= a.end)
                days = {d: b for d, b in days.items() if keep(d)}
                eq0 = ([e for d, e in curve if a.start and d < a.start] or [a.equity])[-1]  # equity at window start
                # shortcut: rescaling ignores whole-share rounding, negligible above a few thousand dollars
                scale = a.equity / eq0  # restart the window at the starting equity
                trades = [t | {"pnl": t["pnl"] * scale} for t in trades if keep(t["date"])]
                curve = [(d, e * scale) for d, e in curve if keep(d)]
            report(days, curve, trades, a.equity)
        else:
            signal(a.source, a.equity, a.atr_stop, tr)


if __name__ == "__main__":
    main()
