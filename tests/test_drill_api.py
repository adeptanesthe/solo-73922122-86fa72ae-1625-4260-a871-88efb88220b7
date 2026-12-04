"""End-to-end API tests for maintenance-margin drill accounts."""

from __future__ import annotations

import io


def csv_file(content: str, name: str = "SAMPLE.csv") -> dict:
    return {"file": (name, io.BytesIO(content.encode("utf-8")), "text/csv")}


# Four consecutive trading days, all on-time at 16:00.
BASE = """trade_date,publish_time,price
2026-01-05,2026-01-05T16:00:00+08:00,100
2026-01-06,2026-01-06T16:00:00+08:00,95
2026-01-07,2026-01-07T16:00:00+08:00,90
2026-01-08,2026-01-08T16:00:00+08:00,90
"""

# Day 2 initially missing (only a late 17:00 print, invisible at 16:30).
GAP = """trade_date,publish_time,price
2026-01-05,2026-01-05T16:00:00+08:00,100
2026-01-06,2026-01-06T17:00:00+08:00,95
2026-01-07,2026-01-07T16:00:00+08:00,90
2026-01-08,2026-01-08T16:00:00+08:00,90
"""

# On-time back-fill for the gapped day.
BACKFILL = """trade_date,publish_time,price
2026-01-06,2026-01-06T16:15:00+08:00,95
"""


def _create(client, **over):
    payload = {
        "name": "演练账甲",
        "start_date": "2026-01-05",
        "end_date": "2026-01-08",
        "initial_holdings": 1000,
        "initial_debt": 100000,
        "ratio_pct": 130,
    }
    payload.update(over)
    return client.post("/api/drills", json=payload)


# --------------------------------------------------------------------------- #
# Account creation & validation
# --------------------------------------------------------------------------- #
def test_create_drill_requires_imported_quotes(client):
    assert _create(client).status_code == 400


def test_create_drill_fixes_calendar_to_imported_trading_days(client):
    client.post("/api/batches", files=csv_file(BASE))
    resp = _create(client)
    assert resp.status_code == 200, resp.text
    account = resp.json()
    assert account["calendar"] == [
        "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08",
    ]
    assert account["settled_count"] == 0
    assert account["next_pending_date"] == "2026-01-05"
    assert account["end_holdings"] == 1000 and account["end_debt"] == 100000
    assert all(v == 0 for v in account["repayments"].values())
    assert account["statements"] == [] and account["pending_dates"] == account["calendar"]


def test_create_drill_validates_parameters(client):
    client.post("/api/batches", files=csv_file(BASE))
    assert _create(client, ratio_pct=100).status_code == 422  # must exceed 100%
    assert _create(client, ratio_pct=99).status_code == 422
    assert _create(client, initial_debt=-1).status_code == 422
    assert _create(client, initial_holdings=-1).status_code == 422
    assert _create(client, start_date="2026-02-01", end_date="2026-02-02").status_code == 400
    assert _create(client, start_date="2026-01-08", end_date="2026-01-05").status_code == 400
    assert _create(client, name=" ").status_code == 422


def test_drill_listing_and_404(client):
    client.post("/api/batches", files=csv_file(BASE))
    assert client.get("/api/drills").json() == []
    _create(client)
    listing = client.get("/api/drills").json()
    assert len(listing) == 1 and listing[0]["name"] == "演练账甲"
    assert client.get("/api/drills/999").status_code == 404


# --------------------------------------------------------------------------- #
# Self-test 1: missing price blocks, back-fill resumes from that day
# --------------------------------------------------------------------------- #
def test_missing_price_blocks_and_backfill_resumes(client):
    client.post("/api/batches", files=csv_file(GAP))
    account = _create(client).json()
    aid = account["id"]

    # first advance: day 1 settles, day 2 is blocked (only a 17:00 print)
    run1 = client.post(f"/api/drills/{aid}/advance").json()
    assert run1["blocked_date"] == "2026-01-06"
    assert "16:30" in run1["blocked_reason"]
    assert run1["booked"] == ["2026-01-05"]
    assert [s["trade_date"] for s in run1["account"]["statements"]] == ["2026-01-05"]

    # a second advance without new quotes cannot move past the blocked day
    run_again = client.post(f"/api/drills/{aid}/advance").json()
    assert run_again["booked"] == [] and run_again["blocked_date"] == "2026-01-06"

    # back-fill an on-time quote, then advance resumes from the blocked day
    client.post("/api/batches", files=csv_file(BACKFILL))
    run2 = client.post(f"/api/drills/{aid}/advance").json()
    assert run2["blocked_date"] is None
    assert run2["booked"] == ["2026-01-06", "2026-01-07", "2026-01-08"]
    statements = run2["account"]["statements"]
    assert [s["trade_date"] for s in statements] == [
        "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08",
    ]
    # the resumed day uses the back-filled quote and carries prior balances
    day2 = statements[1]
    assert day2["price"] == 95 and day2["source_batch_id"] == 2
    assert day2["begin_holdings"] == statements[0]["end_holdings"]
    assert day2["begin_debt"] == statements[0]["end_debt"]
    # every statement is internally consistent and integer-only
    for s in statements:
        assert s["status"] == "已结算"
        assert s["end_holdings"] >= 0 and s["end_debt"] >= 0
        assert s["end_holdings"] * s["price"] * 100 >= s["end_debt"] * 130 or s["end_debt"] == 0


