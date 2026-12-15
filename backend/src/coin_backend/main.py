"""FastAPI 앱. 조회·백테스트·페이퍼 트레이딩 — 실주문 기능은 없다."""

import asyncio
import logging
from contextlib import asynccontextmanager, closing
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field

load_dotenv()  # backend/.env

from coin_backend import backtest, candles, db, paper, upbit  # noqa: E402  (.env 로드 후 import)
from coin_backend.engine import Engine, EngineError  # noqa: E402
from coin_backend.pnl import (  # noqa: E402
    Holding, eval_amount, rate, today_pnl, total_asset, total_pnl, total_unrealized, unrealized_pnl,
)

KST = ZoneInfo("Asia/Seoul")
LOCAL_HOSTS = ["localhost", "127.0.0.1"]
log = logging.getLogger(__name__)
engine = Engine()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 재시작 복원: 서버가 꺼질 때 엔진이 돌고 있었으면 다시 켠다 (포지션·설정은 DB에 있다)
    with closing(db.connect()) as conn:
        resume = db.get_setting(conn, paper.RUNNING_KEY) == "1"
    if resume:
        try:
            await engine.start()
            log.info("페이퍼 엔진 자동 재개")
        except EngineError as e:
            log.warning("페이퍼 엔진 자동 재개 안 함: %s", e)
    yield
    await engine.stop(persist=False)


app = FastAPI(title="코인자동매매", lifespan=lifespan)
# DNS 리바인딩 차단: 외부 사이트가 브라우저를 통해 로컬 API(잔고)를 읽지 못하게 Host를 로컬로 제한
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)


@app.middleware("http")
async def block_cross_site_writes(request: Request, call_next):
    """CSRF 차단: 다른 사이트의 폼·fetch가 엔진 시작·정지·설정 변경을 보내지 못하게 한다.
    브라우저는 교차 출처 POST/PUT에 Origin을 붙인다. Origin이 없으면 브라우저 밖(curl 등) 요청이다."""
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin and httpx.URL(origin).host not in LOCAL_HOSTS:
        return JSONResponse({"detail": "허용되지 않은 출처"}, status_code=403)
    return await call_next(request)

# 데모 모드 샘플 보유분: (종목, 수량, 평단 대비 현재가 상승률, 시세 조회 실패 시 샘플 현재가)
DEMO_HOLDINGS = [("BTC", 0.012, 0.062, 145_000_000), ("ETH", 0.35, -0.031, 5_200_000), ("XRP", 800, 0.12, 3_100)]
DEMO_KRW = 1_250_000
DEMO_PRINCIPAL = 4_000_000
DEMO_REALIZED_CUM = 182_400
DEMO_REALIZED_TODAY = 15_200
DEMO_UNREALIZED_CHANGE_TODAY = -23_800  # 현재 미실현 − 00시 미실현


@app.get("/api/health")
def health():
    return {"status": "ok", "mode": "live" if upbit.has_keys() else "demo", "order_enabled": False,
            "engine": "paper"}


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


def _live_dashboard(conn) -> dict:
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
    unrealized = total_unrealized(holdings)

    now = datetime.now(KST)
    midnight_utc = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    realized_cum = conn.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM trades WHERE is_paper=0").fetchone()[0]
    realized_today = conn.execute(
        "SELECT COALESCE(SUM(realized_pnl),0) FROM trades WHERE is_paper=0 AND executed_at >= ?", (midnight_utc,)
    ).fetchone()[0]

    # shortcut: 자정 스케줄러가 없어 오늘 첫 조회 시점 값을 00시 스냅샷으로 저장. 매매 엔진(4단계)에서 자정 작업으로 교체.
    today = now.date().isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO daily_snapshots(date,is_paper,total_asset,krw,unrealized_pnl,created_at) VALUES(?,0,?,?,?,?)",
        (today, total_asset(krw, holdings), krw, unrealized, now.isoformat()),
    )
    conn.commit()
    snap = conn.execute("SELECT * FROM daily_snapshots WHERE date=? AND is_paper=0", (today,)).fetchone()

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


# ---- 페이퍼 트레이딩 (4단계). 실주문 없음 ----

class ConfigUpdate(BaseModel):
    """주지 않은 항목은 그대로 둔다."""
    strategy: str | None = None
    params: dict[str, float] | None = None
    market: str | None = Field(None, pattern=r"^KRW-[A-Z0-9]{1,15}$")
    unit: Literal["day", "hour"] | None = None
    stop_loss_pct: float | None = Field(None, ge=0, le=50)
    daily_loss_limit_pct: float | None = Field(None, ge=0, le=100)
    slippage_pct: float | None = Field(None, ge=0, le=2)
    position_pct: float | None = Field(None, ge=1, le=100)
    initial_krw: float | None = Field(None, ge=backtest.MIN_ORDER_KRW, le=1e12)  # 바꾸면 가상 계좌를 새로 연다


def _config_view(conn) -> dict:
    initial, started_at = paper.account(conn)
    return asdict(paper.load_config(conn)) | {"initial_krw": initial, "account_started_at": started_at}


@app.get("/api/engine/config")
def get_engine_config():
    with closing(db.connect()) as conn:
        return _config_view(conn)


