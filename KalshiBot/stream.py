"""Live streams: Kalshi's order book, and trades on Coinbase and Kraken."""
import json
import queue
import time
from collections import deque

from websockets.exceptions import ConnectionClosed  # noqa: F401  (raised by recv, handled by Stream)
from websockets.sync.client import connect

from feed import WS, Stream
from model import Book


class BookStream(Stream):
    """Keeps a copy of each watched order book, updated the moment it changes.

    Any doubt (dropped connection, skipped message, impossible prices) means book() returns None,
    and the bot goes back to asking Kalshi directly.
    """
    name, quiet = "live price stream", True
    SILENT = 3   # seconds without a single message before the stream is ignored

    def __init__(self, signer, url=WS):
        super().__init__()
        self.signer, self.url = signer, url
        self.want, self.books, self.heard, self.reset = {}, {}, 0, False
        self.added, self.nudged = {}, set()
        self.jobs = queue.Queue()

    # ----- called by the bot -----
    def watch(self, ticker):
        now = time.time()
        with self.lock:
            new = ticker not in self.want
            self.want[ticker] = now
            if new:
                self.added[ticker] = now
                self.jobs.put(("add_markets", ticker))
            for t in [t for t, seen in self.want.items() if now - seen > 60]:
                del self.want[t]
                self.added.pop(t, None)
                self.nudged -= {t, t + "!"}
                self.books.pop(t, None)
                self.jobs.put(("delete_markets", t))

    def restart(self):
        self.reset = True

    def book(self, ticker):
        with self.lock:
            b = self.books.get(ticker)
            if not b or not b["yes"] or not b["no"] or time.time() - self.heard > self.SILENT:
                return None
            yes, no = max(b["yes"]), max(b["no"])
            out = Book(yes, b["yes"][yes], round(1 - no, 4), b["no"][no])
        return out if 0 < out.yes_bid < out.yes_ask < 1 else None

    # ----- connection -----
    def dropped(self):
        with self.lock:
            self.books.clear()

    def run(self):
        self.reset, sid, seqs, cmd = False, None, {}, 1
        with self.lock:
            tickers = list(self.want)
            self.jobs = queue.Queue()
        head = self.signer.headers("GET", "/trade-api/ws/v2")
        with connect(self.url, additional_headers=head, open_timeout=10) as ws:
            asked = False
            while not self.stopped.is_set() and not self.reset:
                if not asked:
                    with self.lock:   # nothing to watch until the bot asks for a market
                        tickers = list(self.want)
                        if tickers:
                            self.jobs = queue.Queue()
                    if tickers:
                        ws.send(json.dumps({"id": cmd, "cmd": "subscribe", "params": {
                            "channels": ["orderbook_delta"], "market_tickers": tickers}}))
                        asked = True
                elif sid is not None:
                    while not self.jobs.empty():
                        action, t = self.jobs.get()
                        cmd += 1
                        ws.send(json.dumps({"id": cmd, "cmd": "update_subscription", "params": {
                            "sids": [sid], "market_tickers": [t], "action": action}}))
                    for t, step in self.missing():
                        if step == "reconnect":
                            raise RuntimeError("no order book arrived")
                        cmd += 1
                        ws.send(json.dumps({"id": cmd, "cmd": "update_subscription", "params": {
                            "sids": [sid], "market_tickers": [t], "action": "get_snapshot"}}))
                try:
                    m = json.loads(ws.recv(timeout=0.5))
                except TimeoutError:
                    continue
                kind = m.get("type")
                if kind == "error":
                    raise RuntimeError(m.get("msg"))
                if kind == "subscribed":
                    sid = m["msg"]["sid"]
                if "seq" in m and "sid" in m:
                    last = seqs.get(m["sid"])
                    if last is not None and m["seq"] != last + 1:
                        raise RuntimeError("missed a message")
                    seqs[m["sid"]] = m["seq"]
                if kind in ("orderbook_snapshot", "orderbook_delta"):
                    self.apply(kind, m["msg"])

    def missing(self):
        """Markets that were added but never sent a book: ask again once, then reconnect once."""
        out, now = [], time.time()
        with self.lock:
            for t, since in self.added.items():
                if t in self.books:
                    continue
                if now - since > 15 and t + "!" not in self.nudged:
                    self.nudged.add(t + "!")
                    out.append((t, "reconnect"))
                elif now - since > 5 and t not in self.nudged:
                    self.nudged.add(t)
                    out.append((t, "ask"))
        return out

    def apply(self, kind, d):
        t = d["market_ticker"]
        with self.lock:
            self.heard = time.time()
            if t not in self.want:
                return
            if kind == "orderbook_snapshot":
                self.books[t] = {s: {float(p): float(n) for p, n in d.get(f"{s}_dollars_fp") or [] if float(n) > 0}
                                 for s in ("yes", "no")}
            elif t in self.books:
                side, p = self.books[t][d["side"]], float(d["price_dollars"])
                n = round(side.get(p, 0) + float(d["delta_fp"]), 2)
                if n > 0:
                    side[p] = n
                else:
                    side.pop(p, None)
                    if n < 0:
                        raise RuntimeError("book went below zero")


