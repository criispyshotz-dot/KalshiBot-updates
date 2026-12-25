import base64, json, math, random, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
from websockets.sync.server import serve

import bot as B, model as M
from exchange import Kalshi, OrderRejected, OrderUnknown, Signer
from feed import Feed, IndexFeed, index_id
from store import Store

CFG = B.load_config()


def pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


# ---------- model ----------
@pytest.mark.parametrize("left", [600, 90, 60, 30])
def test_probability_matches_simulation(left):
    rng, sig, S, K = random.Random(1), 6e-5, 100000.0, 100040.0
    ticks = [(float(t), S) for t in range(0, 901 - left)]
    close = 900.0
    p = M.prob_yes(ticks, K, close - left, close, sig)
    hits, N = 0, 6000
    for _ in range(N):
        x, tot = S, 0.0
        for s in range(left):
            x += S * sig * rng.gauss(0, 1)
            if left - s <= 60:
                tot += x
        tot += S * max(0, 60 - left)
        hits += tot / 60 >= K
    assert abs(hits / N - p) < 0.025


def test_volatility_recovers_truth():
    rng, x, ticks = random.Random(2), 1e5, []
    for t in range(1800):
        x *= math.exp(5e-5 * rng.gauss(0, 1)); ticks.append((t, x))
    assert M.volatility(ticks, 1800, 1800) == pytest.approx(5e-5, rel=0.2)


def test_missing_final_minute_data_gives_no_price():
    ticks = [(float(t), 100.0) for t in range(845)] + [(880.0, 100.0)]
    assert M.prob_yes(ticks, 100, 880, 900, 5e-5) is None


def test_fee():
    assert M.taker_fee(100, .5, .07) == 1.75
    assert M.taker_fee(1, .5, .07) == .02


def test_signal_sides_and_filters():
    b = M.Book(.49, 100, .50, 100)
    assert M.find_signal(.62, b, CFG, .07)[0].side == "yes"
    s = M.find_signal(.36, b, CFG, .07)[0]
    assert s.side == "no" and s.price == pytest.approx(.51)
    assert M.find_signal(.51, b, CFG, .07)[0] is None
    assert M.find_signal(.99, b, CFG, .07)[0] is None
    assert M.find_signal(.6, M.Book(.45, 9, .55, 9), CFG, .07)[0] is None


def test_size_never_exceeds_limits():
    rng = random.Random(3)
    for _ in range(3000):
        c = rng.uniform(.1, .9); s = M.Signal("yes", c, min(.99, c + rng.uniform(0, .3)), .02)
        bank, room, av = rng.uniform(0, 5000), rng.uniform(-5, 20), rng.uniform(0, 50)
        n = M.size_order(s, bank, room, av, CFG, .07)
        if n:
            assert n * c + M.taker_fee(n, c, .07) <= min(CFG["max_risk_per_trade"], room, bank) + 1e-6
            assert n <= av


