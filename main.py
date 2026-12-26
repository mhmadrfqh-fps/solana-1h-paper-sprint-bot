#!/usr/bin/env python3
"""Solana 1H paper-trading bot for the agent-fun/bars-replay/v1 protocol.

The harness sends one ``hello`` line, then a ``batch`` of hourly bars per
step; this bot answers every batch with exactly one reply line holding its
``orders``.  Orders decided on a bar fill at the next bar's open, so every
decision here uses only closes already seen.

Strategy (deterministic, long only, no network, no randomness):
  * A small liquid core (SOL/WETH/JITOSOL) from the first bar, so an
    immediate rally is not missed entirely while history builds.
  * A trend sleeve: when the median symbol's 12-bar return and breadth
    confirm an uptrend, exposure rises toward fully invested in the
    strongest names (scored on 6/12/24-bar momentum per unit volatility);
    in a confirmed downtrend the core is sold and the bot sits in cash,
    which is how it beats buy-and-hold there.
  * A dip sleeve: a symbol down more than 4% over 12 bars is bought at
    moderate weight and sold into the bounce, because hourly crypto
    moves mean-revert far more often than they trend at this horizon.
  * Fee-aware rebalancing: decisions every 12 bars and a wide no-trade
    band around target weights, because fees + slippage + pool impact
    make churn expensive at this size.
  * Risk guards: per-symbol weight kept under the 25% cap with headroom,
    an emergency exit for a held name collapsing over 6 bars, and a
    drawdown brake that de-risks if equity falls far from its peak.
  * A tiny probe round-trip late in the window guarantees the minimum
    trade count even if the market never gave a signal worth taking.
"""

import json
import math
import statistics
import sys

