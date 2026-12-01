"""BTC scalp bot v2 — dip-reversion state machine (FLAT / BUILD / HOLD / EXIT).

Written fresh from a prose design note. Python standard library only; no
network, no wall clock, no files, no randomness: the same bars always
produce the same orders. All arithmetic is integer (bps), so two runs are
byte-identical.

Design (prose):
- Selective entry: close at least DIP bps below its 20-bar mean, z-score at
  or below -1, 60-bar return not negative, close at least LOW bps above its
  10-bar low. At most MAX_SEL selective trips per 4-hour block, no entries
  after bar LAST_ENTRY of the block.
- Relaxed entry: if no selective trip has fired by bar RELAXED_BAR of the
  block, ONE trip may enter on the same dip shape (relaxed dip, no 60-bar
  filter). Barred the moment a selective trip has fired, capped at one per
  block.
- Build: SLICES buys of exactly SLICE_USDC, one per bar.
- Hold exits: take-profit TP bps above the average entry price; trailing
  fall TRAIL bps below the highest close since entry; hard stop STOP bps
  below the average entry price; TIME_STOP-bar time stop; forced exit from
  bar FORCE_EXIT of the block; equity drawdown guard DD_GUARD bps.
- Exit: sells of about SELL_USDC per bar; the last slice empties the
  position.
- v2 levers (0 / None = v1 behaviour, off):
  - WF_BUILD_BPS: abort the build if the close falls this far below the
    first fill price (a waterfall guard that acts while still building).
  - WF_HOLD_BPS: emergency-exit in HOLD if the close falls this far below
    the average entry price (tighter than the hard stop).
  - EMERGENCY_ONE_SHOT: when a waterfall guard fires, sell the whole
    remaining position in one order instead of slicing out gradually.
  - RELAXED_R60_MIN_BPS: if set, the relaxed trip additionally requires
    the 60-bar return to be at least this (a mild trend filter instead of
    none).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BLOCK = 240  # bars per 4-hour block

# --- parameters (v1 values; the sweep harness overrides entries of PARAMS) ---
PARAMS = dict(
    dip_bps=12,
    z_milli=-1000,          # z-score <= -1.0, in milli-z
    r60_min_bps=0,          # 60-bar return not negative
    low_bps=1,              # close at least this far above its 10-bar low
    relaxed_dip_bps=10,
    relaxed_z_milli=-1000,
    relaxed_low_bps=1,
    relaxed_bar=120,
    max_sel_per_block=2,
    last_entry_bar=210,
    force_exit_bar=229,
    slices=10,
    slice_usdc=100_000_000,  # 100 USDC in quote units
    sell_usdc=101_000_000,   # ~101 USDC in quote units
    tp_bps=85,       # v2 finalist: 85 (was 100)
    trail_bps=80,
    stop_bps=50,
    time_stop=60,
    dd_guard_bps=150,
    max_slip_bps=300,
    # v2 levers (finalist values; the rest stay off / v1 defaults)
    wf_build_bps=0,
    wf_hold_bps=33,   # v2 finalist: 33 (was 0)
    emergency_one_shot=False,
    relaxed_r60_min_bps=None,
    # entry confirmation (defaults = no requirement)
    confirm_bps=0,        # v2 finalist: 0 (was -10000 = off)
    r5_min_bps=-10000,    # 5-bar return must be at least this (bps)
    r60_max_bps=None,     # 60-bar return must be at most this (bps)
    # per-kind exits (None = use the shared value)
    relaxed_stop_bps=None,  # tighter hard stop for relaxed trips only
    relaxed_trail_bps=None,  # tighter trail for relaxed trips only
)


def _isqrt(n):
    # integer square root, exact (math.isqrt is stdlib; wrapped for clarity)
    import math
    return math.isqrt(n)


class Strategy:
    def __init__(self, params=None):
        self.p = dict(PARAMS if params is None else params)
        self.closes = []          # raw closes, oldest first
        self.phase = "FLAT"
        self.trip = None          # trip bookkeeping dict, or None
        self.sel_per_block = {}   # block -> selective trips fired
        self.relaxed_per_block = {}  # block -> relaxed trip fired
        self._scales = None       # (quote_scale, price_scale, qty_scale)
        self.trips_log = []       # per-trip record (bookkeeping only)

    # -- indicator helpers (integer only) --
    def _mean20(self):
        return sum(self.closes[-20:]) // 20

    def _std20(self, mean):
        var = sum((c - mean) * (c - mean) for c in self.closes[-20:]) // 20
        return _isqrt(var)

    def _dip_shape(self, dip_bps, z_milli, low_bps):
        """The dip shape: deep enough below the 20-bar mean, z low enough,
        bounced off the 10-bar low. Returns True/False."""
        if len(self.closes) < 20:
            return False
        close = self.closes[-1]
        mean = self._mean20()
        if mean <= 0:
            return False
        dip = (mean - close) * 10000 // mean
        if dip < dip_bps:
            return False
        std = self._std20(mean)
        if std <= 0:
            return False
        z = (close - mean) * 1000 // std
        if z > z_milli:
            return False
        low = min(self.closes[-10:])
        if low <= 0:
            return False
        if (close - low) * 10000 // low < low_bps:
            return False
        return True

    def _r60_bps(self):
        """60-bar return in bps, or None when not enough history."""
        if len(self.closes) < 61:
            return None
        old = self.closes[-61]
        if old <= 0:
            return None
        return (self.closes[-1] - old) * 10000 // old

    def _return_bps(self, n):
        """Return over the last n bars in bps, or None when not enough history."""
        if len(self.closes) < n + 1:
            return None
        old = self.closes[-(n + 1)]
        if old <= 0:
            return None
        return (self.closes[-1] - old) * 10000 // old

    def _confirm(self):
        """Entry confirmation: the dip is turning up, not still falling."""
        p = self.p
        if len(self.closes) < 2:
            return False
        r1 = self._return_bps(1)
        if r1 is not None and r1 < p["confirm_bps"]:
            return False
        r5 = self._return_bps(5)
        if r5 is not None and r5 < p["r5_min_bps"]:
            return False
        if p["r60_max_bps"] is not None:
            r60 = self._r60_bps()
            if r60 is not None and r60 > p["r60_max_bps"]:
                return False
        return True

    def _qty_for_value(self, value_quote, close):
        qs, ps, qscale = self._scales
        return value_quote * 10 ** (qscale + ps) // (close * 10 ** qs)

    def _position_qty(self, state):
        h = state.positions.get(SYMBOL)
        return 0 if h is None else h.qty

    # -- fill folding --
    def _fold_fills(self, batch):
        """Update trip bookkeeping from this batch's fills."""
        if self.trip is None:
            return
        for f in batch.get("fills", []):
            if f.get("symbol") != SYMBOL or f.get("status") != "filled":
                continue
            if f["side"] == "buy":
                qty = int(f["qty"])
                price = int(f["price"])
                self.trip["buys_filled"] += 1
                self.trip["qty_sum"] += qty
                self.trip["cost_num"] += price * qty
                self.trip["cash_flow"] -= int(f["notional_quote_units"])
                if self.trip["first_fill_price"] is None:
                    self.trip["first_fill_price"] = price
            elif f["side"] == "sell":
                self.trip["cash_flow"] += int(f["notional_quote_units"])

    def _avg_entry(self):
        t = self.trip
        if t is None or t["qty_sum"] <= 0:
            return None
        return t["cost_num"] // t["qty_sum"]

    # -- main callback --
    def on_batch(self, state, batch):
        if self._scales is None:
            sym = state.symbols[SYMBOL]
            self._scales = (state.hello["capital"]["quote_scale"],
                            sym["price_scale"], sym["qty_scale"])
        self._fold_fills(batch)
        bar = batch["bars"][0] if batch.get("bars") else None
        if bar is None:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        seq = state.seq
        block = seq // BLOCK
        block_pos = seq % BLOCK
        pos_qty = self._position_qty(state)

        # A trip whose position is gone is over.
        if self.phase == "EXIT" and pos_qty == 0:
            self._close_trip_log(seq)
            self.phase = "FLAT"
            self.trip = None

        if self.phase == "FLAT":
            return self._maybe_enter(state, seq, block, block_pos, close)
        if self.phase == "BUILD":
            return self._build(state, seq, block, block_pos, close, pos_qty)
        if self.phase == "HOLD":
            return self._hold(state, seq, block, block_pos, close, pos_qty)
        if self.phase == "EXIT":
            return self._exit(state, close, pos_qty)
        return []

    # -- phases --
    def _start_trip(self, state, seq, kind):
        self.phase = "BUILD"
        self.trip = {
            "kind": kind,
            "entry_seq": seq,
            "buys_filled": 0,
            "qty_sum": 0,
            "cost_num": 0,
            "first_fill_price": None,
            "high": self.closes[-1],
            "peak_equity": state.equity,
            "emergency": False,
            "cash_flow": 0,
            "exit_reason": None,
        }
        return self._buy_order()

    def _close_trip_log(self, seq):
        t = self.trip
        if t is None:
            return
        self.trips_log.append({
            "kind": t["kind"], "entry_seq": t["entry_seq"],
            "exit_seq": seq, "exit_reason": t["exit_reason"],
            "buys_filled": t["buys_filled"],
            "pnl_usdc": t["cash_flow"] / 1e6,
        })

    def _maybe_enter(self, state, seq, block, block_pos, close):
        p = self.p
        if block_pos > p["last_entry_bar"]:
            return []
        if state.cash < p["slice_usdc"]:
            return []
        sel_n = self.sel_per_block.get(block, 0)
        # Selective entry.
        if sel_n < p["max_sel_per_block"]:
            if self._dip_shape(p["dip_bps"], p["z_milli"], p["low_bps"]) \
                    and self._confirm():
                r60 = self._r60_bps()
                if r60 is not None and r60 >= p["r60_min_bps"]:
                    self.sel_per_block[block] = sel_n + 1
                    return self._start_trip(state, seq, "sel")
        # Relaxed entry: only from relaxed_bar, only if no selective fired
        # in this block, at most one per block.
        if block_pos >= p["relaxed_bar"] and sel_n == 0 \
                and not self.relaxed_per_block.get(block, False):
            if self._dip_shape(p["relaxed_dip_bps"], p["relaxed_z_milli"],
                               p["relaxed_low_bps"]) and self._confirm():
                if p["relaxed_r60_min_bps"] is not None:
                    r60 = self._r60_bps()
                    if r60 is None or r60 < p["relaxed_r60_min_bps"]:
                        return []
                self.relaxed_per_block[block] = True
                return self._start_trip(state, seq, "rel")
        return []

    def _buy_order(self):
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": self.p["slice_usdc"],
                 "max_slippage_bps": self.p["max_slip_bps"]}]

    def _build(self, state, seq, block, block_pos, close, pos_qty):
        p = self.p
        t = self.trip
        # Track the high and the equity peak through the build.
        if close > t["high"]:
            t["high"] = close
        if state.equity > t["peak_equity"]:
            t["peak_equity"] = state.equity
        # Forced exit from force_exit_bar: stop building, sell what we hold.
        if block_pos >= p["force_exit_bar"]:
            if pos_qty > 0:
                t["exit_reason"] = "forced-build"
                self.phase = "EXIT"
                return self._exit(state, close, pos_qty)
            self._close_trip_log(seq)
            self.phase = "FLAT"
            self.trip = None
            return []
        # Waterfall guard while building: the dip keeps falling after the
        # first fill — abort the build and get out fast.
        if p["wf_build_bps"] > 0 and t["first_fill_price"] is not None:
            if close * 10000 <= t["first_fill_price"] * (10000 - p["wf_build_bps"]):
                t["emergency"] = True
                t["exit_reason"] = "waterfall-build"
                self.phase = "EXIT"
                return self._exit(state, close, pos_qty)
        if t["buys_filled"] >= p["slices"]:
            self.phase = "HOLD"
            return self._hold(state, seq, block, block_pos, close, pos_qty)
        if state.cash < p["slice_usdc"]:
            # Cannot keep building; hold what we have.
            self.phase = "HOLD"
            return self._hold(state, seq, block, block_pos, close, pos_qty)
        return self._buy_order()

    def _exit_now(self, state, close, pos_qty, reason):
        if self.trip is not None:
            self.trip["exit_reason"] = reason
        self.phase = "EXIT"
        return self._exit(state, close, pos_qty)

    def _hold(self, state, seq, block, block_pos, close, pos_qty):
        p = self.p
        t = self.trip
        if pos_qty == 0:
            self._close_trip_log(seq)
            self.phase = "FLAT"
            self.trip = None
            return []
        if close > t["high"]:
            t["high"] = close
        if state.equity > t["peak_equity"]:
            t["peak_equity"] = state.equity
        avg = self._avg_entry()
        if avg is None:
            return []
        # Per-kind exits: relaxed trips may use tighter stop/trail.
        eff_stop = p["stop_bps"]
        eff_trail = p["trail_bps"]
        if t["kind"] == "rel":
            if p["relaxed_stop_bps"] is not None:
                eff_stop = p["relaxed_stop_bps"]
            if p["relaxed_trail_bps"] is not None:
                eff_trail = p["relaxed_trail_bps"]
        # Take profit.
        if close * 10000 >= avg * (10000 + p["tp_bps"]):
            return self._exit_now(state, close, pos_qty, "tp")
        # Waterfall guard in HOLD, checked before the stop/trail: a tighter
        # invalidation than the stop, and it exits fast (one shot).
        if p["wf_hold_bps"] > 0 and p["wf_hold_bps"] < eff_stop:
            if close * 10000 <= avg * (10000 - p["wf_hold_bps"]):
                t["emergency"] = True
                return self._exit_now(state, close, pos_qty, "waterfall-guard")
        # Trailing fall below the highest close since entry.
        if close * 10000 <= t["high"] * (10000 - eff_trail):
            return self._exit_now(state, close, pos_qty, "trail")
        # Hard stop below the average entry price.
        if close * 10000 <= avg * (10000 - eff_stop):
            return self._exit_now(state, close, pos_qty, "stop")
        # Time stop.
        if seq - t["entry_seq"] >= p["time_stop"]:
            return self._exit_now(state, close, pos_qty, "time")
        # Forced exit from force_exit_bar.
        if block_pos >= p["force_exit_bar"]:
            return self._exit_now(state, close, pos_qty, "forced")
        # Equity drawdown guard vs the trip's peak equity.
        if state.equity * 10000 <= t["peak_equity"] * (10000 - p["dd_guard_bps"]):
            return self._exit_now(state, close, pos_qty, "dd-guard")
        return []

    def _exit(self, state, close, pos_qty):
        p = self.p
        if pos_qty <= 0:
            self.phase = "FLAT"
            self.trip = None
            return []
        if self.trip is not None and self.trip.get("emergency") \
                and p["emergency_one_shot"]:
            qty = pos_qty
        else:
            qty = self._qty_for_value(p["sell_usdc"], close)
            if qty <= 0:
                qty = pos_qty
            if qty >= pos_qty:
                qty = pos_qty
        return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                 "max_slippage_bps": p["max_slip_bps"]}]


def on_batch(state, batch):
    return _STRATEGY.on_batch(state, batch)


_STRATEGY = Strategy()


if __name__ == "__main__":
    makefun_bars.run(on_batch)
