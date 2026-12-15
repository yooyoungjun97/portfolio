"""FastAPI 앱. 조회·백테스트 전용 — 주문 기능은 없다."""

import asyncio
import logging
from contextlib import asynccontextmanager, closing
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field

load_dotenv()  # backend/.env

from coin_backend import backtest, candles, db, upbit  # noqa: E402  (.env 로드 후 import)
from coin_backend.pnl import (  # noqa: E402
    Holding, eval_amount, rate, today_pnl, total_asset, total_pnl, total_unrealized, unrealized_pnl,
)

KST = ZoneInfo("Asia/Seoul")
SNAPSHOT_CHECK_SEC = 60  # 오늘(KST) 스냅샷이 없는지 확인하는 간격 → 자정 후 1분 안에 기록


def record_snapshot_if_missing() -> bool:
    """오늘(KST) 실계좌 스냅샷이 없으면 업비트에서 잔고·시세를 받아 기록한다. 기록했으면 True."""
    if not upbit.has_keys():
        return False
    with closing(db.connect()) as conn:
        today = datetime.now(KST).date().isoformat()
        if conn.execute("SELECT 1 FROM daily_snapshots WHERE date=? AND is_paper=0", (today,)).fetchone():
            return False
        krw, holdings = _live_account()
        _save_snapshot(conn, krw, holdings)
        return True


async def _snapshot_loop():
    while True:
        try:
            if await asyncio.to_thread(record_snapshot_if_missing):
                log.info("실계좌 00시 스냅샷 기록")
        except (httpx.HTTPError, RuntimeError) as e:  # 다음 주기에 다시 시도
            log.warning("스냅샷 기록 실패: %s", e)
        await asyncio.sleep(SNAPSHOT_CHECK_SEC)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_snapshot_loop())
    yield
    task.cancel()


app = FastAPI(title="코인자동매매", lifespan=lifespan)
# DNS 리바인딩 차단: 외부 사이트가 브라우저를 통해 로컬 API(잔고)를 읽지 못하게 Host를 로컬로 제한
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
log = logging.getLogger(__name__)

# 데모 모드 샘플 보유분: (종목, 수량, 평단 대비 현재가 상승률, 시세 조회 실패 시 샘플 현재가)
DEMO_HOLDINGS = [("BTC", 0.012, 0.062, 145_000_000), ("ETH", 0.35, -0.031, 5_200_000), ("XRP", 800, 0.12, 3_100)]
DEMO_KRW = 1_250_000
DEMO_PRINCIPAL = 4_000_000
DEMO_REALIZED_CUM = 182_400
DEMO_REALIZED_TODAY = 15_200
DEMO_UNREALIZED_CHANGE_TODAY = -23_800  # 현재 미실현 − 00시 미실현


@app.get("/api/health")
def health():
    return {"status": "ok", "mode": "live" if upbit.has_keys() else "demo", "order_enabled": False}


@app.get("/api/dashboard")
def dashboard():
    if not upbit.has_keys():
        return _demo_dashboard()
    try:
        with closing(db.connect()) as conn:
            return _live_dashboard(conn)
    except httpx.HTTPError as e:
        log.warning("업비트 조회 실패: %s", e)
        raise HTTPException(502, "업비트 조회 실패") from e


def _demo_dashboard() -> dict:
    markets = [f"KRW-{c}" for c, *_ in DEMO_HOLDINGS]
    try:
        prices, price_source = upbit.get_prices(markets), "live"
    except httpx.HTTPError:
        prices, price_source = {}, "sample"
    holdings = []
    for currency, qty, gain, sample_price in DEMO_HOLDINGS:
        price = prices.get(f"KRW-{currency}", sample_price)
        holdings.append(Holding(currency, qty, price / (1 + gain), price))
    unrealized = total_unrealized(holdings)
    return _response(
        mode="demo", price_source=price_source, krw=DEMO_KRW, holdings=holdings,
        realized_cum=DEMO_REALIZED_CUM, realized_today=DEMO_REALIZED_TODAY,
        midnight_unrealized=unrealized - DEMO_UNREALIZED_CHANGE_TODAY, midnight_total=None, today_base_at=None,
        principal=DEMO_PRINCIPAL,
    )