class TradeStream(Stream):
    """Trades as they happen on Kalshi, so practice only counts an offer as taken if it really would be."""
    name, quiet = "Kalshi trades", True

    def __init__(self, signer, url=WS):
        super().__init__()
        self.signer, self.url = signer, url
        self.want, self.live, self.seen, self.epoch = {}, {}, {}, 0

    def watch(self, ticker):
        now = time.time()
        with self.lock:
            self.want[ticker] = now
            for t in [t for t, at in self.want.items() if now - at > 60]:
                for d in (self.want, self.live, self.seen):
                    d.pop(t, None)

    def ready(self, ticker):
        with self.lock:
            return time.time() - self.live.get(ticker, float("inf")) >= 1

    def since(self, ticker, start):
        with self.lock:
            return [x for x in self.seen.get(ticker, ()) if x[0] >= start]

    def dropped(self):
        with self.lock:
            self.live.clear()
            self.epoch += 1

    def run(self):
        sid, seq, cmd, asked = None, None, 0, set()
        head = self.signer.headers("GET", "/trade-api/ws/v2")
        with connect(self.url, additional_headers=head, open_timeout=10) as ws:
            while not self.stopped.is_set():
                with self.lock:
                    new = [t for t in self.want if t not in asked]
                if new and (sid is not None or not asked):
                    cmd += 1
                    ws.send(json.dumps({"id": cmd, "cmd": "subscribe", "params": {
                        "channels": ["trade"], "market_tickers": new}} if not asked else {
                        "id": cmd, "cmd": "update_subscription", "params": {
                            "sids": [sid], "market_tickers": new, "action": "add_markets"}}))
                    asked.update(new)
                    if sid is not None:
                        with self.lock:
                            self.live.update(dict.fromkeys(new, time.time()))
                try:
                    m = json.loads(ws.recv(timeout=0.5))
                except TimeoutError:
                    continue
                if m.get("type") == "error":
                    raise RuntimeError(m.get("msg"))
                if m.get("type") == "subscribed":
                    sid = m["msg"]["sid"]
                    with self.lock:
                        self.live.update(dict.fromkeys(asked, time.time()))
                if "seq" in m:
                    if seq is not None and m["seq"] != seq + 1:
                        raise RuntimeError("missed a message")
                    seq = m["seq"]
                if m.get("type") == "trade" and not m["msg"].get("is_block_trade"):
                    d = m["msg"]
                    with self.lock:
                        self.seen.setdefault(d["market_ticker"], deque(maxlen=20000)).append(
                            (time.time(), float(d["yes_price_dollars"])))


class Tape(Stream):
    """Adds up buying and selling, by who started the trade, until someone collects it."""
    quiet = True

    def __init__(self, coins):
        super().__init__()
        self.coins, self.up, self.sums = coins, False, {}

    def dropped(self):
        with self.lock:
            self.up = False
            self.sums.clear()

    def trade(self, coin, buyer_started, price, size):
        with self.lock:
            s = self.sums.setdefault(coin, [0.0, 0.0, 0.0])
            s[0 if buyer_started else 1] += price * size
            s[2] = price

    def collect(self, coin):
        """(dollars bought, dollars sold, last price) since last time, or None while disconnected."""
        with self.lock:
            if not self.up:
                return None
            b, s, p = self.sums.pop(coin, (0.0, 0.0, None))
            return b, s, p


class CoinbaseTape(Tape):
    name, url = "Coinbase trades", "wss://ws-feed.exchange.coinbase.com"

    def run(self):
        with connect(self.url, open_timeout=10) as ws:
            ws.send(json.dumps({"type": "subscribe", "product_ids": [f"{c}-USD" for c in self.coins],
                                "channels": ["matches", "heartbeat"]}))
            while not self.stopped.is_set():
                m = json.loads(ws.recv(timeout=15))
                if m["type"] == "error":
                    raise RuntimeError(m.get("message"))
                if m["type"] == "subscriptions":
                    self.up = True
                if m["type"] == "match":   # "side" is the resting order, so a resting sell means a buyer stepped in
                    self.trade(m["product_id"].split("-")[0], m["side"] == "sell", float(m["price"]), float(m["size"]))


class KrakenTape(Tape):
    name, url = "Kraken trades", "wss://ws.kraken.com/v2"

    def run(self):
        with connect(self.url, open_timeout=10) as ws:
            ws.send(json.dumps({"method": "subscribe", "params": {
                "channel": "trade", "symbol": [f"{c}/USD" for c in self.coins], "snapshot": False}}))
            while not self.stopped.is_set():
                m = json.loads(ws.recv(timeout=15))   # Kraken sends a heartbeat every second or so
                if m.get("success") is False:
                    raise RuntimeError(m.get("error"))
                if m.get("method") == "subscribe" and m.get("success"):
                    self.up = True
                if m.get("channel") == "trade" and m.get("type") == "update":
                    for d in m["data"]:
                        self.trade(d["symbol"].split("/")[0], d["side"] == "buy", float(d["price"]), float(d["qty"]))
