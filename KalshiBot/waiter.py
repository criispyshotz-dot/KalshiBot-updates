"""Waiting offers: put in a bid at the best price and let someone sell to us, instead of paying the
listed price. No fee and no price gap, but the offers that fill are the ones others wanted to get rid of.

Practice: an offer only counts as taken when a real trade on Kalshi goes THROUGH its price.
Real money: every offer is post-only (never pays the listed price) and expires by itself after
EXPIRES seconds, so nothing is left behind if this computer dies.
"""
import logging
import uuid

import model
from exchange import OrderRejected, OrderUnknown

log = logging.getLogger("bot")
MIN_VALUE = 0.06          # place an offer at this much expected profit per contract
KEEP_VALUE = 0.03         # pull it once the value drops below this
LOW, HIGH = 0.10, 0.90
FIRST, LAST = 840, 60     # seconds left in the window: from, until
EXPIRES = 45
UNSEEN = 3                # pull an offer nobody has re-checked for this many seconds


def value(p, book, cfg):
    """The offer worth making on the likelier side, whatever its value: a Signal at our own bid."""
    side = "yes" if p > 0.5 else "no"
    price = book.yes_bid if side == "yes" else round(1 - book.yes_ask, 4)
    own = max(p, 1 - p)
    mid = book.mid if side == "yes" else 1 - book.mid
    fair = cfg["model_weight"] * own + (1 - cfg["model_weight"]) * mid
    good = (LOW <= price <= HIGH and book.spread <= cfg["max_spread"] + 1e-9
            and abs(own - mid) <= cfg["max_disagreement"])
    return model.Signal(side, price, fair, fair - price if good else -1.0, own)