def _live_account():
    """(원화, 보유 목록) — 업비트 잔고와 현재가."""
    krw, coins = 0.0, []
    for b in upbit.get_balances():
        qty = float(b["balance"]) + float(b["locked"])  # 주문 대기 포함
        if b["currency"] == "KRW":
            krw = qty
        elif qty > 0:
            coins.append((b["currency"], qty, float(b["avg_buy_price"])))
    prices = upbit.get_prices([f"KRW-{c}" for c, *_ in coins])
    # 원화 마켓에 없는 코인(에어드랍 등)은 평가 불가라 제외
    holdings = [Holding(c, q, avg, prices[f"KRW-{c}"]) for c, q, avg in coins if f"KRW-{c}" in prices]
    return krw, holdings


def _save_snapshot(conn, krw, holdings):
    """오늘(KST) 스냅샷이 없을 때만 넣고, 오늘 스냅샷 행을 돌려준다."""
    now = datetime.now(KST)
    today = now.date().isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO daily_snapshots(date,is_paper,total_asset,krw,unrealized_pnl,created_at) VALUES(?,0,?,?,?,?)",
        (today, total_asset(krw, holdings), krw, total_unrealized(holdings), now.isoformat()),
    )
    conn.commit()
    return conn.execute("SELECT * FROM daily_snapshots WHERE date=? AND is_paper=0", (today,)).fetchone()


def _live_dashboard(conn) -> dict:
    krw, holdings = _live_account()

    now = datetime.now(KST)
    midnight_utc = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    realized_cum = conn.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM trades WHERE is_paper=0").fetchone()[0]
    realized_today = conn.execute(
        "SELECT COALESCE(SUM(realized_pnl),0) FROM trades WHERE is_paper=0 AND executed_at >= ?", (midnight_utc,)
    ).fetchone()[0]

    # 보통은 서버의 자정 작업이 이미 기록해 두었다. 서버가 자정에 꺼져 있었으면 지금 값이 오늘 기준이 된다.
    snap = _save_snapshot(conn, krw, holdings)

    principal = float(db.get_setting(conn, "principal_krw") or 0)
    return _response(
        mode="live", price_source="live", krw=krw, holdings=holdings,
        realized_cum=realized_cum, realized_today=realized_today,
        midnight_unrealized=snap["unrealized_pnl"], midnight_total=snap["total_asset"],
        today_base_at=snap["created_at"], principal=principal,
    )


def _response(*, mode, price_source, krw, holdings, realized_cum, realized_today,
              midnight_unrealized, midnight_total, today_base_at, principal) -> dict:
    unrealized = total_unrealized(holdings)
    asset = total_asset(krw, holdings)
    t_pnl = today_pnl(realized_today, unrealized, midnight_unrealized)
    all_pnl = total_pnl(realized_cum, unrealized)
    return {
        "mode": mode,
        "price_source": price_source,
        "updated_at": datetime.now(KST).isoformat(),
        "total_asset": asset,
        "krw": krw,
        "today_pnl": t_pnl,
        "today_base_at": today_base_at,  # 오늘 손익 기준 시각 (자정 스케줄러 전까지는 그날 첫 조회 시각)
        # 오늘 수익률 기준 = 00시 총자산 (데모는 스냅샷이 없어 현재 자산 − 오늘 손익으로 근사)
        "today_pnl_rate": rate(t_pnl, midnight_total if midnight_total is not None else asset - t_pnl),
        "total_pnl": all_pnl,
        "total_pnl_rate": rate(all_pnl, principal),  # 원금 미설정이면 None
        "realized_pnl": realized_cum,
        "unrealized_pnl": unrealized,
        "holdings": [
            {
                "currency": h.currency,
                "quantity": h.quantity,
                "avg_buy_price": h.avg_buy_price,
                "current_price": h.current_price,
                "eval_amount": eval_amount(h),
                "pnl": unrealized_pnl(h),
                "pnl_rate": rate(unrealized_pnl(h), h.quantity * h.avg_buy_price),
            }
            for h in holdings
        ],
    }


