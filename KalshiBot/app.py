"""Desktop app for the Kalshi 15-minute bot."""
import ctypes
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import bot as core
import recorder
import update
from exchange import Kalshi
from feed import IndexFeed, ProxyFeed
from start import find_key
from store import GATE_T, GATE_TRADES, Store
from stream import BookStream, TradeStream

HERE = core.HERE
VERSION = "7.2"
BUILD = 11   # goes up by one every release; this is what the updater compares
WIN = sys.platform == "win32"
FONT = "Segoe UI" if WIN else "Liberation Sans"
BG, PANEL, LINE, FIELD = "#15181d", "#1e2229", "#313742", "#282d36"
TEXT, MUTED = "#eceef1", "#a3abb8"
GREEN, RED, AMBER, BLUE = "#4cc38a", "#f07167", "#f2b84b", "#6cb6ff"
COINS = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana", "XRP": "XRP", "DOGE": "Dogecoin", "ZEC": "Zcash"}

# key, label, help, unit, scale (shown value = saved value x scale), lowest, highest
MONEY = [
    ("max_risk_per_trade", "Most to risk per window", "The most one 15-minute window can lose.", "$", 1, 0.5, 1000),
    ("max_daily_loss", "Stop for the day after losing", "Real money only.", "$", 1, 0.5, 5000),
    ("max_total_loss", "Stop completely after losing", "Real money only. Counts every live trade so far.", "$", 1, 0.5, 20000),
    ("bankroll", "Money the bot plans with", "Bets are sized from this, or from your balance if that's lower.", "$", 1, 1, 100000),
    ("kelly_fraction", "How bold to bet", "Share of the suggested bet it really uses. Higher means bigger swings. 10% is cautious.", "%", 100, 1, 50),
]
TRADING = [
    ("min_edge", "Smallest profit worth trading for", "Expected profit per contract, after fees. Lower means more trades, but weaker ones.", "¢", 100, 0.5, 20),
    ("model_weight", "Trust in the bot's own estimate", "The rest of the weight goes to the market's price.", "%", 100, 5, 100),
    ("min_price", "Lowest price to buy at", "Cheap contracts rarely win.", "¢", 100, 1, 50),
    ("max_price", "Highest price to buy at", "One loss on an expensive contract wipes out many wins.", "¢", 100, 50, 99),
]


def dollars(x, sign=False):
    s = f"${abs(x):,.2f}"
    return ("-" if x < -0.004 else "+" if sign and x > 0.004 else "") + s


def shown(cfg, field):
    return f"{cfg[field[0]] * field[4]:g}"


def parse_settings(raw, coins, favorites=False, wait_real=False):
    """Turns what was typed into config values. Raises ValueError with a readable reason."""
    out = {}
    for key, label, _, unit, scale, lo, hi in MONEY + TRADING:
        try:
            v = float(raw[key].strip().strip("$%¢").replace(",", ""))
        except ValueError:
            raise ValueError(f"\"{label}\" needs a number.") from None
        if not lo <= v <= hi:
            raise ValueError(f"\"{label}\" must be between {lo:g} and {hi:g}.")
        out[key] = round(v / scale, 6)
    if not out["max_risk_per_trade"] <= out["max_daily_loss"] <= out["max_total_loss"]:
        raise ValueError("The window limit can't be above the daily limit, "
                         "and the daily limit can't be above the total limit.")
    if not coins:
        raise ValueError("Pick at least one coin.")
    out["series"] = [f"KX{c}15M" for c in coins]
    out["favorites_only"] = bool(favorites)
    out["wait_real"] = bool(wait_real)
    return out


def save_config(path, values):
    """Changes values in config.toml and keeps its comments."""
    text = path.read_text(encoding="utf-8")
    for k, v in values.items():
        new = "[" + ", ".join(f'"{x}"' for x in v) + "]" if isinstance(v, list) else \
            str(v).lower() if isinstance(v, bool) else str(v)
        text, n = re.subn(rf"(?m)^{k}\s*=\s*(\[[^\]]*\]|[^\s#]+)", lambda m: f"{k} = {new}", text)
        if n == 0:
            text += f"\n{k} = {new}\n"
        elif n > 1:
            raise ValueError(f"config.toml has more than one line for {k}.")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def import_old(old, new):
    """Copies the key, settings and trade history from an earlier copy of the bot."""
    if old.resolve() == new.resolve():
        raise ValueError("That's the folder this app is already in.")
    if not (old / ".env").exists() and (old / "kalshi15" / ".env").exists():
        old = old / "kalshi15"
    if not (old / ".env").exists():
        raise ValueError("No saved key in that folder. Pick the bot folder you used before, like KalshiBot3.")
    env = (old / ".env").read_text(encoding="utf-8")
    m = re.search(r"(?m)^KALSHI_KEY_FILE=(.+)$", env)
    key = old / (m.group(1).strip() if m else "kalshi_private_key.pem")
    if not key.exists():
        raise ValueError(f"The key file {key.name} is missing from that folder.")
    if (old / "trades.db").exists():
        shutil.copy2(old / "trades.db", new / "trades.db")
    if (old / "recorder.db").exists():
        shutil.copy2(old / "recorder.db", new / "recorder.db")
    if (old / "config.toml").exists():
        shutil.copy2(old / "config.toml", new / "config.toml")
    if key.resolve() != (new / key.name).resolve():
        shutil.copy2(key, new / key.name)
    shutil.copy2(old / ".env", new / ".env")


class QueueLog(logging.Handler):
    def __init__(self, q):
        super().__init__()
        self.q = q

    def emit(self, record):
        self.q.put(("log", time.strftime("%H:%M:%S", time.localtime(record.created)),
                    record.getMessage(), record.levelno))


