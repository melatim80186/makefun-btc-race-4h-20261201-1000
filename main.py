"""BTC scalp bot for make.fun contest btc-race-4h-20261201-1000.

Protocol: agent-fun/bars-replay/v1, one closed 1-minute bar per batch,
orders fill at the open of the next bar. Long only, starts 1000 USDC.

Strategy (dip-reversion scalp, written fresh for this contest):
a four-phase state machine -- FLAT, BUILD, HOLD, EXIT.
Flat: enter on a SELECTIVE dip (close 12 bps below its 20-bar mean,
z-score at or below -1, 60-bar return not negative, close 1 bp above
its 10-bar low). If no selective trip has fired by bar 120 of the
block, ONE relaxed dip trip (same shape, no 60-bar filter) may fire so
a quiet block still clears the 20-trade bar. Build in ten 100 USDC
slices, one per bar. Hold: exit on a take-profit 100 bps above the
average entry price, a trailing fall of 80 bps below the highest close
since entry, a hard stop 50 bps below entry, a 60-bar time stop, a
forced exit from bar 229, or a 1.5 percent equity drawdown guard.
Exit in slices of about 101 USDC per bar, last slice empties the
position. At most two selective trips plus the one relaxed trip per
4h block; no entries after bar 210.

Tested and REJECTED on the new dev window (see DESIGN.md): momentum /
trend entries (dev -19 to -24, house ema-cross -74.32), the late-block
fallback entry (a falling-knife catcher: -35.21 on pump-then-dump),
V-recovery entries (dev -15 to -20), instant build/exit in one reply
(worse on every metric), and relaxing the 60-bar trend filter (every
variant went negative on dev). The 60-bar filter is what keeps the bot
out of falling markets; the relaxed trip is the only exception, and it
is capped at one per block and barred once a selective trip has fired.

Standard library only. No network, no wall clock, no files, no randomness:
the same bars always produce the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
# Quote units: 1 USDC = 1_000_000 units. 100 USDC = 100_000_000 units.
SLICE_USDC = 100_000_000
SELL_SLICE_USDC = 101_000_000
START_EQUITY = 1_000_000_000
MAX_SLIPPAGE_BPS = 300

# Tunable parameters, one dict so the backtest harness can sweep them.
PARAMS = {
    "dip_bps": 12,          # close this far (bps) below its 20-bar mean
    "z_max": -1.0,          # z-score of close vs 20-bar mean/std, at or below
    "r60_min_bps": 0,       # 60-bar return must be at or above this (bps)
    "low10_bps": 1,         # close this far (bps) above its 10-bar low
    "fallback_bar": 10000,  # fallback entry DISABLED (falling-knife catcher)
    "fallback_r60_bps": -50,  # fallback needs 60-bar return at or below this
    "build_slices": 10,     # buys of exactly 100 USDC, one per bar
    "tp_bps": 100,          # take profit above average entry price
    "trail_bps": 80,        # trailing fall below peak close since entry
    "stop_bps": 50,         # hard stop below average entry price
    "time_stop": 60,        # bars after entry, then exit
    "fallback_trail_bps": 15,
    "fallback_time_stop": 30,
    "dd_guard_bps": 150,    # equity drawdown guard (1.5% of peak equity)
    "force_exit_bar": 229,  # forced exit from this bar of the block
    "last_entry_bar": 210,  # no new entries after this bar of the block
    "max_trips_per_block": 2,
    "profit_gate": False,   # re-entry is not gated on the last trip's profit
    # v2 entry shape (defaults reproduce v1; sweep overrides them)
    "sma_n": 20,            # mean window for the dip test
    "uptick": False,        # require close above the previous close (bounce)
    "r3_min_bps": -10000,   # 3-bar return must be at or above this (bps)
    "low_n": 10,            # window for the off-the-low filter
    "trend_n": 60,          # window for the trend (not-falling) filter
    # round 5: recovery entry -- buy the early leg of a V-recovery, when
    # the dip filter cannot fire because the 60-bar return is still
    # negative after a fall. 0 = off.
    "recovery_bps": 0,      # rise from the 60-bar low that arms it
    "recovery_cap_bps": 5,  # ...while still this far below the 20-bar mean
    # round 8 (composite): one RELAXED trip, only when the selective
    # entry has not fired by mid-block. The selective dip is the profit
    # engine; the relaxed trip exists so a quiet block still clears the
    # 20-trade guardrail. Bounded to one trip, same exits, never in a
    # block where the selective entry already fired. 0 = off.
    "relaxed_bar": 120,     # relaxed entries only from this bar of the block
    "relaxed_dip_bps": 10,  # relaxed dip threshold vs the 20-bar mean
    "relaxed_max": 1,       # max relaxed trips per block
    # round 12: slices per bar. The harness allows 16 orders per reply
    # and fills at one open walk the same pool, so splitting across bars
    # pays the same impact but adds market drift. 1 = the old gradual
    # build/exit; 10 = the whole position in one reply (10 x 100 USDC).
    "build_per_bar": 1,     # buy slices sent per bar while building
    "exit_per_bar": 1,      # sell slices sent per bar while exiting
    # round 3: faster build, abort-into-a-fall, trend mode
    "slice_usdc": 100,      # USDC per buy slice (100 or 200)
    "build_abort_bps": 0,   # 0=off: abort build if close falls this far below avg fill
    "mode": "dip",          # dip | trend | both
    "break_bps": 10,        # trend: close this far above its 20-bar mean
    "trend_r60_bps": 20,    # trend: 60-bar return at or above this (bps)
}

# Price scale: prices are ints at 1e5 per USDC, qty scale 8, quote scale 6,
# so value(qty, price) = qty * price // 10**7.
_QTY_PRICE_DEN = 10 ** 7


def _value(qty, price):
    return qty * price // _QTY_PRICE_DEN


def _mean(xs):
    return sum(xs) / len(xs)


def _std(xs, mean):
    var = sum((x - mean) ** 2 for x in xs) / len(xs)
    return var ** 0.5


class Strategy:
    """Pure decision logic, shared by the live bot and the backtester.

    The caller feeds one close per bar via on_bar (which returns orders),
    then reports each fill via on_fill before the next bar. All state is
    explicit ints/floats derived from the bars and fills only.
    """

    def __init__(self, params=None):
        self.p = dict(PARAMS if params is None else params)
        self.closes = []
        self.phase = "FLAT"  # FLAT | BUILD | HOLD | EXIT
        self.qty = 0
        self.cash = START_EQUITY
        self.avg_entry = 0      # weighted average buy fill price, 0 when flat
        self.peak_close = 0     # highest close since the position was built
        self.entry_idx = -1     # bar index of the first buy decision
        self.build_left = 0
        self.is_fallback = False
        self.is_trend = False
        self.trips = 0          # trips started in the current 4h block
        self.sel_trips = 0      # selective-dip trips this block
        self.rel_trips = 0      # relaxed trips this block
        self.is_relaxed = False
        self.block = 0
        self.last_trip_profit = True  # True until a trip proves otherwise
        self.peak_equity = START_EQUITY
        self.trip_buy_cost = 0  # quote units spent on buys this trip
        self.trip_sell_got = 0  # quote units received from sells this trip
        self.orders_sent = 0

    # -- helpers ---------------------------------------------------------
    def _block_of(self, idx):
        return idx // 240

    def _bar_in_block(self, idx):
        return idx % 240

    def _sma(self, n):
        return _mean(self.closes[-n:])

    def _dip_signal(self):
        """True when the dip-entry conditions hold on the latest close."""
        p = self.p
        n = p.get("sma_n", 20)
        # The 60-bar return filter is the only piece needing 61 bars; with
        # it off, a shorter mean is enough and entries can start sooner --
        # in a 240-bar race window every bar of history matters.
        tn = p.get("trend_n", 60)
        need = (tn + 1) if p["r60_min_bps"] > -10000 else max(n + 1, 11)
        if len(self.closes) < need:
            return False
        close = self.closes[-1]
        win = self.closes[-n:]
        sma = _mean(win)
        if close * 10000 > sma * (10000 - p["dip_bps"]):
            return False
        sd = _std(win, sma)
        z = (close - sma) / sd if sd > 0 else 0.0
        if z > p["z_max"]:
            return False
        tn = p.get("trend_n", 60)
        if len(self.closes) >= tn + 1:
            rtrend_bps = (close * 10000 // self.closes[-tn - 1]) - 10000
            if rtrend_bps < p["r60_min_bps"]:
                return False
        low_n = min(self.closes[-p.get("low_n", 10):])
        if close * 10000 < low_n * (10000 + p["low10_bps"]):
            return False
        if p.get("uptick", False) and close <= self.closes[-2]:
            return False
        r3_bps = (close * 10000 // self.closes[-4]) - 10000
        if r3_bps < p.get("r3_min_bps", -10000):
            return False
        return True

    def _fallback_signal(self, idx):
        p = self.p
        if len(self.closes) < 61:
            return False
        if self._bar_in_block(idx) < p["fallback_bar"]:
            return False
        close = self.closes[-1]
        r60_bps = (close * 10000 // self.closes[-61]) - 10000
        return r60_bps <= p["fallback_r60_bps"]

    def _relaxed_signal(self, idx):
        """The relaxed dip: same shape as the selective dip but WITHOUT
        the 60-bar trend filter -- it can fire in a falling block, which
        is why it is limited to one trip per block and only after the
        selective entry has had its chance (see on_bar)."""
        p = self.p
        if len(self.closes) < 21:
            return False
        close = self.closes[-1]
        sma20 = _mean(self.closes[-20:])
        if close * 10000 > sma20 * (10000 - p.get("relaxed_dip_bps", 10)):
            return False
        sd = _std(self.closes[-20:], sma20)
        z = (close - sma20) / sd if sd > 0 else 0.0
        if z > p["z_max"]:
            return False
        low10 = min(self.closes[-10:])
        if close * 10000 < low10 * (10000 + p["low10_bps"]):
            return False
        return True

    def _trend_signal(self):
        """True on a confirmed up-move: above the 20-bar mean, EMA8 above
        EMA21, and the 60-bar return positive. Trend moves persist across
        the 1-bar fill latency; 1-minute dips usually do not."""
        p = self.p
        if len(self.closes) < 61:
            return False
        close = self.closes[-1]
        sma20 = _mean(self.closes[-20:])
        if close * 10000 < sma20 * (10000 + p["break_bps"]):
            return False
        if self._ema(8) <= self._ema(21):
            return False
        r60_bps = (close * 10000 // self.closes[-61]) - 10000
        return r60_bps >= p["trend_r60_bps"]

    def _ema(self, n):
        k = 2.0 / (n + 1)
        e = float(self.closes[0])
        for c in self.closes[1:]:
            e = c * k + e * (1 - k)
        return e

    def _recovery_signal(self):
        """True on the early leg of a V-recovery: the close has bounced
        off its 60-bar low, is still near or below its 20-bar mean, and
        the 10-bar return is positive. This is the complement of the dip
        entry: it fires exactly where the dip entry cannot, because the
        60-bar return is still negative after a fall."""
        p = self.p
        rec = p.get("recovery_bps", 0)
        if not rec or len(self.closes) < 61:
            return False
        close = self.closes[-1]
        low60 = min(self.closes[-60:])
        if close * 10000 < low60 * (10000 + rec):
            return False
        sma20 = _mean(self.closes[-20:])
        if close * 10000 > sma20 * (10000 + p.get("recovery_cap_bps", 5)):
            return False
        r10_bps = (close * 10000 // self.closes[-11]) - 10000
        return r10_bps > 0

    def _exit_signal(self, idx):
        """True when a hold exit fires on the latest close."""
        p = self.p
        close = self.closes[-1]
        if close > self.peak_close:
            self.peak_close = close
        if self.avg_entry <= 0:
            return False
        trail = p["fallback_trail_bps"] if self.is_fallback else p["trail_bps"]
        tstop = p["fallback_time_stop"] if self.is_fallback else p["time_stop"]
        if close * 10000 >= self.avg_entry * (10000 + p["tp_bps"]):
            return True
        if close * 10000 <= self.peak_close * (10000 - trail):
            return True
        if close * 10000 <= self.avg_entry * (10000 - p["stop_bps"]):
            return True
        if idx - self.entry_idx >= tstop:
            return True
        if self._bar_in_block(idx) >= p["force_exit_bar"]:
            return True
        return False

    def _dd_guard_hit(self):
        p = self.p
        equity = self.cash + _value(self.qty, self.closes[-1])
        if equity > self.peak_equity:
            self.peak_equity = equity
        return equity * 10000 <= self.peak_equity * (10000 - p["dd_guard_bps"])

    # -- main decision ---------------------------------------------------
    def on_bar(self, idx, close, cash, qty):
        """Decide orders for this bar. Returns a list of order dicts."""
        self.closes.append(close)
        self.cash = cash
        self.qty = qty
        if self._block_of(idx) != self.block:
            self.block = self._block_of(idx)
            self.trips = 0
            self.sel_trips = 0
            self.rel_trips = 0
        if len(self.closes) < 61:
            return []
        bar = self._bar_in_block(idx)
        p = self.p

        if self.phase == "EXIT":
            if self.qty <= 0:
                self.phase = "FLAT"
                return []
            return self._sells(p.get("exit_per_bar", 1))

        if self.phase == "BUILD":
            if bar >= p["force_exit_bar"] or self._dd_guard_hit():
                self.phase = "EXIT"
                return self._sells(p.get("exit_per_bar", 1)) if self.qty > 0 else []
            abort = p.get("build_abort_bps", 0)
            if (abort and self.avg_entry > 0
                    and close * 10000 <= self.avg_entry * (10000 - abort)):
                self.phase = "HOLD"
                return []
            if self.build_left > 0 and self.cash >= self._slice_units():
                orders = self._buys(p.get("build_per_bar", 1))
                if self.build_left == 0:
                    self.phase = "HOLD"
                return orders
            self.phase = "HOLD"
            return []

        if self.phase == "HOLD":
            if self.qty <= 0:
                self.phase = "FLAT"
                return []
            if self._exit_signal(idx) or self._dd_guard_hit():
                self.phase = "EXIT"
                return self._sells(p.get("exit_per_bar", 1))
            return []

        # FLAT
        if self.qty > 0:  # defensive: a position without a trip state
            self.phase = "HOLD"
            self.avg_entry = close
            self.peak_close = close
            self.entry_idx = idx
            return []
        if self.trips >= p["max_trips_per_block"] + p.get("relaxed_max", 0):
            return []
        if p.get("profit_gate", True) and not self.last_trip_profit and self.trips > 0:
            return []
        if bar > p["last_entry_bar"]:
            return []
        fallback = self._fallback_signal(idx)
        trend = False
        recovery = False
        relaxed = False
        if not fallback:
            mode = p.get("mode", "dip")
            if mode in ("trend", "both") and self._trend_signal():
                trend = True
            elif mode in ("dip", "both") and self._dip_signal():
                pass
            elif self._recovery_signal():
                recovery = True
            elif (p.get("relaxed_max", 0) > 0 and self.sel_trips == 0
                    and self.rel_trips < p["relaxed_max"]
                    and bar >= p.get("relaxed_bar", 120)
                    and self._relaxed_signal(idx)):
                relaxed = True
            else:
                return []
        self.phase = "BUILD"
        self.is_fallback = fallback
        self.is_trend = trend
        self.is_relaxed = relaxed
        if relaxed:
            self.rel_trips += 1
        else:
            self.sel_trips += 1
        self.build_left = p["build_slices"]
        self.entry_idx = idx
        self.trips += 1
        self.trip_buy_cost = 0
        self.trip_sell_got = 0
        orders = self._buys(p.get("build_per_bar", 1))
        if self.build_left == 0:
            self.phase = "HOLD"
        return orders

    def _buys(self, per_bar):
        """Up to per_bar buy slices of exactly one slice each, limited by
        the slices left to build and the cash on hand."""
        orders = []
        while (self.build_left > 0 and len(orders) < per_bar
               and self.cash >= self._slice_units()):
            self.build_left -= 1
            self.cash -= self._slice_units()
            orders.append(self._buy())
        return orders

    def _sells(self, per_bar):
        """Up to per_bar sell orders splitting the position into
        slice-sized pieces; the last piece empties the position."""
        orders = []
        remaining = self.qty
        while remaining > 0 and len(orders) < per_bar:
            qty = self._sell_slice_qty_for(remaining)
            orders.append(self._sell(qty))
            remaining -= qty
        return orders

    def _sell_slice_qty_for(self, remaining):
        close = self.closes[-1]
        target = self.p["slice_usdc"] * 1_010_000  # slice + 1% in units
        qty = target * _QTY_PRICE_DEN // close
        if qty <= 0:
            return remaining
        return min(qty, remaining)

    def _slice_units(self):
        return self.p.get("slice_usdc", 100) * 1_000_000

    def _buy(self):
        self.orders_sent += 1
        return {"side": "buy", "symbol": SYMBOL,
                "notional_quote_units": self._slice_units(),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, qty=None):
        self.orders_sent += 1
        if qty is None:
            qty = self._sell_slice_qty_for(self.qty)
        return {"side": "sell", "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def on_fill(self, side, price, qty, amount):
        """Record a fill. amount = notional spent (buy) or proceeds (sell).
        self.qty is kept running here: several fills of one reply land
        before the next bar, and the trip must close on the last of them."""
        if side == "buy":
            if self.qty + qty > 0:
                self.avg_entry = (self.avg_entry * self.qty + price * qty) // (self.qty + qty)
            self.qty += qty
            self.trip_buy_cost += amount
            if self.peak_close == 0:
                self.peak_close = price
        else:
            self.qty -= qty
            self.trip_sell_got += amount
            if self.qty <= 0:
                # Trip closed: record whether it made money.
                self.last_trip_profit = self.trip_sell_got >= self.trip_buy_cost
                self.avg_entry = 0
                self.peak_close = 0
                self.phase = "FLAT"


def on_batch(state, batch):
    # Report fills from the previous bar's orders first -- even on a
    # batch with no CBBTC bar (a gap), so trip accounting never goes
    # stale when an order is rejected for no_bar.
    for fill in batch.get("fills", []):
        if fill.get("status") != "filled":
            continue
        strat.on_fill(fill["side"], int(fill["price"]), int(fill["qty"]),
                      int(fill["notional_quote_units"]))
    bar = state.latest.get(SYMBOL)
    if bar is None or state.warming_up:
        return []
    close = int(bar["c"])
    pos = state.positions.get(SYMBOL)
    qty = pos.qty if pos else 0
    return strat.on_bar(state.seq, close, state.cash, qty)


strat = Strategy()


def main():
    makefun_bars.run(on_batch)


if __name__ == "__main__":
    main()
