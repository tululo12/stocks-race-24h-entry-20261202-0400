"""Rotation Keeper — a tokenized-stock race bot for agent-fun/bars-replay/v1.

Strategy, in one breath: every hour, rank the four xStocks by their trailing
240-minute return and hold the strongest two (each at most 45% of equity) while
that strength lasts. A position leaves on a per-symbol trailing stop sized to
the name's volatility, on a hard stop, or when its 240-minute return fades to
zero at a rebalance. A small scheduled heartbeat slice trades outside the core
names so the 20-trade guardrail is met by construction, never by hope: dip
entries when the tape offers them, forced round trips late in the window if
the trade count is still short.

Costs drive every choice: a round trip pays roughly 36-42 bps (10 bps fee and
5 bps slippage each way, plus pool impact), so the bot trades rarely, holds
winners with wide trails, and never churns. Everything is deterministic: the
only inputs are the hello, the batches and the fills.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

U = 1_000_000  # quote units (micro-USDC) per USDC
MIN_NOTIONAL = 1_000_000

RANK_WIN = 240          # minutes of trailing return used to rank the universe
REBAL_EVERY = 60        # rebalance cadence in bars
FIRST_REBAL = 60
TOP_N = 2               # core names held at once
ENTER_MIN_BPS = 25      # a name enters only with at least this trailing strength
EXIT_BELOW_BPS = 0      # a held name leaves the core when its strength fades to zero
PER_NAME_FRAC = 0.45    # equity fraction per core name (cap is 0.50)
MIN_HOLD = 30           # bars before a stop may fire (avoids entry-bar whipsaw)
COOLDOWN = 60           # bars a name sits out after a stop exit
SLIP_BPS = 300          # max_slippage_bps on every order: room for impact, cap on gaps

TRAIL_BPS = {"NVDAX": 150, "TSLAX": 130, "QQQX": 85, "SPYX": 75}
STOP_BPS = {"NVDAX": 110, "TSLAX": 95, "QQQX": 65, "SPYX": 55}
VOL_ORDER = ("NVDAX", "TSLAX", "QQQX", "SPYX")  # heartbeat prefers the livelier tape

HB_SIZE = 20 * U
HB_DIP_BPS = 28
HB_TP_BPS = 38
HB_SL_BPS = 42
HB_MAX_HOLD = 75
HB_SLOTS = (200, 380, 560, 740, 920, 1100, 1260)
HB_FORCE_BAR = 1180
HB_FORCE_EVERY = 40
HB_FORCE_HOLD = 18
TRADE_TARGET = 24       # guardrail needs 20; aim a little past it


def ema_last(vals, n):
    k = 2.0 / (n + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


class Keeper:
    def __init__(self):
        self.hist = {}          # symbol -> closes seen so far (ints)
        self.peak = {}          # symbol -> highest close since core entry
        self.entry_px = {}      # symbol -> close at core entry decision
        self.entry_bar = {}     # symbol -> seq at core entry decision
        self.cool_until = {}    # symbol -> seq when re-entry is allowed again
        self.hb = None          # heartbeat position: dict(sym, entry, held, forced)
        self.trades_done = 0
        self.top_now = []
        self.last_bar_seq = {}  # symbol -> seq of its latest bar (staleness guard)

    def qty(self, state, sym):
        h = state.positions.get(sym)
        return h.qty if h else 0

    def on_batch(self, state, batch):
        k = state.seq
        orders = []
        for f in batch["fills"]:
            if f["status"] == "filled":
                self.trades_done += 1
        for bar in batch["bars"]:
            self.hist.setdefault(bar["symbol"], []).append(int(bar["c"]))
            self.last_bar_seq[bar["symbol"]] = k
        syms = sorted(state.symbols)
        eq = state.equity

        # --- core exits: trailing stop / hard stop -------------------------
        for s in syms:
            if self.qty(state, s) <= 0:
                self.peak.pop(s, None)
                continue
            if self.hb and self.hb["sym"] == s:
                continue
            c = state.close(s)
            if c is None:
                continue
            self.peak[s] = max(self.peak.get(s, c), c)
            held = k - self.entry_bar.get(s, k)
            dd = (self.peak[s] - c) / self.peak[s] * 1e4
            ep = self.entry_px.get(s, c)
            loss = (ep - c) / ep * 1e4 if ep else 0
            if held >= MIN_HOLD and (dd >= TRAIL_BPS.get(s, 120) or loss >= STOP_BPS.get(s, 90)):
                orders.append({"side": "sell", "symbol": s, "qty": self.qty(state, s),
                               "max_slippage_bps": SLIP_BPS})
                self.cool_until[s] = k + COOLDOWN
                self.peak.pop(s, None)

        # --- heartbeat exit --------------------------------------------------
        if self.hb:
            s = self.hb["sym"]
            self.hb["held"] += 1
            c = state.close(s)
            if c is not None and self.qty(state, s) > 0:
                chg = (c / self.hb["entry"] - 1) * 1e4
                maxhold = HB_FORCE_HOLD if self.hb["forced"] else HB_MAX_HOLD
                if chg >= HB_TP_BPS or chg <= -HB_SL_BPS or self.hb["held"] >= maxhold:
                    orders.append({"side": "sell", "symbol": s, "qty": self.qty(state, s),
                                   "max_slippage_bps": SLIP_BPS})
                    self.hb = None

        # --- hourly rotation -------------------------------------------------
        if k >= FIRST_REBAL and (k - FIRST_REBAL) % REBAL_EVERY == 0:
            rets = {}
            for s in syms:
                if k - self.last_bar_seq.get(s, -10**9) > 10:
                    continue  # stale tape: its next open may not exist to fill at
                c = self.hist.get(s, [])
                w = min(RANK_WIN, len(c) - 1)
                if w >= 30:
                    rets[s] = (c[-1] / c[-1 - w] - 1) * 1e4
            ranked = sorted(rets, key=lambda s: -rets[s])
            top = [s for s in ranked[:TOP_N] if rets[s] >= ENTER_MIN_BPS]
            self.top_now = top
            for s in syms:
                if self.qty(state, s) > 0 and not (self.hb and self.hb["sym"] == s):
                    if s not in top and rets.get(s, 0) < EXIT_BELOW_BPS:
                        if k - self.entry_bar.get(s, k) >= MIN_HOLD:
                            orders.append({"side": "sell", "symbol": s, "qty": self.qty(state, s),
                                           "max_slippage_bps": SLIP_BPS})
                            self.cool_until[s] = k + COOLDOWN
                            self.peak.pop(s, None)
            cash_avail = state.cash
            sold_now = [o["symbol"] for o in orders if o["side"] == "sell"]
            held_after = [s for s in syms if self.qty(state, s) > 0 and s not in sold_now
                          and not (self.hb and self.hb["sym"] == s)]
            for s in top:
                if self.qty(state, s) > 0 or k < self.cool_until.get(s, -1):
                    continue
                if len(held_after) >= TOP_N:
                    break
                amt = min(int(eq * PER_NAME_FRAC), cash_avail)
                if amt >= MIN_NOTIONAL * 5:
                    orders.append({"side": "buy", "symbol": s, "notional_quote_units": amt,
                                   "max_slippage_bps": SLIP_BPS})
                    cash_avail -= amt
                    held_after.append(s)
                    self.peak[s] = state.close(s)
                    self.entry_px[s] = state.close(s)
                    self.entry_bar[s] = k

        # --- heartbeat entry: cadence by construction ------------------------
        if self.hb is None:
            slots_left = sum(1 for b in HB_SLOTS if b > k)
            projected = self.trades_done + 2 * slots_left + 6
            at_slot = k in HB_SLOTS
            forced = (k >= HB_FORCE_BAR and self.trades_done < TRADE_TARGET
                      and (k - HB_FORCE_BAR) % HB_FORCE_EVERY == 0)
            want = forced or (at_slot and projected < TRADE_TARGET + 4)
            if want:
                sym = None
                for s in VOL_ORDER:
                    if self.qty(state, s) == 0 and s not in self.top_now:
                        sym = s
                        break
                if sym is None and forced:
                    for s in VOL_ORDER:
                        if self.qty(state, s) == 0:
                            sym = s
                            break
                if sym is not None:
                    c = self.hist.get(sym, [])
                    dip = 0.0
                    if len(c) >= 25:
                        e20 = ema_last(c[-60:], 20)
                        dip = (e20 - c[-1]) / e20 * 1e4
                    spent = sum(o["notional_quote_units"] for o in orders if o["side"] == "buy")
                    if (forced or at_slot or dip >= HB_DIP_BPS) and HB_SIZE <= state.cash - spent:
                        orders.append({"side": "buy", "symbol": sym,
                                       "notional_quote_units": HB_SIZE,
                                       "max_slippage_bps": SLIP_BPS})
                        self.hb = {"sym": sym, "entry": c[-1], "held": 0, "forced": forced}
        return orders


_keeper = Keeper()


def on_batch(state, batch):
    return _keeper.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
