"""Price feeds, each running in a background thread."""
import json
import logging
import statistics
import threading
import time
from collections import deque

import requests
from websockets.sync.client import connect

WS = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
log = logging.getLogger("bot")


def coin_of(series):
    return series.removeprefix("KX").removesuffix("15M")


def index_id(series):
    coin = coin_of(series)
    return "BRTI" if coin == "BTC" else f"{coin}USD_RTI"


class Stream:
    """A connection kept alive in a background thread. Subclasses write run()."""
    name, quiet = "price feed", False

    def __init__(self):
        self.lock = threading.Lock()
        self.stopped = threading.Event()

    def start(self):
        threading.Thread(target=self._forever, daemon=True).start()
        return self

    def _forever(self):
        wait = 1
        while not self.stopped.is_set():
            began = time.time()
            try:
                self.run()
            except Exception as e:
                if not self.stopped.is_set():
                    log.log(logging.DEBUG if self.quiet else logging.WARNING,
                            "%s: %s: %s (reconnecting)", self.name, type(e).__name__, e)
            finally:
                self.dropped()
            wait = 1 if time.time() - began > 60 else min(wait * 2, 30)
            self.stopped.wait(wait)

    def dropped(self):
        """Called whenever the connection ends."""


class Feed(Stream):
    official = False

    def __init__(self, series, keep=4000):
        super().__init__()
        self.data = {s: deque(maxlen=keep) for s in series}

    def add(self, series, t, price):
        with self.lock:
            d = self.data[series]
            if price > 0 and (not d or t > d[-1][0]):
                d.append((t, price))

    def ticks(self, series):
        with self.lock:
            return list(self.data[series])


class IndexFeed(Feed):
    """The CF Benchmarks index that Kalshi settles on, streamed once a second by Kalshi."""
    official = True

    def __init__(self, series, signer, url=WS):
        super().__init__(series)
        self.signer, self.url = signer, url
        self.names = {index_id(s): s for s in series}

    def run(self):
        head = self.signer.headers("GET", "/trade-api/ws/v2")
        with connect(self.url, additional_headers=head, open_timeout=10) as ws:
            ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                "channels": ["cfbenchmarks_value"], "index_ids": list(self.names)}}))
            while not self.stopped.is_set():
                m = json.loads(ws.recv(timeout=15))
                if m.get("type") == "error":
                    raise RuntimeError(m.get("msg"))
                if m.get("type") == "cfbenchmarks_value":
                    d = json.loads(m["msg"]["data"])
                    s = self.names.get(m["msg"]["index_id"])
                    if s and "value" in d:
                        self.add(s, d["time"] / 1000, float(d["value"]))


class ProxyFeed(Feed):
    """No API key: median of three public exchanges. An approximation, for paper trading only."""

    def run(self):
        http = requests.Session()
        while not self.stopped.is_set():
            began = time.time()
            for s in self.data:
                c, got = coin_of(s), []
                for url, pick in (
                    (f"https://api.exchange.coinbase.com/products/{c}-USD/ticker", lambda j: j["price"]),
                    (f"https://api.kraken.com/0/public/Ticker?pair={c}USD",
                     lambda j: next(iter(j["result"].values()))["c"][0]),
                    (f"https://www.bitstamp.net/api/v2/ticker/{c.lower()}usd/", lambda j: j["last"])):
                    try:
                        got.append(float(pick(http.get(url, timeout=2).json())))
                    except Exception:
                        pass
                if len(got) >= 2:
                    self.add(s, time.time(), statistics.median(got))
            time.sleep(max(0.05, 1 - (time.time() - began)))