class Waiter:
    def __init__(self, bot, trades=None):
        self.bot, self.trades = bot, trades
        self.live = bot.mode == "live"
        self.offers, self.streak, self.rest, self.fails = {}, {}, {}, {}

    @property
    def on(self):
        return bool(self.bot.cfg.get("wait_real")) if self.live else self.trades is not None

    # ----- deciding -----
    def look(self, series, t, book, p, left):
        """Called on every look at a market. p is None when the bot has no odds right now."""
        if not self.on:
            return
        now, o = self.bot.clock(), self.offers.get(t)
        if self.trades:
            self.trades.watch(t)
        sig = value(p, book, self.bot.cfg) if p is not None and LAST <= left <= FIRST else None
        if o:
            o["seen"] = now
            if not (sig and sig.side == o["side"] and abs(sig.price - o["price"]) < 1e-9 and sig.edge >= KEEP_VALUE):
                self.pull(o)
            return
        if not sig or sig.edge < MIN_VALUE:
            self.streak.pop(t, None)
            return
        if self.live and t in self.bot.done:
            return
        if now < self.rest.get(t, 0) or self.bot.store.traded(self.bot.mode, t, None if self.live else "wait"):
            return
        if model.confirmed(self.streak, t, sig.side, now, self.bot.cfg["confirmations"]):
            self.streak.pop(t, None)
            self.place(series, t, sig, now)

    def place(self, series, t, sig, now):
        self.rest[t] = now + 2
        size = self.bot.allowance(series, t, sig, 0.0) if self.live else (self.bot.cfg["bankroll"], float("inf"))
        if size is None:
            return
        n = model.size_order(sig, *size, 1000, self.bot.cfg, 0.0)
        if n < 1:
            return
        o = {"t": t, "side": sig.side, "price": sig.price, "n": n, "sig": sig, "placed": now, "seen": now,
             "pulled": None, "order_id": None, "cid": str(uuid.uuid4()), "poll": now + 1, "ends": now + EXPIRES}
        if not self.live:
            if not self.trades.ready(t):
                return
            o["epoch"] = self.trades.epoch
        o["id"] = self.bot.store.begin(self.bot.mode, t, sig.side, n, sig.price, 0.0, sig.p_win, sig.edge, sig.odds,
                                       kind="wait", cid=o["cid"])
        if self.live:
            try:
                o["order_id"] = self.bot.api.offer(t, sig.side, n, sig.price, o["cid"], int(o["ends"]))
            except OrderRejected as e:
                self.bot.store.drop(o["id"])
                self.fails[t] = self.fails.get(t, 0) + 1
                if "insufficient" in str(e) or self.fails[t] >= 5:
                    self.bot.done.add(t)
                    self.rest[t] = float("inf")
                    log.error("%s  Kalshi turned down the offer, skipping this window: %s", t, e)
                return
            except OrderUnknown as e:
                log.warning("%s  offer not confirmed yet, checking: %s", t, e)
        self.offers[t] = o
        self.bot.show(msg=f"offer waiting: {'Up' if sig.side == 'yes' else 'Down'} x{n} at {sig.price * 100:.3g}¢")

    def pull(self, o):
        if o["pulled"] is None:
            o["pulled"] = self.bot.clock()
            o["poll"] = 0

    # ----- following up -----
    def tend(self):
        """Moves every offer along. Runs once per loop, also for windows that have ended."""
        now = self.bot.clock()
        for o in list(self.offers.values()):
            if now - o["seen"] > UNSEEN:
                self.pull(o)
            try:
                (self.tend_live if self.live else self.tend_paper)(o, now)
            except Exception as e:
                log.warning("%s  checking an offer: %s: %s (will retry)", o["t"], type(e).__name__, e)

    def tend_paper(self, o, now):
        delay = self.bot.cfg["paper_latency_seconds"]
        if not self.trades.ready(o["t"]) or self.trades.epoch != o["epoch"]:
            return self.finish(o, 0)   # we can't see the trades, so this one can't be judged
        until = (o["pulled"] if o["pulled"] is not None else now) + delay
        for at, yes_price in self.trades.since(o["t"], o["placed"] + delay):
            through = yes_price < o["price"] - 1e-9 if o["side"] == "yes" else yes_price > 1 - o["price"] + 1e-9
            if through and at <= until:
                return self.finish(o, o["n"])
        if now >= o["ends"]:
            self.pull(o)
        if o["pulled"] is not None and now >= o["pulled"] + delay:
            self.finish(o, 0)

    def tend_live(self, o, now):
        if now < o["poll"]:
            return
        o["poll"] = now + 1
        if o["pulled"] is not None and o["order_id"]:
            self.bot.api.cancel(o["order_id"], o["t"])   # harmless if it's already gone
        got = self.bot.api.find_order(o["t"], o["cid"])
        if got is None:
            # Never reached Kalshi, or not listed yet. It can't fill once it has expired.
            if now > o["ends"] + 15:
                if self.bot.api.position(o["t"]):
                    del self.offers[o["t"]]
                    self.bot.store.unknown(o["id"])
                    self.bot.done.add(o["t"])
                    return log.error("%s  can't match an offer to your position. Counted as a loss; check Kalshi.", o["t"])
                self.finish(o, 0)
            return
        o["order_id"] = got["id"]
        if got["status"] != "resting":
            self.finish(o, got["filled"], got["fee"])

    def finish(self, o, filled, fee=0.0):
        self.offers.pop(o["t"], None)
        self.rest[o["t"]] = self.bot.clock() + 1
        if not filled:
            return self.bot.store.drop(o["id"])
        self.bot.store.filled(o["id"], filled, o["price"], fee)
        log.info("%s  %s BUY %s x%g at $%.3f, fee $%.2f, waiting offer. Bot's odds of winning: %.0f%%", o["t"],
                 self.bot.mode.upper(), o["side"].upper(), filled, o["price"], fee, o["sig"].odds * 100)

    # ----- starting and stopping -----
    def recover(self):
        """Offers cut off by a crash. They have expired or soon will; find out what became of them."""
        for r in self.bot.store.waiting(self.bot.mode):
            if not self.live:
                self.bot.store.drop(r["id"])
                continue
            sig = model.Signal(r["side"], r["price"], r["p_win"], r["edge"], r["odds"] or r["p_win"])
            now = self.bot.clock()
            self.offers[r["ticker"]] = {"t": r["ticker"], "side": r["side"], "price": r["price"], "n": r["count"],
                                        "sig": sig, "placed": now, "seen": now, "pulled": now, "order_id": None,
                                        "cid": r["cid"], "poll": 0, "ends": r["ts"] + EXPIRES, "id": r["id"]}
            log.info("%s  checking an offer from before the restart", r["ticker"])

    def close(self):
        """Pull everything before the bot stops. Whatever is left expires on Kalshi by itself."""
        for o in self.offers.values():
            self.pull(o)
        for _ in range(12):
            if not self.offers:
                return
            self.tend()
            if self.offers:
                self.bot.sleep(1)
        log.warning("Some offers couldn't be confirmed as pulled. They expire within a minute; "
                    "the bot checks them at the next start.")
