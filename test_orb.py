"""Assert-based self-check on synthetic days. Run: python test_orb.py"""
from datetime import datetime, timezone

from orb import COMMISSION, simulate_day, utc_to_et


def day(*bars):
    """bars: (o, h, l, c) from 9:30 in 5-min steps."""
    return [(datetime(2020, 1, 2, 9 + (30 + 5 * i) // 60, (30 + 5 * i) % 60), *b) for i, b in enumerate(bars)]


# Long, stopped out: green first candle, low 99 -> R = 1 at entry 100.
t = simulate_day(day((99.5, 100.2, 99, 100), (100, 100.5, 98.9, 99.2)), 25_000)
assert t["dir"] == 1 and t["reason"] == "stop" and t["exit"] == 99
assert t["shares"] == 250  # min(250/1, 4*25000/100=1000)
assert abs(t["pnl"] - (-250 - 2 * 250 * COMMISSION)) < 1e-9

# Short, hits 10R target: red candle, high 101 -> R = 1 at entry 100, target 90.
t = simulate_day(day((100.5, 101, 99.8, 100), (100, 100.2, 95, 96), (96, 96, 89, 90)), 25_000)
assert t["dir"] == -1 and t["reason"] == "target" and t["exit"] == 90

# Doji: no trade.
assert simulate_day(day((100, 101, 99, 100), (100, 101, 99, 100)), 25_000) is None

# Leverage cap binds: tiny R=0.05 -> risk sizing 5000 shares, cap 4*25000/100 = 1000. Exits at close.
t = simulate_day(day((99.96, 100, 99.95, 99.99), (100, 100.3, 99.97, 100.2), (100.2, 100.4, 100.1, 100.3)), 25_000)
assert t["shares"] == 1000 and t["reason"] == "eod" and t["exit"] == 100.3

# ATR variant: stop = entry - 0.05*2 = 99.9.
t = simulate_day(day((99.5, 100.2, 99, 100), (100, 100.5, 99.85, 100.4)), 25_000, atr=2.0, atr_stop=0.05)
assert t["stop"] == 100 - 0.1 and t["reason"] == "stop"

# Missing 9:30 candle: skip the day.
assert simulate_day(day((99.5, 100.2, 99, 100), (100, 100.5, 99.85, 100.4))[1:], 25_000) is None

# DST: 14:30 UTC is 9:30 EST in January and 10:30 EDT in July.
assert utc_to_et(datetime(2020, 1, 2, 14, 30, tzinfo=timezone.utc)).hour == 9
assert utc_to_et(datetime(2020, 7, 2, 14, 30, tzinfo=timezone.utc)).hour == 10
assert utc_to_et(datetime(2020, 3, 8, 6, 59, tzinfo=timezone.utc)).hour == 1   # just before switch
assert utc_to_et(datetime(2020, 3, 8, 7, 0, tzinfo=timezone.utc)).hour == 3    # 2am -> 3am

# ATR resets on a 2:1 split gap and re-warms for 14 days.
from datetime import date, timedelta
from orb import atr_by_day
days = {}
for i in range(40):
    px = 100 if i < 20 else 50
    days[date(2020, 1, 1) + timedelta(i)] = [(None, px, px + 1, px - 1, px)]
atr = atr_by_day(days)
split = date(2020, 1, 21)
assert split not in atr and split + timedelta(13) not in atr and split + timedelta(14) in atr
assert atr[split + timedelta(14)] == 2

# Live bracket: stop rounded away from entry to whole cents, size capped by buying power.
from orb import bracket
d, qty, stop, target = bracket((None, 51.27, 51.44, 50.945, 51.30), 51.31, 100_000, 200_000)
assert d == 1 and stop == 50.94 and target == round(51.31 + 10 * (51.31 - 50.94), 2)
assert qty == int(1000 / (51.31 - 50.94))  # 1% risk (~2702) binds before buying power (~3703)
assert bracket((None, 51.27, 51.44, 50.945, 51.30), 51.31, 100_000, 50_000)[1] == int(0.95 * 50_000 / 51.31)  # buying power binds
d, qty, stop, target = bracket((None, 51.30, 51.445, 50.9, 51.27), 51.20, 100_000, 200_000)
assert d == -1 and stop == 51.45 and qty == int(0.95 * 200_000 / 51.20)  # buying power (~3710) binds before 1% risk (4000)

print("all tests passed")
