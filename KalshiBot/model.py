"""Pricing, fees and sizing. Pure functions, no network."""
import math
from dataclasses import dataclass

AVG = 60.0  # settlement is the average of the index over the final 60 seconds


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def window_avg(ticks, start, end, min_cover=0.8):
    """Average of ticks with start < t <= end; None if too many are missing."""
    vals = [p for t, p in ticks if start < t <= end]
    if len(vals) < min_cover * (end - start) - 1 or not vals:
        return None
    return sum(vals) / len(vals)


def volatility(ticks, now, lookback, half_life=120, step=10, floor=1.5e-5):
    """Realized volatility per square-root second, from returns `step` seconds apart.

    Recent moves count more (half as much for every `half_life` seconds of age). Weighing the whole
    window equally kept old jumps in for half an hour, which made comebacks look too likely.
    """
    pts, next_t = [], None
    for t, p in ticks:
        if t < now - lookback:
            continue
        if next_t is None or t >= next_t:
            pts.append((t, p))
            next_t = t + step
    sq = [(math.log(b[1] / a[1]) ** 2 / (b[0] - a[0]), 0.5 ** ((now - b[0]) / half_life))
          for a, b in zip(pts, pts[1:]) if b[0] - a[0] <= 3 * step]
    if len(sq) < 20:
        return None
    return max(math.sqrt(sum(v * w for v, w in sq) / sum(w for _, w in sq)), floor)


def prob_yes(ticks, strike, now, close, sigma, shift=0.0, extra_sd=0.0):
    """P(final 60s average >= strike), assuming a driftless random walk.

    shift is added to every tick (used to line up a proxy feed with the index).
    """
    if not ticks or close <= now:
        return None
    left = close - now
    spot = ticks[-1][1] + shift
    if left >= AVG:
        mean = spot
        sd = spot * sigma * math.sqrt(left - AVG + AVG / 3)
    else:  # part of the average is already locked in
        done = AVG - left
        locked = window_avg(ticks, close - AVG, now)
        if locked is None:
            return None
        mean = (done * (locked + shift) + left * spot) / AVG
        sd = spot * sigma * math.sqrt(left ** 3 / 3) / AVG
    sd = math.hypot(sd, extra_sd)
    if sd <= 0:
        return float(mean >= strike)
    return norm_cdf((mean - strike) / sd)


def taker_fee(contracts, price, rate):
    """Total fee in dollars, rounded up to the cent (the worst case for retail accounts)."""
    return math.ceil(rate * contracts * price * (1 - price) * 100 - 1e-9) / 100


@dataclass
class Book:
    """Best prices, in dollars, and the size available at each."""
    yes_bid: float
    yes_bid_size: float
    yes_ask: float
    yes_ask_size: float

    @property
    def mid(self):
        return (self.yes_bid + self.yes_ask) / 2

    @property
    def spread(self):
        return self.yes_ask - self.yes_bid

    def cost(self, side):
        return self.yes_ask if side == "yes" else 1 - self.yes_bid

    def size(self, side):
        return self.yes_ask_size if side == "yes" else self.yes_bid_size


@dataclass
class Signal:
    side: str
    price: float   # cost of one contract of that side
    p_win: float
    edge: float    # expected profit per contract after fees
    odds: float = None   # the bot's own chance for this side, before blending in the market


def find_signal(p_model, book, cfg, rate):
    """Returns (signal or None, reason)."""
    if book.spread > cfg["max_spread"] + 1e-9:
        return None, "spread too wide"
    if abs(p_model - book.mid) > cfg["max_disagreement"]:
        return None, "model far from market"
    p = cfg["model_weight"] * p_model + (1 - cfg["model_weight"]) * book.mid
    best, skipped = None, False
    for side, pw, own in (("yes", p, p_model), ("no", 1 - p, 1 - p_model)):
        c = book.cost(side)
        if cfg.get("favorites_only") and own <= 0.5:
            skipped = skipped or pw - c - rate * c * (1 - c) >= cfg["min_edge"]
            continue
        if not cfg["min_price"] <= c <= cfg["max_price"]:
            continue
        edge = pw - c - rate * c * (1 - c)
        if best is None or edge > best.edge:
            best = Signal(side, c, pw, edge, own)
    if skipped and (best is None or best.edge < cfg["min_edge"]):
        return None, "skipped a long shot"
    if best is None:
        return None, "price out of range"
    if best.edge < cfg["min_edge"]:
        return None, f"edge {best.edge * 100:+.1f}c"
    return best, "signal"


def confirmed(streaks, key, side, now, looks):
    """True once the same side has shown up `looks` times in a row, about a second apart.

    The settlement index only updates once a second, so faster looks don't count as new evidence.
    """
    old = streaks.get(key)
    if not old or old[0] != side:
        streaks[key] = (side, 1, now)
    elif now - old[2] >= 0.9:
        streaks[key] = (side, old[1] + 1, now)
    return streaks[key][1] >= looks


def size_order(sig, bankroll, room, available, cfg, rate):
    """Whole contracts, such that cost + fee stays inside every limit."""
    c = sig.price + rate * sig.price * (1 - sig.price)
    kelly = max(0.0, (sig.p_win - c) / (1 - c))
    budget = min(bankroll * kelly * cfg["kelly_fraction"], cfg["max_risk_per_trade"], room, bankroll)
    n = int(min(budget / c, available)) if budget > 0 else 0
    while n > 0 and n * sig.price + taker_fee(n, sig.price, rate) > budget + 1e-9:
        n -= 1
    return n
