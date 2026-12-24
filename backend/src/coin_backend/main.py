"""FastAPI 앱. 조회·백테스트·실거래 엔진 (주문은 live.py 안전장치를 거쳐서만, 기본 꺼짐)."""

import asyncio
import ipaddress
import json
import logging
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field

load_dotenv()  # backend/.env

from coin_backend import backtest, candles, db, live, upbit  # noqa: E402  (.env 로드 후 import)
from coin_backend.engine import Engine, EngineError  # noqa: E402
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


LOCAL_HOSTS = ["localhost", "127.0.0.1"]
log = logging.getLogger(__name__)
engine = Engine()


BOOT_RETRY_SEC = (5, 60)  # 자동 재개가 업비트 조회 실패로 막히면 5초부터 60초까지 늘려 가며 재시도


async def _resume_engine() -> None:
    """재시작 복원: 실거래가 켜져 있었고 킬 스위치가 꺼져 있으면 엔진을 다시 켠다 (포지션·설정은 DB에 있다).
    업비트 점검·네트워크·429·응답 해석·DB 오류로 실패하면 보유 포지션 손절 감시가 멈춘 상태이므로 될 때까지 재시도한다.
    꺼짐·긴급 정지·키 없음은 재시도하지 않는다 (start()가 매번 다시 확인하므로 도중에 꺼도 멈춘다)."""
    delay = BOOT_RETRY_SEC[0]
    while True:
        try:
            await engine.start()
            log.warning("실거래 엔진 자동 재개")
            return
        except EngineError as e:
            if e.__cause__ is None:  # 꺼짐·긴급 정지·키 없음
                log.info("실거래 엔진 시작 안 함: %s", e)
                return
            engine.status["error"] = f"자동 재개 실패, {delay}초 후 재시도 (손절 감시 멈춤): {e}"
            log.error(engine.status["error"])
        await asyncio.sleep(delay)
        delay = min(delay * 2, BOOT_RETRY_SEC[1])


@asynccontextmanager
async def lifespan(_app: FastAPI):
    tasks = [asyncio.create_task(_snapshot_loop()), asyncio.create_task(_resume_engine())]
    yield
    for task in tasks:
        task.cancel()
    await engine.stop()


app = FastAPI(title="코인자동매매", lifespan=lifespan)
# DNS 리바인딩 차단: 외부 사이트가 브라우저를 통해 로컬 API(잔고)를 읽지 못하게 Host를 로컬로 제한
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)


