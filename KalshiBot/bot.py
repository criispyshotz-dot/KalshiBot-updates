"""Kalshi 15-minute market bot.

  python bot.py check     test the connection, place nothing
  python bot.py paper     trade with pretend money on live prices
  python bot.py report    show results
  python bot.py live      trade with real money
"""
import argparse
import logging
import os
import socket
import sys
import threading
import time
import tomllib
from datetime import datetime
from pathlib import Path

import requests

import model
from exchange import Kalshi, OrderRejected, OrderUnknown, Signer
from feed import IndexFeed, ProxyFeed
from store import CHECKPOINTS, LOOKS, Store
from waiter import Waiter, value

HERE = Path(__file__).resolve().parent
log = logging.getLogger("bot")


def ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def money(x):
    return f"${x:,.2f}" if x >= 100 else f"${x:,.4f}" if x >= 1 else f"${x:,.6f}"


CRYPTO_SHARD = 2
MOVE_MONEY = "kalshi.com/account/exchange-indexes"


def spendable(total, shards, shard):
    """Cash an order on this shard can use."""
    return total if shards is None else shards.get(shard, 0.0)


def load_config():
    cfg = tomllib.loads((HERE / "config.toml").read_text())
    if not 0 <= cfg["model_weight"] <= 1 or not 0 < cfg["kelly_fraction"] <= 1:
        sys.exit("config.toml: model_weight and kelly_fraction must be between 0 and 1.")
    if min(cfg[k] for k in ("bankroll", "max_risk_per_trade", "max_daily_loss", "max_total_loss")) <= 0:
        sys.exit("config.toml: money limits must be above 0.")
    return cfg


def claim_live():
    """Only one live copy may run on this PC. Hold on to the returned lock."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 47815))
        s.listen(1)
        return s
    except OSError:
        s.close()
        sys.exit("Another copy of the bot is already trading real money on this PC.")


def load_signer():
    env = dict(os.environ)
    if (HERE / ".env").exists():
        for line in (HERE / ".env").read_text().splitlines():
            k, eq, v = line.partition("=")
            if eq and not k.strip().startswith("#"):
                env.setdefault(k.strip(), v.strip().strip("\"'"))
    if not env.get("KALSHI_KEY_ID"):
        return None
    path = Path(env.get("KALSHI_KEY_FILE", "kalshi_private_key.pem")).expanduser()
    path = path if path.is_absolute() else HERE / path
    if not path.exists():
        sys.exit(f"Private key file not found: {path}")
    return Signer(env["KALSHI_KEY_ID"], path.read_bytes())


class LiveBooks:
    """Uses the streamed order book only while it keeps agreeing with Kalshi's normal price check."""
    CHECK_EVERY, TOLERANCE = 10, 0.02

    def __init__(self, api, stream, clock):
        self.api, self.stream, self.clock = api, stream, clock
        self.checked, self.misses, self.live, self.last = {}, {}, None, clock()

    def get(self, ticker):
        if not self.stream:
            return self.api.book(ticker)
        self.stream.watch(ticker)
        fast = self.stream.book(ticker)
        if fast and self.clock() - self.checked.get(ticker, -1e9) < self.CHECK_EVERY:
            return self.note(fast, True)
        slow = self.api.book(ticker)
        if fast and slow:
            fast = self.stream.book(ticker) or fast   # as close in time to the check as possible
            if max(abs(fast.yes_bid - slow.yes_bid), abs(fast.yes_ask - slow.yes_ask)) <= self.TOLERANCE + 1e-9:
                self.checked[ticker], self.misses[ticker] = self.clock(), 0
            else:
                self.checked.pop(ticker, None)
                self.misses[ticker] = self.misses.get(ticker, 0) + 1
                if self.misses[ticker] == 5:
                    self.stream.restart()
        return self.note(slow, bool(fast) and ticker in self.checked)

    def note(self, book, live):
        now = self.clock()
        if live:
            self.last = now
        if live and not self.live:
            self.live = True
            log.info("Live price stream is on")
        elif not live and self.live is not False and now - self.last > 30:
            self.live = False
            log.info("Live price stream is off, checking prices once a second instead")
        return book


