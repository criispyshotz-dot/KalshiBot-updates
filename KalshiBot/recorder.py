"""Saves what the bot saw every few seconds, for testing ideas later. Never affects trading."""
import csv
import io
import logging
import sqlite3
import threading
import time
import zipfile

import model
from store import LOOKS
from stream import CoinbaseTape, KrakenTape

EVERY, KEEP_DAYS = 5, 45
COLS = ("ts", "coin", "ticker", "close", "strike", "price", "up", "down", "up_size", "down_size", "model",
        "cb_buy", "cb_sell", "cb_price", "kr_buy", "kr_sell", "kr_price")


def open_db(path):
    db = sqlite3.connect(path, timeout=10)
    db.execute(f"CREATE TABLE IF NOT EXISTS seen({','.join(COLS)})")
    return db


class Recorder(threading.Thread):
    def __init__(self, bot, path, halt, tapes=None):
        super().__init__(daemon=True)
        self.bot, self.path, self.halt = bot, path, halt
        coins = [s[2:-3] for s in bot.cfg["series"]]
        self.tapes = tapes if tapes is not None else [CoinbaseTape(coins).start(), KrakenTape(coins).start()]

    def rows(self, now):
        out = []
        for s in self.bot.cfg["series"]:
            st, ticks, coin = self.bot.state.get(s, {}), self.bot.feed.ticks(s), s[2:-3]
            flows = [x for t in self.tapes for x in (t.collect(coin) or (None, None, None))]
            m = st.get("window")
            if not m or not ticks or now - ticks[-1][0] > 5:
                continue
            r = lambda x, n: None if x is None else round(x, n)
            out.append((round(now, 1), coin, m["ticker"], m["close"], m["strike"], ticks[-1][1],
                        r(st.get("up"), 4), r(st.get("down"), 4), r(st.get("up_size"), 0), r(st.get("down_size"), 0),
                        r(st.get("model"), 4), *(r(f, 6 if i % 3 == 2 else 0) for i, f in enumerate(flows))))
        return out

    def run(self):
        db = None
        try:
            db = open_db(self.path)
            with db:
                db.execute("DELETE FROM seen WHERE ts < ?", (time.time() - KEEP_DAYS * 86400,))
            looks = 0
            while not self.halt.wait(EVERY):
                looks += 1
                if looks == 6:
                    up = [t.name for t in self.tapes if t.up]
                    logging.getLogger("bot").info("Recording prices%s", " and " + " and ".join(up) if up else
                                                  " (Coinbase and Kraken aren't connected yet)")
                try:
                    with db:
                        db.executemany(f"INSERT INTO seen VALUES({','.join('?' * len(COLS))})", self.rows(time.time()))
                except sqlite3.Error:
                    logging.getLogger("bot").debug("recorder", exc_info=True)
        except Exception as e:
            logging.getLogger("bot").warning("Recorder stopped (trading isn't affected): %s", e)
        finally:
            for t in self.tapes:
                t.stopped.set()
            if db:
                db.close()


def backfill(path, store, cfg):
    """Fills the Skipped page once from prices recorded before that page existed."""
    if not path.exists() or store.run("SELECT 1 FROM looks LIMIT 1").fetchone():
        return 0
    db, n = open_db(path), 0
    try:
        for left in LOOKS:
            rows = db.execute("SELECT ticker, close, up, down, model, MIN(ABS(close-ts-?)) FROM seen WHERE up IS NOT NULL "
                              "AND down IS NOT NULL AND ABS(close-ts-?)<=10 GROUP BY ticker", (left, left)).fetchall()
            for ticker, close, up, down, p, _ in rows:
                why = "building price history"
                if p is not None:
                    sig, why = model.find_signal(p, model.Book(1 - down, 1, up, 1), cfg, cfg["fee_rate"])
                    why = "wanted to buy" if sig else why
                store.look(ticker, left, close, up, down, p, why)
                n += 1
    finally:
        db.close()
    return n


def summary(path):
    """(rows, hours covered)"""
    if not path.exists():
        return 0, 0.0
    db = open_db(path)
    try:
        n, buckets = db.execute("SELECT COUNT(*), COUNT(DISTINCT CAST(ts/900 AS INTEGER)) FROM seen").fetchone()
        return n, buckets / 4
    finally:
        db.close()


def export(folder, trades_db, out):
    """One zip with the recording and results. No key, no account details."""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path, tables in ((folder / "recorder.db", ("seen",)),
                             (trades_db, ("trades", "forecasts", "looks"))):
            if not path.exists():
                continue
            db = sqlite3.connect(path, timeout=10)
            try:
                for t in tables:
                    cur = db.execute(f"SELECT * FROM {t}")
                    with z.open(f"{t}.csv", "w", force_zip64=True) as raw:
                        f = io.TextIOWrapper(raw, encoding="utf-8", newline="")
                        w = csv.writer(f)
                        w.writerow([c[0] for c in cur.description])
                        w.writerows(cur)
                        f.flush()
                        f.detach()
            finally:
                db.close()
        z.write(folder / "config.toml", "config.toml")
