"""Pretend-money test: would selling early beat holding to the end?

Runs beside the bot in Practice and Real money mode. It never talks to the exchange and
can't place an order. It only looks at prices the bot has already fetched.
"""
import time

import model

WIN, CUT = 0.05, 0.20   # per contract: take a gain of 5c after both fees; cut a 20c loss
NEEDED = 200


def bid(book, side):
    """What that side can be sold for right now, and how many."""
    return ((book.yes_bid, book.yes_bid_size) if side == "yes"
            else (round(1 - book.yes_ask, 4), book.yes_ask_size))


class EarlyTest:
    def __init__(self, store, cfg, clock=time.time):
        self.store, self.cfg, self.clock = store, cfg, clock
        self.streak, self.waiting, self.open = {}, {}, {}
        store.tests_resume()

    def prices(self, t, book, rate):
        """Called on every look at the order book. Orders act about a second later, like real ones."""
        share = self.cfg["paper_depth_share"]
        now, delay = self.clock(), 0.9 * self.cfg["paper_latency_seconds"]
        want = self.waiting.get(t)
        if want:
            sig, n, asked = want
            if now - asked < delay:
                return
            del self.waiting[t]
            n = min(n, int(book.size(sig.side) * share))
            if book.cost(sig.side) <= sig.price + 1e-9 and n > 0:
                price = book.cost(sig.side)
                fee = model.taker_fee(n, price, rate)
                tid = self.store.test_open(self.clock(), t, sig.side, n, price, fee)
                self.open[t] = {"id": tid, "side": sig.side, "n": n, "price": price, "fee": fee, "orders": {}}
            return
        o = self.open.get(t)
        if not o:
            return
        sell, size = bid(book, o["side"])
        if size * share < o["n"] or sell <= 0:
            return
        gain = o["n"] * (sell - o["price"]) - o["fee"] - model.taker_fee(o["n"], sell, rate)
        for plan in ("quick", "cut"):
            if plan in o["orders"].get("done", ()):
                continue
            limit, asked = o["orders"].get(plan, (None, 0))
            if limit is not None and now - asked < delay:
                continue
            o["orders"].pop(plan, None)
            if limit is not None and sell >= limit - 1e-9:
                self.store.test_sold(o["id"], plan, gain)
                o["orders"].setdefault("done", set()).add(plan)
            elif gain >= WIN * o["n"] - 1e-9:
                o["orders"][plan] = (sell, now)
            elif plan == "cut" and gain <= -CUT * o["n"]:
                o["orders"][plan] = (0.0, now)   # get out at whatever the next price is

    def signal(self, t, sig, rate, size):
        """Same entry rule as the bot: the signal has to hold for a few looks in a row."""
        if t in self.open or t in self.waiting or self.store.test_exists(t):
            return
        if not sig:
            self.streak.pop(t, None)
            return
        if model.confirmed(self.streak, t, sig.side, self.clock(), self.cfg["confirmations"]):
            self.streak.pop(t)
            count = model.size_order(sig, self.cfg["bankroll"], float("inf"),
                                     size * self.cfg["paper_depth_share"], self.cfg, rate)
            if count:
                self.waiting[t] = (sig, count, self.clock())
