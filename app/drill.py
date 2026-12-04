"""Maintenance-margin drill engine (pure functions, integer cents only).

A drill account (演练账) fixes a calendar of trading days once, at creation
time.  Advancing means settling the calendar days strictly in order: every
trading day uses the *last quote published by 16:30 (inclusive)* of that day.
A day without any such quote, or whose chosen quote is zero, cannot be booked
and blocks the whole run until the quote is back-filled; advancing then
resumes from that very day.

Settlement of one bookable day, in order:

1. The repayment registered for that day is applied first.  Any amount above
   the debt still owed is refunded immediately (debt never goes negative).
2. If the holdings' market value is below ``remaining debt * ratio / 100``,
   the minimum whole number of shares that restores the ratio at that day's
   price is sold; sale proceeds repay the remaining debt and any excess is
   again refunded.
3. If even selling every share fails to restore the ratio, the remaining
   debt is carried as a shortfall (status ``uncovered``).

All money is integer cents, so every comparison below is exact; no float is
ever used in the accounting.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Sequence

from .engine import Record

CUTOFF_TIME = time(16, 30)

# Statement statuses (Chinese label kept as the stable wire value).
STATUS_SETTLED = "已结算"          # booked, ratio satisfied (possibly with zero debt)
STATUS_UNCOVERED = "卖尽未达标"    # every share sold but the ratio is still not met
STATUS_BLOCKED = "缺价挂起"        # not booked: no on-time quote, or a zero quote


@dataclass(frozen=True)
class Quote:
    """The quote chosen for one trading day at booking time."""

    price: int
    publish_dt: datetime
    source_batch_id: int
    source_seq: int


def cutoff_quote(records: Sequence[Record], day: date) -> Quote | None:
    """Latest quote for ``day`` published at or before 16:30, else ``None``.

    A quote whose price is zero is treated as unusable (same effect as a
    missing quote): the day cannot be booked on it.
    """
    tzinfo = records[0].publish_dt.tzinfo
    deadline = datetime.combine(day, CUTOFF_TIME, tzinfo=tzinfo)
    candidates = [
        r
        for r in records
        if r.trade_date == day and r.publish_dt <= deadline and r.price > 0
    ]
    if not candidates:
        return None
    chosen = max(candidates, key=lambda r: (r.publish_dt, r.seq))
    return Quote(
        price=chosen.price,
        publish_dt=chosen.publish_dt,
        source_batch_id=chosen.batch_id,
        source_seq=chosen.seq,
    )


def shares_to_restore_ratio(
    holdings: int, price: int, debt: int, ratio_pct: int
) -> int:
    """Minimum whole shares to sell so that the maintenance ratio holds.

    Returns ``0`` when no sale is needed.  The caller must first have applied
    the day's repayment, so ``debt`` is the debt *after* repayment.

    Exact integer derivation.  Selling ``s`` shares at price ``p``::

        remaining shares  h' = h - s
        remaining debt    d' = max(d - s*p, 0)

    The ratio is restored once ``h' * p * 100 >= d' * m`` (``m`` = ratio %).
    """
    if holdings <= 0 or debt <= 0:
        return 0
    # Already compliant?  market value * 100 vs debt * ratio — exact integers.
    if holdings * price * 100 >= debt * ratio_pct:
        return 0

    # If liquidating everything cannot even repay the debt, no ratio is
    # achievable: sell all shares and leave the residual debt as shortfall.
    if holdings * price <= debt:
        return holdings

    # Here total holdings value exceeds the debt, so a finite minimum sale
    # exists.  While debt > 0 after the sale (s*p < d):
    #   (h-s)*p*100 >= (d-s*p)*m
    #   s >= (m*d - 100*h*p) / ((m - 100)*p)
    numerator = ratio_pct * debt - 100 * holdings * price
    denominator = (ratio_pct - 100) * price
    sell = (numerator + denominator - 1) // denominator  # ceil division, both > 0
    sell = max(1, min(sell, holdings))

    # Guard against any off-by-one at the integer boundary: walk up until the
    # ratio genuinely holds (or nothing is left to sell).
    while sell < holdings:
        new_holdings = holdings - sell
        new_debt = debt - sell * price  # > 0 in this branch
        if new_holdings * price * 100 >= new_debt * ratio_pct:
            break
        sell += 1
    return sell


def settle_day(
    day: date,
    quote: Quote | None,
    repayment: int,
    holdings: int,
    debt: int,
    ratio_pct: int,
) -> dict:
    """Produce one immutable statement for a calendar day.

    ``holdings`` / ``debt`` are the carried-in balances from the previous
    (already settled) day.  When ``quote`` is ``None`` (missing or zero price)
    the day is not booked: balances carry forward untouched.
    """
    if quote is None:
        return {
            "trade_date": day.isoformat(),
            "status": STATUS_BLOCKED,
            "price": None,
            "publish_time": None,
            "source_batch_id": None,
            "source_seq": None,
            "repayment_registered": repayment,
            "repayment_applied": 0,
            "shares_sold": 0,
            "sale_proceeds": 0,
            "refund": 0,
            "begin_holdings": holdings,
            "begin_debt": debt,
            "end_holdings": holdings,
            "end_debt": debt,
            "market_value": 0,  # no usable price today
            "maintenance_threshold": None,
            "shortfall_debt": debt,
        }

    price = quote.price
    begin_holdings = holdings
    begin_debt = debt

    # Step 1: repayment first; anything above the debt is refunded at once.
    applied_repay = min(repayment, debt)
    refund_repay = repayment - applied_repay
    debt -= applied_repay

    # Step 2: maintenance check and forced sale.
    market_value = holdings * price
    threshold = debt * ratio_pct  # compare against market_value * 100
    shares_sold = 0
    sale_proceeds = 0
    refund_sale = 0
    status = STATUS_SETTLED
    shortfall = 0

    if debt > 0 and market_value * 100 < threshold:
        shares_sold = shares_to_restore_ratio(holdings, price, debt, ratio_pct)
        sale_proceeds = shares_sold * price
        holdings -= shares_sold
        # Proceeds repay the remaining debt; excess is refunded.
        applied_sale = min(sale_proceeds, debt)
        refund_sale = sale_proceeds - applied_sale
        debt -= applied_sale
        market_value = holdings * price
        if debt > 0 and market_value * 100 < debt * ratio_pct:
            status = STATUS_UNCOVERED
            shortfall = debt

    refund = refund_repay + refund_sale
    return {
        "trade_date": day.isoformat(),
        "status": status,
        "price": price,
        "publish_time": quote.publish_dt.isoformat(),
        "source_batch_id": quote.source_batch_id,
        "source_seq": quote.source_seq,
        "repayment_registered": repayment,
        "repayment_applied": applied_repay,
        "shares_sold": shares_sold,
        "sale_proceeds": sale_proceeds,
        "refund": refund,
        "begin_holdings": begin_holdings,
        "begin_debt": begin_debt,
        "end_holdings": holdings,
        "end_debt": debt,
        "market_value": market_value,
        "maintenance_threshold": threshold,
        "shortfall_debt": shortfall,
    }


def advance(
    calendar: Sequence[date],
    records: Sequence[Record],
    repayments: dict[date, int],
    start_holdings: int,
    start_debt: int,
    ratio_pct: int,
    already_settled: Sequence[dict],
) -> list[dict]:
    """Settle calendar days in order, stopping at the first blocked day.

    ``already_settled`` are statements from previous runs (a prefix of the
    calendar).  They are immutable; the run continues from the first day not
    yet settled and uses the carried balances of the last settled statement.
    Returns the full ordered list of statements (old ones plus the new ones).
    """
    statements = [dict(s) for s in already_settled]
    settled_dates = {s["trade_date"] for s in statements}
    if statements:
        last = statements[-1]
        holdings, debt = last["end_holdings"], last["end_debt"]
    else:
        holdings, debt = start_holdings, start_debt

    for day in calendar:
        if day.isoformat() in settled_dates:
            continue
        quote = cutoff_quote(records, day)
        statement = settle_day(
            day,
            quote,
            repayments.get(day, 0),
            holdings,
            debt,
            ratio_pct,
        )
        if statement["status"] == STATUS_BLOCKED:
            # Not booked: do not append, do not mutate balances.  Back-fill the
            # quote and advance again to resume from this day.
            break
        statements.append(statement)
        holdings, debt = statement["end_holdings"], statement["end_debt"]
    return statements
