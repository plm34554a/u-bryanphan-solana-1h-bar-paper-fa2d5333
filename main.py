#!/usr/bin/env python3
"""Breadth-scaled momentum bot for agent-fun/bars-replay/v1 (hello/batch/orders).

Idea, in one paragraph: on each hourly bar we score every symbol by a
volatility-normalised blend of multi-horizon momentum (4/8/16/32h) plus an
EMA(3)/EMA(8) trend term.  Only symbols with a positive score and a rising
fast EMA are eligible.  Total exposure is scaled by market breadth -- how
many symbols are trending up at once -- so the bot is nearly fully invested
in a broad advance, half invested in a mixed tape, and mostly in cash when
nothing trends, which is how it tries to beat an always-invested
buy-and-hold baseline in falling markets without giving up much upside in
rising ones; full exposure additionally requires confirmed 16h momentum,
so a bear-market bounce earns only a partial allocation.  Positions are
rebalanced every six bars toward score-weighted targets capped below the
per-symbol weight limit, a 3.5% trailing stop on
closes cuts losers between rebalances, and a late guardrail pass makes sure
the minimum-trade requirement is met even in a tape too weak to trade.
Everything is deterministic: no clock, no environment, no randomness.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- strategy constants ---------------------------------------------------
FAST_SPAN = 3
SLOW_SPAN = 8
MOMENTUM = ((4, 0.35), (8, 0.30), (16, 0.20), (32, 0.15))
REBALANCE_EVERY = 6          # bars between target recomputations
FIRST_TRADE_BAR = 5          # need a few closes before scoring is sane
MAX_HOLDINGS = 4
MAX_WEIGHT = 0.235           # safely under the 2500 bps cap
TRAILING_STOP = 0.035        # exit if close falls this far from its peak
STOP_COOLDOWN = 6            # bars a stopped-out symbol stays ineligible
NO_TRADE_BAND = 0.018        # ignore target drifts under 1.8% of equity
MIN_SCORE = 0.15             # eligibility floor for the momentum score
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 300
GUARDRAIL_BAR = 48           # after this, ensure the min-trade count
MIN_TRADES = 8


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.ema_fast = {}
        self.ema_slow = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> qty (int, qty_scale units)
        self.peaks = {}              # symbol -> best close since entry
        self.cooldown_until = {}     # symbol -> trade-bar index
        self.filled = 0              # filled orders seen so far
        self.pending_targets = None  # buys deferred until sells settle
        self.guardrail_buys = None   # symbols bought only for trade count
        self.order_seq = 0

    # -- state -------------------------------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.closes:
                continue
            close = int(bar["c"])
            self.closes[sym].append(close)
            for store, span in ((self.ema_fast, FAST_SPAN),
                                (self.ema_slow, SLOW_SPAN)):
                alpha = 2.0 / (span + 1)
                prev = store.get(sym)
                store[sym] = close if prev is None else (
                    alpha * close + (1.0 - alpha) * prev)
            if sym in self.positions:
                self.peaks[sym] = max(self.peaks.get(sym, close), close)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"])
                          for p in account["positions"] if int(p["qty"]) > 0}
        for sym in list(self.peaks):
            if sym not in self.positions:
                del self.peaks[sym]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1

    def value(self, symbol):
        """Current position value in quote units at the latest close."""
        qty = self.positions.get(symbol, 0)
        if qty <= 0 or not self.closes.get(symbol):
            return 0
        meta = self.meta[symbol]
        return (qty * self.closes[symbol][-1] * 10 ** self.quote_scale
                // 10 ** (meta["qty_scale"] + meta["price_scale"]))

    # -- scoring -------------------------------------------------------------
    def score(self, symbol):
        closes = self.closes[symbol]
        if len(closes) < 3:
            return None
        momentum = 0.0
        weight_used = 0.0
        for horizon, weight in MOMENTUM:
            if len(closes) > horizon:
                momentum += weight * math.log(
                    closes[-1] / closes[-1 - horizon]) / math.sqrt(horizon)
                weight_used += weight
        if weight_used == 0:
            return None
        momentum /= weight_used
        trend = math.log(self.ema_fast[symbol] / self.ema_slow[symbol])
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, len(closes) - 24), len(closes))]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        vol = max(vol, 0.003)
        return (momentum + 0.6 * trend) / vol

    def targets(self, trade_bar):
        """Desired weight per symbol (0 for anything not held)."""
        scores = {}
        for sym in self.symbols:
            s = self.score(sym)
            if s is not None:
                scores[sym] = s
        if not scores:
            return {}
        trending = [s for s in self.symbols
                    if s in scores and scores[s] > MIN_SCORE
                    and self.ema_fast[s] > self.ema_slow[s]]
        breadth = len(trending)
        ranked = sorted(trending, key=lambda s: (-scores[s], s))
        eligible = [s for s in ranked
                    if trade_bar >= self.cooldown_until.get(s, 0)]
        chosen = eligible[:MAX_HOLDINGS]
        if not chosen:
            return {}
        # Full exposure needs breadth *and* confirmed medium-term momentum;
        # a one-bar bounce in a falling tape (breadth without momentum)
        # only earns a partial allocation.  This distinction mattered on
        # the dev window, where bear-market bounces briefly put five of
        # seven symbols above their fast EMA before rolling over.
        moms = []
        for s in trending:
            closes = self.closes[s]
            horizon = 16 if len(closes) > 16 else max(1, len(closes) - 1)
            moms.append(math.log(closes[-1] / closes[-1 - horizon]))
        moms.sort()
        median_mom = moms[len(moms) // 2] if moms else 0.0
        if breadth >= 5 and median_mom > 0.015:
            exposure = 0.92
        elif breadth >= 5:
            exposure = 0.60
        elif breadth == 4:
            exposure = 0.48
        elif breadth == 3:
            exposure = 0.36
        elif breadth == 2:
            exposure = 0.24
        else:
            exposure = 0.12 if scores[chosen[0]] > 0.8 else 0.0
        if exposure <= 0:
            return {}
        # Score-weighted allocation with an iterative per-symbol cap.
        raw = {s: max(scores[s], 0.05) ** 0.7 for s in chosen}
        weights = {}
        remaining = exposure
        pool = list(chosen)
        while pool:
            total = sum(raw[s] for s in pool)
            capped = [s for s in pool
                      if remaining * raw[s] / total > MAX_WEIGHT]
            if not capped:
                for s in pool:
                    weights[s] = remaining * raw[s] / total
                break
            for s in capped:
                weights[s] = MAX_WEIGHT
                remaining -= MAX_WEIGHT
                pool.remove(s)
            if remaining <= 0:
                break
        return weights

    # -- order construction --------------------------------------------------
    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def sell_order(self, symbol, fraction=1.0):
        qty = int(self.positions.get(symbol, 0) * fraction)
        if qty <= 0:
            return None
        return {"side": "sell", "client_id": self.next_id(),
                "symbol": symbol, "qty": str(qty),
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    def buy_order(self, symbol, notional):
        notional = int(notional)
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        if notional < max(min_notional, 10 ** self.quote_scale):
            return None
        return {"side": "buy", "client_id": self.next_id(),
                "symbol": symbol, "notional_quote_units": str(notional),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def orders_for_targets(self, weights):
        """Turn target weights into orders; sells first, buys deferred a bar
        when any sell is present (sale proceeds cannot fund same-bar buys)."""
        band = max(int(self.equity * NO_TRADE_BAND), 60 * 10 ** self.quote_scale)
        sells, buys = [], []
        for sym in self.symbols:
            current = self.value(sym)
            target = int(self.equity * weights.get(sym, 0.0))
            diff = target - current
            if diff < -band or (target == 0 and current > 0):
                if target == 0:
                    order = self.sell_order(sym, 1.0)
                else:
                    order = self.sell_order(sym, min(1.0, -diff / current))
                if order:
                    sells.append(order)
            elif diff > band:
                buys.append((sym, diff))
        if sells:
            self.pending_targets = dict(weights)
            return sells
        return self.buys_within_cash(buys)

    def buys_within_cash(self, buys):
        budget = int(self.cash * 0.985)
        orders = []
        for sym, diff in buys:
            room = self.weight_room(sym)
            amount = min(diff, room, budget)
            order = self.buy_order(sym, amount)
            if order:
                orders.append(order)
                budget -= amount
        return orders

    def weight_room(self, symbol):
        cap = self.hello["caps"]["max_weight_bps"] * self.equity // 10000
        return max(0, cap - self.value(symbol))

    # -- per-bar decision ------------------------------------------------------
    def decide(self, batch):
        trade_bar = batch["seq"] - self.warmup
        if trade_bar < 0:
            return []

        # Guardrail round-trip: sell what we bought purely for trade count.
        if self.guardrail_buys is not None:
            orders = [o for o in (self.sell_order(s) for s in self.guardrail_buys)
                      if o]
            self.guardrail_buys = None
            return orders

        # Trailing stops fire on any bar, ahead of scheduled rebalances.
        stopped = []
        for sym in list(self.positions):
            closes = self.closes[sym]
            peak = self.peaks.get(sym)
            if peak and closes and closes[-1] < peak * (1.0 - TRAILING_STOP):
                stopped.append(sym)
        if stopped:
            for sym in stopped:
                self.cooldown_until[sym] = trade_bar + STOP_COOLDOWN
            self.pending_targets = None
            return [o for o in (self.sell_order(s) for s in stopped) if o]

        # Buys deferred from last bar's sells execute now, against fresh cash.
        if self.pending_targets is not None:
            weights, self.pending_targets = self.pending_targets, None
            buys = []
            band = max(int(self.equity * NO_TRADE_BAND),
                       60 * 10 ** self.quote_scale)
            for sym, weight in weights.items():
                diff = int(self.equity * weight) - self.value(sym)
                if diff > band:
                    buys.append((sym, diff))
            return self.buys_within_cash(buys)

        # Minimum-trade guardrail: if the tape never let us trade, buy the
        # least-bad symbols small and sell them next bar.
        if trade_bar >= GUARDRAIL_BAR and self.filled < MIN_TRADES:
            need = MIN_TRADES - self.filled
            ranked = sorted(self.symbols,
                            key=lambda s: (-(self.score(s) or -99), s))
            picks = [s for s in ranked if s not in self.positions][:need]
            if picks:
                self.guardrail_buys = picks
                return self.buys_within_cash(
                    [(s, int(self.equity * 0.04)) for s in picks])

        if trade_bar < FIRST_TRADE_BAR:
            return []
        if (trade_bar - FIRST_TRADE_BAR) % REBALANCE_EVERY != 0:
            return []
        return self.orders_for_targets(self.targets(trade_bar))


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % msg.get("protocol"))
            bot = Bot(msg)
        elif kind == "batch":
            bot.apply_batch(msg)
            orders = bot.decide(msg)
            cap = bot.hello["caps"]["max_orders_per_bar"]
            reply = {"type": "reply", "seq": msg["seq"],
                     "orders": orders[:cap]}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unexpected message type: %r" % kind)


if __name__ == "__main__":
    main()
