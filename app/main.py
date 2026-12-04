"""FastAPI application: offline moving-average replay."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import sample
from .csv_import import CsvError, _offset_str, parse_csv
from .drill import advance
from .drill_store import DrillStore
from .engine import run_replay
from .models import (
    AdvanceResult,
    BatchOut,
    DrillAccountDetail,
    DrillAccountSummary,
    DrillCreate,
    QuoteOut,
    RepaymentIn,
    ReplayResult,
    ReplayResultSummary,
)
from .store import Store

app = FastAPI(title="离线均线回放与维持担保演练", version="2.0.0")
store = Store()
drill_store = DrillStore()

# Latest successful replay. A failed replay never overwrites this.
_last_result: dict | None = None

STATIC_DIR = Path(__file__).parent / "static"


# --------------------------------------------------------------------------- #
# Data ingestion
# --------------------------------------------------------------------------- #
@app.post("/api/sample", response_model=list[BatchOut])
def load_builtin_sample() -> list[dict]:
    """Load the two built-in synthetic batches (only on an empty store)."""
    with store.lock:
        if store.list_batches():
            raise HTTPException(
                status_code=409,
                detail="已存在导入批次；请先清空数据再载入内置样例",
            )
        created = []
        for filename, content in (
            (sample.ON_TIME_BATCH_NAME + ".csv", sample.on_time_csv()),
            (sample.REVISION_BATCH_NAME + ".csv", sample.revision_csv()),
        ):
            rows = parse_csv(content.encode("utf-8"))
            created.append(store.add_batch(filename, sample.SYMBOL, rows))
        return created


@app.post("/api/batches", response_model=BatchOut)
async def upload_batch(file: UploadFile = File(...)) -> dict:
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    try:
        rows = parse_csv(content)  # full validation first — atomic on failure
    except CsvError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    filename = file.filename or "uploaded.csv"
    symbol = Path(filename).stem
    with store.lock:
        if store.symbol is not None and symbol != store.symbol:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"批次标的 {symbol!r} 与已导入标的 {store.symbol!r} 不一致；"
                    "本页仅回放同一标的，请清空后重新导入"
                ),
            )
        offset = _offset_str(rows[0].publish_dt)
        if store.timezone is not None and offset != store.timezone:
            raise HTTPException(
                status_code=409,
                detail=f"文件时区 {offset} 与已有数据时区 {store.timezone} 不一致；同一标的必须使用同一时区",
            )
        existing = store.existing_keys()
        duplicates = [
            (d.isoformat(), dt.isoformat()) for (d, dt) in existing.intersection(
                {(r.trade_date, r.publish_dt) for r in rows}
            )
        ]
        if duplicates:
            raise HTTPException(
                status_code=409,
                detail=f"以下（交易日, 发布时间）已存在，重复导入被拒绝：{duplicates}",
            )
        return store.add_batch(filename, symbol, rows)


@app.get("/api/batches", response_model=list[BatchOut])
def list_batches() -> list[dict]:
    with store.lock:
        return store.list_batches()


@app.get("/api/quotes", response_model=list[QuoteOut])
def list_quotes() -> list[dict]:
    with store.lock:
        return store.quotes()


@app.delete("/api/state")
def reset_state() -> dict:
    with store.lock:
        store.reset()
    with drill_store.lock:
        drill_store.reset()
    return {"status": "cleared"}


# --------------------------------------------------------------------------- #
# Replay
# --------------------------------------------------------------------------- #
@app.post("/api/replay", response_model=ReplayResult)
def replay(n: int) -> dict:
    global _last_result
    if n <= 0:
        raise HTTPException(status_code=400, detail="N 必须为正整数")
    with store.lock:
        records = store.records_snapshot()
        batch_ids = store.batch_ids()
        batches = store.list_batches()
        symbol = store.symbol
        tz = store.timezone
    if not records:
        raise HTTPException(status_code=400, detail="尚未导入任何报价批次")

    try:
        result = run_replay(records, n=n, batch_ids=batch_ids)
    except Exception as exc:  # keep the previous result untouched
        raise HTTPException(status_code=500, detail=f"回放失败，已保留上次结果：{exc}") from exc

    result["computed_at"] = datetime.now(timezone.utc).isoformat()
    result["symbol"] = symbol
    result["timezone"] = tz
    result["total_records"] = len(records)
    result["batches"] = batches
    _last_result = result
    return result


@app.get("/api/replay/last", response_model=ReplayResult | None)
def last_replay() -> dict | None:
    return _last_result


@app.get("/api/replay/last/summary", response_model=ReplayResultSummary | None)
def last_replay_summary() -> dict | None:
    if _last_result is None:
        return None
    r = _last_result
    return {
        "n": r["n"],
        "batch_ids": r["batch_ids"],
        "computed_at": r["computed_at"],
        "symbol": r["symbol"],
        "timezone": r["timezone"],
        "total_records": r["total_records"],
        "row_count": len(r["rows"]),
        "first_divergence_date": r["first_divergence"]["trade_date"]
        if r["first_divergence"]
        else None,
        "batches": r["batches"],
    }


# --------------------------------------------------------------------------- #
# Maintenance-margin drill accounts
# --------------------------------------------------------------------------- #
def _all_trading_days() -> list[date]:
    """Trading days known to the imported data set, in calendar order."""
    return sorted({r.trade_date for r in store.records_snapshot()})


def _blocked_reason(day: date) -> str:
    """Why ``day`` cannot be booked right now (caller holds store.lock)."""
    tzinfo = store.records_snapshot()[0].publish_dt.tzinfo
    deadline = datetime.combine(day, datetime.min.time(), tzinfo).replace(hour=16, minute=30)
    on_time = [
        r
        for r in store.records_snapshot()
        if r.trade_date == day and r.publish_dt <= deadline
    ]
    if not on_time:
        return "截至 16:30 没有任何已发布报价，请补录行情后续办"
    if all(r.price == 0 for r in on_time):
        return "截至 16:30 的报价全部为零，无法入账，请补录非零报价后续办"
    return "缺价，请补录行情后续办"


@app.post("/api/drills", response_model=DrillAccountDetail)
def create_drill(payload: DrillCreate) -> dict:
    try:
        start = date.fromisoformat(payload.start_date)
        end = date.fromisoformat(payload.end_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD") from exc
    if start > end:
        raise HTTPException(status_code=400, detail="起始日不能晚于截止日")

    with store.lock:
        if not store.records_snapshot():
            raise HTTPException(status_code=400, detail="尚未导入任何报价，无法选定交易日历")
        available = _all_trading_days()
        calendar = [d for d in available if start <= d <= end]
    if not calendar:
        raise HTTPException(
            status_code=400,
            detail=f"区间 {payload.start_date} ~ {payload.end_date} 内没有任何已导入的交易日",
        )

    with drill_store.lock:
        return drill_store.create_account(
            name=payload.name.strip(),
            calendar=calendar,
            holdings=payload.initial_holdings,
            debt=payload.initial_debt,
            ratio_pct=payload.ratio_pct,
        )


@app.get("/api/drills", response_model=list[DrillAccountSummary])
def list_drills() -> list[dict]:
    with drill_store.lock:
        return drill_store.list_accounts()


@app.get("/api/drills/{account_id}", response_model=DrillAccountDetail)
def get_drill(account_id: int) -> dict:
    with drill_store.lock:
        account = drill_store.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail=f"演练账 #{account_id} 不存在")
    return account


@app.post("/api/drills/{account_id}/repayments", response_model=DrillAccountDetail)
def register_repayment(account_id: int, payload: RepaymentIn) -> dict:
    try:
        date.fromisoformat(payload.trade_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD") from exc
    with drill_store.lock:
        try:
            return drill_store.set_repayment(account_id, payload.trade_date, payload.amount)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"演练账 #{account_id} 不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/drills/{account_id}/advance", response_model=AdvanceResult)
def advance_drill(account_id: int) -> dict:
    with drill_store.lock:
        account = drill_store.get_account(account_id)
        if account is None:
            raise HTTPException(status_code=404, detail=f"演练账 #{account_id} 不存在")
        calendar = [date.fromisoformat(d) for d in account["calendar"]]
        repayments = {
            date.fromisoformat(d): amount for d, amount in account["repayments"].items()
        }
        with store.lock:
            # Snapshot the quotes at booking time; settled statements stay
            # immutable even if more batches are imported afterwards.
            records = store.records_snapshot()
            statements = advance(
                calendar=calendar,
                records=records,
                repayments=repayments,
                start_holdings=account["initial_holdings"],
                start_debt=account["initial_debt"],
                ratio_pct=account["ratio_pct"],
                already_settled=account["statements"],
            )
            drill_store.replace_statements(account_id, statements)
            refreshed = drill_store.get_account(account_id)
            settled_dates = {s["trade_date"] for s in statements}
            blocked_day = next((d for d in account["calendar"] if d not in settled_dates), None)
            blocked_reason = _blocked_reason(date.fromisoformat(blocked_day)) if blocked_day else None
            booked = [
                d
                for d in account["calendar"]
                if d in {s["trade_date"] for s in statements}
                and d not in {x["trade_date"] for x in account["statements"]}
            ]
    return {
        "account": refreshed,
        "booked": booked,
        "blocked_date": blocked_day,
        "blocked_reason": blocked_reason,
    }


# --------------------------------------------------------------------------- #
# Frontend
# --------------------------------------------------------------------------- #
@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