def test_zero_price_blocks_like_missing_quote(client):
    zero = (
        "trade_date,publish_time,price\n"
        "2026-01-05,2026-01-05T16:00:00+08:00,100\n"
        "2026-01-06,2026-01-06T16:00:00+08:00,0\n"
        "2026-01-07,2026-01-07T16:00:00+08:00,90\n"
    )
    client.post("/api/batches", files=csv_file(zero))
    aid = _create(client, end_date="2026-01-07").json()["id"]
    run = client.post(f"/api/drills/{aid}/advance").json()
    assert run["blocked_date"] == "2026-01-06" and run["booked"] == ["2026-01-05"]
    # nonzero back-fill for the same day unlocks it and the run reaches the end
    client.post("/api/batches", files=csv_file(BACKFILL))
    run2 = client.post(f"/api/drills/{aid}/advance").json()
    assert run2["blocked_date"] is None
    assert [s["trade_date"] for s in run2["account"]["statements"]] == [
        "2026-01-05", "2026-01-06", "2026-01-07",
    ]


# --------------------------------------------------------------------------- #
# Self-test 2: repayments interleaved with settlement; settled days are locked
# --------------------------------------------------------------------------- #
def test_repayments_interleaved_and_settled_days_immutable(client):
    client.post("/api/batches", files=csv_file(BASE))
    aid = _create(client).json()["id"]

    # register a repayment for day 3 *before* any settlement
    r = client.post(
        f"/api/drills/{aid}/repayments",
        json={"trade_date": "2026-01-07", "amount": 5000},
    )
    assert r.status_code == 200 and r.json()["repayments"]["2026-01-07"] == 5000

    # settle only day 1 (advance stops at the end of available data — all 4
    # days are bookable, so instead settle, then try to amend day 1)
    run1 = client.post(f"/api/drills/{aid}/advance").json()
    assert run1["blocked_date"] is None and len(run1["booked"]) == 4
    day1 = run1["account"]["statements"][0]
    day3 = run1["account"]["statements"][2]
    # the pre-registered repayment is booked on day 3, capped at the debt left
    assert day3["repayment_registered"] == 5000
    assert day3["repayment_applied"] == min(5000, day3["begin_debt"])

    # settled days reject repayment edits
    locked = client.post(
        f"/api/drills/{aid}/repayments",
        json={"trade_date": "2026-01-05", "amount": 1},
    )
    assert locked.status_code == 409 and "已结算" in locked.json()["detail"]

    # re-advancing changes nothing: statements are immutable
    run2 = client.post(f"/api/drills/{aid}/advance").json()
    assert run2["booked"] == []
    assert run2["account"]["statements"][0] == day1


def test_repayment_modified_before_settlement_takes_effect(client):
    client.post("/api/batches", files=csv_file(GAP))  # day 2 blocked initially
    aid = _create(client).json()["id"]

    # register, then modify a repayment on the not-yet-settled day 3
    client.post(f"/api/drills/{aid}/repayments",
                json={"trade_date": "2026-01-07", "amount": 1000})
    upd = client.post(f"/api/drills/{aid}/repayments",
                      json={"trade_date": "2026-01-07", "amount": 9000})
    assert upd.status_code == 200 and upd.json()["repayments"]["2026-01-07"] == 9000

    client.post(f"/api/drills/{aid}/advance")  # settles day 1, blocks on day 2
    # still editable while day 3 is unsettled
    upd2 = client.post(f"/api/drills/{aid}/repayments",
                       json={"trade_date": "2026-01-07", "amount": 7000})
    assert upd2.status_code == 200

    client.post("/api/batches", files=csv_file(BACKFILL))
    out = client.post(f"/api/drills/{aid}/advance").json()
    day3 = next(s for s in out["account"]["statements"] if s["trade_date"] == "2026-01-07")
    # the last modification (7000) is what gets booked; applied amount is
    # capped at whatever debt remains after the previous days' settlements
    assert day3["repayment_registered"] == 7000
    assert day3["repayment_applied"] == min(7000, day3["begin_debt"])


