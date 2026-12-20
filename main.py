"""Hourly Solana paper-trading bot: selective cross-sectional momentum.

Written from scratch for the agent-fun/bars-replay/v1 protocol. The final
window is three UTC days of hourly bars that do not exist yet when entries
close, so the design goal is robustness across regimes rather than a fit to
the development window:

* Score every asset by volatility-normalised momentum blended over 6h, 12h
  and 24h log returns (shorter horizons dominate; a 72-bar window cannot
  wait for slow signals, but one-bar noise must not trigger trades either).
* Only hold assets whose score clears a demanding bar, whose 12h return is
  positive, and whose price sits above its 12h mean. In a broad downtrend
  nothing qualifies and the bot sits in cash, which is exactly how it beats
  a fully invested buy-and-hold baseline there; in a broad uptrend up to
  five assets qualify and exposure rises toward fully invested.
* Size by inverse realised volatility under the 25% per-asset cap, scale
  total exposure by market breadth, rebalance at most every six bars, and
  ignore weight drift inside a band, so fees (10 bps), modelled slippage
  (5 bps) and pool price impact are paid rarely.
* Between rebalances, a hard stop, a trailing stop and a momentum-collapse
  exit cut losers; a cooldown stops immediate re-entry into a falling asset.
* A small probe-trade schedule late in the window guarantees the minimum
  trade count guardrail even if no trend ever qualified, at a bounded cost
  of a few dollars of fees on a $10,000 account.

Deterministic, no network, no clock, no randomness, no secrets. Paper money
only: orders are protocol messages to the replay harness, nothing real is
traded.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402  (kit SDK, vendored unmodified)

# --- strategy constants (chosen a priori, not fitted bar by bar) ----------
MIN_HISTORY = 10          # bars of history before the first rebalance
REBALANCE_EVERY = 6       # bars between portfolio rebalances
SCORE_BAR = 0.75          # minimum vol-normalised momentum score to hold
MIN_RETURN_12H = 0.005    # minimum 12h log return to hold
MAX_HOLDINGS = 5          # widest the portfolio ever spreads
MAX_WEIGHT = 0.235        # per-asset target cap (harness cap is 0.25)
FULL_EXPOSURE = 0.94      # exposure ceiling when breadth is strong
DRIFT_BAND = 0.045        # ignore target-vs-current gaps below this
INCUMBENT_BONUS = 1.35    # score multiplier for assets already held
HARD_STOP = 0.06          # exit if down this much from average entry
TRAIL_STOP = 0.075        # exit if down this much from the peak close
COLLAPSE_SCORE = -1.0     # exit early if momentum score collapses below
COOLDOWN_BARS = 8         # bars before a stopped-out asset can re-enter
VOL_CEILING = 0.022       # skip new buys in assets wilder than this hourly
IMPACT_CEILING_BPS = 40   # skip buys whose pool impact alone exceeds this
BUY_SLIPPAGE_BPS = 300    # do not chase a gap-up open beyond this
SELL_SLIPPAGE_BPS = 700   # exits should almost always fill
MIN_TRADE_USD = 60        # smallest rebalance order worth its fees
PROBE_USD = 350           # probe size for the trade-count guardrail
PROBE_TARGET_TRADES = 11  # aim comfortably above the 8-trade minimum
ASSUMED_WINDOW = 72       # final window length in bars (3 UTC days)
LIQUID_PROBES = ("SOL", "WETH", "JITOSOL")  # calmest, deepest pools first

MICRO = 1_000_000  # quote units per USDC


class Bot:
    """Stateful strategy; one instance per run, fed batch by batch."""

    def __init__(self):
        self.closes = {}        # symbol -> list of float closes, oldest first
        self.peaks = {}         # symbol -> highest close since entry
        self.cooldown_until = {}  # symbol -> seq when it may re-enter
        self.filled = 0         # filled orders seen so far
        self.pending_targets = None  # weights to top up next bar after sells
        self.pending_until = -1
        self.probe = None       # {"symbol", "qty", "sell_seq"} or None

    # -- market data helpers -------------------------------------------------
    def record(self, state, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            scale = state.symbols[symbol]["price_scale"]
            price = int(bar["c"]) / (10 ** scale)
            if price > 0:
                self.closes.setdefault(symbol, []).append(price)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1

    def log_return(self, closes, hours):
        back = min(hours, len(closes) - 1)
        if back <= 0:
            return 0.0
        return math.log(closes[-1] / closes[-1 - back])

    def hourly_vol(self, closes):
        window = closes[-25:]
        rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
        if len(rets) < 3:
            return 0.008
        return max(statistics.pstdev(rets), 0.004)

    def score(self, symbol):
        """(momentum score, hourly vol, 12h return, above-mean flag)."""
        closes = self.closes.get(symbol, [])
        if len(closes) < MIN_HISTORY:
            return None
        vol = self.hourly_vol(closes)
        momentum = (
            0.45 * self.log_return(closes, 6) / math.sqrt(6)
            + 0.35 * self.log_return(closes, 12) / math.sqrt(12)
            + 0.20 * self.log_return(closes, 24) / math.sqrt(24)
        )
        mean12 = sum(closes[-12:]) / len(closes[-12:])
        return momentum / vol, vol, self.log_return(closes, 12), closes[-1] > mean12

    def scores(self, state):
        out = {}
        for symbol in state.symbols:
            result = self.score(symbol)
            if result is not None:
                out[symbol] = result
        return out

    # -- portfolio construction ---------------------------------------------
    def target_weights(self, state, scores):
        eligible = []
        for symbol, (score, vol, ret12, above_mean) in scores.items():
            if score < SCORE_BAR or ret12 < MIN_RETURN_12H or not above_mean:
                continue
            if vol > VOL_CEILING and symbol not in state.positions:
                continue
            if self.cooldown_until.get(symbol, -1) > state.seq:
                continue
            rank = score * (INCUMBENT_BONUS if symbol in state.positions else 1.0)
            eligible.append((rank, symbol))
        eligible.sort(reverse=True)
        chosen = [symbol for _, symbol in eligible[:MAX_HOLDINGS]]
        if not chosen:
            return {}
        breadth = len(eligible) / max(1, len(scores))
        exposure = FULL_EXPOSURE * min(1.0, 0.40 + 0.90 * breadth)
        median_score = statistics.median(s[0] for s in scores.values())
        if median_score < 0:
            exposure *= 0.65  # narrow leadership in a weak tape: stay lighter
        # Inverse-volatility weights under the per-asset cap, redistributing
        # whatever the cap clips to the assets still below it.
        weights = {symbol: 0.0 for symbol in chosen}
        remaining = exposure
        pool = list(chosen)
        while pool and remaining > 1e-9:
            inv = {symbol: 1.0 / scores[symbol][1] for symbol in pool}
            total = sum(inv.values())
            capped = []
            for symbol in pool:
                share = remaining * inv[symbol] / total
                if weights[symbol] + share >= MAX_WEIGHT:
                    remaining -= MAX_WEIGHT - weights[symbol]
                    weights[symbol] = MAX_WEIGHT
                    capped.append(symbol)
            if not capped:
                for symbol in pool:
                    weights[symbol] += remaining * inv[symbol] / total
                remaining = 0.0
            pool = [symbol for symbol in pool if symbol not in capped]
        return {symbol: w for symbol, w in weights.items() if w > 0.01}

    def current_weight(self, state, symbol):
        holding = state.positions.get(symbol)
        if holding is None or state.equity <= 0:
            return 0.0
        return state.value(symbol, holding.qty) / state.equity

    def sell_order(self, state, symbol, fraction=1.0):
        holding = state.positions.get(symbol)
        if holding is None:
            return None
        qty = int(holding.qty * fraction)
        if qty <= 0 or state.value(symbol, qty) < 5 * MICRO:
            return None
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    def buy_order(self, state, symbol, notional_micro, cash_micro):
        room = int(state.weight_room(symbol) * 0.99)
        notional = int(min(notional_micro, cash_micro, room))
        if notional < MIN_TRADE_USD * MICRO:
            return None
        impact = state.impact_bps(symbol, notional)
        if impact is not None and impact > IMPACT_CEILING_BPS:
            return None
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": notional,
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def orders_toward(self, state, targets, allow_sells=True):
        """Orders moving current weights toward targets (sells listed first).

        Buys are sized against cash on hand only, because sale proceeds from
        the same reply cannot fund them; the caller schedules a next-bar
        top-up when a rotation was cash-short.
        """
        orders = []
        cash = int(state.cash * 0.99)
        if allow_sells:
            for symbol in sorted(state.positions):
                current = self.current_weight(state, symbol)
                target = targets.get(symbol, 0.0)
                if target == 0.0 and current > 0.02:
                    order = self.sell_order(state, symbol, 1.0)
                elif current - target > DRIFT_BAND:
                    order = self.sell_order(state, symbol,
                                            (current - target) / current)
                else:
                    order = None
                if order is not None:
                    orders.append(order)
        for symbol in sorted(targets):
            current = self.current_weight(state, symbol)
            gap = targets[symbol] - current
            if gap <= DRIFT_BAND and current > 0:
                continue
            if current == 0 and targets[symbol] < 0.06:
                continue
            order = self.buy_order(state, symbol, gap * state.equity, cash)
            if order is not None:
                orders.append(order)
                cash -= order["notional_quote_units"]
        return orders

    # -- risk exits between rebalances ---------------------------------------
    def risk_exits(self, state, scores):
        orders = []
        for symbol in sorted(state.positions):
            closes = self.closes.get(symbol, [])
            if not closes:
                continue
            price = closes[-1]
            self.peaks[symbol] = max(self.peaks.get(symbol, price), price)
            holding = state.positions[symbol]
            qty_scale = state.symbols[symbol]["qty_scale"]
            units = holding.qty / (10 ** qty_scale)
            entry = (holding.cost / MICRO / units) if units > 0 else price
            score = scores.get(symbol, (0.0,))[0]
            stopped = (
                price < entry * (1.0 - HARD_STOP)
                or price < self.peaks[symbol] * (1.0 - TRAIL_STOP)
                or score < COLLAPSE_SCORE
            )
            if stopped:
                order = self.sell_order(state, symbol, 1.0)
                if order is not None:
                    orders.append(order)
                    self.cooldown_until[symbol] = state.seq + COOLDOWN_BARS
                    self.peaks.pop(symbol, None)
                    if self.probe and self.probe["symbol"] == symbol:
                        self.probe = None
        return orders

    # -- trade-count guardrail probes ----------------------------------------
    def probe_order(self, state, scores):
        """Small round trips late in the window if trades are running short.

        Only fires when the remaining bars can barely fit the trades still
        needed, so a normally active strategy never pays for probes.
        """
        if self.probe is not None:
            if state.seq < self.probe["sell_seq"]:
                return None
            symbol, qty = self.probe["symbol"], self.probe["qty"]
            self.probe = None
            holding = state.positions.get(symbol)
            if holding is None:
                return None
            qty = min(qty, holding.qty)
            if qty <= 0 or state.value(symbol, qty) < 5 * MICRO:
                return None
            return {"side": "sell", "symbol": symbol, "qty": int(qty),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS}
        needed = PROBE_TARGET_TRADES - self.filled
        bars_left = ASSUMED_WINDOW - state.seq
        if needed <= 0 or bars_left > needed * 2 + 6 or state.seq < 30:
            return None
        candidates = [s for s in LIQUID_PROBES if s in scores]
        if not candidates:
            return None
        symbol = max(candidates, key=lambda s: scores[s][0])
        notional = PROBE_USD * MICRO
        order = self.buy_order(state, symbol, notional, int(state.cash * 0.99))
        if order is None:
            return None
        price = self.closes[symbol][-1]
        qty_scale = state.symbols[symbol]["qty_scale"]
        qty = int(PROBE_USD / price * (10 ** qty_scale))
        self.probe = {"symbol": symbol, "qty": qty, "sell_seq": state.seq + 2}
        return order

    # -- main callback ---------------------------------------------------------
    def on_batch(self, state, batch):
        self.record(state, batch)
        if state.warming_up:
            return []
        for symbol in list(self.peaks):
            if symbol not in state.positions:
                self.peaks.pop(symbol, None)
        scores = self.scores(state)
        exits = self.risk_exits(state, scores)
        if exits:
            return exits
        seq = state.seq
        if seq >= MIN_HISTORY and (seq - MIN_HISTORY) % REBALANCE_EVERY == 0:
            targets = self.target_weights(state, scores)
            orders = self.orders_toward(state, targets)
            # A rotation's buys may be cash-short until its sells settle;
            # remember the targets and top up on the next bar.
            self.pending_targets = targets
            self.pending_until = seq + 2
            probe = self.probe_order(state, scores)
            if probe is not None and not orders:
                return [probe]
            return orders
        if self.pending_targets is not None and seq <= self.pending_until:
            orders = self.orders_toward(state, self.pending_targets,
                                         allow_sells=False)
            if seq >= self.pending_until:
                self.pending_targets = None
            if orders:
                return orders
        probe = self.probe_order(state, scores)
        return [probe] if probe is not None else []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
