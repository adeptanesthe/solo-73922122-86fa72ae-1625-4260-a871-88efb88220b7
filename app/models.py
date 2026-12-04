"""Pydantic request/response models."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class QuoteOut(BaseModel):
    seq: int
    batch_id: int
    trade_date: str
    publish_time: str
    price: int


class BatchOut(BaseModel):
    id: int
    filename: str
    symbol: str
    timezone: str
    record_count: int
    imported_at: str


class ReplayQuoteDetail(BaseModel):
    price: int | None
    publish_time: str | None
    source_batch_id: int | None
    source_seq: int | None


class ReplayWindowPoint(BaseModel):
    trade_date: str
    price: int | None
    source_batch_id: int | None


class DivergenceDetail(BaseModel):
    trade_date: str
    cutoff_position: int
    revised_position: int
    cutoff_quote: ReplayQuoteDetail
    revised_quote: ReplayQuoteDetail
    cutoff_missing_dates: list[str]
    revised_missing_dates: list[str]
    cutoff_window: list[ReplayWindowPoint]
    revised_window: list[ReplayWindowPoint]


class ReplayRow(BaseModel):
    trade_date: str
    cutoff_position: int
    revised_position: int
    cutoff_rule: str
    revised_rule: str
    cutoff_price: int | None
    revised_price: int | None
    cutoff_mean: float | None
    revised_mean: float | None
    cutoff_missing_dates: list[str]
    revised_missing_dates: list[str]
    cutoff_source_batch_id: int | None
    revised_source_batch_id: int | None
    cutoff_publish_time: str | None
    revised_publish_time: str | None


class ReplayResult(BaseModel):
    n: int
    batch_ids: list[int]
    trading_days: list[str]
    rows: list[ReplayRow]
    first_divergence: DivergenceDetail | None
    computed_at: str
    symbol: str
    timezone: str
    total_records: int
    batches: list[BatchOut]


class ReplayResultSummary(BaseModel):
    n: int
    batch_ids: list[int]
    computed_at: str
    symbol: str
    timezone: str
    total_records: int
    row_count: int
    first_divergence_date: str | None
    batches: list[BatchOut]


# --------------------------------------------------------------------------- #
# Maintenance-margin drill
# --------------------------------------------------------------------------- #
class DrillCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    start_date: str  # inclusive calendar bound, ISO date
    end_date: str  # inclusive calendar bound, ISO date
    initial_holdings: int = Field(ge=0)
    initial_debt: int = Field(ge=0)
    ratio_pct: int = Field(ge=101)  # integer percentage strictly above 100%

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("演练账名称不能为空白")
        return value


class DrillStatement(BaseModel):
    trade_date: str
    status: str
    price: int | None
    publish_time: str | None
    source_batch_id: int | None
    source_seq: int | None
    repayment_registered: int
    repayment_applied: int
    shares_sold: int
    sale_proceeds: int
    refund: int
    begin_holdings: int
    begin_debt: int
    end_holdings: int
    end_debt: int
    market_value: int
    maintenance_threshold: int | None
    shortfall_debt: int


class DrillAccountSummary(BaseModel):
    id: int
    name: str
    calendar: list[str]
    initial_holdings: int
    initial_debt: int
    ratio_pct: int
    settled_count: int
    next_pending_date: str | None
    uncovered_dates: list[str]
    end_holdings: int
    end_debt: int
    created_at: str
    updated_at: str


class DrillAccountDetail(DrillAccountSummary):
    repayments: dict[str, int]
    statements: list[DrillStatement]
    pending_dates: list[str]


class RepaymentIn(BaseModel):
    trade_date: str
    amount: int = Field(ge=0)


class AdvanceResult(BaseModel):
    account: DrillAccountDetail
    booked: list[str]
    blocked_date: str | None
    blocked_reason: str | None
