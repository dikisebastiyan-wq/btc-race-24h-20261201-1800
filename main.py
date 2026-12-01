"""BTC 24h race bot: slow EMA trend-following on 1-minute cbBTC closes.

Protocol: agent-fun/bars-replay/v1. The harness sends one hello, then one
batch per bar (each batch carries the bar that just closed, the fills of the
orders sent on the previous batch, and the account), then done. The bot
answers every batch with exactly one reply echoing its seq and carrying its
orders. Orders decided on the batch of the bar closing at minute t fill at
the open of the next bar.

Strategy (original, written for this race only):
  * Track EMA(60) and EMA(240) of the 1-minute closes. The slow pair only
    reacts to multi-hour drift, so 1-minute noise (stdev ~7 bps) cannot
    whipsaw it, while a full round trip costs ~26 bps in fees, slippage
    and price impact -- a trade must catch a move far larger than that.
    Neighbouring spans (90/300, 90/240, 120/360) all pass the dev gate
    with the same 2-trade shape and 1.0-1.6% drawdown; 60/240 is chosen
    because it is best on the full window and on each half of it, with
    the smallest loss on the fading half -- not a lone spike.
  * Buy the full cash balance when the fast EMA crosses above the slow EMA
    with a gap wider than 10 bps of the close (a strength filter that
    rejects flat, drifting crosses).
  * Sell everything when the fast EMA crosses back below the slow EMA, or
    when the position falls 2% from its peak value since entry (trailing
    stop), or 3% below its cost (hard stop).
  * After a sell, wait 30 bars before any new buy (cooldown against
    re-entering the same chop that stopped the bot out).
  * No buys are placed while the EMAs are still warming up (first 240 bars).

Determinism: pure function of the hello and the batches. No clock, no
environment, no files, no randomness, no network. Only the standard
library. All arithmetic is fixed-order float/int math, so two runs on the
same bars produce byte-identical order replies.
"""

import json
import sys

SYMBOL = "CBBTC"
FAST_SPAN = 60
SLOW_SPAN = 240
STRENGTH_BPS = 10          # buy only if fast-slow gap exceeds this share of close
TRAIL_BPS = 200            # trailing stop: sell 2% below peak position value
STOP_BPS = 300             # hard stop: sell 3% below entry cost
COOLDOWN_BARS = 30         # bars to wait after a sell before re-buying
MAX_SLIPPAGE_BPS = 200     # 2%: far above any 1-minute move seen on dev (~52 bps max)
MIN_NOTIONAL = 1000000     # 1 USDC, in quote units


class Ema:
    """One EMA: seeded with the simple mean of its first span closes."""

    __slots__ = ("span", "warm", "value")

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def push(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / self.span


def main():
    closes = []
    fast = Ema(FAST_SPAN)
    slow = Ema(SLOW_SPAN)
    prev_gap = None
    peak_val = 0
    last_sell_seq = -1000000000
    next_id = 1
    cash = 0

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            cash = int(msg["capital"]["quote_units"])
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        seq = msg["seq"]
        acct = msg["account"]
        cash = int(acct["cash_quote_units"])
        qty = 0
        cost = 0
        for p in acct["positions"]:
            if p["symbol"] == SYMBOL:
                qty = int(p["qty"])
                cost = int(p["cost_quote_units"])
        orders = []
        bar = None
        for b in msg["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
                break
        if bar is not None:
            close = int(bar["c"])
            closes.append(close)
            fast.push(close)
            slow.push(close)
            gap = None
            if fast.value is not None and slow.value is not None:
                gap = fast.value - slow.value
            if qty:
                value = qty * close // 10000000
                if value > peak_val:
                    peak_val = value
                sell = False
                if prev_gap is not None and gap is not None and prev_gap >= 0 and gap < 0:
                    sell = True  # fast EMA crossed back below slow EMA
                if value * 10000 <= peak_val * (10000 - TRAIL_BPS):
                    sell = True  # trailing stop: 2% below peak value
                if value * 10000 <= cost * (10000 - STOP_BPS):
                    sell = True  # hard stop: 3% below entry cost
                if sell:
                    orders.append({
                        "side": "sell",
                        "client_id": "o%d" % next_id,
                        "symbol": SYMBOL,
                        "qty": str(qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    next_id += 1
                    last_sell_seq = seq
                    peak_val = 0
            else:
                # Enter on a cross up (prev gap <= 0, now > 0), or on the first
                # bar both EMAs are set when the trend is already up: the
                # slow EMA only becomes defined at bar 300, by which time
                # the gap may already be wide, and that is a valid entry.
                crossed_up = (
                    gap is not None
                    and ((prev_gap is not None and prev_gap <= 0 and gap > 0)
                         or (prev_gap is None and gap > 0))
                )
                if (crossed_up
                        and gap * 10000 > close * STRENGTH_BPS
                        and seq - last_sell_seq >= COOLDOWN_BARS
                        and cash >= MIN_NOTIONAL):
                    orders.append({
                        "side": "buy",
                        "client_id": "o%d" % next_id,
                        "symbol": SYMBOL,
                        "notional_quote_units": str(cash),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    next_id += 1
                    peak_val = 0
            prev_gap = gap
        reply = {"type": "reply", "seq": seq, "orders": orders}
        sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
