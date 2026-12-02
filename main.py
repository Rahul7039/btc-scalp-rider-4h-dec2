"""cbBTC Trend-Rider + breakout filler for btc-race-4h-20261202-1000.

Two legs, one open position at a time (the race caps it at one):

* Trend core: enter when EMA(25) > EMA(100), the close is above EMA(100),
  60-bar momentum clears a threshold and a strength gate passes (30-bar
  range wide enough or 30-bar momentum strong). Size ~80% of equity.
  Exits on an EMA fast<slow cross, a trailing stop or a hard stop under the
  entry reference close. A 30-bar cooldown follows every exit.
* Breakout filler: while flat, enter a small position when the close makes
  a new 28-bar high with short momentum behind it. Size ~15% of equity,
  tighter trail/stop. Its job is trade frequency: the race bar needs at
  least 20 trades on a 240-bar window, which a trend core alone rarely
  reaches.
* Dip leg: while flat, buy a new 30-bar low and sell the bounce (take
  profit, hard stop, max hold). On this dev window — a slow grind down
  with tiny volatility — momentum longs systematically lose, while dips
  have the least-bad forward returns, so the dip leg is the profit
  engine and the other legs are kept only where they help it.

An equity drawdown guard flattens everything and sits out 90 bars at -9%
from peak equity. Pure stdlib, integer math only, deterministic: the bot
is a pure function of the bars it has seen.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000
MIN_BUY = 100_000_000  # $100 in quote units (USDC, 6 decimals)
MAX_SLIPPAGE_BPS = 250

# Tunable parameters; the local sweep patches this dict in-process, the
# submitted entry runs with the defaults below. Defaults are the best
# configuration found on this dev window: the dip leg alone. The trend
# core and the breakout filler both lose money on this window (a slow
# grind down with tiny volatility punishes momentum longs), and the
# snap-back leg's edge rests on too few trades to trust, so they are
# switched off by default.
PARAMS = {
    "core_on": False,
    "ema_fast": 25,
    "ema_slow": 100,
    "mom60": 25,          # core entry: 60-bar momentum, bps
    "mom30": 50,          # strength gate: 30-bar momentum, bps
    "range30": 60,        # strength gate: 30-bar high-low range, bps
    "core_size_bps": 8000,
    "trail_bps": 150,
    "stop_bps": 150,
    "cooldown": 30,
    "dd_guard_bps": 900,  # flatten + sit out at -9% from peak equity
    "sitout": 90,
    "fill_on": False,
    "fill_lookback": 28,  # new-high lookback, bars
    "fill_mom": 15,       # filler entry: 6-bar momentum, bps
    "fill_size_bps": 1500,
    "fill_trail_bps": 80,
    "fill_stop_bps": 120,
    "fill_cooldown": 15,
    "dip_on": True,
    "dip_lookback": 30,   # new-low lookback, bars
    "dip_near_bps": 0,    # enter within this far above the lookback low
    "dip_min_drop_bps": 60,  # min fall from the lookback high to buy the dip
    "dip_tp_bps": 90,     # take profit from the entry close, bps
    "dip_stop_bps": 50,   # hard stop from the entry close, bps
    "dip_trail_bps": 0,   # trailing stop from the peak close, bps (0 = off)
    "dip_hold": 60,       # max bars held, then sell
    "dip_size_bps": 2000,
    "dip_cooldown": 10,
    "snap_on": False,
    "snap_mom": -40,      # snap entry: 6-bar momentum at or below this, bps
    "snap_tp_bps": 60,    # take profit from the entry close, bps
    "snap_stop_bps": 40,  # hard stop from the entry close, bps
    "snap_trail_bps": 20,  # trailing stop from the peak close, bps (0 = off)
    "snap_hold": 10,      # max bars held, then sell
    "snap_size_bps": 2000,
    "snap_cooldown": 5,
}

# Per-run state, reset in on_hello.
_S = {}


def on_hello(state):
    """Reset all per-run state for a fresh replay."""
    _S.clear()
    _S.update(
        {
            "closes": [],
            "highs": [],
            "lows": [],
            "ema_fast": None,
            "ema_slow": None,
            "mode": None,        # "core" | "fill" | "dip" | "snap" | None
            "entry_ref": None,   # close at entry
            "entry_seq": None,   # seq at entry
            "peak_close": None,  # highest close since entry
            "peak_equity": None,
            "cooldown_until": -1,
            "sitout_until": -1,
        }
    )


def _mom_bps(closes, n):
    """Momentum over n bars in bps, or None without enough history."""
    if len(closes) <= n:
        return None
    ref = closes[-n - 1]
    return (closes[-1] - ref) * BPS // ref


def _range_bps(highs, lows, close, n):
    """High-low range over the last n bars in bps, or None."""
    if len(highs) < n:
        return None
    hi = max(highs[-n:])
    lo = min(lows[-n:])
    return (hi - lo) * BPS // close


def _buy(state, size_bps):
    """A buy order sized at size_bps of equity, or None if it cannot clear $100."""
    notional = state.equity * size_bps // BPS
    room = state.weight_room(SYMBOL)
    if room < notional:
        notional = room
    if notional > state.cash:
        notional = state.cash
    if notional < MIN_BUY:
        return None
    return {
        "side": "buy",
        "symbol": SYMBOL,
        "notional_quote_units": notional,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _sell_all(state):
    holding = state.positions.get(SYMBOL)
    if holding is None or holding.qty <= 0:
        return None
    return {
        "side": "sell",
        "symbol": SYMBOL,
        "qty": holding.qty,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def on_batch(state, batch):
    p = PARAMS
    if state.warming_up:
        return []
    close = state.close(SYMBOL)
    if close is None:
        return []
    bar = state.latest[SYMBOL]
    hi = int(bar["h"])
    lo = int(bar["l"])

    closes = _S["closes"]
    highs = _S["highs"]
    lows = _S["lows"]
    closes.append(close)
    highs.append(hi)
    lows.append(lo)

    # Incremental EMAs, seeded on the first close.
    k_fast = 2.0 / (p["ema_fast"] + 1)
    k_slow = 2.0 / (p["ema_slow"] + 1)
    if _S["ema_fast"] is None:
        _S["ema_fast"] = float(close)
        _S["ema_slow"] = float(close)
    else:
        _S["ema_fast"] = close * k_fast + _S["ema_fast"] * (1.0 - k_fast)
        _S["ema_slow"] = close * k_slow + _S["ema_slow"] * (1.0 - k_slow)
    ema_fast = _S["ema_fast"]
    ema_slow = _S["ema_slow"]

    seq = state.seq

    # Equity drawdown guard: flatten and sit out.
    if _S["peak_equity"] is None or state.equity > _S["peak_equity"]:
        _S["peak_equity"] = state.equity
    if state.equity * BPS <= _S["peak_equity"] * (BPS - p["dd_guard_bps"]):
        _S["sitout_until"] = seq + p["sitout"]
        _S["mode"] = None
        _S["entry_ref"] = None
        _S["entry_seq"] = None
        _S["peak_close"] = None
        order = _sell_all(state)
        return [order] if order else []
    if seq < _S["sitout_until"]:
        return []

    holding = state.positions.get(SYMBOL)
    if holding is not None and holding.qty <= 0:
        holding = None
    if holding is None and _S["mode"] is not None:
        # The entry order was rejected (or never filled): clear the mode.
        _S["mode"] = None
        _S["entry_ref"] = None
        _S["entry_seq"] = None
        _S["peak_close"] = None

    if holding is not None:
        # Track the peak close since entry; check exits for this leg.
        if _S["peak_close"] is None or close > _S["peak_close"]:
            _S["peak_close"] = close
        exit_now = False
        if _S["mode"] == "core":
            trail = p["trail_bps"]
            stop = p["stop_bps"]
            cool = p["cooldown"]
            if ema_fast < ema_slow:
                exit_now = True
            elif _S["peak_close"] is not None and close * BPS <= _S["peak_close"] * (BPS - trail):
                exit_now = True
            elif _S["entry_ref"] is not None and close * BPS <= _S["entry_ref"] * (BPS - stop):
                exit_now = True
        elif _S["mode"] == "dip":
            cool = p["dip_cooldown"]
            if _S["entry_ref"] is not None and close * BPS >= _S["entry_ref"] * (BPS + p["dip_tp_bps"]):
                exit_now = True
            elif _S["entry_ref"] is not None and close * BPS <= _S["entry_ref"] * (BPS - p["dip_stop_bps"]):
                exit_now = True
            elif p["dip_trail_bps"] and _S["peak_close"] is not None and close * BPS <= _S["peak_close"] * (BPS - p["dip_trail_bps"]):
                exit_now = True
            elif _S["entry_seq"] is not None and seq - _S["entry_seq"] >= p["dip_hold"]:
                exit_now = True
        elif _S["mode"] == "snap":
            cool = p["snap_cooldown"]
            if _S["entry_ref"] is not None and close * BPS >= _S["entry_ref"] * (BPS + p["snap_tp_bps"]):
                exit_now = True
            elif _S["entry_ref"] is not None and close * BPS <= _S["entry_ref"] * (BPS - p["snap_stop_bps"]):
                exit_now = True
            elif p["snap_trail_bps"] and _S["peak_close"] is not None and close * BPS <= _S["peak_close"] * (BPS - p["snap_trail_bps"]):
                exit_now = True
            elif _S["entry_seq"] is not None and seq - _S["entry_seq"] >= p["snap_hold"]:
                exit_now = True
        else:  # "fill"
            trail = p["fill_trail_bps"]
            stop = p["fill_stop_bps"]
            cool = p["fill_cooldown"]
            if ema_fast < ema_slow:
                exit_now = True
            elif _S["peak_close"] is not None and close * BPS <= _S["peak_close"] * (BPS - trail):
                exit_now = True
            elif _S["entry_ref"] is not None and close * BPS <= _S["entry_ref"] * (BPS - stop):
                exit_now = True
        if exit_now:
            _S["cooldown_until"] = seq + cool
            _S["mode"] = None
            _S["entry_ref"] = None
            _S["entry_seq"] = None
            _S["peak_close"] = None
            order = _sell_all(state)
            return [order] if order else []
        return []

    # Flat: entries, after cooldown.
    if seq < _S["cooldown_until"]:
        return []

    mom60 = _mom_bps(closes, 60)
    mom30 = _mom_bps(closes, 30)
    range30 = _range_bps(highs, lows, close, 30)

    # Trend core entry.
    if (
        p["core_on"]
        and len(closes) > p["ema_slow"]
        and mom60 is not None
        and mom30 is not None
        and range30 is not None
        and ema_fast > ema_slow
        and close > ema_slow
        and mom60 > p["mom60"]
        and (range30 > p["range30"] or mom30 > p["mom30"])
    ):
        order = _buy(state, p["core_size_bps"])
        if order is not None:
            _S["mode"] = "core"
            _S["entry_ref"] = close
            _S["entry_seq"] = seq
            _S["peak_close"] = close
            return [order]
        return []

    # Dip entry: near a new lookback low, after a real fall.
    if p["dip_on"] and len(closes) > p["dip_lookback"]:
        prev_low = min(closes[-p["dip_lookback"] - 1 : -1])
        lookback_high = max(closes[-p["dip_lookback"] - 1 : -1])
        drop = (lookback_high - close) * BPS // lookback_high if lookback_high else 0
        near = (close - prev_low) * BPS // prev_low if prev_low else 0
        if near <= p["dip_near_bps"] and drop >= p["dip_min_drop_bps"]:
            order = _buy(state, p["dip_size_bps"])
            if order is not None:
                _S["mode"] = "dip"
                _S["entry_ref"] = close
                _S["entry_seq"] = seq
                _S["peak_close"] = close
                return [order]

    # Snap-back entry: a sharp 6-bar drop; buy the bounce.
    if p["snap_on"]:
        mom6 = _mom_bps(closes, 6)
        if mom6 is not None and mom6 <= p["snap_mom"]:
            order = _buy(state, p["snap_size_bps"])
            if order is not None:
                _S["mode"] = "snap"
                _S["entry_ref"] = close
                _S["entry_seq"] = seq
                _S["peak_close"] = close
                return [order]

    # Breakout filler entry: new lookback high with short momentum.
    if p["fill_on"] and len(closes) > p["fill_lookback"]:
        mom6 = _mom_bps(closes, 6)
        prev_high = max(closes[-p["fill_lookback"] - 1 : -1])
        if mom6 is not None and mom6 > p["fill_mom"] and close > prev_high:
            order = _buy(state, p["fill_size_bps"])
            if order is not None:
                _S["mode"] = "fill"
                _S["entry_ref"] = close
                _S["entry_seq"] = seq
                _S["peak_close"] = close
                return [order]
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