# 쓰기 요청을 받아 주는 브라우저 출처 (프론트 dev·preview 서버). 다른 포트의 로컬 페이지도 막는다
ALLOWED_ORIGINS = set(os.getenv("ALLOWED_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(","))
CSRF_HEADER = "x-coinbot"  # 실거래 쓰기 요청 필수 헤더 (프론트가 붙인다)


KILL_PATH = "/api/live/kill"
TAILNET_PORT = 5173
TAILNET_RANGE = ipaddress.ip_network("100.64.0.0/10")
NAME_LOOKUP_SEC = 1.0  # 이름 조회가 이보다 느리면 포기한다 (IP 주소로 접속하면 조회 없이 통과)
_name_lookup = ThreadPoolExecutor(1, "tailnet-name")  # 조회가 멈춰도 엔진이 쓰는 기본 스레드 풀을 차지하지 않게


def _own_tailnet_ip() -> str | None:
    """이 컴퓨터의 Tailscale IP. 꺼져 있으면 None. UDP connect는 경로만 정하고 패킷을 보내지 않는다."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("100.100.100.100", 53))
            ip = s.getsockname()[0]
        return ip if ipaddress.ip_address(ip) in TAILNET_RANGE else None
    except (OSError, ValueError):
        return None


async def _is_own_tailnet_origin(origin: str) -> bool:
    """이 컴퓨터 자신의 Tailscale 주소(IP, MagicDNS 전체 이름, 짧은 이름)로 연 프론트 화면인가. 다른 기기·대역 전체는 아니다."""
    ip = _own_tailnet_ip()
    if ip is None:
        return False
    if origin == f"http://{ip}:{TAILNET_PORT}":
        return True
    try:
        lookup = asyncio.get_running_loop().run_in_executor(_name_lookup, socket.gethostbyaddr, ip)
        name = (await asyncio.wait_for(lookup, NAME_LOOKUP_SEC))[0].rstrip(".").lower()
    except (OSError, UnicodeError):  # 조회 실패·시간 초과(TimeoutError는 OSError) → IP만 허용
        return False
    return name.endswith(".ts.net") and origin in {f"http://{h}:{TAILNET_PORT}" for h in (name, name.split(".")[0])}


@app.middleware("http")
async def block_cross_site_writes(request: Request, call_next):
    """CSRF 차단 (실거래 활성화·긴급 정지·설정 변경이 걸려 있다).
    1) 브라우저는 교차 출처 POST/PUT에 Origin을 붙인다 → 정확히 허용 목록에 있어야 한다 (Origin 없음 = 브라우저 밖).
    2) /api/live/* 쓰기는 사용자 정의 헤더 필수 → 다른 출처의 폼은 헤더를 못 붙이고, fetch는 preflight에서
       막힌다 (CORS 허용 없음).
    예외: 긴급 정지(POST) 하나만 이 컴퓨터의 Tailscale 주소로 연 화면(휴대폰)에서도 받는다. 헤더는 똑같이 필수."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        phone_kill = (request.method == "POST" and request.url.path == KILL_PATH
                      and request.headers.get(CSRF_HEADER) == "1")  # 헤더부터: 외부 페이지가 이름 조회를 일으키지 못하게
        if origin is not None and origin not in ALLOWED_ORIGINS and not (
                phone_kill and await _is_own_tailnet_origin(origin)):
            return JSONResponse({"detail": "허용되지 않은 출처"}, status_code=403)
        if request.url.path.startswith("/api/live/") and request.headers.get(CSRF_HEADER) != "1":
            return JSONResponse({"detail": f"{CSRF_HEADER} 헤더가 필요합니다"}, status_code=403)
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
    with closing(db.connect()) as conn:
        t = live.Trader(conn)
        order_enabled = upbit.has_keys() and t.enabled() and not t.killed()
    return {"status": "ok", "mode": "live" if upbit.has_keys() else "demo", "order_enabled": order_enabled}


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


# ---- 실거래 엔진 ----

class Confirm(BaseModel):
    confirm: str


class LiveConfigUpdate(BaseModel):
    budget_mode: Literal["all", "fixed"] | None = None
    # 하한 10,000원: 5,000원어치를 사면 손절 때 5,000원 미만이 되어 팔 수 없다
    trade_budget_krw: float | None = Field(None, ge=40_000, le=1e10)  # ÷4 슬롯 1만원: 손절 뒤에도 최소 주문 5,000원 이상으로 팔 수 있게
    stop_loss_pct: float | None = Field(None, gt=0, le=20)  # 손절은 끌 수 없다
    daily_loss_limit_pct: float | None = Field(None, gt=0, le=50)
    vol_sizing: bool | None = None
    target_vol_pct: float | None = Field(None, ge=5, le=200)
    min_weight_pct: float | None = Field(None, ge=5, le=100)
    stop_mode: Literal["fixed", "atr"] | None = None
    atr_mult: float | None = Field(None, ge=0.5, le=5)
    trend_filter: bool | None = None
    drawdown_guard: bool | None = None
    drawdown_limit_pct: float | None = Field(None, ge=2, le=50)
    partial_tp: bool | None = None
    partial_tp_pct: float | None = Field(None, ge=1, le=100)
    partial_tp_fraction: float | None = Field(None, gt=0, lt=1)  # 1 이상이면 전량 매도라 부분 익절이 아니다
    regime_half: bool | None = None
    early_entry: bool | None = None


@app.get("/api/live/status")
async def live_status():
    def read():
        with closing(db.connect()) as conn:
            t = live.Trader(conn)
            now = datetime.now(UTC)
            markets = []
            for m in live.ALL_MARKETS:
                tm, view = live.Trader(conn, market=m), engine.markets[m]
                pos, price = tm.position(), view["last_price"]
                markets.append({
                    "market": m,
                    "last_price": price,
                    "last_tick_at": view["last_tick_at"],
                    "signal": view["signal"],
                    "note": view["note"] or ("급등 선진입 보유 중 (목표의 절반, 다음 일봉 신호로 확정·청산)" if tm.early_bar() else None),
                    "error": view["error"],
                    "pending_order": tm.pending(),
                    "position": dict(pos) | {
                        "current_price": price,
                        "stop_price": tm.stop_price(pos),
                        "unrealized_pnl": tm.unrealized(price) if price else None,
                    } if pos else None,
                })
            orders = conn.execute("SELECT * FROM trades WHERE is_paper=0 ORDER BY executed_at DESC, id DESC LIMIT 20")
            logs = conn.execute("SELECT created_at, level, message FROM logs WHERE message LIKE '[실거래]%' "
                                "ORDER BY id DESC LIMIT 15")
            return {
                "has_keys": upbit.has_keys(),
                "enabled": t.enabled(),
                "killed": t.killed(),
                "halted_today": t.halted(now),
                "start_mismatch": t.start_mismatch(),
                "drawdown": t.drawdown() if t.cfg.drawdown_guard else None,
                "running": engine.running,
                "connected": engine.status["connected"],
                "reconnects": engine.status["reconnects"],
                "error": engine.status["error"] or engine.status["ws_error"],
                "markets": markets,
                "rules": {"markets": list(live.MARKETS), "unit": live.UNIT, "ma": live.MA_PERIOD},
                "config": asdict(t.cfg),
                "orders": [dict(r) | {"detail": json.loads(r["detail"]) if r["detail"] else None} for r in orders],
                "logs": [dict(r) for r in logs],
                "confirm_phrase": live.CONFIRM_PHRASE,
            }
    return await asyncio.to_thread(read)


@app.post("/api/live/enable")
async def live_enable(req: Confirm):
    """실거래 활성화. 확인 문구를 정확히 입력해야 한다."""
    if req.confirm != live.CONFIRM_PHRASE:
        raise HTTPException(400, f"확인 문구가 다릅니다: '{live.CONFIRM_PHRASE}'를 입력하세요")
    if not upbit.has_keys():
        raise HTTPException(409, "업비트 API 키가 없습니다 (.env)")
    with closing(db.connect()) as conn:
        if live.Trader(conn).killed():
            raise HTTPException(409, "긴급 정지 상태입니다. 먼저 해제하세요")
        was_enabled = live.Trader(conn).enabled()
        db.set_setting(conn, live.ENABLED_KEY, "1")
        db.add_log(conn, "warning", "[실거래] 실거래 활성화 (대시보드)")
    try:
        await engine.start()
    except EngineError as e:
        if not was_enabled and not engine.running:  # 겹친 다른 활성화가 이미 켰으면 끄지 않는다. 원래 켜져 있었으면(부팅 재시도 중) 그대로 둔다: 0으로 바꾸면 재시도까지 멈춘다
            with closing(db.connect()) as conn:
                db.set_setting(conn, live.ENABLED_KEY, "0")
        raise HTTPException(409, str(e)) from e
    return await live_status()


@app.post("/api/live/disable")
async def live_disable():
    """실거래 끄기 (정상 정지). 보유분은 그대로 두며, 꺼져 있는 동안은 손절 감시도 없다."""
    with closing(db.connect()) as conn:
        db.set_setting(conn, live.ENABLED_KEY, "0")
        db.add_log(conn, "info", "[실거래] 실거래 비활성화")
    await engine.stop()
    return await live_status()


@app.post("/api/live/kill")
async def live_kill():
    """긴급 정지: 주문 금지를 먼저 기록하고 엔진을 즉시 멈춘다. 새 주문(청산 포함)은 내지 않는다."""
    with closing(db.connect()) as conn:
        db.set_setting(conn, live.KILL_KEY, "1")
        db.set_setting(conn, live.ENABLED_KEY, "0")
        db.add_log(conn, "warning", "[실거래] 긴급 정지(킬 스위치)")
    await engine.stop()

    def record_inflight():  # 멈추기 직전 보낸 주문이 있었다면 결과만 기록 (주문 아님)
        with closing(db.connect()) as conn:
            for m in live.ALL_MARKETS:  # 한 종목 조회 실패가 다른 종목 기록을 막지 않게
                try:
                    live.Trader(conn, market=m).reconcile()
                except (httpx.HTTPError, RuntimeError) as e:
                    log.warning("긴급 정지 후 %s 주문 결과 확인 실패: %s", m, e)
    await asyncio.to_thread(record_inflight)
    return await live_status()


@app.post("/api/live/kill/release")
async def live_kill_release(req: Confirm):
    if req.confirm != "정지 해제":
        raise HTTPException(400, "확인 문구가 다릅니다: '정지 해제'를 입력하세요")
    with closing(db.connect()) as conn:
        db.set_setting(conn, live.KILL_KEY, "0")
        db.add_log(conn, "warning", "[실거래] 긴급 정지 해제 (실거래는 꺼진 상태, 다시 활성화해야 주문)")
    return await live_status()


@app.put("/api/live/config")
async def live_config(req: LiveConfigUpdate):
    changes = req.model_dump(exclude_none=True)
    # 부분 익절 on/off만은 실행 중에도 허용: 엔진이 평가마다 load_config로 다시 읽는다
    if engine.running and changes.keys() != {"partial_tp"}:
        raise HTTPException(409, "실거래를 끈 뒤 설정을 바꾸세요")
    with closing(db.connect()) as conn:
        old = live.load_config(conn)
        cfg = replace(old, **changes)
        live.save_config(conn, cfg)
        if cfg.drawdown_guard and not old.drawdown_guard:  # 새로 켜면 예전 고점이 아니라 지금부터 잰다
            db.set_setting(conn, live.DRAWDOWN_KEY, "")
        db.add_log(conn, "info", f"[실거래] 설정 변경: {asdict(cfg)}")
    return await live_status()


@app.post("/api/live/drawdown/reset")
async def live_drawdown_reset(req: Confirm):
    """드로다운 킬스위치 해제: 고점을 지우고 다음 갱신 때 현재 자산을 새 고점으로 잡는다."""
    if req.confirm != "고점 재설정":
        raise HTTPException(400, "확인 문구가 다릅니다: '고점 재설정'을 입력하세요")
    with closing(db.connect()) as conn:
        db.set_setting(conn, live.DRAWDOWN_KEY, "")
        db.add_log(conn, "warning", "[실거래] 드로다운 고점 재설정 (신규 매수 중단 해제)")
    return await live_status()
