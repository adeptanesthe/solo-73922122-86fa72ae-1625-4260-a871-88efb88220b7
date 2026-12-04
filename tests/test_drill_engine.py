"""Unit tests for the maintenance-margin drill engine (pure functions)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.drill import (
    STATUS_BLOCKED,
    STATUS_SETTLED,
    STATUS_UNCOVERED,
    Quote,
    advance,
    cutoff_quote,
    settle_day,
    shares_to_restore_ratio,
)
from app.engine import Record

TZ = timezone(timedelta(hours=8))


def rec(seq: int, day: str, price: int, hour: int = 16, minute: int = 0, batch: int = 1) -> Record:
    d = date.fromisoformat(day)
    return Record(
        seq=seq,
        batch_id=batch,
        trade_date=d,
        publish_dt=datetime.combine(d, datetime.min.time(), TZ).replace(
            hour=hour, minute=minute
        ),
        price=price,
    )


def quote(price: int, day: str = "2026-01-05") -> Quote:
    d = date.fromisoformat(day)
    return Quote(price, datetime.combine(d, datetime.min.time(), TZ).replace(hour=16), 1, 1)


# --------------------------------------------------------------------------- #
# shares_to_restore_ratio
# --------------------------------------------------------------------------- #
def test_no_sale_when_ratio_already_met():
    # 1000 shares * 100 = 100000; debt 50000 * 130% = 65000 -> compliant
    assert shares_to_restore_ratio(1000, 100, 50000, 130) == 0
    # exact boundary: MV*100 == debt*ratio counts as compliant
    assert shares_to_restore_ratio(130, 100, 10000, 130) == 0


def test_sold_amount_is_the_minimal_whole_shares():
    # MV 100000 < debt 90000 * 1.30 = 117000 -> sale needed
    sell = shares_to_restore_ratio(1000, 100, 90000, 130)
    assert sell == 567
    # selling one share fewer must fail, the returned count must pass
    def compliant(s: int) -> bool:
        return (1000 - s) * 100 * 100 >= (90000 - s * 100) * 130

    assert compliant(sell)
    assert not compliant(sell - 1)


def test_liquidate_all_when_holdings_cannot_cover_debt():
    # total value 5000 < debt 8000 -> no achievable ratio, sell everything
    assert shares_to_restore_ratio(100, 50, 8000, 130) == 100
    assert shares_to_restore_ratio(100, 100, 10000, 130) == 100  # value == debt


def test_ratio_101_near_boundary():
    sell = shares_to_restore_ratio(1000, 100, 99500, 101)
    assert sell > 0
    ok = lambda s: (1000 - s) * 100 * 100 >= (99500 - s * 100) * 101
    assert ok(sell) and not ok(sell - 1)


def test_zero_debt_or_zero_holdings_needs_no_sale():
    assert shares_to_restore_ratio(1000, 100, 0, 130) == 0
    assert shares_to_restore_ratio(0, 100, 5000, 130) == 0


# --------------------------------------------------------------------------- #
# cutoff_quote
# --------------------------------------------------------------------------- #
def test_cutoff_quote_picks_latest_at_or_before_16_30():
    records = [
        rec(1, "2026-01-05", 100, 16, 0),
        rec(2, "2026-01-05", 101, 16, 30),       # exactly 16:30 counts
        rec(3, "2026-01-05", 102, 16, 31, 2),   # one minute late, invisible
    ]
    q = cutoff_quote(records, date(2026, 1, 5))
    assert q is not None and q.price == 101 and q.source_seq == 2


def test_cutoff_quote_missing_or_zero_is_none():
    records = [
        rec(1, "2026-01-06", 0, 16, 0),                       # zero price unusable
        rec(2, "2026-01-06", 50, 16, 31, 2),                  # late quote unusable at cutoff
        rec(3, "2026-01-07", 0, 16, 0),
        rec(4, "2026-01-07", 0, 16, 30),                      # all on-time prints zero
    ]
    assert cutoff_quote(records, date(2026, 1, 6)) is None
    assert cutoff_quote(records, date(2026, 1, 7)) is None
    assert cutoff_quote(records, date(2026, 1, 8)) is None   # no quote at all


def test_cutoff_quote_late_backfill_then_becomes_available():
    records = [rec(1, "2026-01-06", 77, 17, 0)]
    assert cutoff_quote(records, date(2026, 1, 6)) is None
    records.append(rec(2, "2026-01-06", 78, 16, 15, 2))
    q = cutoff_quote(records, date(2026, 1, 6))
    assert q is not None and q.price == 78 and q.source_batch_id == 2


# --------------------------------------------------------------------------- #
# settle_day
# --------------------------------------------------------------------------- #
def test_settle_blocked_day_changes_nothing_but_keeps_registered_repayment():
    st = settle_day(date(2026, 1, 5), None, 1234, 100, 8000, 130)
    assert st["status"] == STATUS_BLOCKED
    assert st["repayment_registered"] == 1234 and st["repayment_applied"] == 0
    assert st["end_holdings"] == 100 and st["end_debt"] == 8000
    assert st["price"] is None and st["shares_sold"] == 0


def test_settle_repayment_first_then_forced_sale():
    # debt 100000, repay 20000 first -> 80000; price 100, holdings 1000, ratio 130
    st = settle_day(date(2026, 1, 5), quote(100), 20000, 1000, 100000, 130)
    assert st["status"] == STATUS_SETTLED
    assert st["repayment_applied"] == 20000
    assert st["shares_sold"] == shares_to_restore_ratio(1000, 100, 80000, 130)
    assert st["sale_proceeds"] == st["shares_sold"] * 100
    # balances tie out
    assert st["end_holdings"] == 1000 - st["shares_sold"]
    assert st["end_debt"] == 80000 - st["sale_proceeds"]
    assert st["end_debt"] >= 0 and st["refund"] == 0
    assert st["end_holdings"] * 100 * 100 >= st["end_debt"] * 130


def test_settle_overpayment_is_refunded():
    st = settle_day(date(2026, 1, 5), quote(90), 99999, 714, 47160, 130)
    assert st["status"] == STATUS_SETTLED
    assert st["repayment_applied"] == 47160
    assert st["refund"] == 99999 - 47160
    assert st["end_debt"] == 0 and st["shares_sold"] == 0


def test_settle_sale_proceeds_above_debt_refunded():
    # debt 900, holdings 10, p 100 -> MV 1000 < 1170, a forced sale is needed;
    # the minimum sale (6 shares = 600) restores the ratio without clearing
    # the whole debt, then a near-full-debt case shows the refund path:
    # debt 950 -> selling 10 shares (1000) clears it and refunds 50.
    st = settle_day(date(2026, 1, 5), quote(100), 0, 10, 900, 130)
    assert st["shares_sold"] == 6 and st["end_debt"] == 300 and st["refund"] == 0

    st2 = settle_day(date(2026, 1, 5), quote(100), 0, 10, 950, 130)
    assert st2["shares_sold"] == 8  # minimal: 8 leaves 2 shares vs debt 150, ratio met
    assert st2["sale_proceeds"] == 800 and st2["end_debt"] == 150
    assert st2["refund"] == 0

    # full-liquidation case where proceeds exceed the remaining debt -> refund
    st3 = settle_day(date(2026, 1, 5), quote(100), 0, 10, 999, 130)
    assert st3["shares_sold"] == 10 and st3["sale_proceeds"] == 1000
    assert st3["end_debt"] == 0 and st3["refund"] == 1


def test_settle_liquidation_shortfall_status():
    st = settle_day(date(2026, 1, 5), quote(50), 0, 100, 8000, 130)
    assert st["status"] == STATUS_UNCOVERED
    assert st["shares_sold"] == 100 and st["end_holdings"] == 0
    assert st["end_debt"] == 3000 and st["shortfall_debt"] == 3000


def test_settle_records_original_quote_identity():
    q = Quote(103, datetime(2026, 1, 5, 16, 0, tzinfo=TZ), 7, 99)
    st = settle_day(date(2026, 1, 5), q, 0, 1000, 50000, 130)
    assert st["price"] == 103
    assert st["source_batch_id"] == 7 and st["source_seq"] == 99
    assert st["publish_time"] == q.publish_dt.isoformat()


# --------------------------------------------------------------------------- #
# advance
# --------------------------------------------------------------------------- #
def _calendar() -> list[date]:
    return [date.fromisoformat(d) for d in
            ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]]


def test_advance_stops_at_first_blocked_day_and_resumes_after_backfill():
    days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
    records = [
        rec(1, days[0], 100),
        # day 1 (2026-01-06) has no on-time quote yet
        rec(4, days[2], 90),
        rec(5, days[3], 90),
    ]
    reps = {date.fromisoformat(d): 0 for d in days}
    reps[date.fromisoformat(days[0])] = 20000
    reps[date.fromisoformat(days[2])] = 5000
    reps[date.fromisoformat(days[3])] = 99999

    first = advance(_calendar(), records, reps, 1000, 100000, 130, [])
    assert [s["trade_date"] for s in first] == [days[0]]
    end_h, end_d = first[-1]["end_holdings"], first[-1]["end_debt"]

    # back-fill the missing day with an on-time quote, then resume
    records.append(rec(6, days[1], 95))
    second = advance(_calendar(), records, reps, 1000, 100000, 130, first)
    assert [s["trade_date"] for s in second] == days
    # the previously settled statement is byte-for-byte unchanged
    assert second[0] == first[0]
    # resume used the carried balances, not the initial ones
    assert second[1]["begin_holdings"] == end_h and second[1]["begin_debt"] == end_d
    # last day overpayment refunded, debt fully cleared
    assert second[-1]["end_debt"] == 0
    assert second[-1]["refund"] == 99999 - second[-1]["repayment_applied"]


def test_advance_zero_price_blocks_then_nonzero_backfill_resumes():
    days = ["2026-01-05", "2026-01-06"]
    records = [rec(1, days[0], 100), rec(2, days[1], 0)]
    reps = {date.fromisoformat(d): 0 for d in days}
    first = advance([date.fromisoformat(d) for d in days], records, reps, 100, 5000, 130, [])
    assert [s["trade_date"] for s in first] == [days[0]]
    records.append(rec(3, days[1], 99, 16, 15, batch=2))
    second = advance([date.fromisoformat(d) for d in days], records, reps, 100, 5000, 130, first)
    assert [s["trade_date"] for s in second] == days
    assert second[1]["price"] == 99 and second[1]["source_batch_id"] == 2


def test_advance_carries_shortfall_into_next_day():
    days = ["2026-01-05", "2026-01-06"]
    records = [rec(1, days[0], 50), rec(2, days[1], 50)]
    reps = {date.fromisoformat(d): 0 for d in days}
    out = advance([date.fromisoformat(d) for d in days], records, reps, 100, 8000, 130, [])
    assert out[0]["status"] == STATUS_UNCOVERED
    assert out[1]["begin_debt"] == 3000 and out[1]["begin_holdings"] == 0
    # no shares left: nothing can be sold; debt keeps carrying
    assert out[1]["end_debt"] == 3000 and out[1]["shares_sold"] == 0