class Bot:
    def __init__(self, mode, cfg, api, feed, store, clock=time.time, sleep=time.sleep, stream=None, trades=None):
        self.mode, self.cfg, self.api, self.feed, self.store = mode, cfg, api, feed, store
        self.clock, self.sleep = clock, sleep
        self.markets, self.rates, self.streak = {}, {}, {}
        self.done, self.said, self.settle_at = set(), {}, 0
        self.books = LiveBooks(api, stream, clock)
        self.stop = threading.Event()
        self.waiter = Waiter(self, trades)
        self.state, self.now_on = {}, None   # what the desktop app shows, per series

    def setup(self):
        for t in self.store.recover(self.mode):
            log.warning("order on %s was cut off by a restart; counted as a loss, check Kalshi", t)
        self.waiter.recover()
        for s in self.cfg["series"]:
            info = self.api.series(s)
            kind = info.get("fee_type", "quadratic")
            if not kind.startswith("quadratic"):
                sys.exit(f"{s} uses fee type '{kind}', which this bot can't price.")
            self.rates[s] = self.cfg["fee_rate"] * float(info.get("fee_multiplier") or 1)

    def say(self, key, msg):
        """Logs a status line only when it changes or every 30 seconds."""
        self.show(msg=msg)
        last = self.said.get(key, ("", 0))
        if msg.split("|")[0] != last[0].split("|")[0] or self.clock() - last[1] >= 30:
            self.said[key] = (msg, self.clock())
            log.info("%s  %s", key, msg)

    def show(self, **info):
        self.state[self.now_on] = {**self.state.get(self.now_on, {}), **info}

    def current(self, series):
        now, m = self.clock(), self.markets.get(series)
        if not m or now >= m["close"]:
            self.markets.pop(series, None)
            live = [x for x in self.api.open_markets(series)
                    if ts(x["open_time"]) <= now < ts(x["close_time"]) and x.get("floor_strike")
                    and str(x.get("strike_type", "greater")).startswith("greater")]
            if not live:
                return None
            x = min(live, key=lambda x: ts(x["close_time"]))
            m = self.markets[series] = {"ticker": x["ticker"], "strike": float(x["floor_strike"]),
                                        "shard": x.get("exchange_index", CRYPTO_SHARD),
                                        "open": ts(x["open_time"]), "close": ts(x["close_time"])}
            log.info("%s  new window, target %s", x["ticker"], money(m["strike"]))
        return m

    def fair(self, series, m):
        """Returns (probability of YES or None, reason)."""
        now, ticks = self.clock(), self.feed.ticks(series)
        if not ticks:
            return None, "waiting for prices"
        age = now - ticks[-1][0]
        if not -1.5 <= age <= 3:
            return None, "price feed stale, or this computer's clock is wrong"
        if now - ticks[0][0] < self.cfg["min_history_seconds"]:
            return None, "building price history"
        sigma = model.volatility(ticks, now, self.cfg["vol_window_seconds"], self.cfg.get("vol_half_life", 120))
        if not sigma:
            return None, "building price history"
        # The target is the index average for the minute before the open, so our own average
        # of that minute shows whether we are looking at the same number Kalshi is.
        ours = model.window_avg(ticks, m["open"] - 60, m["open"])
        shift = extra = 0.0
        if self.feed.official:
            if ours and abs(ours / m["strike"] - 1) > 2e-4:
                return None, "index does not match the target, skipping window"
        else:
            if ours is None:
                return None, "waiting for the next full window"
            shift, extra = m["strike"] - ours, 1e-4 * m["strike"]
        p = model.prob_yes(ticks, m["strike"], now, m["close"],
                           sigma * self.cfg.get("vol_adjust", 1.0), shift, extra)
        return (p, "ok") if p is not None else (None, "gaps in the final minute")

    def step(self, series):
        self.now_on = series
        m = self.current(series)
        self.show(window=m, model=None, **({} if m else dict.fromkeys(("up", "down", "up_size", "down_size"))))
        if not m:
            return self.say(series, "no open window")
        t, left = m["ticker"], m["close"] - self.clock()
        book = self.books.get(t)
        if not book:
            self.streak[t] = 0
            return self.say(t, "order book is empty on one side")
        self.show(up=book.cost("yes"), down=book.cost("no"), up_size=book.size("yes"), down_size=book.size("no"))
        rate = self.rates[series]
        p, why = self.fair(series, m)
        if p is None:
            self.note(t, m, left, book, None, why)
            self.streak[t] = 0
            self.offers(series, t, book, None, left)
            return self.say(t, why)
        self.show(model=p)
        for c in CHECKPOINTS:
            if c - 5 <= left <= c:
                self.store.forecast(t, c, p, book.mid, self.feed.official)
        in_time = self.cfg["min_seconds_left"] <= left <= self.cfg["max_seconds_left"]
        sig, why = model.find_signal(p, book, self.cfg, rate)
        self.note(t, m, left, book, p, "wanted to buy" if sig else why)
        if t in self.done or self.store.traded(self.mode, t, None if self.mode == "live" else "take"):
            self.offers(series, t, book, p, left)
            waiting = t in self.waiter.offers and self.mode == "live"
            return waiting or self.show(msg="skipping this window" if t in self.done else "holding a bet")
        self.offers(series, t, book, p, left)
        if self.mode == "live" and self.waiter.on:   # real money does one or the other, never both
            if t not in self.waiter.offers and not self.store.traded("live", t):
                best = value(p, book, self.cfg).edge
                self.say(t, f"watching for an offer | {left:.0f}s left, model {p:.0%}, market {book.mid:.0%}, "
                            + (f"value {best * 100:+.1f}c" if best > -1 else "price out of range"))
            return
        if not in_time:
            self.streak[t] = 0
            return self.show(msg="too early or too late in the window to trade")
        if not sig:
            self.streak[t] = 0
            return self.say(t, f"watching | {left:.0f}s left, model {p:.0%}, market {book.mid:.0%}, {why}")
        if not model.confirmed(self.streak, t, sig.side, self.clock(), self.cfg["confirmations"]):
            return
        self.streak[t] = 0
        self.enter(series, t, sig, book, rate)

    def note(self, t, m, left, book, p, why):
        """Remembers prices with 5 and 2 minutes left, for the Skipped page."""
        for c in LOOKS:
            if c - 5 <= left <= c:
                if why == "wanted to buy":
                    last = self.state.get(self.now_on, {}).get("msg", "")
                    why = last if last.startswith(("signal, but", "loss limit", "skipping")) else why
                self.store.look(t, c, m["close"], book.cost("yes"), book.cost("no"), p, why)

    def offers(self, *args):
        """Waiting offers must never be able to break the rest of the bot."""
        try:
            self.waiter.look(*args)
        except Exception as e:
            log.warning("waiting offers: %s: %s (will retry)", type(e).__name__, e)

    def allowance(self, series, t, sig, rate):
        """Real money only: (what to size from, most that may be spent), or None for no trade."""
        if (HERE / "STOP").exists():
            return self.say("STOP", "STOP file present, not opening trades")
        room = self.store.room("live", self.cfg)
        if room <= 0:
            return self.say("LIMIT", "loss limit reached, not opening trades")
        total, shards = self.api.balances()
        cash = spendable(total, shards, self.markets[series]["shard"])
        if cash < sig.price + model.taker_fee(1, sig.price, rate):
            self.done.add(t)
            return log.warning("%s  found a trade, but only $%.2f is in your crypto balance. "
                               "Move money there at %s", t, cash, MOVE_MONEY)
        if self.api.position(t):
            self.done.add(t)
            return log.info("%s  you already hold a position here, skipping", t)
        return min(self.cfg["bankroll"], total), min(room, cash)

    def enter(self, series, t, sig, book, rate):
        avail = book.size(sig.side)
        if self.mode == "live":
            size = self.allowance(series, t, sig, rate)
            if size is None:
                return
            bankroll, room = size
        else:
            if (HERE / "STOP").exists():
                return self.say("STOP", "STOP file present, not opening trades")
            bankroll, room = self.cfg["bankroll"], float("inf")
            avail *= self.cfg["paper_depth_share"]
        n = model.size_order(sig, bankroll, room, avail, self.cfg, rate)
        if n < 1:
            return self.say(t, "signal, but too small to trade within limits")
        fee = model.taker_fee(n, sig.price, rate)
        tid = self.store.begin(self.mode, t, sig.side, n, sig.price, fee, sig.p_win, sig.edge, sig.odds)
        try:
            got, price, paid = (self.buy_live if self.mode == "live" else self.buy_paper)(t, sig, n)
        except OrderRejected as e:
            self.store.filled(tid, 0, sig.price, 0)
            self.done.add(t)
            if "insufficient" in str(e):
                return log.error("%s  Kalshi says there isn't enough in your crypto balance. "
                                 "Move money there at %s", t, MOVE_MONEY)
            return log.error("%s  order rejected: %s", t, e)
        except OrderUnknown as e:
            self.store.unknown(tid)
            self.done.add(t)
            return log.error("%s  can't confirm the order (%s). Counted as a loss; check Kalshi.", t, e)
        except BaseException:
            if self.mode == "paper":  # pretend orders can't be left hanging
                self.store.filled(tid, 0, sig.price, 0)
            raise
        if paid is None:
            paid = model.taker_fee(got, price, rate)
        self.store.filled(tid, got, price, paid if got else 0)
        if got:
            log.info("%s  %s BUY %s x%g at $%.3f, fee $%.2f. Bot's odds of winning: %.0f%%", t, self.mode.upper(),
                     sig.side.upper(), got, price, paid, sig.odds * 100)
        else:
            log.info("%s  price moved before the order filled", t)

    def buy_paper(self, t, sig, n):
        self.sleep(self.cfg["paper_latency_seconds"])
        book = self.api.book(t)
        if not book or book.cost(sig.side) > sig.price + 1e-9:
            return 0, sig.price, 0
        got = min(n, int(book.size(sig.side) * self.cfg["paper_depth_share"]))
        return got, book.cost(sig.side), None

    def buy_live(self, t, sig, n):
        try:
            return self.api.buy(t, sig.side, n, sig.price)
        except OrderUnknown:
            # Look for the position. Finding none proves nothing, so that stays "unknown".
            for _ in range(5):
                self.sleep(2)
                try:
                    held = self.api.position(t)
                except requests.RequestException:
                    continue
                if held:
                    return abs(held), sig.price, None
            raise

    def settle(self):
        if self.clock() < self.settle_at:
            return
        self.settle_at = self.clock() + 10
        active = {m["ticker"] for m in self.markets.values() if self.clock() < m["close"]}
        for t in [t for t in self.store.unsettled() if t not in active][:8]:   # a few at a time keeps trading quick
            m = self.api.market(t)
            if m["status"] != "finalized":
                continue
            if m["result"] in ("yes", "no"):
                value = float(m["result"] == "yes")
            elif m.get("settlement_value_dollars"):
                value = float(m["settlement_value_dollars"])
            else:
                self.say(t, "settled in an unusual way, check Kalshi")
                continue
            for mode, side, n, pnl in self.store.settle(t, value):
                log.info("%s  %s %s x%g settled: %s %s$%.2f", t, mode.upper(), side.upper(), n,
                         "WON" if pnl > 0 else "LOST", "+" if pnl > 0 else "-", abs(pnl))

    def run(self):
        try:
            while not self.stop.is_set():
                began = self.clock()
                for s in self.cfg["series"]:
                    if self.stop.is_set():
                        return
                    self.guard(self.step, s)
                self.waiter.tend()
                self.guard(self.settle)
                pace = 0.4 if self.books.live else self.cfg["poll_seconds"]
                self.sleep(max(0.05, pace - (self.clock() - began)))
        finally:
            self.waiter.close()

    def guard(self, fn, *args):
        try:
            fn(*args)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (401, 403):
                sys.exit(f"Kalshi refused the API key: {e.response.text[:200]}")
            self.oops(e)
        except Exception as e:
            self.oops(e)

    def oops(self, e):
        log.warning("%s: %s (will retry)", type(e).__name__, e)
        self.sleep(3)


