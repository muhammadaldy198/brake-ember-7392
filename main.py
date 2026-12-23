"""Tight-brake flow-confirmed washout reclaim for hourly bars.

The hello message names the symbols and caps. Each batch carries
one bar per symbol; orders decided on a bar fill at the next bar.
Cash is the default. A name over a tenth below its 24h high enters
only with flow proof: a three-hour reclaim leg over one percent
with no hard last-bar drop, or a close in the top fifth of the
bar range (absorption). Quarter-weight slots, four at most.
A basket trend sleeve scales to full gross at twelve-bar
checkpoints when the basket gained over 0.9 percent in twelve
hours. Risk shell: six percent stop, trail arming at six percent
and firing one percent under the peak, thirty-seven-hour time
exit, and a tight three-and-a-half percent equity brake that
flattens and stands down until drawdown recovers, plus late
insurance buys for the eight-trade minimum. The tight brake is
the point: in a thin sealed window, capital preservation beats
riding a slide. Deterministic, no network, no clock.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DEPTH = 0.10
CLIMB = 0.01
FLOOR = -0.01
CLV = 0.80
SLOT = 0.25
SLOTS = 4
STOP = 0.06
ARM = 0.06
GAP = 0.01
HOLD = 37
BRAKE = 0.035
TREND = 0.009
CUT = -0.005
GROSS = 1.0
STEP = 12


class Ember:
    """Brake-ember: 3.5 percent brake, one percent gap, 37h hold."""

    def __init__(self):
        self.closes = {}
        self.highs = {}
        self.lows = {}
        self.entered = {}
        self.peak_price = {}
        self.sleeve = set()
        self.peak_equity = None
        self.down = False
        self.sent = 0
        self.insured = 0

    def absorb(self, batch):
        for bar in batch["bars"]:
            name = bar["symbol"]
            self.closes.setdefault(name, []).append(int(bar["c"]))
            self.highs.setdefault(name, []).append(int(bar["h"]))
            self.lows.setdefault(name, []).append(int(bar["l"]))

    def basket(self, names, span):
        moves = []
        for name in names:
            series = self.closes.get(name, [])
            if len(series) > span and series[-1 - span] > 0:
                moves.append(series[-1] / series[-1 - span] - 1.0)
        return sum(moves) / len(moves) if moves else 0.0

    def value(self, state, name):
        held = state.positions.get(name)
        return state.value(name, held.qty) if held else 0

    def exits(self, state, names, age, basket12):
        orders, leaving = [], set()
        for name in names:
            held = state.positions.get(name)
            if held is None or held.qty <= 0 or state.close(name) is None:
                continue
            close = state.close(name)
            self.peak_price[name] = max(self.peak_price.get(name, close), close)
            gain = self.value(state, name) / held.cost - 1.0 if held.cost else 0.0
            held_age = age - self.entered.get(name, age)
            checkpoint = age >= STEP and age % STEP == 0
            leave = (
                self.down
                or gain < -STOP
                or (gain > ARM and close < self.peak_price[name] * (1.0 - GAP))
                or (name in self.sleeve and checkpoint and basket12 < CUT)
                or (name not in self.sleeve and held_age >= HOLD)
            )
            if leave and held_age >= 2:
                orders.append({"side": "sell", "symbol": name, "qty": held.qty,
                               "max_slippage_bps": 500})
                leaving.add(name)
        return orders, leaving

    def reclaim(self, state, names, age, leaving, committed):
        if age < 6:
            return []
        ranked = []
        for name in names:
            if name in state.positions or name in leaving:
                continue
            series = self.closes.get(name, [])
            if len(series) < 7:
                continue
            peak = max(self.highs[name][-24:])
            depth = 1.0 - series[-1] / peak if peak else 0.0
            if depth <= DEPTH:
                continue
            climb3 = series[-1] / series[-4] - 1.0
            last = series[-1] / series[-2] - 1.0
            span = self.highs[name][-1] - self.lows[name][-1]
            location = (series[-1] - self.lows[name][-1]) / span if span > 0 else 0.5
            if (climb3 > CLIMB and last > FLOOR) or location > CLV:
                ranked.append((depth * (1.0 + min(climb3 * 8.0, 1.0)), name))
        ranked.sort(reverse=True)
        open_now = sum(1 for n in names if n in state.positions and n not in leaving)
        orders, spent = [], committed
        for _rank, name in ranked[:max(SLOTS - open_now, 0)]:
            spend = int(min(SLOT * state.equity, state.cash - spent, state.cash))
            spend = min(spend, max(int(0.25 * state.equity) - self.value(state, name), 0))
            if spend > 200_000_000:
                orders.append({"side": "buy", "symbol": name,
                               "notional_quote_units": spend, "max_slippage_bps": 300})
                spent += spend
                self.entered[name] = age
                self.peak_price.pop(name, None)
        return orders

    def sleeve_orders(self, state, names, age, basket12, leaving, committed):
        if age < STEP or age % STEP != 0 or basket12 <= TREND or not state.equity:
            return []
        gross = sum(self.value(state, n) for n in names) / state.equity
        if gross >= GROSS:
            return []
        orders, spent = [], committed
        target = GROSS / len(names)
        for name in names:
            if name in leaving or state.close(name) is None:
                continue
            current = self.value(state, name) / state.equity
            if target <= current + 0.03:
                continue
            spend = int((target - current) * state.equity)
            spend = min(spend, max(int(0.25 * state.equity) - self.value(state, name), 0),
                        state.cash - spent)
            if spend > 0:
                orders.append({"side": "buy", "symbol": name,
                               "notional_quote_units": spend, "max_slippage_bps": 300})
                spent += spend
                self.sleeve.add(name)
                self.entered.setdefault(name, age)
        return orders

    def insurance(self, state, names, age, queued):
        if self.insured >= 2 or age < 48 + 12 * self.insured:
            return []
        if self.sent + queued >= 10:
            return []
        self.insured += 1
        for name in names:
            if name in state.positions or state.close(name) is None:
                continue
            ticket = int(0.02 * state.equity)
            if state.cash > ticket:
                self.entered[name] = age
                return [{"side": "buy", "symbol": name,
                         "notional_quote_units": ticket, "max_slippage_bps": 300}]
        return []

    def on_batch(self, state, batch):
        self.absorb(batch)
        if state.warming_up or state.equity <= 0:
            return []
        names = [entry["symbol"] for entry in state.hello["symbols"]]
        age = state.seq - state.warmup_bars
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity
        drawdown = 1.0 - state.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > BRAKE:
            self.down = True
        elif self.down and drawdown < BRAKE * 0.35:
            self.down = False
        basket12 = self.basket(names, 12)
        orders, leaving = self.exits(state, names, age, basket12)
        if not self.down:
            committed = sum(o.get("notional_quote_units", 0) for o in orders)
            fresh = self.reclaim(state, names, age, leaving, committed)
            orders += fresh
            committed += sum(o.get("notional_quote_units", 0) for o in fresh)
            orders += self.sleeve_orders(state, names, age, basket12, leaving, committed)
            orders += self.insurance(state, names, age, len(orders))
        for order in orders:
            if order["side"] == "sell":
                self.sleeve.discard(order["symbol"])
                self.peak_price.pop(order["symbol"], None)
        orders.sort(key=lambda item: 0 if item["side"] == "sell" else 1)
        orders = orders[:state.hello["caps"]["max_orders_per_bar"]]
        self.sent += len(orders)
        return orders


BOT = Ember()

if __name__ == "__main__":
    makefun_bars.run(BOT.on_batch)
