"""Kalshi trading fee model.

Taker fee = ceil(0.07 * C * P * (1 - P)) rounded UP to the next cent, P in dollars.
Check https://kalshi.com/docs/kalshi-fee-schedule.pdf -- some series use different
multipliers, and resting (maker) orders may be cheaper or free.
"""
import math

TAKER_RATE = 0.07


def taker_fee_cents(count: int, price_c: int, rate: float = TAKER_RATE) -> int:
    if count <= 0:
        return 0
    p = price_c / 100.0
    # tiny epsilon avoids float noise pushing exact cents up
    return math.ceil(rate * count * p * (1 - p) * 100 - 1e-9)


def total_cost_cents(count: int, price_c: int) -> int:
    return count * price_c + taker_fee_cents(count, price_c)


def max_contracts_for_budget(budget_c: int, price_c: int) -> int:
    if price_c <= 0:
        return 0
    n = budget_c // price_c
    while n > 0 and total_cost_cents(n, price_c) > budget_c:
        n -= 1
    return n


def breakeven_prob(count: int, price_c: int) -> float:
    """Win probability needed to break even on this order (fees included)."""
    if count <= 0:
        return 1.0
    return total_cost_cents(count, price_c) / (100.0 * count)


def fee_dollars(count: int, price: float, rate: float = TAKER_RATE) -> float:
    """Taker fee in dollars: rate * count * p * (1 - p), rounded UP to the next cent.

    price is dollars per contract (0.46 means 46 cents). An exact cent is not rounded
    further. This is the same schedule as taker_fee_cents.
    """
    if count <= 0:
        return 0.0
    return math.ceil(rate * count * price * (1.0 - price) * 100 - 1e-9) / 100.0


def pair_quote(count: int, price_a: float, price_b: float, rate_a: float = TAKER_RATE,
               rate_b: float = 0.02085) -> dict:
    """Equal contract count, unequal dollar stakes, after each leg's own fee.

    edge_pct is the modeled gap versus a $1 payout, as a percent of that payout,
    after fees only. It is not a promised return: one leg can miss, rules can
    differ, and a tie may not pay the model.
    """
    fee_a = fee_dollars(count, price_a, rate_a)
    fee_b = fee_dollars(count, price_b, rate_b)
    stake_a = count * price_a + fee_a
    stake_b = count * price_b + fee_b
    cost = stake_a + stake_b
    payout = float(count)
    edge = payout - cost
    return {
        "contracts": count,
        "fee_a": fee_a,
        "fee_b": fee_b,
        "stake_a": stake_a,
        "stake_b": stake_b,
        "cost": cost,
        "edge": edge,
        "edge_pct": (edge / payout * 100.0) if payout else 0.0,
        "net_per_pair": (cost / count) if count else None,
    }