def check(cfg, api, feed):
    ok = True
    for s in cfg["series"]:
        info = api.series(s)
        print(f"{s}: fee {info.get('fee_type')} x{info.get('fee_multiplier')}")
        for m in api.open_markets(s)[:1]:
            print(f"  {m['ticker']} target {m.get('floor_strike')} closes {m['close_time']}")
            print(f"  {api.book(m['ticker'])}")
    if api.signer:
        print(f"API key works. Balance ${api.balance():.2f}")
    print("Waiting up to 20 seconds for prices...")
    for s in cfg["series"]:
        end = time.time() + 20
        while not feed.ticks(s) and time.time() < end:
            time.sleep(0.5)
        tk = feed.ticks(s)
        ok &= bool(tk)
        print(f"  {s}: " + (f"{tk[-1][1]} ({time.time() - tk[-1][0]:.1f}s old)" if tk else "NO PRICES"))
    print("Feed: " + ("official settlement index" if feed.official else "public exchanges (approximate)"))
    if not ok:
        sys.exit("Problem: no price feed.")
    print("All good.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "paper", "live", "report"])
    ap.add_argument("--override-gate", action="store_true", help="go live without a proven paper edge")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S",
                        handlers=[logging.StreamHandler(), logging.FileHandler(HERE / "bot.log")])
    cfg = load_config()
    store = Store(HERE / cfg["database"])
    if a.command == "report":
        print(store.report("paper"), "\n")
        print(store.report("live"))
        return
    signer = load_signer()
    if a.command == "live":
        if not signer:
            sys.exit("Live trading needs a Kalshi API key. See README.md.")
        print(store.report("paper"), "\n")
        if not store.stats("paper")["pass"] and not a.override_gate:
            sys.exit("Not going live: paper trading has not shown an edge yet.\n"
                     "Keep running 'python bot.py paper', or add --override-gate to accept the risk.")
        print(f"REAL MONEY. Up to ${cfg['max_risk_per_trade']:.2f} per window, "
              f"${cfg['max_daily_loss']:.2f} per day, ${cfg['max_total_loss']:.2f} in total.")
        if input("Type TRADE LIVE to start: ").strip() != "TRADE LIVE":
            sys.exit("Cancelled.")
        lock = claim_live()  # held until the program ends
    api = Kalshi(signer)
    feed = (IndexFeed(cfg["series"], signer) if signer else ProxyFeed(cfg["series"])).start()
    if a.command == "check":
        try:
            return check(cfg, api, feed)
        except requests.RequestException as e:
            sys.exit(f"Check failed: {e}")
    if not feed.official:
        log.warning("No API key: using approximate prices from public exchanges.")
    bot = Bot(a.command, cfg, api, feed, store)
    try:
        bot.setup()
    except requests.RequestException as e:
        sys.exit(f"Can't reach Kalshi: {e}")
    log.info("%s trading started. Ctrl+C to stop.", a.command.upper())
    try:
        bot.run()
    except KeyboardInterrupt:
        log.info("Stopped. Open positions stay open until they settle.")
        print("\n" + store.report(a.command))


if __name__ == "__main__":
    main()
