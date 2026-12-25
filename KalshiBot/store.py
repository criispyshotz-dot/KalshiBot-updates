"""Trade log and performance report (SQLite)."""
import math
import sqlite3
import time
from datetime import datetime

GATE_TRADES, GATE_T = 200, 2.0
CHECKPOINTS = (600, 300, 120, 45)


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
        CREATE TABLE IF NOT EXISTS early_test(id INTEGER PRIMARY KEY, ts REAL, ticker TEXT UNIQUE, side TEXT,
          count REAL, price REAL, fee REAL, quick REAL, cut REAL, hold REAL, valid INTEGER DEFAULT 1);""")
        if "odds" not in [c[1] for c in self.db.execute("PRAGMA table_info(trades)")]:
            try:
                self.run("ALTER TABLE trades ADD COLUMN odds REAL")
            except sqlite3.OperationalError:
                pass  # another connection added it a moment ago

    def run(self, sql, *args):
        with self.db:
            return self.db.execute(sql, args)

    def begin(self, mode, ticker, side, count, price, fee, p_win, edge, odds=None):
        return self.run("INSERT INTO trades(mode,ts,ticker,side,count,price,fee,p_win,edge,odds,status) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,'pending')",
                        mode, time.time(), ticker, side, count, price, fee, p_win, edge, odds).lastrowid

    def filled(self, tid, count, price, fee):
        self.run("UPDATE trades SET count=?,price=?,fee=?,status=? WHERE id=?",
                 count, price, fee, "open" if count > 0 else "none", tid)

    def unknown(self, tid):
        self.run("UPDATE trades SET status='unknown', pnl=-(count*price+fee) WHERE id=?", tid)

    def recover(self, mode):
        """A crash between sending an order and logging the answer leaves a pending row."""
        rows = self.run("SELECT id,ticker FROM trades WHERE mode=? AND status='pending'", mode).fetchall()
        for r in rows:
            self.unknown(r["id"])
        return [r["ticker"] for r in rows]

    def traded(self, mode, ticker):
        return self.run("SELECT 1 FROM trades WHERE mode=? AND ticker=? AND status!='none'",
                        mode, ticker).fetchone() is not None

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
        return [r[0] for r in self.run("SELECT ticker FROM trades WHERE status='open' UNION "
                                       "SELECT ticker FROM forecasts WHERE result IS NULL UNION "
                                       "SELECT ticker FROM early_test WHERE hold IS NULL")]

    def settle(self, ticker, yes_value):
        """yes_value: what one YES contract paid (1 or 0). Returns this market's settled trades."""
        self.run("UPDATE forecasts SET result=? WHERE ticker=?", yes_value, ticker)
        for r in self.run("SELECT * FROM early_test WHERE ticker=? AND hold IS NULL", ticker).fetchall():
            pay = yes_value if r["side"] == "yes" else 1 - yes_value
            hold = r["count"] * (pay - r["price"]) - r["fee"]
            # A plan that never sold simply held to the end.
            self.run("UPDATE early_test SET hold=?, quick=COALESCE(quick,?), cut=COALESCE(cut,?) WHERE id=?",
                     hold, hold, hold, r["id"])
        rows = self.run("SELECT * FROM trades WHERE ticker=? AND status='open'", ticker).fetchall()
        out = []
        for r in rows:
            pay = yes_value if r["side"] == "yes" else 1 - yes_value
            pnl = r["count"] * (pay - r["price"]) - r["fee"]
            self.run("UPDATE trades SET status='settled', pnl=? WHERE id=?", pnl, r["id"])
            out.append((r["mode"], r["side"], r["count"], pnl))
        return out

    # ----- early-selling test (pretend money) -----
    def tests_resume(self):
        """Bets nobody was watching while the bot was off can't be judged fairly."""
        self.run("UPDATE early_test SET valid=0 WHERE hold IS NULL AND (quick IS NULL OR cut IS NULL)")

    def test_exists(self, ticker):
        return self.run("SELECT 1 FROM early_test WHERE ticker=?", ticker).fetchone() is not None

    def test_open(self, now, ticker, side, n, price, fee):
        return self.run("INSERT INTO early_test(ts,ticker,side,count,price,fee) VALUES(?,?,?,?,?,?)",
                        now, ticker, side, n, price, fee).lastrowid

    def test_sold(self, tid, plan, pnl):
        assert plan in ("quick", "cut")
        self.run(f"UPDATE early_test SET {plan}=? WHERE id=? AND {plan} IS NULL", pnl, tid)

    def test_stats(self):
        rows = self.run("SELECT * FROM early_test WHERE hold IS NOT NULL AND valid=1").fetchall()
        n, out = len(rows), {"n": len(rows)}
        for plan in ("hold", "quick", "cut"):
            out[plan] = {"pnl": sum(r[plan] for r in rows),
                         "win": sum(r[plan] > 0 for r in rows) / n if n else 0, "t": 0.0}
            # Same bets both ways, so compare bet by bet, per dollar risked.
            d = [(r[plan] - r["hold"]) / (r["count"] * r["price"] + r["fee"]) for r in rows]
            if n > 1:
                m = sum(d) / n
                sd = math.sqrt(sum((x - m) ** 2 for x in d) / (n - 1))
                out[plan]["t"] = m / (sd / math.sqrt(n)) if sd else 0.0
        return out

    def today(self, mode):
        """Profit from trades settled out of today's entries."""
        day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.run("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE mode=? AND ts>=? "
                        "AND status IN ('settled','unknown')", mode, day).fetchone()[0]

    def recent(self, mode, limit=300):
        return self.run("SELECT * FROM trades WHERE mode=? AND status!='none' ORDER BY id DESC LIMIT ?",
                        mode, limit).fetchall()

    def equity(self, mode):
        out, total = [0.0], 0.0
        for r in self.run("SELECT pnl FROM trades WHERE mode=? AND status='settled' ORDER BY id", mode):
            total += r["pnl"]
            out.append(total)
        return out

    def stats(self, mode):
        rows = self.run("SELECT * FROM trades WHERE mode=? AND status='settled'", mode).fetchall()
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