@app.put("/api/engine/config")
async def put_engine_config(req: ConfigUpdate):
    if engine.running:
        raise HTTPException(409, "엔진을 정지한 뒤 설정을 바꾸세요")
    with closing(db.connect()) as conn:
        cur = paper.load_config(conn)
        changes = req.model_dump(exclude_none=True, exclude={"initial_krw"})
        if "strategy" in changes and "params" not in changes and changes["strategy"] != cur.strategy:
            changes["params"] = {}  # 전략을 바꾸면 파라미터는 새 전략 기본값
        new = replace(cur, **changes)
        try:
            new.params = backtest.resolve_params(new.strategy, new.params)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        initial, _ = paper.account(conn)
        reset = req.initial_krw is not None and req.initial_krw != initial
        has_pos = paper.Trader(conn, cur).position() is not None
        if has_pos and (reset or new.market != cur.market or new.unit != cur.unit or new.strategy != cur.strategy):
            raise HTTPException(409, "보유 포지션이 있으면 종목·봉·전략·원금을 바꿀 수 없습니다 (먼저 청산)")
        if new.market != cur.market:
            try:
                markets = await asyncio.to_thread(upbit.krw_markets)
            except httpx.HTTPError as e:
                raise HTTPException(502, "업비트 마켓 목록 조회 실패") from e
            if new.market not in markets:
                raise HTTPException(400, f"원화 마켓에 없는 종목: {new.market}")
            if engine.running:  # 조회를 기다리는 사이 시작됐으면 옛 설정으로 돌고 있으므로 거절
                raise HTTPException(409, "엔진을 정지한 뒤 설정을 바꾸세요")
        paper.save_config(conn, new)
        if reset:
            db.set_setting(conn, paper.INITIAL_KEY, str(req.initial_krw))
            # 새 계좌의 일일 손실 기준이 옛 계좌 값이 되지 않도록 오늘 스냅샷을 지운다
            conn.execute("DELETE FROM daily_snapshots WHERE is_paper=1 AND date=?",
                         (paper.kst_date(datetime.now(UTC)),))
            conn.commit()
            db.set_setting(conn, paper.HALT_KEY, "")  # 옛 계좌의 오늘 중단은 새 계좌에 넘기지 않는다
        db.add_log(conn, "info", f"페이퍼 설정 변경: {changes}" + (f", 원금 {req.initial_krw:,.0f}원으로 계좌 초기화" if reset else ""))
        return _config_view(conn)


@app.post("/api/engine/start")
async def start_engine():
    try:
        await engine.start()
    except EngineError as e:
        raise HTTPException(409, str(e)) from e
    return await engine_status()


@app.post("/api/engine/stop")
async def stop_engine():
    await engine.stop()
    return await engine_status()


@app.post("/api/engine/kill")
async def kill_engine():
    result = await engine.kill()
    return await engine_status() | {"kill_result": result}


@app.post("/api/engine/kill/release")
async def release_kill():
    if engine.running:
        raise HTTPException(409, "엔진이 실행 중입니다")
    with closing(db.connect()) as conn:
        db.set_setting(conn, paper.KILL_KEY, "0")
        db.add_log(conn, "info", "긴급 정지 해제")
    return await engine_status()


@app.get("/api/engine/status")
async def engine_status():
    with closing(db.connect()) as conn:
        trader = paper.Trader(conn)
        pos = trader.position()
        market = pos["market"] if pos else trader.cfg.market
        price = engine.last_price if engine.running else None
        if price is None:
            price = await engine.fetch_price(market)
        now = datetime.now(UTC)
        snap = conn.execute("SELECT total_asset FROM daily_snapshots WHERE is_paper=1 AND date=?",
                            (paper.kst_date(now),)).fetchone()
        total = trader.total(price)
        unrealized = trader.unrealized(price)
        all_pnl = trader.realized() + unrealized
        return {
            "mode": "paper",
            "running": engine.running,
            "killed": trader.killed(),
            "halted_today": trader.halted(now),
            "connected": engine.status["connected"],
            "reconnects": engine.status["reconnects"],
            "error": engine.status["error"],
            "last_price": price,
            "last_tick_at": engine.last_tick_at,
            "recent_actions": engine.last_actions,
            "config": _config_view(conn),
            "account": {
                "initial": trader.initial,
                "cash": trader.cash(),
                "total_asset": total,
                "unrealized_pnl": unrealized,
                "realized_pnl": trader.realized(),
                "total_pnl": all_pnl,
                "total_pnl_rate": rate(all_pnl, trader.initial),
                "today_pnl": total - snap["total_asset"] if snap else None,
                "today_pnl_rate": rate(total - snap["total_asset"], snap["total_asset"]) if snap else None,
                "position": dict(pos) | {"current_price": price} if pos else None,
            },
        }


@app.get("/api/engine/snapshots")
def engine_snapshots():
    """페이퍼 계좌의 날짜별 00시 총자산 (현재 계좌 시작 이후)."""
    with closing(db.connect()) as conn:
        _, started_at = paper.account(conn)
        rows = conn.execute("SELECT date, total_asset, krw, unrealized_pnl, created_at FROM daily_snapshots "
                            "WHERE is_paper=1 AND created_at>=? ORDER BY date", (started_at,)).fetchall()
        return [dict(r) for r in rows]


@app.get("/api/trades")
def trades(limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0), paper_only: bool = True):
    with closing(db.connect()) as conn:
        where = "WHERE is_paper=1" if paper_only else ""
        total = conn.execute(f"SELECT COUNT(*) FROM trades {where}").fetchone()[0]
        rows = conn.execute(f"SELECT * FROM trades {where} ORDER BY executed_at DESC, id DESC LIMIT ? OFFSET ?",
                            (limit, offset)).fetchall()
        return {"total": total, "trades": [dict(r) for r in rows]}