def test_repayment_rejects_unknown_day_and_negative_amount(client):
    client.post("/api/batches", files=csv_file(BASE))
    aid = _create(client).json()["id"]
    bad_day = client.post(
        f"/api/drills/{aid}/repayments",
        json={"trade_date": "2026-02-02", "amount": 100},
    )
    assert bad_day.status_code == 409 and "日历" in bad_day.json()["detail"]
    bad_amt = client.post(
        f"/api/drills/{aid}/repayments",
        json={"trade_date": "2026-01-05", "amount": -5},
    )
    assert bad_amt.status_code == 422


# --------------------------------------------------------------------------- #
# Booking uses the quote visible at booking time; later imports don't rewrite
# --------------------------------------------------------------------------- #
def test_settled_statement_keeps_quote_visible_at_booking_time(client):
    client.post("/api/batches", files=csv_file(BASE))
    aid = _create(client).json()["id"]
    client.post(f"/api/drills/{aid}/advance")
    before = client.get(f"/api/drills/{aid}").json()["statements"]

    # a later, higher revision for an already settled day must not rewrite it
    revision = (
        "trade_date,publish_time,price\n"
        "2026-01-05,2026-01-05T16:20:00+08:00,177\n"
    )
    client.post("/api/batches", files=csv_file(revision))
    after = client.post(f"/api/drills/{aid}/advance").json()["account"]["statements"]
    assert after == before
    assert after[0]["price"] == 100  # original booking price preserved


# --------------------------------------------------------------------------- #
# Forced sale, refund and shortfall end-to-end
# --------------------------------------------------------------------------- #
def test_forced_sale_refund_and_full_clearance(client):
    client.post("/api/batches", files=csv_file(BASE))
    # day 1: repay 20000, then forced sale; day 4: overpay to clear everything
    aid = _create(client).json()["id"]
    client.post(f"/api/drills/{aid}/repayments",
                json={"trade_date": "2026-01-05", "amount": 20000})
    client.post(f"/api/drills/{aid}/repayments",
                json={"trade_date": "2026-01-07", "amount": 5000})
    client.post(f"/api/drills/{aid}/repayments",
                json={"trade_date": "2026-01-08", "amount": 99999})
    out = client.post(f"/api/drills/{aid}/advance").json()["account"]["statements"]

    day1, day2, day3, day4 = out
    assert day1["repayment_applied"] == 20000 and day1["shares_sold"] > 0
    assert day2["begin_debt"] == day1["end_debt"]
    assert day3["repayment_applied"] == 5000
    assert day4["end_debt"] == 0
    assert day4["refund"] == 99999 - day4["repayment_applied"]
    # shares and debt only move down; refunds never negative
    for s in out:
        assert s["end_holdings"] <= s["begin_holdings"]
        assert s["end_debt"] <= s["begin_debt"]
        assert s["refund"] >= 0 and s["shares_sold"] >= 0


def test_uncovered_shortfall_is_listed(client):
    csv = (
        "trade_date,publish_time,price\n"
        "2026-01-05,2026-01-05T16:00:00+08:00,50\n"
        "2026-01-06,2026-01-06T16:00:00+08:00,50\n"
    )
    client.post("/api/batches", files=csv_file(csv))
    aid = _create(client, initial_holdings=100, initial_debt=8000,
                  end_date="2026-01-06").json()["id"]
    out = client.post(f"/api/drills/{aid}/advance").json()
    assert out["account"]["uncovered_dates"] == ["2026-01-05", "2026-01-06"]
    day1 = out["account"]["statements"][0]
    assert day1["status"] == "卖尽未达标"
    assert day1["shares_sold"] == 100 and day1["end_debt"] == 3000
    # day 2 has no shares left to sell; the residual debt carries as shortfall
    day2 = out["account"]["statements"][1]
    assert day2["status"] == "卖尽未达标"
    assert day2["shares_sold"] == 0 and day2["end_debt"] == 3000
    summary = client.get("/api/drills").json()[0]
    assert summary["uncovered_dates"] == ["2026-01-05", "2026-01-06"]
    assert summary["end_debt"] == 3000


def test_reset_clears_drill_accounts(client):
    client.post("/api/batches", files=csv_file(BASE))
    _create(client)
    assert len(client.get("/api/drills").json()) == 1
    client.delete("/api/state")
    assert client.get("/api/drills").json() == []
