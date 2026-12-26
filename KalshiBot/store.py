"""Trade log and performance report (SQLite)."""
import math
import random
import sqlite3
import time
from datetime import datetime

GATE_TRADES, GATE_T = 200, 2.0
CHECKPOINTS = (600, 300, 120, 45)
LOOKS = (300, 120)   # seconds left when the Skipped page takes its snapshots


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        # status: pending -> open -> settled, or none (no fill), or unknown (booked as a full loss)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, mode TEXT, ts REAL, ticker TEXT,
          side TEXT, count REAL, price REAL, fee REAL, p_win REAL, edge REAL, status TEXT, pnl REAL);
        CREATE TABLE IF NOT EXISTS forecasts(ticker TEXT, left INTEGER, model REAL, market REAL,
          official INTEGER, result REAL, PRIMARY KEY(ticker, left));
        CREATE TABLE IF NOT EXISTS looks(ticker TEXT, left INTEGER, close REAL, up REAL, down REAL, model REAL,
          why TEXT, result REAL, PRIMARY KEY(ticker, left));""")
        have = [c[1] for c in self.db.execute("PRAGMA table_info(trades)")]
        # kind: take = bought at the listed price, wait = a waiting offer that got filled
        for col in ("odds REAL", "kind TEXT DEFAULT 'take'", "cid TEXT"):
            if col.split()[0] not in have:
                try:
                    self.run(f"ALTER TABLE trades ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass  # another connection added it a moment ago

    def run(self, sql, *args):
        with self.db:
            return self.db.execute(sql, args)

    def begin(self, mode, ticker, side, count, price, fee, p_win, edge, odds=None, kind="take", cid=None):
        return self.run("INSERT INTO trades(mode,ts,ticker,side,count,price,fee,p_win,edge,odds,kind,cid,status) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'pending')",
                        mode, time.time(), ticker, side, count, price, fee, p_win, edge, odds, kind, cid).lastrowid

    def filled(self, tid, count, price, fee):
        self.run("UPDATE trades SET count=?,price=?,fee=?,status=? WHERE id=?",
                 count, price, fee, "open" if count > 0 else "none", tid)

    def drop(self, tid):
        """An offer that was never taken leaves no trace."""
        self.run("DELETE FROM trades WHERE id=? AND status='pending'", tid)

    def waiting(self, mode):
        return self.run("SELECT * FROM trades WHERE mode=? AND kind='wait' AND status='pending'", mode).fetchall()

    def unknown(self, tid):
        self.run("UPDATE trades SET status='unknown', pnl=-(count*price+fee) WHERE id=?", tid)

    def recover(self, mode):
        """A crash between sending an order and logging the answer leaves a pending row."""
        rows = self.run("SELECT id,ticker FROM trades WHERE mode=? AND status='pending' AND kind='take'",
                        mode).fetchall()
        for r in rows:
            self.unknown(r["id"])
        return [r["ticker"] for r in rows]

    def traded(self, mode, ticker, kind=None):
        return self.run("SELECT 1 FROM trades WHERE mode=? AND ticker=? AND status!='none' AND kind LIKE ?",
                        mode, ticker, kind or "%").fetchone() is not None

    def room(self, mode, cfg, now=None):
        """Dollars that can still be risked today. Open trades count as if already lost."""
        day = datetime.fromtimestamp(now or time.time()).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        q = ("SELECT COALESCE(SUM(CASE WHEN status IN ('open','pending') THEN -(count*price+fee) "
             "ELSE COALESCE(pnl,0) END),0) FROM trades WHERE mode=? AND ts>=?")
        today, total = (self.run(q, mode, t).fetchone()[0] for t in (day, 0))
        return min(cfg["max_daily_loss"] + min(today, 0), cfg["max_total_loss"] + min(total, 0))

    def forecast(self, ticker, left, model, market, official):
        self.run("INSERT OR IGNORE INTO forecasts VALUES(?,?,?,?,?,NULL)",
                 ticker, left, model, market, int(official))

    def unsettled(self):
        """Open bets first. The rest come in random order, so one odd market can't hold up the others."""
        first = [r[0] for r in self.run("SELECT DISTINCT ticker FROM trades WHERE status='open'")]
        rest = [r[0] for r in self.run("SELECT ticker FROM forecasts WHERE result IS NULL UNION "
                                       "SELECT ticker FROM looks WHERE result IS NULL") if r[0] not in first]
        random.shuffle(rest)
        return first + rest

    # ----- windows it passed on -----
    def look(self, ticker, left, close, up, down, model, why):
        self.run("INSERT OR IGNORE INTO looks VALUES(?,?,?,?,?,?,?,NULL)", ticker, left, close, up, down, model, why)

    def skipped(self, limit=400):
        """Windows with no bet, newest first: {ticker, close, result, 300: row, 120: row}."""
        out = {}
        for r in self.run("SELECT * FROM looks WHERE ticker NOT IN (SELECT ticker FROM trades WHERE status!='none') "
                          "ORDER BY close DESC, ticker"):
            w = out.setdefault(r["ticker"], {"ticker": r["ticker"], "close": r["close"], "result": r["result"]})
            w[r["left"]] = r
            if len(out) > limit:
                out.pop(r["ticker"])
                break
        return list(out.values())

    def settle(self, ticker, yes_value):
        """yes_value: what one YES contract paid (1 or 0). Returns this market's settled trades."""
        self.run("UPDATE forecasts SET result=? WHERE ticker=?", yes_value, ticker)
        self.run("UPDATE looks SET result=? WHERE ticker=?", yes_value, ticker)
        rows = self.run("SELECT * FROM trades WHERE ticker=? AND status='open'", ticker).fetchall()
        out = []
        for r in rows:
            pay = yes_value if r["side"] == "yes" else 1 - yes_value
            pnl = r["count"] * (pay - r["price"]) - r["fee"]
            self.run("UPDATE trades SET status='settled', pnl=? WHERE id=?", pnl, r["id"])
            out.append((r["mode"], r["side"], r["count"], pnl))
        return out

    def today(self, mode, kind=None):
        """Profit from trades settled out of today's entries."""
        day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.run("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE mode=? AND ts>=? "
                        "AND status IN ('settled','unknown') AND kind LIKE ?", mode, day, kind or "%").fetchone()[0]

    def recent(self, mode, limit=300):
        return self.run("SELECT * FROM trades WHERE mode=? AND status!='none' ORDER BY id DESC LIMIT ?",
                        mode, limit).fetchall()

    @staticmethod
    def of(coin):
        """Matches one coin's markets, or every market."""
        return f"KX{coin}15M-%" if coin else "%"

    def coins(self, mode):
        """Coins with at least one bet, most bets first."""
        rows = self.run("SELECT substr(ticker, 3, instr(ticker, '15M-') - 3) c FROM trades WHERE mode=? AND "
                        "status!='none' AND ticker LIKE 'KX%15M-%' GROUP BY c ORDER BY COUNT(*) DESC, c", mode)
        return [r["c"] for r in rows]

    def equity(self, mode, kind=None, coin=None):
        out, total = [0.0], 0.0
        for r in self.run("SELECT pnl FROM trades WHERE mode=? AND status='settled' AND kind LIKE ? "
                          "AND ticker LIKE ? ORDER BY id", mode, kind or "%", self.of(coin)):
            total += r["pnl"]
            out.append(total)
        return out

    def stats(self, mode, kind=None, coin=None):
        rows = self.run("SELECT * FROM trades WHERE mode=? AND status='settled' AND kind LIKE ? "
                        "AND ticker LIKE ?", mode, kind or "%", self.of(coin)).fetchall()
        n = len(rows)
        if not n:
            return {"n": 0, "t": 0.0, "pass": False}
        # Return per dollar risked, so big and small trades count alike.
        ret = [r["pnl"] / (r["count"] * r["price"] + r["fee"]) for r in rows]
        mean = sum(ret) / n
        sd = math.sqrt(sum((x - mean) ** 2 for x in ret) / (n - 1)) if n > 1 else 0
        t = mean / (sd / math.sqrt(n)) if sd else 0.0
        pnl = sum(r["pnl"] for r in rows)
        peak = cum = dd = 0.0
        for r in rows:
            cum += r["pnl"]
            peak = max(peak, cum)
            dd = max(dd, peak - cum)
        return {"n": n, "wins": sum(r["pnl"] > 0 for r in rows), "pnl": pnl, "mean": mean, "t": t,
                "fees": sum(r["fee"] for r in rows), "drawdown": dd,
                "expected": sum(r["p_win"] for r in rows) / n,
                "needed": sum(r["price"] + r["fee"] / r["count"] for r in rows) / n,
                "each": pnl / sum(r["count"] for r in rows),
                "pass": n >= GATE_TRADES and t >= GATE_T and pnl > 0}

    def report(self, mode):
        s, out = self.stats(mode), [f"=== {mode.upper()} RESULTS ==="]
        if not s["n"]:
            out.append("No settled trades yet.")
        else:
            out += [f"Settled trades   {s['n']}",
                    f"Win rate         {s['wins'] / s['n']:.1%}  (bot predicted {s['expected']:.1%})",
                    f"Net profit       ${s['pnl']:+.2f}  after ${s['fees']:.2f} in fees",
                    f"Return per $1    {s['mean']:+.1%} average per trade",
                    f"Worst drawdown   ${s['drawdown']:.2f}",
                    f"t-statistic      {s['t']:+.2f}  (above {GATE_T:.0f} suggests more than luck)"]
        bad = self.run("SELECT COUNT(*) FROM trades WHERE mode=? AND status='unknown'", mode).fetchone()[0]
        if bad:
            out.append(f"{bad} order(s) with an unknown outcome, counted as losses in the limits: "
                       "check them on Kalshi.")
        out.append("VERDICT: " + ("evidence of an edge so far; it can still fade." if s["pass"] else
                   f"no proven edge (needs {GATE_TRADES}+ trades and t of {GATE_T:.0f}+)."))
        lines = []
        for c in CHECKPOINTS:
            r = self.run("SELECT COUNT(*) n, AVG((model-result)*(model-result)) m, "
                         "AVG((market-result)*(market-result)) k FROM forecasts "
                         "WHERE left=? AND result IS NOT NULL", c).fetchone()
            if r["n"]:
                lines.append(f"  {c:>4}s left   model {r['m']:.4f}   market {r['k']:.4f}   "
                             f"{'model' if r['m'] < r['k'] else 'market'} better   ({r['n']} windows)")
        if lines:
            out += ["", "Forecast error, all windows (lower is better):"] + lines
        return "\n".join(out)