MAX_DAYS = {"day": 3650, "hour": 730}  # 한 번에 받는 캔들 수 제한 (시간봉 2년 ≈ 업비트 호출 88회)


class BacktestRequest(BaseModel):
    strategy: str
    market: str = Field("KRW-BTC", pattern=r"^KRW-[A-Z0-9]{1,15}$")
    unit: Literal["day", "hour"] = "day"
    start: date
    end: date  # 포함
    split_date: date | None = None  # 주면 [start, split) 학습 / [split, end] 검증 구간을 따로 돌린다
    params: dict[str, float] = {}
    stop_loss_pct: float = Field(3.0, ge=0, le=50)
    slippage_pct: float = Field(0.05, ge=0, le=2)
    position_pct: float = Field(100, ge=1, le=100)
    initial_krw: float = Field(1_000_000, ge=backtest.MIN_ORDER_KRW, le=1e12)


@app.get("/api/strategies")
def strategies():
    return {"strategies": [{"id": k} | v for k, v in backtest.STRATEGIES.items()],
            "common_params": backtest.COMMON_PARAMS}


@app.post("/api/backtest")
def run_backtest(req: BacktestRequest):
    try:
        params = backtest.resolve_params(req.strategy, req.params)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if req.start > req.end:
        raise HTTPException(400, "시작일은 종료일보다 늦을 수 없습니다")
    if (req.end - req.start).days > MAX_DAYS[req.unit]:
        raise HTTPException(400, f"기간은 최대 {MAX_DAYS[req.unit]}일입니다")
    if req.split_date and not req.start < req.split_date <= req.end:
        raise HTTPException(400, "분할일은 시작일 다음 날부터 종료일 사이여야 합니다")

    def utc(d: date) -> datetime:
        return datetime.combine(d, time(), UTC)

    step = candles.UNITS[req.unit][1]
    start, end = utc(req.start), utc(req.end + timedelta(days=1))
    try:
        with closing(db.connect()) as conn:
            series = candles.load(conn, req.market, req.unit,
                                  start - step * backtest.warmup_bars(req.strategy, params), end)
    except httpx.HTTPStatusError as e:
        raise HTTPException(400 if e.response.status_code == 404 else 502, "업비트 캔들 조회 실패") from e
    except httpx.HTTPError as e:
        log.warning("업비트 캔들 조회 실패: %s", e)
        raise HTTPException(502, "업비트 캔들 조회 실패") from e

    kw = dict(initial=req.initial_krw, stop_loss_pct=req.stop_loss_pct,
              slippage_pct=req.slippage_pct, position_pct=req.position_pct)
    fmt = candles.TS_FMT

    def period(a: datetime, b: datetime):
        return backtest.run_period(series, req.strategy, params, a.strftime(fmt), b.strftime(fmt), **kw)

    try:
        full = period(start, end)
        train = test = None
        if req.split_date:
            train, test = period(start, utc(req.split_date)), period(utc(req.split_date), end)
    except ValueError as e:  # 해당 구간 캔들 없음
        raise HTTPException(400, f"{e} (기간을 확인하세요)") from e
    return {"strategy": req.strategy, "market": req.market, "unit": req.unit, "params": params,
            "full": full, "train": train, "test": test}


@app.get("/api/snapshots")
def snapshots():
    """실계좌 날짜별 00시 총자산 (자산 추이 그래프용, 오래된 순)."""
    with closing(db.connect()) as conn:
        rows = conn.execute("SELECT date, total_asset, krw, unrealized_pnl, created_at FROM daily_snapshots "
                            "WHERE is_paper=0 ORDER BY date").fetchall()
        return [dict(r) for r in rows]
