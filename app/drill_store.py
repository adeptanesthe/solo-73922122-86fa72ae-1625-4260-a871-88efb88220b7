"""In-memory store for drill (maintenance-margin) accounts.

An account fixes its trading calendar at creation time.  Quote back-fills
always go through the main :class:`~app.store.Store` (the same imported data
set feeds every account); an account only keeps its own parameters, its
per-day repayment register and its immutable settled statements.
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timezone
from typing import Sequence


class DrillStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._accounts: dict[int, dict] = {}
        self._next_id = 1

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def reset(self) -> None:
        with self._lock:
            self._accounts.clear()
            self._next_id = 1

    def create_account(
        self,
        name: str,
        calendar: Sequence[date],
        holdings: int,
        debt: int,
        ratio_pct: int,
    ) -> dict:
        with self._lock:
            account_id = self._next_id
            self._next_id += 1
            now = datetime.now(timezone.utc).isoformat()
            account = {
                "id": account_id,
                "name": name,
                "calendar": [d.isoformat() for d in calendar],
                "initial_holdings": holdings,
                "initial_debt": debt,
                "ratio_pct": ratio_pct,
                "repayments": {d.isoformat(): 0 for d in calendar},
                "statements": [],
                "created_at": now,
                "updated_at": now,
            }
            self._accounts[account_id] = account
            return self.get_account(account_id)  # type: ignore[return-value]

    def list_accounts(self) -> list[dict]:
        with self._lock:
            return [self._summary(self._accounts[k]) for k in sorted(self._accounts)]

    def get_account(self, account_id: int) -> dict | None:
        with self._lock:
            account = self._accounts.get(account_id)
            return self._detail(account) if account else None

    def _raw(self, account_id: int) -> dict | None:
        return self._accounts.get(account_id)

    def set_repayment(self, account_id: int, day: str, amount: int) -> dict:
        """Register or replace the repayment for a not-yet-settled calendar day."""
        with self._lock:
            account = self._accounts.get(account_id)
            if account is None:
                raise KeyError(account_id)
            if day not in account["repayments"]:
                raise ValueError(
                    f"{day} 不在演练账 #{account_id} 的固定日历内，不能登记还款"
                )
            settled = {s["trade_date"] for s in account["statements"]}
            if day in settled:
                raise ValueError(
                    f"{day} 已结算：结算时已锁定当时报价与还款，不能再修改"
                )
            account["repayments"][day] = amount
            account["updated_at"] = datetime.now(timezone.utc).isoformat()
            return self._detail(account)  # type: ignore[return-value]

    def replace_statements(self, account_id: int, statements: list[dict]) -> None:
        with self._lock:
            account = self._accounts.get(account_id)
            if account is None:
                raise KeyError(account_id)
            account["statements"] = statements
            account["updated_at"] = datetime.now(timezone.utc).isoformat()

    def _summary(self, account: dict) -> dict:
        statements = account["statements"]
        settled_dates = [s["trade_date"] for s in statements]
        next_day = next(
            (d for d in account["calendar"] if d not in set(settled_dates)), None
        )
        uncovered = [s["trade_date"] for s in statements if s["status"] == "卖尽未达标"]
        latest = statements[-1] if statements else None
        return {
            "id": account["id"],
            "name": account["name"],
            "calendar": list(account["calendar"]),
            "initial_holdings": account["initial_holdings"],
            "initial_debt": account["initial_debt"],
            "ratio_pct": account["ratio_pct"],
            "settled_count": len(statements),
            "next_pending_date": next_day,
            "uncovered_dates": uncovered,
            "end_holdings": latest["end_holdings"] if latest else account["initial_holdings"],
            "end_debt": latest["end_debt"] if latest else account["initial_debt"],
            "created_at": account["created_at"],
            "updated_at": account["updated_at"],
        }

    def _detail(self, account: dict) -> dict:
        detail = self._summary(account)
        detail["repayments"] = dict(account["repayments"])
        detail["statements"] = [dict(s) for s in account["statements"]]
        # Days that have not been booked yet, in calendar order.
        settled = {s["trade_date"] for s in account["statements"]}
        detail["pending_dates"] = [d for d in account["calendar"] if d not in settled]
        return detail
