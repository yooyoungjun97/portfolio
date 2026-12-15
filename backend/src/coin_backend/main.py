"""FastAPI 앱. 조회 전용 — 이 단계에는 주문 기능이 없다."""

import logging
from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.trustedhost import TrustedHostMiddleware

load_dotenv()  # backend/.env

from coin_backend import db, upbit  # noqa: E402  (.env 로드 후 import)
from coin_backend.pnl import (  # noqa: E402
    Holding, eval_amount, rate, today_pnl, total_asset, total_pnl, total_unrealized, unrealized_pnl,
)

KST = ZoneInfo("Asia/Seoul")
app = FastAPI(title="코인자동매매")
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
        "INSERT OR IGNORE INTO daily_snapshots(date,total_asset,krw,unrealized_pnl,created_at) VALUES(?,?,?,?,?)",
        (today, total_asset(krw, holdings), krw, unrealized, now.isoformat()),
    )
    conn.commit()
    snap = conn.execute("SELECT * FROM daily_snapshots WHERE date=?", (today,)).fetchone()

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
