"""Kalshi REST client. Request formats follow docs.kalshi.com (V2 orders)."""
import base64
import time
import uuid
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding

from model import Book

REST = "https://external-api.kalshi.com/trade-api/v2"


class OrderRejected(Exception):
    """The exchange definitely did not accept the order."""


class OrderUnknown(Exception):
    """The order may or may not have reached the exchange."""


class Signer:
    def __init__(self, key_id, pem):
        self.key_id = key_id
        self.key = serialization.load_pem_private_key(pem, password=None)

    def headers(self, method, path):
        ts = str(int(time.time() * 1000))
        msg = (ts + method + path).encode()
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            sig = self.key.sign(msg)
        else:
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}


class Kalshi:
    def __init__(self, signer=None, base=REST):
        self.signer, self.base, self.http = signer, base, requests.Session()

    def _send(self, method, path, params=None, body=None, auth=False):
        url = self.base + path
        if auth and not self.signer:
            raise RuntimeError("This needs a Kalshi API key. See README.md.")
        headers = self.signer.headers(method, urlparse(url).path) if auth else {}
        return self.http.request(method, url, params=params, json=body, headers=headers, timeout=5)

    def get(self, path, params=None, auth=False):
        for attempt in range(3):
            try:
                r = self._send("GET", path, params, auth=auth)
                if r.status_code != 429 and r.status_code < 500:
                    r.raise_for_status()
                    return r.json()
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 2:
                    raise
            time.sleep(0.5 * (attempt + 1))
        r.raise_for_status()

    def open_markets(self, series):
        return self.get("/markets", {"series_ticker": series, "status": "open", "limit": 20})["markets"]

    def market(self, ticker):
        return self.get(f"/markets/{ticker}")["market"]

    def series(self, series):
        return self.get(f"/series/{series}")["series"]

    def book(self, ticker):
        """The API lists bids only, best last. A NO bid at x is a YES ask at 1-x."""
        ob = self.get(f"/markets/{ticker}/orderbook")["orderbook_fp"]
        yes, no = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        if not yes or not no:
            return None
        return Book(float(yes[-1][0]), float(yes[-1][1]),
                    round(1 - float(no[-1][0]), 4), float(no[-1][1]))

    def balances(self):
        """(total, {shard: dollars}). Kalshi keeps cash per exchange shard, and an API order can
        only spend what is on its own market's shard."""
        d = self.get("/portfolio/balance", auth=True)
        rows = d.get("balance_breakdown")
        return d["balance"] / 100, (None if rows is None else
                                    {int(r["exchange_index"]): float(r["balance"]) for r in rows})

    def balance(self):
        return self.balances()[0]

    def position(self, ticker):
        """Contracts held: positive = YES, negative = NO."""
        rows = self.get("/portfolio/positions", {"ticker": ticker}, auth=True)["market_positions"]
        return sum(float(r["position_fp"]) for r in rows if r["ticker"] == ticker)

    def _order(self, body):
        """Sends one order, never twice: a repeat after a timeout could double the position."""
        try:
            r = self._send("POST", "/portfolio/events/orders", body=body, auth=True)
        except requests.RequestException as e:
            raise OrderUnknown(str(e)) from e
        if 400 <= r.status_code < 500:
            raise OrderRejected(f"{r.status_code} {r.text[:300]}")
        try:
            if r.status_code != 201:
                raise ValueError(f"HTTP {r.status_code}")
            return r.json()
        except ValueError as e:
            raise OrderUnknown(str(e)) from e

    def offer(self, ticker, side, count, price, cid, expires):
        """A bid that waits. Post-only, so it can't pay the listed price. Returns the order id."""
        yes_price = price if side == "yes" else 1 - price
        d = self._order({"ticker": ticker, "client_order_id": cid, "side": "bid" if side == "yes" else "ask",
                         "count": f"{count:.2f}", "price": f"{yes_price:.4f}", "time_in_force": "good_till_canceled",
                         "expiration_time": int(expires), "post_only": True, "cancel_order_on_pause": True,
                         "self_trade_prevention_type": "taker_at_cross"})
        return d.get("order_id")

    def cancel(self, order_id, ticker):
        """True if Kalshi confirms. False means it was already gone, which find_order explains."""
        r = self._send("DELETE", f"/portfolio/events/orders/{order_id}", {"market_ticker": ticker}, auth=True)
        if r.status_code in (400, 404, 409):
            return False
        r.raise_for_status()
        return True

    def find_order(self, ticker, cid):
        """What became of the order we tagged with cid, or None if Kalshi doesn't list it."""
        rows = self.get("/portfolio/orders", {"ticker": ticker, "limit": 200}, auth=True)["orders"]
        for o in rows:
            if o.get("client_order_id") == cid:
                return {"id": o["order_id"], "status": o["status"], "filled": float(o["fill_count_fp"]),
                        "fee": float(o.get("maker_fees_dollars") or 0) + float(o.get("taker_fees_dollars") or 0)}
        return None

    def buy(self, ticker, side, count, price):
        """Immediate-or-cancel limit buy. Returns (filled, avg cost, total fee).

        Never retried: a repeat after a timeout could double the position.
        """
        yes_price = price if side == "yes" else 1 - price
        body = {"ticker": ticker, "client_order_id": str(uuid.uuid4()),
                "side": "bid" if side == "yes" else "ask",
                "count": f"{count:.2f}", "price": f"{yes_price:.4f}",
                "time_in_force": "immediate_or_cancel",
                "self_trade_prevention_type": "taker_at_cross"}
        d = self._order(body)
        try:
            filled = float(d["fill_count"])
            if filled == 0:
                return 0.0, price, 0.0
            avg = float(d.get("average_fill_price", yes_price))
            return (filled, avg if side == "yes" else 1 - avg,
                    filled * float(d["average_fee_paid"]) if "average_fee_paid" in d else None)
        except (ValueError, KeyError, TypeError) as e:
            raise OrderUnknown(str(e)) from e