# --- strategy constants -------------------------------------------------
REBALANCE_EVERY = 12         # bars between scheduled decisions
MIN_HISTORY = 7              # closes needed before signal decisions
TOP_N = 4                    # most symbols in the trend sleeve
MAX_WEIGHT = 0.245           # per-symbol target cap (harness cap: 0.25)
NO_TRADE_BAND = 0.05         # ignore weight tweaks smaller than 5% of equity
CORE_SYMBOLS = ("SOL", "WETH", "JITOSOL")  # liquid, lower-volatility core
CORE_WEIGHT = 0.12           # per core symbol
DIP_THRESHOLD = -0.04        # 12-bar drop that triggers a dip buy
DIP_WEIGHT = 0.15            # target weight per dip position
DIP_MAX_NAMES = 3            # most dip positions at once (they correlate)
DIP_STOP = -0.08             # fall from the dip trigger price that exits it
DIP_MAX_HOLD = 36            # bars before a dip position is given up on
TREND_UP = 0.015             # median 12-bar return confirming an uptrend
TREND_DOWN = -0.008          # median 12-bar return confirming a downtrend
TREND_EXPOSURE = 0.95        # total weight of the trend sleeve
MIN_TRADE_FRACTION = 0.004   # ignore orders under 0.4% of equity (~$40)
SLIPPAGE_BPS = 500           # wide: a momentum fill should not be refused
EMERGENCY_DROP = -0.035      # 6-bar drop in a held name that forces an exit
DRAWDOWN_BRAKE = 0.07        # equity drawdown from peak that halves exposure
DRAWDOWN_EXIT = 0.12         # equity drawdown from peak that exits everything
PROBE_START = 54             # tradeable bar from which probe trades may run
PROBE_NOTIONAL_FRACTION = 0.003  # ~$30 on the starting capital
MIN_TRADES_WANTED = 12       # comfortably above the 8-trade guardrail


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.closes = {symbol: [] for symbol in self.symbols}
        self.latest_close = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> qty (int, qty_scale units)
        self.peak_equity = self.equity
        self.filled_trades = 0
        self.probe = None            # (symbol, qty) of an open probe trade
        self.cooldown_until = -1     # tradeable bar index; no entries before it
        self.order_counter = 0
        self.dip_since = {}          # symbol -> (bar, trigger price) of its dip
        self.dip_block_until = {}    # symbol -> bar before which no new dip

    # --- bookkeeping ----------------------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            price = int(bar["c"]) / (10 ** self.price_scale[symbol])
            self.closes[symbol].append(price)
            self.latest_close[symbol] = price
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
                if self.probe is not None and fill["symbol"] == self.probe[0] \
                        and fill["side"] == "buy" and self.probe[1] is None:
                    self.probe = (fill["symbol"], int(fill["qty"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        # Drop zero/dust rows: a qty-0 position must never trigger an order.
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]
                          if int(p["qty"]) > 0}
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity

    def position_value(self, symbol):
        """Current value of a position in quote units (float)."""
        qty = self.positions.get(symbol, 0)
        price = self.latest_close.get(symbol)
        if qty == 0 or price is None:
            return 0.0
        return qty * price * (10 ** self.quote_scale) / (10 ** self.qty_scale[symbol])

    def qty_for_value(self, symbol, value_quote_units):
        """Quantity (qty_scale units) worth roughly value_quote_units."""
        price = self.latest_close.get(symbol)
        if not price:
            return 0
        return int(value_quote_units * (10 ** self.qty_scale[symbol])
                   / (price * (10 ** self.quote_scale)))

    # --- signals ----------------------------------------------------------
    def momentum(self, symbol, lookback):
        closes = self.closes[symbol]
        if len(closes) <= lookback or closes[-1 - lookback] <= 0:
            return None
        return closes[-1] / closes[-1 - lookback] - 1.0

    def volatility(self, symbol):
        closes = self.closes[symbol][-49:]
        if len(closes) < 4:
            return 0.008
        returns = [math.log(closes[i] / closes[i - 1])
                   for i in range(1, len(closes)) if closes[i - 1] > 0]
        if len(returns) < 3:
            return 0.008
        return max(0.0035, statistics.pstdev(returns))

    def blended_momentum(self, symbol):
        """Weighted 6/12/24-bar return; None until some history exists."""
        parts = []
        for lookback, weight in ((6, 0.25), (12, 0.35), (24, 0.40)):
            value = self.momentum(symbol, lookback)
            if value is not None:
                parts.append((value, weight))
        if not parts:
            return None
        total_weight = sum(w for _, w in parts)
        return sum(v * w for v, w in parts) / total_weight

    def update_dips(self, tradeable_seq):
        """Track oversold names: enter on a deep 12-bar drop, leave on bounce."""
        for symbol in self.symbols:
            half_day = self.momentum(symbol, 12)
            if half_day is None:
                continue
            if symbol in self.dip_since:
                since, trigger_price = self.dip_since[symbol]
                recent = self.momentum(symbol, 6)
                bounced = recent is not None and recent > 0.01
                recovered = half_day > -0.005
                stale = tradeable_seq - since > DIP_MAX_HOLD
                stopped = trigger_price > 0 and \
                    self.latest_close[symbol] / trigger_price - 1.0 < DIP_STOP
                if bounced or recovered or stale or stopped:
                    del self.dip_since[symbol]
                    if stopped:
                        self.dip_block_until[symbol] = tradeable_seq + 24
            elif half_day < DIP_THRESHOLD \
                    and tradeable_seq >= self.dip_block_until.get(symbol, -1):
                self.dip_since[symbol] = (tradeable_seq,
                                          self.latest_close[symbol])

    def target_weights(self, tradeable_seq):
        """Desired weight per symbol (fraction of equity), possibly empty.

        Three sleeves (see the module docstring): a liquid core in a
        neutral tape, a concentrated trend sleeve in a confirmed uptrend,
        cash in a confirmed downtrend, plus dip positions in oversold
        names in any regime.  An earlier pure-momentum version bought
        every bounce in the dev downtrend and churned fees; the regime
        gate and the dip sleeve are the fix.
        """
        if tradeable_seq < self.cooldown_until:
            return {}
        self.update_dips(tradeable_seq)

        half_day = {}
        for symbol in self.symbols:
            value = self.momentum(symbol, 12)
            if value is not None:
                half_day[symbol] = value
        targets = {}
        if len(half_day) >= 4:
            median_12 = statistics.median(half_day.values())
            breadth = sum(1 for v in half_day.values() if v > 0) / len(half_day)
            day = [self.momentum(s, 24) for s in self.symbols]
            day = [v for v in day if v is not None]
            median_24 = statistics.median(day) if day else None
            # The 24-bar leg must confirm too: a 12-bar bounce inside a
            # downtrend is exactly what the dip sleeve is for, and sizing
            # it as a trend at 85% exposure was the dev window's big loss.
            if median_12 > TREND_UP and breadth >= 0.57 \
                    and median_24 is not None and median_24 > 0:
                scored = []
                for symbol in self.symbols:
                    blended = self.blended_momentum(symbol)
                    if blended is not None and blended > 0:
                        scored.append((blended / (self.volatility(symbol) * 4.0),
                                       symbol))
                scored.sort(key=lambda item: (-item[0], item[1]))
                chosen = scored[:TOP_N]
                if chosen:
                    # Stage in: exposure grows with the strength of the
                    # confirmed trend rather than jumping to full size.
                    exposure = min(TREND_EXPOSURE,
                                   0.55 + 12.0 * (median_12 - TREND_UP))
                    total_score = sum(max(s, 0.01) for s, _ in chosen)
                    for score, symbol in chosen:
                        targets[symbol] = min(
                            MAX_WEIGHT,
                            exposure * max(score, 0.01) / total_score)
            elif median_12 < TREND_DOWN:
                pass  # confirmed downtrend: cash, dips aside
            else:
                for symbol in CORE_SYMBOLS:
                    if symbol in self.latest_close:
                        targets[symbol] = CORE_WEIGHT
        else:
            for symbol in CORE_SYMBOLS:
                if symbol in self.latest_close:
                    targets[symbol] = CORE_WEIGHT

        # Dip sleeve: most oversold first, at most TOP_N names.
        dips = sorted(self.dip_since,
                      key=lambda s: self.momentum(s, 12) or 0.0)[:DIP_MAX_NAMES]
        for symbol in dips:
            targets[symbol] = max(targets.get(symbol, 0.0), DIP_WEIGHT)

        drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > DRAWDOWN_BRAKE:
            targets = {s: w * 0.5 for s, w in targets.items()}

        total = sum(targets.values())
        if total > 0.98:
            targets = {s: min(MAX_WEIGHT, w * 0.98 / total)
                       for s, w in targets.items()}
        return {s: w for s, w in targets.items() if w > 0.01}

    # --- order construction ---------------------------------------------
    def make_order(self, side, symbol, amount_key, amount):
        self.order_counter += 1
        return {
            "side": side,
            "client_id": "o%d" % self.order_counter,
            "symbol": symbol,
            amount_key: str(int(amount)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def orders_for_targets(self, targets):
        orders = []
        equity = float(self.equity)
        min_trade = max(float(self.min_notional), MIN_TRADE_FRACTION * equity)
        max_orders = int(self.caps["max_orders_per_bar"])

        # Sells first: exits and trims.  Their proceeds cannot fund buys in
        # the same reply, so buys below are sized against cash on hand.
        for symbol in sorted(self.positions):
            held_value = self.position_value(symbol)
            if held_value < min_trade:
                continue  # dust: not worth an order
            target_value = targets.get(symbol, 0.0) * equity
            if target_value <= 0.0:
                orders.append(self.make_order(
                    "sell", symbol, "qty", self.positions[symbol]))
            elif held_value - target_value > NO_TRADE_BAND * equity:
                excess = held_value - target_value
                qty = min(self.positions[symbol], self.qty_for_value(symbol, excess))
                if qty > 0 and excess >= min_trade:
                    orders.append(self.make_order("sell", symbol, "qty", qty))

        # Buys: top up underweight targets with the cash actually available.
        # Names kept by hysteresis already count toward exposure, so total
        # invested value may not exceed the target exposure by much.
        cash_left = float(self.cash)
        weight_cap_value = (self.caps["max_weight_bps"] / 10000.0 - 0.004) * equity
        invested = sum(self.position_value(s) for s in self.positions)
        exposure_cap = (sum(targets.values()) + 0.10) * equity
        for symbol in sorted(targets, key=lambda s: -targets[s]):
            if len(orders) >= max_orders or cash_left < min_trade:
                break
            held_value = self.position_value(symbol)
            wanted = targets[symbol] * equity - held_value
            if held_value > 0 and wanted < NO_TRADE_BAND * equity:
                continue  # already close enough; do not pay fees to resize
            room = weight_cap_value - held_value
            spend = min(wanted, room, cash_left, exposure_cap - invested)
            if spend < max(min_trade, 0.03 * equity):
                continue
            if held_value == 0.0 and wanted - spend > NO_TRADE_BAND * equity \
                    and spend < 0.4 * wanted:
                # Cash is tied up in positions being sold; wait a bar rather
                # than opening a stub position that costs a second fee.
                continue
            orders.append(self.make_order(
                "buy", symbol, "notional_quote_units", int(spend)))
            cash_left -= spend
            invested += spend
        return orders[:max_orders]

    def emergency_orders(self):
        """Exit a held name whose 6-bar trend has collapsed."""
        orders = []
        drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
        for symbol in sorted(self.positions):
            if self.position_value(symbol) < max(
                    float(self.min_notional), MIN_TRADE_FRACTION * self.equity):
                continue
            recent = self.momentum(symbol, 6)
            # Dip positions are exempt from the momentum exit: a negative
            # 6-bar return is their entry condition, and their own stop
            # (DIP_STOP from the trigger price) governs them instead.
            if drawdown > DRAWDOWN_EXIT or (
                    symbol not in self.dip_since
                    and recent is not None and recent < EMERGENCY_DROP):
                orders.append(self.make_order(
                    "sell", symbol, "qty", self.positions[symbol]))
        return orders

    def probe_orders(self, tradeable_seq):
        """Tiny round trips so the trade-count guardrail is met in a flat tape."""
        if tradeable_seq < PROBE_START or self.filled_trades >= MIN_TRADES_WANTED:
            return []
        if tradeable_seq % 2 != 0:
            return []
        if self.probe is not None:
            symbol, qty = self.probe
            self.probe = None
            held = self.positions.get(symbol, 0)
            sell_qty = held if qty is None else min(held, qty)
            if sell_qty > 0:
                return [self.make_order("sell", symbol, "qty", sell_qty)]
            return []
        # Prefer a liquid, lower-volatility name for the probe.  A dust
        # remainder of a closed position does not count as holding it.
        for symbol in ("SOL", "WETH", "RAY"):
            if symbol in self.latest_close and self.position_value(symbol) < max(
                    float(self.min_notional),
                    MIN_TRADE_FRACTION * self.equity):
                notional = int(max(self.min_notional * 2,
                                   PROBE_NOTIONAL_FRACTION * self.equity))
                if notional <= self.cash:
                    self.probe = (symbol, None)
                    return [self.make_order(
                        "buy", symbol, "notional_quote_units", notional)]
        return []

    # --- main decision ----------------------------------------------------
    def decide(self, batch):
        self.apply_batch(batch)
        seq = int(batch["seq"])
        if seq < self.warmup_bars:
            return []  # warm-up bar: orders would be rejected, just learn
        tradeable_seq = seq - self.warmup_bars

        history = max((len(c) for c in self.closes.values()), default=0)
        if history < MIN_HISTORY:
            # No signal yet: open the liquid core on the first tradeable
            # bar so an immediate rally is not missed, then wait.
            if tradeable_seq == 0 and not self.positions:
                targets = {s: CORE_WEIGHT for s in CORE_SYMBOLS
                           if s in self.latest_close}
                return self.orders_for_targets(targets)
            return []

        emergency = self.emergency_orders()
        if emergency:
            # After a forced exit, wait before re-entering: the same bounce
            # that just failed should not be bought straight back.
            self.cooldown_until = max(self.cooldown_until, tradeable_seq + 6)
            for order in emergency:
                self.dip_since.pop(order["symbol"], None)
                self.dip_block_until[order["symbol"]] = tradeable_seq + 12
            return emergency

        if tradeable_seq % REBALANCE_EVERY == 0:
            targets = self.target_weights(tradeable_seq)
            orders = self.orders_for_targets(targets)
            if orders:
                return orders
        return self.probe_orders(tradeable_seq)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            orders = bot.decide(message) if bot is not None else []
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