# ---------- exchange client over real HTTP ----------
@pytest.fixture
def server():
    state = {"reqs": [], "status": 201, "reply": {}}

    class H(BaseHTTPRequestHandler):
        def do_GET(self): self.go()
        def do_POST(self): self.go()
        def log_message(self, *a): pass
        def go(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state["reqs"].append((self.command, self.path, dict(self.headers), body))
            out = json.dumps(state["reply"]).encode()
            self.send_response(state["status"] if self.command == "POST" else 200)
            self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    state["base"] = f"http://127.0.0.1:{s.server_port}/trade-api/v2"
    yield state
    s.shutdown()


@pytest.mark.parametrize("kind", ["rsa", "ed"])
def test_signature_excludes_query(server, kind):
    key = rsa.generate_private_key(65537, 2048) if kind == "rsa" else ed25519.Ed25519PrivateKey.generate()
    server["reply"] = {"market_positions": [{"ticker": "T", "position_fp": "-3.00"}]}
    assert Kalshi(Signer("id", pem(key)), server["base"]).position("T") == -3
    _, path, h, _ = server["reqs"][0]
    h = {k.upper(): v for k, v in h.items()}
    msg = (h["KALSHI-ACCESS-TIMESTAMP"] + "GET" + path.split("?")[0]).encode()
    sig = base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"])
    if kind == "rsa":
        key.public_key().verify(sig, msg, padding.PSS(padding.MGF1(hashes.SHA256()), 32), hashes.SHA256())
    else:
        key.public_key().verify(sig, msg)


def test_order_payloads_and_outcomes(server):
    api = Kalshi(Signer("id", pem(ed25519.Ed25519PrivateKey.generate())), server["base"])
    server["reply"] = {"order_id": "x", "fill_count": "4.00", "remaining_count": "0.00", "ts_ms": 1,
                       "average_fill_price": "0.4500", "average_fee_paid": "0.0175"}
    got, price, fee = api.buy("T", "no", 4, .55)
    assert (got, price, fee) == (4, pytest.approx(.55), pytest.approx(.07))
    b = json.loads(server["reqs"][0][3])
    assert server["reqs"][0][1].endswith("/portfolio/events/orders")
    assert (b["side"], b["price"], b["count"], b["time_in_force"]) == ("ask", "0.4500", "4.00", "immediate_or_cancel")
    server["reply"] = {"order_id": "x", "fill_count": "0.00", "remaining_count": "0.00", "ts_ms": 1}
    assert api.buy("T", "yes", 4, .55)[0] == 0
    assert json.loads(server["reqs"][1][3])["side"] == "bid"
    server["status"] = 400
    with pytest.raises(OrderRejected): api.buy("T", "yes", 1, .5)
    server["status"] = 503
    with pytest.raises(OrderUnknown): api.buy("T", "yes", 1, .5)
    assert len(server["reqs"]) == 4  # never resent


def test_book(server):
    server["reply"] = {"orderbook_fp": {"yes_dollars": [["0.10", "9.00"], ["0.48", "20.00"]],
                                        "no_dollars": [["0.05", "9.00"], ["0.51", "30.00"]]}}
    assert Kalshi(base=server["base"]).book("T") == M.Book(.48, 20, .49, 30)


def test_index_websocket():
    seen = {}
    def h(ws):
        seen["key"] = ws.request.headers["KALSHI-ACCESS-KEY"]; seen["sub"] = json.loads(ws.recv())
        ws.send(json.dumps({"type": "cfbenchmarks_value", "sid": 1, "seq": 1, "msg": {"index_id": "BRTI",
            "received_at": 1, "data": json.dumps({"type": "value", "id": "BRTI", "time": 1710000000000, "value": "68000.12"})}}))
        time.sleep(1)
    with serve(h, "127.0.0.1", 0) as s:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        f = IndexFeed(["KXBTC15M"], Signer("id", pem(ed25519.Ed25519PrivateKey.generate())),
                      f"ws://127.0.0.1:{s.socket.getsockname()[1]}").start()
        time.sleep(.7)
        assert f.ticks("KXBTC15M") == [(1710000000.0, 68000.12)]
        assert seen["key"] == "id" and seen["sub"]["params"]["index_ids"] == ["BRTI"]
        s.shutdown()
    assert index_id("KXETH15M") == "ETHUSD_RTI"


# ---------- whole bot against a simulated exchange ----------
class Sim:
    """Seconds-resolution fake market. The market quotes a price `lag` seconds old."""
    def __init__(self, tmp, mode="paper", lag=0, seed=0, official=True, offset=0.0):
        self.now = (int(time.time()) // 86400 * 86400) + 43200.0
        self.start, self.rng, self.lag = self.now, random.Random(seed), lag
        self.px, self.path = 100000.0, {}
        self.feed = Feed(["KXBTC15M"]); self.feed.official = official
        self.offset, self.orders, self.fail, self.pos = offset, [], None, 0
        for _ in range(1200): self.tick()
        self.store = Store(tmp / f"{mode}{seed}{lag}.db")
        self.bot = B.Bot(mode, dict(CFG, max_total_loss=1e9, max_daily_loss=1e9), self, self.feed,
                         self.store, lambda: self.now, self.sleep)
        self.signer = None
        self.bot.setup()
    def tick(self):
        self.now += 1; self.px *= math.exp(6e-5 * self.rng.gauss(0, 1))
        self.path[int(self.now)] = self.px; self.feed.add("KXBTC15M", self.now, self.px + self.offset)
    def sleep(self, s):
        for _ in range(max(1, round(s))): self.tick()
    def avg(self, end): return sum(self.path[int(end) - i] for i in range(60)) / 60
    def series(self, s): return {"fee_type": "quadratic", "fee_multiplier": 1}
    def iso(self, t): return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")
    def open_markets(self, s):
        o = int(self.now) // 900 * 900
        return [{"ticker": f"T{o}", "open_time": self.iso(o), "close_time": self.iso(o + 900),
                 "floor_strike": self.avg(o)}]
    def book(self, t):
        o = int(t[1:]); at = int(self.now) - self.lag
        tk = [(k, self.path[k]) for k in range(max(o - 60, at - 70), at + 1)]
        p = M.prob_yes(tk, self.avg(o), at, o + 900, 6e-5) or .5
        bid = min(.98, max(.01, math.floor(p * 100) / 100))
        return M.Book(bid, 500, round(bid + .01, 2), 500)
    def market(self, t):
        o = int(t[1:])
        if self.now < o + 905: return {"status": "closed", "result": ""}
        return {"status": "finalized", "result": "yes" if self.avg(o + 900) >= self.avg(o) else "no"}
    cash = {0: 0.0, 2: 200.0}
    def balances(self): return 200.0, self.cash
    def position(self, t): return self.pos
    def buy(self, t, side, n, price):
        self.orders.append((t, side, n, price))
        if self.fail: raise self.fail
        return float(n), price, M.taker_fee(n, price, .07)
    def go(self, windows):
        end = self.now + 900 * windows
        while self.now < end:
            self.bot.step("KXBTC15M"); self.bot.settle(); self.sleep(1)


def test_beats_a_slow_market_but_not_an_efficient_one(tmp_path):
    slow, fair = Sim(tmp_path, lag=25), Sim(tmp_path, lag=0)
    slow.go(150); fair.go(150)
    a, b = slow.store.stats("paper"), fair.store.stats("paper")
    print(a, b)
    assert a["n"] > 80 and a["t"] > 2 and a["pnl"] > 0
    assert b["n"] < a["n"] / 4
    dup = slow.store.run("SELECT MAX(c) FROM (SELECT COUNT(*) c FROM trades WHERE status!='none' GROUP BY ticker)")
    assert dup.fetchone()[0] == 1
    assert "VERDICT" in slow.store.report("paper")


def test_proxy_feed_is_aligned_to_target(tmp_path):
    s = Sim(tmp_path, official=False, offset=80.0); s.go(3)
    m = s.bot.current("KXBTC15M"); s.sleep(100)
    p, _ = s.bot.fair("KXBTC15M", m)
    assert abs(p - s.book(m["ticker"]).mid) < .12


def test_index_mismatch_blocks_trading(tmp_path):
    s = Sim(tmp_path, offset=80.0, lag=25); s.go(5)
    assert not s.store.run("SELECT * FROM trades").fetchall()


def test_live_unknown_order_not_repeated(tmp_path):
    s = Sim(tmp_path, mode="live", lag=25); s.fail = OrderUnknown("timeout"); s.go(8)
    assert s.orders and len(s.orders) == len({o[0] for o in s.orders})
    r = s.store.run("SELECT * FROM trades").fetchall()
    assert all(x["status"] == "unknown" and x["pnl"] < 0 for x in r)


def test_live_unknown_order_found_by_position(tmp_path):
    s = Sim(tmp_path, mode="live", lag=25); s.fail = OrderUnknown("timeout")
    s.position = lambda t: 3 if s.orders and s.orders[-1][0] == t else 0
    s.go(8)
    assert {x["status"] for x in s.store.run("SELECT status FROM trades")} <= {"open", "settled"}
    assert s.orders


def test_live_skips_manual_position(tmp_path):
    s = Sim(tmp_path, mode="live", lag=25); s.pos = 7; s.go(6)
    assert not s.orders


def test_loss_limit_and_restart(tmp_path):
    st = Store(tmp_path / "x.db"); cfg = dict(CFG, max_daily_loss=10, max_total_loss=50)
    a = st.begin("live", "A", "yes", 10, .5, .2, .6, .03)
    assert st.room("live", cfg) == pytest.approx(4.8)      # pending counts as lost
    assert st.recover("live") == ["A"] and st.traded("live", "A")
    assert st.room("live", cfg) == pytest.approx(4.8)
    b = st.begin("live", "B", "no", 10, .4, .2, .6, .03); st.filled(b, 10, .4, .2)
    assert st.settle("B", 0.0)[0][3] == pytest.approx(5.8)
    assert st.room("paper", cfg) == 10


def test_live_stops_at_daily_limit(tmp_path):
    s = Sim(tmp_path, mode="live", lag=25)
    s.bot.cfg = dict(CFG, max_daily_loss=6, max_total_loss=1e9)
    s.bot.store.settle = lambda t, v: []          # nothing ever settles, so risk only piles up
    s.go(12)
    risked = s.store.run("SELECT SUM(count*price+fee) FROM trades").fetchone()[0]
    assert 0 < risked <= 6 + 1e-6


def test_guided_setup(tmp_path, monkeypatch):
    import shutil, start, tomllib
    shutil.copy(B.HERE / "config.toml", tmp_path)
    (tmp_path / "README.txt").write_text("not a key")
    (tmp_path / "my bot.txt").write_bytes(pem(ed25519.Ed25519PrivateKey.generate()))
    answers = iter(["oops", "a952bcbe-ec3b-4b5b-b8f9-11dae589608c"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    start.setup(tmp_path)
    assert tomllib.loads((tmp_path / "config.toml").read_text())["max_total_loss"] == 20
    monkeypatch.setattr(B, "HERE", tmp_path)
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    s = B.load_signer()
    assert s.key_id.startswith("a952") and s.headers("GET", "/x")


# ---------- desktop app ----------
def app_module():
    pytest.importorskip("tkinter")
    import app
    return app


def test_settings_round_trip(tmp_path):
    import shutil, tomllib
    A = app_module()
    f = tmp_path / "config.toml"; shutil.copy(B.HERE / "config.toml", f)
    raw = {x[0]: A.shown(CFG, x) for x in A.MONEY + A.TRADING}
    same = A.parse_settings(raw, ["BTC"])
    assert all(same[k] == pytest.approx(CFG[k]) for k in same if k != "series")
    raw.update(max_risk_per_trade="$2", min_edge="3")
    A.save_config(f, A.parse_settings(raw, ["BTC", "ETH"]))
    c = tomllib.loads(f.read_text(encoding="utf-8"))
    assert c["max_risk_per_trade"] == 2 and c["min_edge"] == .03 and c["series"] == ["KXBTC15M", "KXETH15M"]
    assert c["paper_depth_share"] == CFG["paper_depth_share"] and "# skip long shots" in f.read_text()
    for bad in ({"max_risk_per_trade": "50"}, {"min_edge": "abc"}, {"max_price": "150"}, {"bankroll": "nan"}):
        with pytest.raises(ValueError): A.parse_settings({**raw, **bad}, ["BTC"])
    with pytest.raises(ValueError): A.parse_settings(raw, [])


def test_import_old_folder(tmp_path):
    A = app_module()
    old, new = tmp_path / "old" / "kalshi15", tmp_path / "new"; old.mkdir(parents=True); new.mkdir()
    with pytest.raises(ValueError): A.import_old(old, new)
    (old / ".env").write_text("KALSHI_KEY_ID=x\nKALSHI_KEY_FILE=k.txt\n"); (old / "k.txt").write_text("key")
    (old / "trades.db").write_bytes(b"db")
    A.import_old(tmp_path / "old", new)
    assert {p.name for p in new.iterdir()} == {".env", "k.txt", "trades.db"}


def test_only_one_live_copy():
    a = B.claim_live()
    with pytest.raises(SystemExit): B.claim_live()
    a.close()


def test_stop_ends_the_loop(tmp_path):
    s = Sim(tmp_path); real, n = s.sleep, []
    s.bot.sleep = lambda x: (n.append(1), real(x), len(n) > 5 and s.bot.stop.set())
    s.bot.run()
    assert len(n) <= 8


# ---------- early-selling test ----------
def early_setup(tmp_path):
    from early import EarlyTest
    st = Store(tmp_path / "e.db")
    return st, EarlyTest(st, dict(CFG, paper_depth_share=.5), iter(range(1, 999)).__next__)


def test_early_quick_win_then_hold_loses(tmp_path):
    st, e = early_setup(tmp_path)
    sig, b = M.Signal("yes", .50, .6, .05), M.Book(.49, 100, .50, 100)
    e.signal("T", sig, .07, 100); assert not e.waiting
    e.signal("T", sig, .07, 100); assert e.waiting
    e.prices("T", b, .07); n = e.open["T"]["n"]
    e.signal("T", sig, .07, 100); e.signal("T", sig, .07, 100); assert not e.waiting   # one per window
    e.prices("T", M.Book(.70, 100, .71, 100), .07)                          # decides to sell...
    assert st.run("SELECT quick FROM early_test").fetchone()[0] is None      # ...but not on that look
    e.prices("T", M.Book(.70, 100, .71, 100), .07)
    want = n * .20 - M.taker_fee(n, .5, .07) - M.taker_fee(n, .7, .07)
    r = st.run("SELECT * FROM early_test").fetchone()
    assert r["quick"] == pytest.approx(want) and r["cut"] == pytest.approx(want)
    assert "T" in st.unsettled(); st.settle("T", 0.0)
    r = st.run("SELECT * FROM early_test").fetchone()
    assert r["hold"] < 0 < r["quick"] and st.test_stats()["n"] == 1


def test_early_cut_only_and_no_side(tmp_path):
    st, e = early_setup(tmp_path)
    sig = M.Signal("no", .50, .6, .05)
    e.signal("T", sig, .07, 100); e.signal("T", sig, .07, 100)
    e.prices("T", M.Book(.50, 100, .51, 100), .07)
    e.prices("T", M.Book(.79, 100, .80, 100), .07)   # NO now sells for 20c
    e.prices("T", M.Book(.84, 100, .85, 100), .07)   # filled at the worse next price, 15c
    r = st.run("SELECT * FROM early_test").fetchone(); n = r["count"]
    assert r["quick"] is None
    assert r["cut"] == pytest.approx(n * (.15 - .50) - M.taker_fee(n, .5, .07) - M.taker_fee(n, .15, .07))
    st.settle("T", 0.0)                               # NO wins after all
    r = st.run("SELECT * FROM early_test").fetchone()
    assert r["quick"] == r["hold"] > 0 > r["cut"]


def test_early_unwatched_bets_are_left_out(tmp_path):
    st, e = early_setup(tmp_path)
    st.test_open(1, "T", "yes", 1, .5, .02); st.tests_resume(); st.settle("T", 1.0)
    assert st.test_stats()["n"] == 0


def test_early_runs_beside_live_without_orders(tmp_path):
    s = Sim(tmp_path, mode="live", lag=25); s.pos = 7; s.go(6)   # live is blocked, the test still runs
    assert not s.orders and s.store.test_stats()["n"] >= 2
    assert not s.store.run("SELECT * FROM trades").fetchall()


def test_early_failure_cannot_stop_live(tmp_path):
    s = Sim(tmp_path, mode="live", lag=25)
    s.bot.early.prices = s.bot.early.signal = lambda *a: 1 / 0
    s.go(6); assert s.orders


# ---------- updates ----------
def make_zip(files):
    import io, zipfile
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for k, v in files.items(): z.writestr(k, v)
    return b.getvalue()


def test_update_installs_only_program_files(tmp_path, monkeypatch):
    import hashlib, update as U
    for n in ("app.py", "bot.py"): (tmp_path / n).write_text("old = 1")
    for n in (".env", "trades.db", "config.toml", "my.key"): (tmp_path / n).write_text("mine")
    data = make_zip({"KalshiBot/app.py": "new = 2", "KalshiBot/bot.py": "new = 2", "KalshiBot/START.bat": "x",
                     "KalshiBot/.env": "evil", "KalshiBot/trades.db": "evil", "KalshiBot/config.toml": "evil",
                     "KalshiBot/my.key": "evil", "KalshiBot/../../evil.py": "evil", "KalshiBot/sub/a.py": "x"})
    monkeypatch.setattr(U, "fetch", lambda url: data)
    good = {"version": 9, "sha256": hashlib.sha256(data).hexdigest()}
    with pytest.raises(ValueError): U.install({**good, "sha256": "0" * 64}, tmp_path)
    assert (tmp_path / "app.py").read_text() == "old = 1"
    U.install(good, tmp_path)
    assert (tmp_path / "app.py").read_text() == "new = 2"
    assert (tmp_path / "previous_version" / "app.py").read_text() == "old = 1"
    assert all((tmp_path / n).read_text() == "mine" for n in (".env", "trades.db", "config.toml", "my.key"))
    assert not list(tmp_path.glob("*.new")) and not (tmp_path / "sub").exists()


def test_update_rejects_broken_code(tmp_path):
    import hashlib, update as U
    data = make_zip({"KalshiBot/app.py": "def (", "KalshiBot/bot.py": "x=1"})
    with pytest.raises(SyntaxError): U.unpack(data, hashlib.sha256(data).hexdigest())


def test_update_check(server, monkeypatch):
    import update as U
    monkeypatch.setattr(U, "BASE", server["base"])
    server["reply"] = {"version": 5, "sha256": "a" * 64, "notes": []}
    assert U.check("4")["version"] == 5 and U.check("5") is None and U.check(10) is None


def test_money_on_the_wrong_shard(tmp_path, server):
    s = Sim(tmp_path, mode="live", lag=25); s.cash = {0: 200.0, 2: 0.0}; s.go(5)
    assert not s.orders and not s.store.run("SELECT * FROM trades").fetchall()
    s.cash = {0: 180.0, 2: .80}; s.go(12)
    assert s.orders and all(n * p + M.taker_fee(n, p, .07) <= .80 + 1e-9 for _, _, n, p in s.orders)
    server["reply"] = {"balance": 5893, "balance_breakdown": [{"exchange_index": 0, "balance": "58.9300"}]}
    api = Kalshi(Signer("id", pem(ed25519.Ed25519PrivateKey.generate())), server["base"])
    assert B.spendable(*api.balances(), 2) == 0 and api.balance() == 58.93


# ---------- live streams ----------
class FakeBook:
    def __init__(self, book): self.b, self.resets = book, 0
    def watch(self, t): pass
    def book(self, t): return self.b
    def restart(self): self.resets += 1


def test_stream_only_used_while_it_agrees():
    now, calls = [100.0], []
    good, other = M.Book(.50, 10, .51, 10), M.Book(.60, 10, .61, 10)
    class Api:
        book_ = good
        def book(self, t): calls.append(1); return self.book_
    st = FakeBook(good); lb = B.LiveBooks(Api(), st, lambda: now[0])
    lb.get("T"); assert len(calls) == 1                       # checked before it is trusted
    for _ in range(9): now[0] += 1; lb.get("T")
    assert len(calls) == 1 and lb.live                        # then used without asking
    now[0] += 2; lb.get("T"); assert len(calls) == 2           # and checked again
    st.b = other; now[0] += 11
    for _ in range(6): assert lb.get("T") is good; now[0] += 1  # wrong stream: the real price wins
    assert st.resets == 1
    st.b = None; now[0] += 40; assert lb.get("T") is good; assert lb.live is False


def test_faster_looks_do_not_confirm_faster():
    s = {}
    assert not any(M.confirmed(s, "T", "yes", t / 10, 2) for t in range(0, 9))
    assert M.confirmed(s, "T", "yes", .95, 2)
    assert not M.confirmed(s, "T", "no", 1.0, 2)


def ws_server(handler):
    s = serve(handler, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, f"ws://127.0.0.1:{s.socket.getsockname()[1]}"


def until(fn, secs=6):
    end = time.time() + secs
    while time.time() < end:
        if fn(): return True
        time.sleep(.02)
    return False


def test_book_stream_follows_changes_and_new_windows():
    from stream import BookStream
    log, conns = [], []
    def h(ws):
        conns.append(ws); n = [0]
        def send(kind, **msg): n[0] += 1; ws.send(json.dumps({"type": kind, "sid": 7, "seq": n[0], "msg": msg}))
        snap = lambda t: send("orderbook_snapshot", market_ticker=t, yes_dollars_fp=[["0.4000", "5.00"], ["0.4800", "20.00"]], no_dollars_fp=[["0.5100", "30.00"]])
        for raw in ws:
            m = json.loads(raw); log.append(m); p = m["params"]
            if m["cmd"] == "subscribe":
                ws.send(json.dumps({"id": m["id"], "type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 7}}))
                for t in p["market_tickers"]: snap(t)
                send("orderbook_delta", market_ticker="A", price_dollars="0.4800", delta_fp="-20.00", side="yes")
                send("orderbook_delta", market_ticker="A", price_dollars="0.5200", delta_fp="8.00", side="no")
            elif p["action"] == "add_markets":
                assert p["sids"] == [7]; snap(p["market_tickers"][0])
                if len(conns) == 1:
                    n[0] += 1      # a message goes missing
                    send("orderbook_delta", market_ticker="A", price_dollars="0.4100", delta_fp="1.00", side="yes")
    s, url = ws_server(h)
    st = BookStream(Signer("id", pem(ed25519.Ed25519PrivateKey.generate())), url)
    st.watch("A"); st.start()
    assert until(lambda: st.book("A") == M.Book(.40, 5, .48, 8))
    st.watch("B")
    assert until(lambda: len(conns) == 2 and st.book("A") and st.book("B"))   # gap: reconnected with both
    assert sorted(log[-1]["params"]["market_tickers"]) == ["A", "B"]
    st.heard -= 10; assert st.book("A") is None                                # silence: not trusted
    st.stopped.set(); s.shutdown()


def test_trade_tapes():
    from stream import CoinbaseTape, KrakenTape
    def cb(ws):
        assert json.loads(ws.recv())["product_ids"] == ["BTC-USD"]
        for m in ({"type": "subscriptions"}, {"type": "last_match", "product_id": "BTC-USD", "side": "sell", "price": "1", "size": "1"},
                  {"type": "match", "product_id": "BTC-USD", "side": "sell", "price": "100", "size": "2"},
                  {"type": "match", "product_id": "BTC-USD", "side": "buy", "price": "99", "size": "1"}): ws.send(json.dumps(m))
        time.sleep(2)
    def kr(ws):
        ws.recv(); ws.send(json.dumps({"method": "subscribe", "success": True}))
        ws.send(json.dumps({"channel": "trade", "type": "update", "data": [{"symbol": "BTC/USD", "side": "buy", "price": 10.0, "qty": 3.0}]}))
        time.sleep(2)
    for cls, h, want in ((CoinbaseTape, cb, (200, 99, 99)), (KrakenTape, kr, (30, 0, 10))):
        s, url = ws_server(h); t = cls(["BTC"]); assert t.collect("BTC") is None
        t.url = url; t.start()
        assert until(lambda: t.up and sum(x[0] + x[1] for x in t.sums.values()) >= want[0] + want[1])
        assert t.collect("BTC") == want and t.collect("BTC") == (0, 0, None)
        t.stopped.set(); s.shutdown()


def test_recorder_and_export(tmp_path):
    import recorder as R, shutil, zipfile
    s = Sim(tmp_path); s.bot.step("KXBTC15M")
    class T:
        stopped = threading.Event()
        def collect(self, c): return 5.4, 2.2, 100.123
    r = R.Recorder(s.bot, tmp_path / "recorder.db", threading.Event(), [T(), T()])
    rows = r.rows(s.now); assert len(rows) == 1 and len(rows[0]) == len(R.COLS)
    d = dict(zip(R.COLS, rows[0]))
    assert d["coin"] == "BTC" and d["cb_buy"] == 5 and d["kr_price"] == 100.123 and 0 < d["up"] < 1 and d["model"] is not None
    db = R.open_db(tmp_path / "recorder.db")
    with db: db.executemany(f"INSERT INTO seen VALUES({','.join('?' * len(R.COLS))})", rows)
    db.close()
    assert R.summary(tmp_path / "recorder.db")[0] == 1
    shutil.copy(B.HERE / "config.toml", tmp_path); (tmp_path / ".env").write_text("KALSHI_KEY_ID=secret")
    s.store.db.close(); R.export(tmp_path, next(tmp_path.glob("paper*.db")), tmp_path / "o.zip")
    z = zipfile.ZipFile(tmp_path / "o.zip")
    assert set(z.namelist()) == {"seen.csv", "trades.csv", "forecasts.csv", "early_test.csv", "config.toml"}
    assert z.read("seen.csv").decode().splitlines()[0] == ",".join(R.COLS)


# ---------- 6.1 ----------
def test_favorites_only():
    b = M.Book(.75, 100, .76, 100)                      # the real XRP case: Down at 25c, bot's odds of Up 65%
    s, _ = M.find_signal(.65, b, CFG, .07)
    assert s.side == "no" and s.price == pytest.approx(.25) and s.odds == pytest.approx(.35)
    fav = dict(CFG, favorites_only=True)
    assert M.find_signal(.65, b, fav, .07) == (None, "skipped a long shot")
    assert M.find_signal(.90, b, fav, .07)[0].side == "yes"
    assert M.find_signal(.40, M.Book(.49, 9, .50, 9), fav, .07)[0].side == "no"
    rng = random.Random(5)
    for _ in range(3000):
        m, bid = rng.random(), rng.randint(5, 93) / 100
        s, _ = M.find_signal(m, M.Book(bid, 9, round(bid + .01, 2), 9), fav, .07)
        assert not s or s.odds > .5


def test_old_database_and_settings_upgrade(tmp_path):
    import shutil, sqlite3, tomllib
    A = app_module()
    db = sqlite3.connect(tmp_path / "t.db")
    db.execute("CREATE TABLE trades(id INTEGER PRIMARY KEY, mode TEXT, ts REAL, ticker TEXT, side TEXT, count REAL, "
               "price REAL, fee REAL, p_win REAL, edge REAL, status TEXT, pnl REAL)")
    db.execute("INSERT INTO trades VALUES(1,'live',1,'A','no',1,.25,.02,.31,.05,'open',NULL)"); db.commit(); db.close()
    for _ in range(2): st = Store(tmp_path / "t.db")
    assert st.recent("live")[0]["odds"] is None
    st.begin("live", "B", "no", 1, .25, .02, .31, .05, .35)
    assert st.recent("live")[0]["odds"] == .35 and len(st.recent("live")) == 2
    f = tmp_path / "config.toml"; shutil.copy(B.HERE / "config.toml", f)
    f.write_text("\n".join(l for l in f.read_text().splitlines() if not l.startswith("favorites_only")))
    raw = {x[0]: A.shown(CFG, x) for x in A.MONEY + A.TRADING}
    A.save_config(f, A.parse_settings(raw, ["BTC"], True)); assert tomllib.loads(f.read_text())["favorites_only"] is True
    A.save_config(f, A.parse_settings(raw, ["BTC"], False)); assert tomllib.loads(f.read_text())["favorites_only"] is False


def test_decimal_version_names():
    import update as U
    assert U.name({"version": 7, "name": "6.1"}) == "6.1" and U.name({"version": 7}) == "7"
    assert U.name({"version": 7, "name": "<evil>"}) == "7"


def test_jumpiness_follows_the_market_down():
    """An early burst must not keep long shots looking cheap after things calm down."""
    rng, x, ticks = random.Random(8), 1e5, []
    for t in range(1800):
        x *= math.exp((1.2e-4 if t < 900 else 4e-5) * rng.gauss(0, 1)); ticks.append((t, x))
    old = M.volatility(ticks, 1800, 1800, half_life=1e9)
    new = M.volatility(ticks, 1800, 1800)
    assert old > 7.5e-5 and new == pytest.approx(4e-5, rel=.35) and new < old * .7


def test_old_config_multiplier_is_ignored(tmp_path):
    a, b = Sim(tmp_path, seed=3), Sim(tmp_path, seed=3, mode="live")
    b.bot.cfg = dict(b.bot.cfg, vol_multiplier=5.0)
    for s in (a, b): s.sleep(300)
    assert a.bot.fair("KXBTC15M", a.bot.current("KXBTC15M")) == b.bot.fair("KXBTC15M", b.bot.current("KXBTC15M"))
