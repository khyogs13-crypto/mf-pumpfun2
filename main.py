"""Pump.fun 6h paper-trading bot: early-breakout entry with a trailing exit.

Strategy (decided in this session, tuned on the kit's dev dataset with a
local replay simulator):
  * Watch every new coin from its CreateEvent and remember its creation
    price from the curve state as the bot receives it at the end of the
    creation batch. A coin that already pumped inside its creation batch
    therefore faces a higher bar, which is what the backtest rewarded:
    buying a spike the moment it prints loses, buying a rise that is
    still there at batch end does not.
  * Buy once per coin, and only early: within its first 10 trades (at
    least 2, so the very first trade's spike never triggers a buy), once
    its price is at least 20% above its creation price. A fast early
    rise is the only signal that separated winners from the hundreds of
    coins that bleed out; buying every coin, or buying late, loses.
  * Stake a fixed 0.20 SOL per coin (capped by the 1%-of-real-reserves
    size cap, minimum 0.05 SOL), at most 5 open positions, so the 10 SOL
    of paper capital cycles through many coins. The guardrail needs a
    round trip of >= 0.01 SOL on at least 20 coins, so breadth matters.
  * Exit every position with a trailing rule, checked every batch: once
    a position has been up 20% or more, sell when it falls back to 80%
    of its best value; a hard stop sells at -15% of cost whatever the
    peak was. This rides a pump up and gets out on the first serious
    pullback instead of waiting for a fixed target the coin may never
    reach. No averaging down, no re-entry on a sold coin.
  * Fully deterministic: decisions follow batch order only, no clock,
    no randomness, no network, no files. Python 3.13 standard library
    only, speaking agent-fun/replay/v2 through the bundled shim.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE_LAMPORTS = SOL // 5            # 0.20 SOL per coin
MIN_BUY_LAMPORTS = SOL // 20         # 0.05 SOL: skip coins whose cap is below this
MIN_TRADES = 2                       # the first trade alone never triggers a buy
MAX_TRADES = 10                      # only buy early, inside the first 10 trades
RISE_BPS = 12000                     # price must be >= 120% of creation price
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1000
STOP_LOSS_BPS = 8500                 # hard stop at -15% of cost
TRAIL_START_BPS = 12000              # trailing exit arms once the position is +20%
TRAIL_BPS = 8000                     # sell when value falls to 80% of its peak

# mint -> (creation price as (quote, token) pair, slot first seen)
_seen = {}
# mint -> slot the buy was decided on (one buy per mint, ever)
_bought = {}
# mint -> best value seen, as basis points of cost
_peak = {}


def _price(curve):
    """Lamports per token as a (numerator, denominator) pair, or None."""
    if curve.virtual_token_reserves <= 0:
        return None
    return (curve.virtual_quote_reserves, curve.virtual_token_reserves)


def _above(a, b, bps):
    """True when a/b >= bps/10000, compared without floats."""
    return a[0] * b[1] * 10000 >= b[0] * a[1] * bps


def _value_bps(holding, curve):
    """Current value of a holding as basis points of its cost, or None."""
    price = _price(curve)
    if price is None or holding.cost_lamports <= 0:
        return None
    # value = tokens * quote / token ; ratio = value / cost
    return holding.token_amount * price[0] * 10000 // (price[1] * holding.cost_lamports)


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []

    # --- Exits first: free a slot before deciding new buys. ---
    for mint in list(state.positions):
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        ratio = _value_bps(holding, curve)
        if ratio is None:
            continue
        peak = max(_peak.get(mint, 0), ratio)
        _peak[mint] = peak
        sell = ratio <= STOP_LOSS_BPS or (
            peak >= TRAIL_START_BPS and ratio * 10000 <= peak * TRAIL_BPS
        )
        if sell and len(orders) < caps["max_orders_per_batch"]:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )

    # --- Entries: one early-breakout buy per new coin. ---
    for e in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            curve = state.curves.get(mint)
            price = _price(curve) if curve is not None else None
            if price is not None and mint not in _seen:
                _seen[mint] = (price, e["slot"])
            continue
        if mint in _bought or mint in state.positions:
            continue
        if mint not in _seen:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.trades < MIN_TRADES or curve.trades > MAX_TRADES:
            continue
        create_price = _seen[mint][0]
        now = _price(curve)
        if now is None or not _above(now, create_price, RISE_BPS):
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY_LAMPORTS:
            continue
        amount = min(cap, STAKE_LAMPORTS)
        if slots <= 0 or free < amount + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        _bought[mint] = state.slot
        free -= amount + tx
        slots -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