class Worker(threading.Thread):
    """Runs the bot off the window's thread. The window only reads bot.state and the queue."""

    def __init__(self, mode, q, seed=None):
        super().__init__(daemon=True)
        self.mode, self.q, self.bot, self.feed, self.balance = mode, q, None, None, None
        self.stream = self.trades = None
        self.halt, self.seed = threading.Event(), seed or {}

    def stop(self):
        self.halt.set()
        if self.bot:
            self.bot.stop.set()

    def run(self):
        lock, error = None, None
        try:
            if WIN:  # keeps the PC awake until this thread ends
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
            cfg = core.load_config()
            signer = core.load_signer()
            if self.mode == "live":
                if not signer:
                    raise SystemExit("Add your Kalshi key on the Account page first.")
                lock = core.claim_live()
            api = Kalshi(signer)
            self.feed = IndexFeed(cfg["series"], signer) if signer else ProxyFeed(cfg["series"])
            for s in cfg["series"]:  # after a settings restart, keep the prices already collected
                for t, p in self.seed.get(s, []):
                    self.feed.add(s, t, p)
            self.feed.start()
            self.stream = BookStream(signer).start() if signer else None
            self.trades = TradeStream(signer).start() if signer and self.mode == "paper" else None
            b = core.Bot(self.mode, cfg, api, self.feed, Store(HERE / cfg["database"]), stream=self.stream,
                         trades=self.trades)
            b.stop = self.halt
            b.setup()
            try:
                recorder.backfill(HERE / "recorder.db", b.store, cfg)
            except Exception:
                logging.getLogger("bot").exception("couldn't fill in earlier skipped windows")
            if signer:
                threading.Thread(target=self.watch_balance, args=(api.signer,), daemon=True).start()
            self.bot = b
            recorder.Recorder(b, HERE / "recorder.db", self.halt).start()
            logging.getLogger("bot").info("Started trading %s.",
                                          "REAL money" if self.mode == "live" else "practice money")
            b.run()
        except SystemExit as e:
            error = str(e)
        except Exception as e:
            logging.getLogger("bot").exception("stopped by an error")
            error = f"{type(e).__name__}: {e}"
        finally:
            self.halt.set()   # also ends the recorder and the balance check
            for f in (self.feed, self.stream, self.trades):
                if f:
                    f.stopped.set()
            if lock:
                lock.close()
            self.q.put(("stopped", error))

    def watch_balance(self, signer):
        api = Kalshi(signer)  # own connection, so it never shares one with the trading thread
        while not self.halt.is_set():
            try:
                total, shards = api.balances()
                self.balance = total, core.spendable(total, shards, core.CRYPTO_SHARD)
            except Exception:
                pass
            self.halt.wait(30)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Kalshi 15-Minute Bot - Version {VERSION}")
        self.k = max(1.0, self.winfo_fpixels("1i") / 96) if WIN else 1.0
        w, h = self.px(1080), self.px(740)
        w, h = min(w, self.winfo_screenwidth() - 40), min(h, self.winfo_screenheight() - 90)
        self.geometry(f"{w}x{h}+{(self.winfo_screenwidth() - w) // 2}+{(self.winfo_screenheight() - h) // 3}")
        self.minsize(min(w, self.px(900)), min(h, self.px(600)))
        self.configure(bg=BG)
        if WIN and (HERE / "icon.ico").exists():
            self.iconbitmap(default=str(HERE / "icon.ico"))
        self.q, self.worker, self.mode = queue.Queue(), None, tk.StringVar(value="paper")
        self.cfg = core.load_config()
        self.store = Store(HERE / self.cfg["database"])
        self.closing = self.restart = False
        self.update_info, self.updating = None, False
        lg = logging.getLogger("bot")
        lg.setLevel(logging.INFO)
        lg.addHandler(QueueLog(self.q))
        fh = logging.FileHandler(HERE / "bot.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s  %(message)s"))
        lg.addHandler(fh)
        self.style()
        self.build()
        self.refresh_history()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.go("Dashboard" if self.key_ready() else "Account")
        self.tick()
        self.after(2000, self.check_updates)

    # ----- look -----
    def px(self, n):
        return round(n * self.k)

    def style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT, borderwidth=0,
                    font=(FONT, 10), rowheight=self.px(30))
        s.configure("Treeview.Heading", background=PANEL, foreground=MUTED, borderwidth=0, relief="flat",
                    font=(FONT, 10), padding=self.px(6))
        s.map("Treeview.Heading", background=[("active", PANEL)])
        s.map("Treeview", background=[("selected", FIELD)], foreground=[("selected", TEXT)])
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Vertical.TScrollbar", background=LINE, troughcolor=PANEL, borderwidth=0,
                    arrowcolor=MUTED, bordercolor=PANEL, lightcolor=LINE, darkcolor=LINE)
        s.map("Vertical.TScrollbar", background=[("disabled", PANEL), ("active", MUTED)])

    def label(self, parent, text="", size=10, color=TEXT, bold=False, **kw):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, anchor="w", justify="left",
                        font=(FONT, size, "bold" if bold else "normal"), **kw)

    def button(self, parent, text, command, bg=FIELD, fg=TEXT, size=10, bold=False):
        return tk.Button(parent, text=text, command=command, bg=bg, fg=fg, relief="flat", bd=0,
                         activebackground=LINE, activeforeground=TEXT, disabledforeground=MUTED,
                         font=(FONT, size, "bold" if bold else "normal"), cursor="hand2",
                         padx=self.px(16), pady=self.px(8), highlightthickness=self.px(1),
                         highlightbackground=bg, highlightcolor=TEXT)

    def panel(self, parent):
        return tk.Frame(parent, bg=PANEL, padx=self.px(18), pady=self.px(14))

    def entry(self, parent, width):
        return tk.Entry(parent, width=width, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat",
                        font=(FONT, 11), highlightthickness=self.px(1), highlightbackground=LINE,
                        highlightcolor=GREEN)

    # ----- layout -----
    def build(self):
        side = tk.Frame(self, bg=PANEL, width=self.px(180))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        self.label(side, "Kalshi Bot", 15, bold=True).pack(anchor="w", padx=self.px(20), pady=self.px(20))
        self.nav, self.pages = {}, {}
        body = tk.Frame(self, bg=BG)
        body.pack(side="left", fill="both", expand=True)
        for name, make in (("Dashboard", self.dashboard), ("Trades", self.trades), ("Skipped", self.skipped), ("Results", self.results),
                           ("Settings", self.settings), ("Account", self.account)):
            b = tk.Button(side, text=name, command=lambda n=name: self.go(n), relief="flat", bd=0, anchor="w",
                          bg=PANEL, fg=MUTED, activebackground=FIELD, activeforeground=TEXT, cursor="hand2",
                          font=(FONT, 11), padx=self.px(20), pady=self.px(10), highlightthickness=0)
            b.pack(fill="x")
            self.nav[name] = b
            page = tk.Frame(body, bg=BG, padx=self.px(24), pady=self.px(20))
            page.place(relwidth=1, relheight=1)
            self.pages[name] = page
            make(page)
        self.label(side, f"Version {VERSION}", 9, MUTED).pack(side="bottom", anchor="w", padx=self.px(20), pady=(0, self.px(14)))
        self.side_status = self.label(side, "Stopped", 10, MUTED)
        self.side_status.pack(side="bottom", anchor="w", padx=self.px(20), pady=(0, self.px(4)))
        self.update_btn = self.button(side, "", self.do_update, bg=GREEN, fg=BG, bold=True)

    def go(self, name):
        self.page = name
        self.pages[name].tkraise()
        for n, b in self.nav.items():
            b.config(bg=FIELD if n == name else PANEL, fg=TEXT if n == name else MUTED)
        if name in ("Trades", "Results"):
            self.refresh_history()
        if name == "Skipped":
            self.show_skipped()
        if name == "Account":
            self.show_recorded()

    def dashboard(self, p):
        top = tk.Frame(p, bg=BG)
        top.pack(fill="x")
        seg = tk.Frame(top, bg=PANEL, padx=self.px(4), pady=self.px(4))
        seg.pack(side="left")
        self.mode_buttons = {}
        for m, text in (("paper", "Practice"), ("live", "Real money")):
            b = tk.Button(seg, text=text, command=lambda m=m: self.set_mode(m), relief="flat", bd=0,
                          font=(FONT, 11), padx=self.px(18), pady=self.px(7), cursor="hand2",
                          highlightthickness=0, disabledforeground=MUTED)
            b.pack(side="left")
            self.mode_buttons[m] = b
        self.start_btn = self.button(top, "Start", self.toggle, size=12, bold=True)
        self.start_btn.pack(side="right")
        self.banner = self.label(top, "", 11, MUTED)
        self.banner.pack(side="left", padx=self.px(18))

        cards = tk.Frame(p, bg=BG)
        cards.pack(fill="x", pady=self.px(16))
        self.cards = {}
        for i, (k, title) in enumerate((("balance", "Kalshi balance"), ("today", "Profit today"),
                                        ("total", "Profit so far"), ("trades", "Finished trades"))):
            c = self.panel(cards)
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else self.px(12), 0))
            cards.columnconfigure(i, weight=1, uniform="c")
            t = self.label(c, title, 10, MUTED)
            t.pack(anchor="w")
            if k == "balance":
                self.balance_title = t
            self.cards[k] = self.label(c, "-", 18, bold=True)
            self.cards[k].pack(anchor="w")

        now = self.panel(p)
        now.pack(fill="both", expand=True)
        head = tk.Frame(now, bg=PANEL)
        head.pack(fill="x")
        self.now_title = self.label(head, "This window", 13, bold=True)
        self.now_title.pack(side="left")
        self.coin_bar = tk.Frame(head, bg=PANEL)
        self.coin_bar.pack(side="right")
        self.now_msg = self.label(now, "Press Start to begin.", 11, MUTED)
        self.now_msg.pack(anchor="w", pady=(self.px(2), self.px(8)))
        nums = tk.Frame(now, bg=PANEL)
        nums.pack(fill="x")
        self.nums = {}
        for i, (k, title) in enumerate((("price", "Price now"), ("strike", "Target"), ("left", "Time left"),
                                        ("up", "Buy Up for"), ("down", "Buy Down for"),
                                        ("model", "Bot's odds of Up"))):
            f = tk.Frame(nums, bg=PANEL)
            f.grid(row=0, column=i, sticky="w")
            nums.columnconfigure(i, weight=1, uniform="n")
            self.label(f, title, 10, MUTED).pack(anchor="w")
            self.nums[k] = self.label(f, "-", 14, bold=True)
            self.nums[k].pack(anchor="w")
        self.chart = tk.Canvas(now, bg=PANEL, highlightthickness=0, height=self.px(130))
        self.chart.pack(fill="both", expand=True, pady=(self.px(10), 0))

        logbox = self.panel(p)
        logbox.pack(fill="x", pady=(self.px(16), 0))
        self.label(logbox, "Activity", 13, bold=True).pack(anchor="w", pady=(0, self.px(4)))
        self.logtext = tk.Text(logbox, height=7, bg=PANEL, fg=MUTED, relief="flat", bd=0, wrap="word",
                               font=(FONT, 10), highlightthickness=0, state="disabled", padx=0)
        self.logtext.pack(fill="x")
        for tag, color in (("buy", BLUE), ("won", GREEN), ("lost", RED)):
            self.logtext.tag_config(tag, foreground=color, font=(FONT, 10, "bold"))
        self.logtext.tag_config("bad", foreground=AMBER)
        self.coin, self.coin_btns = None, {}
        self.set_mode("paper")

    def trades(self, p):
        self.trades_title = self.label(p, "", 16, bold=True)
        self.trades_title.pack(anchor="w", pady=(0, self.px(12)))
        box = tk.Frame(p, bg=PANEL)
        box.pack(fill="both", expand=True)
        cols = (("when", "Time", 122), ("coin", "Coin", 55), ("side", "Bet", 55), ("how", "Bought by", 75), ("count", "Contracts", 78),
                ("price", "Price", 55), ("cost", "Cost with fee", 100), ("odds", "Bot's odds", 80), ("status", "   Status", 115),
                ("pnl", "Profit", 80))
        self.table = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", selectmode="browse")
        for c, title, w in cols:
            right = c in ("count", "price", "cost", "odds", "pnl")
            self.table.heading(c, text=title, anchor="e" if right else "w")
            self.table.column(c, width=self.px(w), anchor="e" if right else "w")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.tag_configure("win", foreground=GREEN)
        self.table.tag_configure("loss", foreground=RED)
        self.no_trades = self.label(box, "No trades yet. They'll show up here as the bot makes them.", 11, MUTED)

    def skipped(self, p):
        self.label(p, "Windows it skipped", 16, bold=True).pack(anchor="w", pady=(0, self.px(12)))
        q = self.panel(p)
        q.pack(fill="x", pady=(0, self.px(14)))
        self.label(q, "What if it had bought the favorite anyway?", 13, bold=True).pack(anchor="w")
        self.skip_msg = self.label(q, "", 10, MUTED, wraplength=self.px(800))
        self.skip_msg.pack(anchor="w", pady=(self.px(2), self.px(6)))
        row = tk.Frame(q, bg=PANEL)
        row.pack(fill="x")
        self.skip_cells = {}
        for i, title in enumerate(("", "Windows", "Won", "Needed", "Per contract", "One contract each")):
            row.columnconfigure(i, weight=1, uniform="s")
            self.label(row, title, 10, MUTED).grid(row=0, column=i, sticky="w")
        for r, (k, title) in enumerate(((300, "5 min left"), (120, "2 min left"), ("sure", "2 min left, 90¢+")), 1):
            self.label(row, title, 11).grid(row=r, column=0, sticky="w")
            self.skip_cells[k] = [self.label(row, "-", 11, bold=True) for _ in range(5)]
            for i, l in enumerate(self.skip_cells[k], 1):
                l.grid(row=r, column=i, sticky="w", pady=self.px(2))
        box = tk.Frame(p, bg=PANEL)
        box.pack(fill="both", expand=True)
        cols = (("when", "Ended", 120), ("coin", "Coin", 45), ("p5", "Up / Down, 5 min", 118), ("odds", "Bot on Up", 74),
                ("why", "Why it passed", 190), ("p2", "2 min left", 108), ("end", "Result", 58), ("pnl", "Favorite", 90))
        self.skips = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", selectmode="browse")
        for c, title, w in cols:
            right = c == "pnl"
            self.skips.heading(c, text=title, anchor="e" if right else "w")
            self.skips.column(c, width=self.px(w), anchor="e" if right else "w")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.skips.yview)
        self.skips.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.skips.pack(side="left", fill="both", expand=True)
        self.skips.tag_configure("win", foreground=GREEN)
        self.skips.tag_configure("loss", foreground=RED)

    @staticmethod
    def favorite(look, result):
        """(price of the favorite, did it win, profit per contract after the fee) at that moment."""
        up = look["up"] >= look["down"]
        price = look["up"] if up else look["down"]
        if not 0 < price < 1:
            return None
        won = (result if up else 1 - result) > 0.5
        return price, won, won - price - 0.07 * price * (1 - price)

    def why(self, look):
        w = look["why"] or ""
        m = re.match(r"edge ([+-][\d.]+)c", w)
        if m:
            v = float(m.group(1))
            return f"Would lose on avg. ({v:+.1f}¢)" if v < 0 else f"Too little profit ({v:+.1f}¢)"
        if w == "price out of range":
            hi = self.cfg["max_price"]
            return f"Favorite over {hi * 100:.0f}¢" if max(look["up"], look["down"]) > hi else "Price outside your range"
        return {"skipped a long shot": "Only liked the long shot", "spread too wide": "Price gap too wide",
                "model far from market": "Odds too far apart", "building price history": "Still warming up",
                "wanted to buy": "Liked it, but price moved",
                "signal, but too small to trade within limits": "Bet too small to place"}.get(
                    w, w[:1].upper() + w[1:])

    def show_skipped(self):
        rows = self.store.skipped()
        sums = {300: [], 120: [], "sure": []}
        self.skips.delete(*self.skips.get_children())
        for w in rows:
            a, b, res = w.get(300), w.get(120), w["result"]
            tag, pnl, end = (), "", "Waiting"
            if res is not None:
                end = "Up" if res > 0.5 else "Down"
                for k, look in ((300, a), (120, b)):
                    f = self.favorite(look, res) if look else None
                    if f:
                        sums[k].append(f)
                        if k == 120 and f[0] >= 0.9:
                            sums["sure"].append(f)
                f = self.favorite(a or b, res)
                if f:
                    tag, pnl = ("win" if f[1] else "loss",), f"{'won' if f[1] else 'lost'} {abs(f[2]) * 100:.1f}¢"
            c = re.match(r"KX([A-Z]+)15M", w["ticker"])
            pair = lambda x: f"{x['up'] * 100:.3g}¢ / {x['down'] * 100:.3g}¢" if x else "-"
            look = a or b
            self.skips.insert("", "end", tags=tag, values=(
                datetime.fromtimestamp(w["close"]).strftime("%b %d, %I:%M %p").replace(" 0", " "),
                c.group(1) if c else w["ticker"], pair(a),
                f"{look['model']:.0%}" if look["model"] is not None else "-", self.why(look), pair(b), end, pnl))
        for k, cells in self.skip_cells.items():
            s, n = sums[k], len(sums[k])
            each = sum(x[2] for x in s) / n if n else 0
            vals = ("0", "-", "-", "-", "-") if not n else (
                str(n), f"{sum(x[1] for x in s) / n:.1%}", f"{sum(x[1] - x[2] for x in s) / n:.1%}",
                f"{each * 100:+.1f}¢", dollars(each * n, True))
            for i, (l, v) in enumerate(zip(cells, vals)):
                l.config(text=v, fg=(GREEN if each > 0 else RED) if n and i >= 3 else TEXT)
        n = len(sums[120]) or len(sums[300])
        self.skip_msg.config(text="Every window with no bet, if you'd bought one contract of the pricier side at the listed price, "
                             "fee included. " + ("Green means skipping cost you money." if n >= 200 else
                             f"Only {n} finished so far, so it can still swing either way. Give it 200."))

    def results(self, p):
        top = tk.Frame(p, bg=BG)
        top.pack(fill="x", pady=(0, self.px(12)))
        self.results_title = self.label(top, "", 16, bold=True)
        self.results_title.pack(side="left")
        self.pick_bar = tk.Frame(top, bg=BG)   # one score per coin
        self.pick_bar.pack(side="right")
        self.pick, self.picks = None, None
        v = self.panel(p)
        v.pack(fill="x")
        self.verdict = self.label(v, "", 13, bold=True)
        self.verdict.pack(anchor="w")
        self.verdict_why = self.label(v, "", 11, MUTED, wraplength=self.px(780))
        self.verdict_why.pack(anchor="w", pady=(self.px(4), 0))
        g = self.panel(p)
        g.pack(fill="x", pady=self.px(16))
        self.res = {}
        for i, (k, title) in enumerate((("pnl", "Profit after fees"), ("fees", "Fees paid"),
                                        ("win", "Win rate"), ("expected", "Win rate it expected"),
                                        ("drawdown", "Worst losing stretch"), ("n", "Finished trades"))):
            f = tk.Frame(g, bg=PANEL)
            f.grid(row=i // 3, column=i % 3, sticky="w", pady=self.px(6))
            g.columnconfigure(i % 3, weight=1, uniform="r")
            self.label(f, title, 10, MUTED).pack(anchor="w")
            self.res[k] = self.label(f, "-", 15, bold=True)
            self.res[k].pack(anchor="w")
        q = self.panel(p)
        q.pack(side="bottom", fill="x", pady=(self.px(16), 0))
        self.label(q, "Two ways to buy", 13, bold=True).pack(anchor="w")
        self.ways_msg = self.label(q, "", 10, MUTED, wraplength=self.px(800))
        self.ways_msg.pack(anchor="w", pady=(self.px(2), self.px(6)))
        row = tk.Frame(q, bg=PANEL)
        row.pack(fill="x")
        self.ways = {}
        for i, title in enumerate(("", "Bets", "Win rate", "Needed", "Per contract", "Profit")):
            row.columnconfigure(i, weight=1, uniform="w")
            self.label(row, title, 10, MUTED).grid(row=0, column=i, sticky="w")
        for r, (k, title) in enumerate((("take", "Listed price"), ("wait", "Waiting offers")), 1):
            self.label(row, title, 11).grid(row=r, column=0, sticky="w")
            self.ways[k] = [self.label(row, "-", 11, bold=True) for _ in range(5)]
            for i, l in enumerate(self.ways[k], 1):
                l.grid(row=r, column=i, sticky="w", pady=self.px(2))
        e = self.panel(p)
        e.pack(fill="both", expand=True)
        self.label(e, "Profit over time", 13, bold=True).pack(anchor="w")
        self.curve = tk.Canvas(e, bg=PANEL, highlightthickness=0, height=self.px(80))
        self.curve.pack(fill="both", expand=True, pady=(self.px(8), 0))
        self.curve.bind("<Configure>", lambda _: self.draw_curve())

    def settings(self, p):
        foot = tk.Frame(p, bg=BG)
        foot.pack(side="bottom", fill="x", pady=(self.px(10), 0))
        self.button(foot, "Save settings", self.save, bg=GREEN, fg=BG, bold=True).pack(side="left")
        self.saved = self.label(foot, "", 10, MUTED, wraplength=self.px(560))
        self.saved.pack(side="left", padx=self.px(14))
        outer = tk.Canvas(p, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(p, orient="vertical", command=outer.yview)
        sb.pack(side="right", fill="y")
        outer.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(outer, bg=BG)
        win = outer.create_window(0, 0, window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _: outer.configure(scrollregion=outer.bbox("all")))
        outer.bind("<Configure>", lambda e: outer.itemconfig(win, width=e.width - self.px(12)))
        outer.configure(yscrollcommand=sb.set)

        def wheel(e):
            if self.page == "Settings" and inner.winfo_height() > outer.winfo_height():
                outer.yview_scroll(-1 if e.delta > 0 or e.num == 4 else 1, "units")
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.bind_all(ev, wheel, add="+")
        self.fields, self.coins = {}, {}
        box = self.panel(inner)
        box.pack(fill="x", pady=(0, self.px(14)))
        self.label(box, "Coins to trade", 13, bold=True).pack(anchor="w")
        self.label(box, "Bitcoin has the most buyers and sellers, so it's the best place to start.",
                   10, MUTED).pack(anchor="w", pady=(0, self.px(6)))
        row = tk.Frame(box, bg=PANEL)
        row.pack(anchor="w")
        for c, name in COINS.items():
            v = self.coins[c] = tk.BooleanVar(value=f"KX{c}15M" in self.cfg["series"])
            tk.Checkbutton(row, text=name, variable=v, command=self.unsaved, bg=PANEL, fg=TEXT, selectcolor=FIELD, font=(FONT, 11),
                           activebackground=PANEL, activeforeground=TEXT, highlightthickness=0, bd=0,
                           cursor="hand2").pack(side="left", padx=(0, self.px(18)))
        for title, group in (("Money limits", MONEY), ("When to trade", TRADING)):
            box = self.panel(inner)
            box.pack(fill="x", pady=(0, self.px(14)))
            box.columnconfigure(0, weight=1)
            self.label(box, title, 13, bold=True).grid(row=0, column=0, sticky="w", pady=(0, self.px(4)))
            for i, f in enumerate(group, 1):
                t = tk.Frame(box, bg=PANEL)
                t.grid(row=i, column=0, sticky="w", pady=self.px(5))
                self.label(t, f[1], 11).pack(anchor="w")
                self.label(t, f[2], 10, MUTED).pack(anchor="w")
                self.label(box, "$" if f[3] == "$" else "", 11, MUTED).grid(row=i, column=1, padx=self.px(4))
                e = self.entry(box, 8)
                e.config(justify="right")
                e.insert(0, shown(self.cfg, f))
                e.grid(row=i, column=2, ipady=self.px(5))
                self.label(box, "" if f[3] == "$" else f[3], 11, MUTED, width=2).grid(row=i, column=3, padx=self.px(4))
                e.bind("<KeyRelease>", self.unsaved)
                self.fields[f[0]] = e
            if group is TRADING:
                self.favorites = tk.BooleanVar(value=bool(self.cfg.get("favorites_only")))
                t = tk.Frame(box, bg=PANEL)
                t.grid(row=len(group) + 1, column=0, columnspan=4, sticky="w", pady=self.px(5))
                tk.Checkbutton(t, text="Only bet on the side the bot thinks is more likely", variable=self.favorites,
                               command=self.unsaved, bg=PANEL, fg=TEXT, selectcolor=FIELD, font=(FONT, 11),
                               activebackground=PANEL, activeforeground=TEXT, highlightthickness=0, bd=0, padx=0,
                               cursor="hand2").pack(anchor="w")
                self.label(t, "Skips long shots, even cheap ones. Fewer bets, and it loses less often.",
                           10, MUTED).pack(anchor="w")
        box = self.panel(inner)
        box.pack(fill="x", pady=(0, self.px(14)))
        self.label(box, "Waiting offers", 13, bold=True).pack(anchor="w", pady=(0, self.px(4)))
        self.wait_real = tk.BooleanVar(value=bool(self.cfg.get("wait_real")))
        tk.Checkbutton(box, text="Use waiting offers with real money", variable=self.wait_real, command=self.unsaved,
                       bg=PANEL, fg=TEXT, selectcolor=FIELD, font=(FONT, 11), activebackground=PANEL,
                       activeforeground=TEXT, highlightthickness=0, bd=0, padx=0, cursor="hand2").pack(anchor="w")
        self.label(box, "Real money then makes offers and waits for someone to take them, instead of buying at the listed "
                        "price. It only offers on the likelier side, at 6¢ or more of value. Practice always tests both.",
                   10, MUTED, wraplength=self.px(700)).pack(anchor="w")

    def account(self, p):
        self.label(p, "Kalshi account", 16, bold=True).pack(anchor="w", pady=(0, self.px(12)))
        self.old_box = self.panel(p)
        self.label(self.old_box, "Used the earlier version?", 13, bold=True).pack(anchor="w")
        self.label(self.old_box, "Pick the folder you used before (like KalshiBot3) to bring over your key, settings and trade history.",
                   10, MUTED).pack(anchor="w", pady=(0, self.px(8)))
        self.button(self.old_box, "Choose old folder", self.import_folder, bg=GREEN, fg=BG, bold=True).pack(anchor="w")
        box = self.key_box = self.panel(p)
        box.pack(fill="x", pady=(0, self.px(14)))
        self.label(box, "API key", 13, bold=True).pack(anchor="w")
        self.label(box, "Create one on kalshi.com in your account settings. It needs permission to trade. "
                        "It stays on this PC.", 10, MUTED).pack(anchor="w", pady=(0, self.px(10)))
        self.label(box, "Key ID", 10, MUTED).pack(anchor="w")
        self.key_id = self.entry(box, 46)
        self.key_id.config(show="•")
        self.key_id.pack(anchor="w", ipady=self.px(6), pady=(self.px(2), self.px(10)))
        self.label(box, "Private key file", 10, MUTED).pack(anchor="w")
        row = tk.Frame(box, bg=PANEL)
        row.pack(anchor="w", pady=(self.px(2), self.px(12)))
        self.button(row, "Choose file", self.pick_key).pack(side="left")
        self.key_name = self.label(row, "", 10, MUTED)
        self.key_name.pack(side="left", padx=self.px(12))
        row = tk.Frame(box, bg=PANEL)
        row.pack(anchor="w")
        self.test_btn = self.button(row, "Save and test", self.save_key, bg=FIELD, bold=True)
        self.test_btn.pack(side="left")
        self.key_msg = self.label(row, "", 10, MUTED, wraplength=self.px(540))
        self.key_msg.pack(side="left", padx=self.px(12))
        d = self.panel(p)
        d.pack(fill="x", pady=(0, self.px(14)))
        self.label(d, "Updates", 13, bold=True).pack(anchor="w")
        row = tk.Frame(d, bg=PANEL)
        row.pack(anchor="w", pady=(self.px(8), 0))
        self.button(row, "Check for updates", lambda: self.check_updates(True)).pack(side="left")
        self.upd_msg = self.label(row, f"You have version {VERSION}.", 10, MUTED, wraplength=self.px(540))
        self.upd_msg.pack(side="left", padx=self.px(12))
        d = self.panel(p)
        d.pack(fill="x", pady=(0, self.px(14)))
        self.label(d, "Recorded data", 13, bold=True).pack(anchor="w")
        self.rec_msg = self.label(d, "", 10, MUTED, wraplength=self.px(780))
        self.rec_msg.pack(anchor="w", pady=(self.px(2), 0))
        row = tk.Frame(d, bg=PANEL)
        row.pack(anchor="w", pady=(self.px(8), 0))
        self.export_btn = self.button(row, "Save a copy", self.export_data)
        self.export_btn.pack(side="left")
        self.exp_msg = self.label(row, "", 10, MUTED, wraplength=self.px(540))
        self.exp_msg.pack(side="left", padx=self.px(12))
        if WIN:
            d = self.panel(p)
            d.pack(fill="x")
            self.label(d, "Desktop icon", 13, bold=True).pack(anchor="w")
            row = tk.Frame(d, bg=PANEL)
            row.pack(anchor="w", pady=(self.px(8), 0))
            self.button(row, "Add icon to desktop", self.shortcut).pack(side="left")
            self.icon_msg = self.label(row, "", 10, MUTED)
            self.icon_msg.pack(side="left", padx=self.px(12))
        self.key_path = None
        self.load_key()

    # ----- account -----
    def key_ready(self):
        try:
            return core.load_signer() is not None
        except (SystemExit, Exception):
            return False

    def load_key(self):
        env = (HERE / ".env").read_text(encoding="utf-8") if (HERE / ".env").exists() else ""
        kid = re.search(r"(?m)^KALSHI_KEY_ID=(.*)$", env)
        self.key_id.delete(0, "end")
        self.key_id.insert(0, kid.group(1).strip() if kid else "")
        f = re.search(r"(?m)^KALSHI_KEY_FILE=(.+)$", env)
        path = HERE / f.group(1).strip() if f else find_key(HERE)
        self.key_path = path if path and path.exists() else None
        self.key_name.config(text=self.key_path.name if self.key_path else "No file chosen")
        if self.key_ready():
            self.old_box.pack_forget()
            self.key_msg.config(text="Key saved.", fg=MUTED)
        else:
            self.old_box.pack(fill="x", pady=(0, self.px(14)), before=self.key_box)

    def pick_key(self):
        f = filedialog.askopenfilename(title="Choose your Kalshi private key", parent=self,
                                       filetypes=[("Key files", "*.key *.pem *.txt"), ("All files", "*.*")])
        if f:
            self.key_path = Path(f)
            self.key_name.config(text=self.key_path.name)

    def import_folder(self):
        f = filedialog.askdirectory(title="Choose the bot folder you used before", parent=self)
        if not f:
            return
        if self.running():
            return messagebox.showinfo("Bot is running", "Stop the bot first.", parent=self)
        self.store.db.close()  # Windows won't replace a file that is open
        try:
            import_old(Path(f), HERE)
        except (ValueError, OSError) as e:
            messagebox.showerror("Couldn't bring it over", str(e), parent=self)
            return
        finally:
            self.reload_config()
        for x in MONEY + TRADING:
            self.fields[x[0]].delete(0, "end")
            self.fields[x[0]].insert(0, shown(self.cfg, x))
        for c, v in self.coins.items():
            v.set(f"KX{c}15M" in self.cfg["series"])
        self.favorites.set(bool(self.cfg.get("favorites_only")))
        self.wait_real.set(bool(self.cfg.get("wait_real")))
        self.load_key()
        self.test_key()

    def save_key(self):
        if self.running():
            return self.key_msg.config(text="Stop the bot first.", fg=AMBER)
        kid = self.key_id.get().strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{20,}", kid):
            return self.key_msg.config(text="That doesn't look like a key ID. It's the long code with dashes.", fg=AMBER)
        if not self.key_path or not self.key_path.exists():
            return self.key_msg.config(text="Choose your private key file.", fg=AMBER)
        try:
            core.Signer(kid, self.key_path.read_bytes())
        except Exception:
            return self.key_msg.config(text="That file isn't a private key. It should start with a BEGIN ... "
                                            "PRIVATE KEY line.", fg=AMBER)
        if self.key_path.parent.resolve() != HERE:
            self.key_path = Path(shutil.copy2(self.key_path, HERE / self.key_path.name))
        (HERE / ".env").write_text(f"KALSHI_KEY_ID={kid}\nKALSHI_KEY_FILE={self.key_path.name}\n", encoding="utf-8")
        self.old_box.pack_forget()
        self.test_key()

    def test_key(self):
        self.key_msg.config(text="Checking with Kalshi...", fg=MUTED)
        self.test_btn.config(state="disabled")

        def work():
            try:
                self.q.put(("key", True, f"Connected. Balance {dollars(Kalshi(core.load_signer()).balance())}."))
            except (SystemExit, Exception) as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                self.q.put(("key", False, "Kalshi didn't accept this key. Check that the ID and file belong together."
                            if code in (401, 403) else f"Couldn't check: {str(e)[:160]}"))
        threading.Thread(target=work, daemon=True).start()

    def shortcut(self):
        ps = ("$d=[Environment]::GetFolderPath('Desktop');"
              "$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d 'Kalshi Bot.lnk'));"
              "$s.TargetPath=$env:KB_EXE;$s.Arguments='\"'+$env:KB_APP+'\"';"
              "$s.WorkingDirectory=$env:KB_DIR;$s.IconLocation=$env:KB_ICO;$s.Save()")
        exe = Path(sys.executable).with_name("pythonw.exe")
        env = dict(os.environ, KB_EXE=str(exe if exe.exists() else sys.executable), KB_APP=str(HERE / "app.py"),
                   KB_DIR=str(HERE), KB_ICO=str(HERE / "icon.ico"))
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, check=True, timeout=30,
                           creationflags=0x08000000)
            self.icon_msg.config(text="Done. Look for \"Kalshi Bot\" on your desktop.")
        except Exception:
            self.icon_msg.config(text="Windows didn't allow it. Keep using START instead.")

    # ----- settings -----
    def reload_config(self):
        self.cfg = core.load_config()
        self.store.db.close()  # harmless if already closed
        self.store = Store(HERE / self.cfg["database"])
        self.refresh_history()

    def save(self):
        try:
            vals = parse_settings({k: e.get() for k, e in self.fields.items()},
                                  [c for c, v in self.coins.items() if v.get()], self.favorites.get(), self.wait_real.get())
            save_config(HERE / "config.toml", vals)
        except (ValueError, OSError) as e:
            return self.saved.config(text=str(e), fg=AMBER)
        self.cfg = c = core.load_config()
        self.saved.config(text="Saved.", fg=GREEN)
        if not self.running() or self.worker.halt.is_set():
            return
        coins = ", ".join(COINS.get(s[2:-3], s[2:-3]) for s in c["series"])
        limits = (f"\n\nThis is REAL money. Per window: up to {dollars(c['max_risk_per_trade'])} on each coin. "
                  f"Per day: {dollars(c['max_daily_loss'])}. In total: {dollars(c['max_total_loss'])}."
                  if self.worker.mode == "live" else "")
        if messagebox.askyesno("Use the new settings now?", f"The bot needs a quick restart to use them. "
                               f"It will trade: {coins}.{limits}\n\nRestart now?", parent=self):
            self.restart = True
            self.worker.stop()
            self.paint_mode()
        else:
            self.saved.config(text="Saved, but the bot is still using the old settings until you stop and start it.",
                              fg=AMBER)

    def unsaved(self, *_):
        self.saved.config(text="Not saved yet. Click Save settings to keep your changes.", fg=AMBER)

    # ----- recorded data -----
    def show_recorded(self):
        try:
            n, hours = recorder.summary(HERE / "recorder.db")
        except Exception:
            n, hours = 0, 0
        about = "Prices and exchange buying and selling, saved while the bot runs. Doesn't include your key. "
        self.rec_msg.config(text=about + (f"So far: {hours:,.0f} hours." if hours >= 1 else
                                          "So far: less than an hour." if n else "Nothing recorded yet."))

    def export_data(self):
        f = filedialog.asksaveasfilename(title="Save a copy of the recorded data", parent=self, defaultextension=".zip",
                                         initialfile="KalshiBot-data.zip", filetypes=[("Zip file", "*.zip")])
        if not f:
            return
        self.export_btn.config(state="disabled")
        self.exp_msg.config(text="Saving...", fg=MUTED)

        def work():
            try:
                recorder.export(HERE, HERE / self.cfg["database"], Path(f))
                self.q.put(("exported", True, f"Saved {Path(f).name} ({Path(f).stat().st_size / 1e6:.1f} MB)."))
            except Exception as e:
                self.q.put(("exported", False, f"Couldn't save: {str(e)[:120]}"))
        threading.Thread(target=work, daemon=True).start()

    # ----- updates -----
    def check_updates(self, asked=False):
        if asked:
            self.upd_msg.config(text="Checking...", fg=MUTED)
        else:
            self.after(6 * 3600 * 1000, self.check_updates)

        def work():
            try:
                self.q.put(("update", update.check(BUILD), None, asked))
            except Exception as e:
                self.q.put(("update", None, f"Couldn't check: {str(e)[:120]}", asked))
        threading.Thread(target=work, daemon=True).start()

    def show_update(self, info, error, asked):
        if info:
            self.update_info = info
            self.update_btn.config(text=f"Update to {update.name(info)}")
            self.update_btn.pack(side="bottom", fill="x", padx=self.px(16), pady=(0, self.px(14)))
            self.upd_msg.config(text=f"Version {update.name(info)} is ready. Click the green Update button.", fg=GREEN)
        elif error:
            if asked:
                self.upd_msg.config(text=error, fg=AMBER)
        else:
            self.upd_msg.config(text=f"You have the newest version ({VERSION}).", fg=MUTED)

    def do_update(self):
        i = self.update_info
        if not i or self.updating:
            return
        notes = "\n".join(f"• {str(n)[:200]}" for n in i.get("notes", [])[:8])
        stop = "\n\nThe bot is running and will be stopped. Any open bet stays open until its window ends." \
            if self.running() else ""
        if not messagebox.askyesno(f"Update to version {update.name(i)}?", f"What's new:\n{notes}{stop}\n\n"
                                   "Your key, settings and trades stay as they are. The app will reopen, "
                                   "and you press Start when you're ready.\n\nUpdate now?", parent=self):
            return
        self.updating = True
        self.update_btn.config(text="Updating...", state="disabled")
        if self.running():
            self.worker.stop()   # the install starts once the bot has fully stopped
            self.paint_mode()
        else:
            self.install_update()

    def install_update(self):
        def work():
            try:
                update.install(self.update_info, HERE)
                self.q.put(("installed", None))
            except Exception as e:
                logging.getLogger("bot").exception("update failed")
                self.q.put(("installed", str(e)[:300]))
        threading.Thread(target=work, daemon=True).start()

    def reopen(self):
        """START also installs anything new the update needs, then opens the app."""
        if WIN:
            subprocess.Popen(["cmd", "/c", "START.bat"], cwd=HERE, creationflags=0x00000010)
        else:
            subprocess.Popen([sys.executable, str(HERE / "app.py")], cwd=HERE)
        self.destroy()

    # ----- running -----
    def running(self):
        return self.worker is not None

    def set_mode(self, m):
        self.mode.set(m)
        self.paint_mode()
        self.refresh_history()

    def paint_mode(self):
        on, m = self.running(), self.mode.get()
        for k, b in self.mode_buttons.items():
            sel = k == m
            color = AMBER if k == "live" else TEXT
            b.config(bg=(color if sel else PANEL), fg=(BG if sel else MUTED), state="disabled" if on else "normal",
                     activebackground=color if sel else FIELD, activeforeground=BG if sel else TEXT,
                     disabledforeground=BG if sel else MUTED)
        stopping = on and self.worker.halt.is_set()
        self.start_btn.config(text="Stopping..." if stopping else "Stop" if on else "Start",
                              state="disabled" if stopping else "normal",
                              bg=RED if on else GREEN, fg=BG, highlightbackground=RED if on else GREEN)
        text = ("Trading real money" if m == "live" else "Practicing with pretend money") if on else "Stopped"
        self.banner.config(text=text if on else ("" if m == "paper" else "This will use your Kalshi balance."),
                           fg=AMBER if m == "live" else MUTED)
        if hasattr(self, "side_status"):
            self.side_status.config(text=("Real money" if m == "live" else "Practicing") if on else text, fg=(AMBER if m == "live" else GREEN) if on else MUTED)

    def toggle(self):
        if self.updating:
            return
        if self.running():
            self.worker.stop()
            return self.paint_mode()
        m = self.mode.get()
        if m == "live":
            if not self.key_ready():
                self.go("Account")
                return self.key_msg.config(text="Add your key here before trading real money.", fg=AMBER)
            c = self.cfg
            wait = bool(c.get("wait_real"))
            proven = self.store.stats("paper", "wait" if wait else "take")["pass"]
            if not messagebox.askyesno("Trade real money?", (
                    f"The bot will place real orders on your Kalshi account, "
                    + ("by making offers and waiting" if wait else "buying at the listed price") + ".\n\n"
                    f"Per window: up to {dollars(c['max_risk_per_trade'])}\n"
                    f"Per day: up to {dollars(c['max_daily_loss'])}\n"
                    f"In total: up to {dollars(c['max_total_loss'])}\n\n"
                    + ("Practice results have been positive, but that can fade."
                       if proven else "It hasn't been shown to make money yet.") + "\n\nStart?"),
                    icon="warning", default="no", parent=self):
                return
        self.launch(m)

    def launch(self, mode, seed=None):
        self.worker = Worker(mode, self.q, seed)
        self.worker.start()
        self.coin = None
        self.paint_mode()

    def on_close(self):
        if self.running():
            if not messagebox.askyesno("Close the bot?", "This stops trading. Any open bet stays open until its "
                                       "window ends.\n\nStop and close?", parent=self):
                return
            self.closing = True
            self.worker.stop()
            return self.paint_mode()
        self.destroy()

    def add_log(self, when, msg, level):
        msg = re.sub(r"\bKX([A-Z]+)15M(-\S+)?", r"\1", msg).replace(" | ", ": ")
        tag = ("bad" if level >= logging.WARNING else "buy" if re.search(r"\b(LIVE|PAPER) BUY ", msg) else
               "won" if "settled: WON" in msg else "lost" if "settled: LOST" in msg else "")
        msg = msg.replace("BUY YES", "bet Up").replace("BUY NO", "bet Down").replace("PAPER", "Practice")\
            .replace("LIVE", "Real money").replace(" NO x", " Down x").replace(" YES x", " Up x")
        self.logtext.config(state="normal")
        self.logtext.insert("end", f"{when}   {msg}\n", tag)
        if int(self.logtext.index("end-1c").split(".")[0]) > 500:
            self.logtext.delete("1.0", "100.0")
        self.logtext.see("end")
        self.logtext.config(state="disabled")

    def tick(self):
        """Every half second: read messages from the bot, then repaint."""
        try:
            while True:
                kind, *a = self.q.get_nowait()
                if kind == "log":
                    self.add_log(*a)
                    if re.search(r"BUY|settled", a[1]):
                        self.refresh_history()
                    if self.page == "Skipped" and "new window" in a[1]:
                        self.show_skipped()
                elif kind == "key":
                    self.test_btn.config(state="normal")
                    self.key_msg.config(text=a[1], fg=GREEN if a[0] else AMBER)
                elif kind == "exported":
                    self.export_btn.config(state="normal")
                    self.exp_msg.config(text=a[1], fg=GREEN if a[0] else AMBER)
                elif kind == "update":
                    self.show_update(*a)
                elif kind == "installed":
                    if not a[0]:
                        return self.reopen()
                    self.updating = False
                    self.update_btn.config(text=f"Update to {update.name(self.update_info)}", state="normal")
                    messagebox.showerror("Update didn't install", f"{a[0]}\n\nYou still have version {VERSION}, "
                                         "and it still works.", parent=self)
                elif kind == "stopped":
                    old, self.worker = self.worker, None
                    if self.closing:
                        return self.destroy()
                    if self.updating:
                        self.paint_mode()
                        self.install_update()
                        continue
                    again, self.restart = self.restart and not a[0], False
                    if again:
                        self.add_log(time.strftime("%H:%M:%S"), "Restarting with the new settings.", logging.INFO)
                        self.launch(old.mode, {s: old.feed.ticks(s) for s in old.feed.data} if old.feed else None)
                        continue
                    self.paint_mode()
                    self.refresh_history()
                    if a[0]:
                        self.add_log(time.strftime("%H:%M:%S"), a[0], logging.ERROR)
                        messagebox.showerror("The bot stopped", a[0], parent=self)
                    else:
                        self.add_log(time.strftime("%H:%M:%S"), "Stopped.", logging.INFO)
        except queue.Empty:
            pass
        try:
            self.repaint()
        except tk.TclError:
            raise
        except Exception:
            logging.getLogger("bot").exception("display problem")
        self.after(500, self.tick)

    def repaint(self):
        w = self.worker
        if w and w.balance is not None:
            total, crypto = w.balance
            self.cards["balance"].config(text=dollars(total))
            self.balance_title.config(text=f"Balance ({dollars(crypto)} in crypto)",
                                      fg=AMBER if crypto < 1 else MUTED)
        b = w.bot if w else None
        if not b:
            self.now_title.config(text="This window")
            self.now_msg.config(text="Connecting to Kalshi..." if w else "Press Start to begin.", fg=MUTED)
            for l in self.nums.values():
                l.config(text="-", fg=TEXT)
            self.chart.delete("all")
            for c in self.coin_bar.winfo_children():
                c.destroy()
            self.coin, self.coin_btns = None, {}
            return
        series = b.cfg["series"]
        if self.coin not in series:
            self.coin = series[0]
            for c in self.coin_bar.winfo_children():
                c.destroy()
            self.coin_btns = {}
            for s in series if len(series) > 1 else []:
                cb = self.coin_btns[s] = self.button(self.coin_bar, s[2:-3], lambda s=s: setattr(self, "coin", s))
                cb.config(padx=self.px(10), pady=self.px(5))
                cb.pack(side="left", padx=self.px(3))
        for s, cb in self.coin_btns.items():
            up = b.state.get(s, {}).get("up")
            cb.config(text=s[2:-3] + (f"  {up * 100:.3g}¢" if up is not None else ""),
                     bg=TEXT if s == self.coin else FIELD, fg=BG if s == self.coin else TEXT)
        st, ticks = b.state.get(self.coin, {}), b.feed.ticks(self.coin)
        m, coin = st.get("window"), self.coin[2:-3]
        self.now_title.config(text=f"{COINS.get(coin, coin)}, this window")
        broke = w.mode == "live" and w.balance is not None and w.balance[1] < 1
        self.now_msg.config(text=f"Can't trade yet: your crypto balance is {dollars(w.balance[1])}. Move money to "
                            f"Exchange 2 at {core.MOVE_MONEY}" if broke else self.plain(st, ticks, b),
                            fg=AMBER if broke else MUTED)
        price = ticks[-1][1] if ticks else None
        fmt = core.money
        self.nums["price"].config(text=fmt(price) if price else "-",
                                  fg=TEXT if not (price and m) else GREEN if price >= m["strike"] else RED)
        self.nums["strike"].config(text=fmt(m["strike"]) if m else "-")
        left = max(0, int(m["close"] - time.time())) if m else None
        self.nums["left"].config(text=f"{left // 60}:{left % 60:02d}" if m else "-")
        for k in ("up", "down"):
            v = st.get(k)
            self.nums[k].config(text=f"{v * 100:.3g}¢" if v is not None else "-")
        v = st.get("model")
        self.nums["model"].config(text=f"{v:.0%}" if v is not None else "-")
        self.draw_chart(ticks, m)

    @staticmethod
    def plain(st, ticks, b):
        msg = st.get("msg", "Connecting...")
        if msg == "building price history" and ticks:
            left = max(0, b.cfg["min_history_seconds"] - (time.time() - ticks[0][0]))
            return f"Collecting prices before the first trade, about {max(1, round(left / 60))} min to go."
        for a, t in (("watching", "Watching. No good price right now."),
                     ("holding a bet", "Bet placed. Waiting for this window to finish."),
                     ("skipping this", "Skipping this window. Waiting for the next one."),
                     ("too early", "Too early or too late in this window to trade."),
                     ("waiting for prices", "Waiting for the first prices..."),
                     ("no open window", "No window is open on Kalshi right now."),
                     ("loss limit", "Loss limit reached, so it isn't opening new trades. You can change limits in Settings."),
                     ("signal, but", "Found a trade, but it's too small for your limits.")):
            if msg.startswith(a):
                return t
        return msg[0].upper() + msg[1:] + "."

    # ----- charts -----
    def draw_chart(self, ticks, m):
        c = self.chart
        c.delete("all")
        W, H = c.winfo_width(), c.winfo_height()
        if not m or W < 50 or H < 50:
            return
        pts = [(t, p) for t, p in ticks if m["open"] <= t <= m["close"]]
        lo = min([p for _, p in pts] + [m["strike"]])
        hi = max([p for _, p in pts] + [m["strike"]])
        gap = max(hi - lo, m["strike"] * 2e-4)
        lo, hi, right, bottom = lo - gap * .15, hi + gap * .15, self.px(64), self.px(22)
        X = lambda t: (t - m["open"]) / (m["close"] - m["open"]) * (W - right)
        Y = lambda p: (hi - p) / (hi - lo) * (H - bottom)
        y = Y(m["strike"])
        c.create_line(0, y, W - right, y, fill=MUTED, dash=(4, 4))
        c.create_text(W - right + self.px(8), y, text="Target", fill=MUTED, anchor="w", font=(FONT, 9))
        for t, a in ((m["open"], "nw"), (m["close"], "ne")):
            c.create_text(X(t), H - self.px(18), anchor=a, fill=MUTED, font=(FONT, 9),
                          text=datetime.fromtimestamp(t).strftime("%I:%M %p").lstrip("0"))
        if len(pts) > 1:
            col = GREEN if pts[-1][1] >= m["strike"] else RED
            c.create_line(*[v for t, p in pts for v in (X(t), Y(p))], fill=col, width=self.px(2))
            r, (t, p) = self.px(4), pts[-1]
            c.create_oval(X(t) - r, Y(p) - r, X(t) + r, Y(p) + r, fill=col, outline="")

    def draw_curve(self):
        c = self.curve
        c.delete("all")
        eq, W, H = self.store.equity(self.mode.get(), self.shown_kind(), self.pick), c.winfo_width(), c.winfo_height()
        if W < 50:
            return
        if len(eq) < 3:
            c.create_text(0, self.px(6), anchor="nw", fill=MUTED, font=(FONT, 11),
                          text="The line starts after two finished trades.")
            return
        lo, hi = min(eq), max(eq)
        pad, right = max((hi - lo) * .1, .1), self.px(70)
        Y = lambda v: (hi + pad - v) / (hi - lo + 2 * pad) * H
        c.create_line(0, Y(0), W - right, Y(0), fill=LINE)
        col = GREEN if eq[-1] >= 0 else RED
        if abs(Y(0) - Y(eq[-1])) > self.px(16):
            c.create_text(W - right + self.px(8), Y(0), text="$0", fill=MUTED, anchor="w", font=(FONT, 9))
        c.create_line(*[v for i, e in enumerate(eq) for v in (i / (len(eq) - 1) * (W - right), Y(e))],
                      fill=col, width=self.px(2))
        c.create_text(W - right + self.px(8), Y(eq[-1]), text=dollars(eq[-1], True), fill=col, anchor="w",
                      font=(FONT, 10, "bold"))

    # ----- history -----
    def shown_kind(self):
        """Practice totals cover listed-price bets only, so its waiting offers don't mix in. Real money is everything."""
        return None if self.mode.get() == "live" else "take"

    def refresh_history(self):
        if not hasattr(self, "curve"):
            return  # still building the window
        m, s = self.mode.get(), self.store.stats(self.mode.get(), self.shown_kind())
        name = "Real money" if m == "live" else "Practice"
        pnl = s.get("pnl", 0.0)
        color = lambda x: GREEN if x > .004 else RED if x < -.004 else TEXT
        today = self.store.today(m, self.shown_kind())
        self.cards["today"].config(text=dollars(today, True), fg=color(today))
        self.cards["total"].config(text=dollars(pnl, True), fg=color(pnl))
        self.cards["trades"].config(text=str(s["n"]))
        self.trades_title.config(text=f"{name} trades")
        self.results_title.config(text=f"{name} results")
        self.show_picks(m)
        s = self.store.stats(m, self.shown_kind(), self.pick)   # from here on, only the chosen coin
        pnl = s.get("pnl", 0.0)
        self.table.delete(*self.table.get_children())
        rows = self.store.recent(m)
        for r in rows:
            done = r["status"] in ("settled", "unknown")
            status = {"open": "Open", "pending": "Placing", "unknown": "Check on Kalshi"}.get(
                r["status"], "Won" if (r["pnl"] or 0) > 0 else "Lost")
            c = re.match(r"KX([A-Z]+)15M", r["ticker"])
            self.table.insert("", "end", tags=("win" if (r["pnl"] or 0) > 0 else "loss",) if done else (), values=(
                datetime.fromtimestamp(r["ts"]).strftime("%b %d, %I:%M %p").replace(" 0", " "),
                c.group(1) if c else r["ticker"], "Up" if r["side"] == "yes" else "Down",
                "Offer" if r["kind"] == "wait" else "Listed", f"{r['count']:g}",
                f"{r['price'] * 100:.3g}¢", dollars(r["count"] * r["price"] + r["fee"]), self.odds(r), "   " + status,
                dollars(r["pnl"], True) if done else ""))
        self.no_trades.place_forget()
        if not rows:
            self.no_trades.place(relx=.5, rely=.45, anchor="center")
        n = s["n"]
        if not n:
            v, why = "No results yet", "Start the bot and let trades finish."
        elif s["pass"]:
            v, why = "Looks like a real edge so far", "This is probably more than luck, but it can still fade."
        elif n < GATE_TRADES:
            v = "Too early to tell"
            why = (f"{n} of {GATE_TRADES} trades finished. Until then, a profit or a loss could easily be luck.")
        elif pnl > 0:
            v, why = "Up, but it could be luck", (f"The score is {s['t']:.1f}. It takes {GATE_T:.0f} or more to suggest skill.")
        else:
            v, why = "Losing money", f"After {n} trades it's behind. That's a good reason to stop."
        self.verdict.config(text=v, fg=GREEN if s["pass"] else TEXT if n < GATE_TRADES or pnl > 0 else RED)
        self.verdict_why.config(text=why)
        vals = {"n": str(n)} if not n else {
            "pnl": dollars(pnl, True), "fees": dollars(s["fees"]), "win": f"{s['wins'] / n:.0%}",
            "expected": f"{s['expected']:.0%}", "drawdown": dollars(s["drawdown"]), "n": str(n)}
        for k, l in self.res.items():
            l.config(text=vals.get(k, "-"), fg=color(pnl) if k == "pnl" and n else TEXT)
        self.show_ways()
        self.draw_curve()

    def show_picks(self, mode):
        """Buttons for All and each coin with bets, shown once there is more than one coin."""
        coins = self.store.coins(mode)
        if self.pick not in coins:
            self.pick = None
        if self.picks != coins:
            self.picks = coins
            for w in self.pick_bar.winfo_children():
                w.destroy()
            self.pick_btns = {}
            for c in [None, *coins] if len(coins) > 1 else []:
                b = self.pick_btns[c] = self.button(self.pick_bar, COINS.get(c, c) if c else "All coins",
                                                    lambda c=c: self.choose(c))
                b.config(padx=self.px(10), pady=self.px(5))
                b.pack(side="left", padx=(self.px(6), 0))
        for c, b in self.pick_btns.items():
            b.config(bg=TEXT if c == self.pick else FIELD, fg=BG if c == self.pick else TEXT)

    def choose(self, coin):
        self.pick = coin
        self.refresh_history()

    def odds(self, r):
        """The bot's own odds for the side it bought, when it bought."""
        if r["odds"] is not None:
            return f"{r['odds']:.0%}"
        w = self.cfg["model_weight"]   # trades from before 6.1 only saved the blended odds
        return f"~{min(1, max(0, (r['p_win'] - (1 - w) * r['price']) / w)):.0%}" if w > 0 and r["p_win"] else ""

    def show_ways(self):
        """Buying at the listed price next to making offers and waiting."""
        m = self.mode.get()
        n = 0
        for k, cells in self.ways.items():
            s = self.store.stats(m, k, self.pick)
            if k == "wait":
                n = s["n"]
            vals = ("0", "-", "-", "-", "-") if not s["n"] else (
                str(s["n"]), f"{s['wins'] / s['n']:.0%}", f"{s['needed']:.0%}", f"{s['each'] * 100:+.1f}¢",
                dollars(s["pnl"], True))
            for l, v in zip(cells, vals):
                l.config(text=v, fg=TEXT)
            if s["n"]:
                for l in cells[3:]:
                    l.config(fg=GREEN if s["pnl"] > .004 else RED if s["pnl"] < -.004 else TEXT)
        if m == "live":
            msg = ("Real money is using waiting offers." if self.cfg.get("wait_real") else
                   "Real money is buying at the listed price. You can switch it in Settings.")
        else:
            msg = ("Practice runs both side by side. An offer only counts as taken when real trades go through its price."
                   + ("" if n >= GATE_TRADES else f" Give it {GATE_TRADES} before you trust it."))
        self.ways_msg.config(text=msg)


def main():
    if WIN:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("kalshi15.bot")
        except Exception:
            pass
    try:
        App().mainloop()
    except (SystemExit, Exception) as e:
        (HERE / "crash.log").write_text(traceback.format_exc(), encoding="utf-8")
        messagebox.showerror("Kalshi Bot couldn't open", f"{e}\n\nDetails are in crash.log in the bot's folder.")


if __name__ == "__main__":
    main()
