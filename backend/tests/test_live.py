"""실거래 규칙·안전장치 테스트. 모든 주문은 FakeBroker로 — 업비트에 주문을 보내지 않는다 (conftest가 POST 자체도 막음)."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from coin_backend import db, live, main
from coin_backend.backtest import Candle
from coin_backend.engine import Engine
from coin_backend.upbit import _auth as real_auth  # conftest가 막기 전 원본 (네트워크 안 씀)

FEE = 0.0005
T0 = datetime(2030, 1, 15, 1, 0, tzinfo=UTC)  # KST 10:00
BAR = "2030-01-15T00:00:00"
NEXT_BAR = "2030-01-16T00:00:00"


def http_error(status, name="invalid", message="거절"):
    req = httpx.Request("POST", "https://api.upbit.com/v1/orders")
    return httpx.HTTPStatusError("x", request=req,
                                 response=httpx.Response(status, json={"error": {"name": name, "message": message}},
                                                         request=req))


class FakeBroker:
    """업비트 흉내: 시장가 주문을 현재가에 즉시 체결. price·btc = KRW-BTC, eth_price·eth = KRW-ETH (SOL·XRP·NOT도 eth_price로 체결).
    listed = KRW-NOT 거래 시작 여부 (tradable)."""

    def __init__(self, krw=1_000_000.0, btc=0.0, price=100_000_000.0, eth_price=5_000_000.0):
        self.krw, self.btc, self.price = krw, btc, price
        self.eth, self.eth_price = 0.0, eth_price
        self.sol = self.xrp = 0.0
        setattr(self, "not", 0.0)  # NOT 잔고 (예약어라 getattr로)
        self.listed = False
        self.old_candles = []
        self.tests, self.orders, self.by_id = [], [], {}
        self.fail_test = self.fail_order = None
        self.fill = True  # False면 주문은 생기지만 응답이 끊긴 것처럼 (네트워크 오류)
        self.reject_market = False  # True면 시장가 주문 거절 (상장 초기 지정가만 허용)
        self.limit_fills = True  # False면 지정가 FOK가 체결 없이 취소

    def get_balances(self):
        return [{"currency": "KRW", "balance": str(self.krw), "locked": "0", "avg_buy_price": "0"},
                {"currency": "BTC", "balance": str(self.btc), "locked": "0", "avg_buy_price": "0"},
                *({"currency": c.upper(), "balance": str(getattr(self, c)), "locked": "0", "avg_buy_price": "0"}
                  for c in ("eth", "sol", "xrp", "not"))]

    def tradable(self, market):
        return self.listed

    def get_candles(self, market, unit, count, to=None):
        return self.old_candles  # 거래 시작 확인 기한보다 오래된 1분봉 (기본 없음 = 막 상장)

    def test_order(self, body):
        self.tests.append(body)
        if self.fail_test:
            raise self.fail_test
        if self.reject_market and body["ord_type"] != "limit":
            raise http_error(400, "market_order_not_allowed", "시장가 주문 불가")

    def create_order(self, body):
        if self.fail_order:
            raise self.fail_order
        self.orders.append(body)
        coin = body["market"].split("-")[1].lower()
        price = self.price if coin == "btc" else self.eth_price
        limit = body["ord_type"] == "limit"
        if limit:  # 지정가 FOK: 지정가에 전량 체결하거나(limit_fills) 체결 없이 취소
            assert body["time_in_force"] == "fok"
            price = float(body["price"])
        if limit and not self.limit_fills:
            vol = funds = 0.0
        elif body["side"] == "bid":
            funds = float(body["volume"]) * price if limit else float(body["price"])
            assert funds * (1 + FEE) <= self.krw + 1e-6, "잔고 초과 매수"
            vol = funds / price
            self.krw -= funds * (1 + FEE)
            setattr(self, coin, getattr(self, coin) + vol)
        else:
            vol = float(body["volume"])
            assert vol <= getattr(self, coin) + 1e-12, "잔고 초과 매도"
            funds = vol * price
            setattr(self, coin, getattr(self, coin) - vol)
            self.krw += funds * (1 - FEE)
        order_uuid = f"uuid-{len(self.orders)}"
        self.by_id[body["identifier"]] = self.by_id[order_uuid] = {
            "uuid": order_uuid, "side": body["side"], "state": "done" if body["side"] == "ask" and vol else "cancel",
            "executed_volume": str(vol), "paid_fee": str(funds * FEE),
            "created_at": T0.isoformat(), "trades": [{"price": str(price), "volume": str(vol), "funds": str(funds)}],
        }
        if not self.fill:
            raise httpx.ReadTimeout("응답 없음")
        return {"uuid": order_uuid}

    def get_order(self, uuid_=None, identifier=None):
        key = uuid_ or identifier
        if key not in self.by_id:
            raise http_error(404, "order_not_found")
        return self.by_id[key]


@pytest.fixture
def conn():
    with closing(db.connect(":memory:")) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
        yield c


def trader(conn, broker, market="KRW-BTC", **cfg):
    if cfg:
        live.save_config(conn, live.Config(**cfg))
    return live.Trader(conn, broker, sleep=lambda s: None, market=market)


def pending_key(market="KRW-BTC"):
    return live.key(live.PENDING_KEY, market)


def trades(conn):
    return conn.execute("SELECT * FROM trades ORDER BY id").fetchall()


# ---- 신호 ----

def candles_from(closes):
    return [Candle(f"d{i:03}", c, c, c, c) for i, c in enumerate(closes)]


def test_signal_golden_and_dead_cross():
    flat = [100.0] * 25
    up = candles_from(flat[:-1] + [130])  # 마지막 완성 봉에서 5일선이 20일선 위로
    assert live.signal(up, "now", 1) == (True, False)
    down = candles_from([100.0] * 20 + [120] * 5 + [10])  # 위에 있던 5일선이 아래로
    assert live.signal(down, "now", 1) == (False, True)
    assert live.signal(candles_from(flat), "now", 1) == (False, False)
    assert live.signal(candles_from(flat[:10]), "now", 1) == (False, False)  # 데이터 부족


# ---- 운용 자금 상한 ----

def test_buy_amount_is_quarter_of_equity_capped_by_balance():
    assert live.buy_amount(live.Config(), 1_000_000, 1_000_000) == 250_000  # 계좌 자산의 1/4
    assert live.buy_amount(live.Config(), 300_000, 2_000_000) == 299_700  # 원화가 모자라면 잔고의 99.9%
    assert live.buy_amount(live.Config(), 1_000_000, 1_000_000, 0.5) == 125_000  # × 변동성 비중


def test_buy_amount_fixed_mode_caps():
    cfg = live.Config(budget_mode="fixed", trade_budget_krw=50_000)
    assert live.buy_amount(cfg, 10_000_000, 10_000_000) == 12_500  # 돈이 더 있어도 상한의 1/4까지만
    assert live.buy_amount(cfg, 30_000, 30_000) == 7_500  # 자산이 상한보다 적으면 자산의 1/4


def test_buy_all_mode_order_body(conn):
    b = FakeBroker(krw=1_000_000)
    acts = trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    assert acts == ["KRW-BTC 이동평균 상향 돌파 (5일선 > 20일선) — 시장가 매수"]
    body = b.orders[0]
    assert {k: body[k] for k in ("market", "side", "ord_type", "price")} == {
        "market": "KRW-BTC", "side": "bid", "ord_type": "price", "price": "250000"}  # 계좌 자산의 1/4
    assert "volume" not in body and body["identifier"].startswith("coinbot-")
    assert b.tests[0]["price"] == "250000"  # 실주문 전에 주문 테스트
    t = trades(conn)[0]
    assert t["side"] == "buy" and t["is_paper"] == 0 and "이동평균 상향 돌파" in t["reason"]
    assert t["quantity"] == pytest.approx(250_000 / b.price) and t["fee"] == pytest.approx(250_000 * FEE)
    pos = trader(conn, b).position()
    assert pos["avg_buy_price"] == pytest.approx(b.price)


def test_fixed_budget_never_exceeded(conn):
    b = FakeBroker(krw=5_000_000)
    trader(conn, b, budget_mode="fixed", trade_budget_krw=50_000).on_tick(b.price, T0, True, False, BAR)
    assert b.orders[0]["price"] == "12500"  # 상한 50,000원의 1/4
    assert b.krw == pytest.approx(5_000_000 - 12_500 * (1 + FEE))


def test_below_min_order_blocked(conn):
    b = FakeBroker(krw=4_000)
    with pytest.raises(live.OrderBlocked, match="최소 매수"):
        trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    assert b.orders == [] and b.tests == []


def test_slot_too_small_to_sell_at_stop_is_not_bought(conn):
    assert live.min_buy_krw(live.Config()) == 5_207  # 5,000 / 0.97 × 1.01
    assert live.min_buy_krw(live.Config(stop_mode="atr")) == 6_313  # ATR 손절은 최대 -20%
    b = FakeBroker(krw=20_800)  # 슬롯 5,200원: -3% 손절 때 5,044원 → 수수료·슬리피지면 못 팔 수 있다
    with pytest.raises(live.OrderBlocked, match="손절 가능 최소 매수"):
        trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    b.krw = 21_000  # 슬롯 5,250원 → 매수, 작은 하락에도 관리에서 빠지지 않는다
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.price *= 0.995
    assert t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR) == [] and t.position() is not None
    b.price = 97_000_000  # 손절은 정상 체결
    assert t.on_tick(b.price, T0 + timedelta(minutes=2), False, False, BAR)[0].startswith("손절")
    assert [o["side"] for o in b.orders] == ["bid", "ask"]


# ---- 손절 ----

def test_stop_loss_minus_3_pct_sells_all_at_market(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.price = 97_100_000  # -2.9%: 유지
    assert t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR) == []
    b.price = 97_000_000
    acts = t.on_tick(b.price, T0 + timedelta(minutes=2), False, False, BAR)
    assert acts[0].startswith("손절 -3% 도달 KRW-BTC")
    sell = b.orders[-1]
    assert sell["side"] == "ask" and sell["ord_type"] == "market" and "price" not in sell
    assert float(sell["volume"]) == pytest.approx(250_000 / 100_000_000, abs=1e-8)
    assert t.position() is None
    assert trades(conn)[-1]["realized_pnl"] < 0


def test_sell_volume_capped_by_real_balance(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.btc /= 2  # 운영자이 절반을 직접 팔았음
    half = b.btc
    b.price = 90_000_000
    t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    assert float(b.orders[-1]["volume"]) == pytest.approx(half, abs=1e-8)  # 봇 수량이 아니라 실제 잔고까지만


def test_strategy_sell_on_dead_cross(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    acts = t.on_tick(b.price, T0 + timedelta(days=1), False, True, NEXT_BAR)
    assert acts == ["KRW-BTC 이동평균 하향 돌파 (5일선 < 20일선) — 전량 매도"] and t.position() is None


# ---- 일일 손실 한도 ----

def test_daily_loss_limit_halts_but_stop_loss_still_works(conn):
    b = FakeBroker()
    t = trader(conn, b, stop_loss_pct=25)  # 손절보다 한도가 먼저 닿게
    t.on_tick(b.price, T0, True, False, BAR)  # 운용 자금 = 1,000,000, 매수 250,000
    b.price = 79_000_000  # 미실현 ≈ -52,500 → -5% 넘음
    acts = t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    assert acts[0].startswith("일일 손실 한도 -5% 도달") and t.halted(T0)
    n = len(b.orders)
    t.on_tick(b.price, T0 + timedelta(hours=1), False, True, BAR)  # 전략 매도 신호 무시
    assert len(b.orders) == n and t.position() is not None
    b.price = 74_000_000  # 손절(-25%)은 그대로 적용
    assert t.on_tick(b.price, T0 + timedelta(hours=2), False, False, BAR)[0].startswith("손절")
    assert t.position() is None


def test_daily_loss_base_fixed_mode_is_budget(conn):
    b = FakeBroker(krw=10_000_000)
    t = trader(conn, b, budget_mode="fixed", trade_budget_krw=50_000)
    t.on_tick(b.price, T0, True, False, BAR)
    assert t.day_base({"KRW-BTC": b.price}, T0)["capital"] == 50_000


# ---- 킬 스위치·활성화 ----

def test_kill_switch_blocks_all_orders(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    db.set_setting(conn, live.KILL_KEY, "1")
    b.price = 50_000_000
    assert t.on_tick(b.price, T0 + timedelta(minutes=1), False, True, BAR) == []  # 손절가 아래여도 주문 없음
    with pytest.raises(live.OrderBlocked, match="긴급 정지"):
        t.sell(b.price, T0, "수동")
    assert len(b.orders) == 1


def test_disabled_by_default_sends_nothing():
    with closing(db.connect(":memory:")) as c:
        b = FakeBroker()
        t = live.Trader(c, b)
        assert not t.enabled()
        assert t.on_tick(b.price, T0, True, False, BAR) == []
        with pytest.raises(live.OrderBlocked, match="비활성화"):
            t.buy(T0, "수동")
        assert b.orders == [] and b.tests == []


# ---- 중복 주문 방지 ----

def test_same_signal_never_buys_twice(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.price = 96_000_000
    t.on_tick(b.price, T0 + timedelta(minutes=1), True, False, BAR)  # 손절
    for i in range(3):  # 같은 봉, 같은 매수 신호가 계속 켜져 있어도
        assert t.on_tick(b.price, T0 + timedelta(minutes=2 + i), True, False, BAR) == []
    # 재시작해도 (새 Trader) 같은 신호로는 안 산다
    assert trader(conn, b).on_tick(b.price, T0 + timedelta(hours=1), True, False, BAR) == []
    assert [o["side"] for o in b.orders] == ["bid", "ask"]


def test_rejected_buy_can_retry_but_buys_once(conn):
    b = FakeBroker()
    b.fail_order = http_error(400, "insufficient_funds_bid")
    t = trader(conn, b)
    with pytest.raises(live.OrderFailed):
        t.on_tick(b.price, T0, True, False, BAR)
    assert t.pending() is None and b.orders == []  # 거절 = 주문 없음, 신호 기록도 안 남김
    b.fail_order = None
    assert t.on_tick(b.price, T0 + timedelta(minutes=1), True, False, BAR) != []  # 재시도
    assert t.on_tick(b.price, T0 + timedelta(minutes=2), True, False, BAR) == []
    assert [o["side"] for o in b.orders] == ["bid"]


def test_kill_during_order_test_blocks_order(conn):
    b = FakeBroker()
    t = trader(conn, b)
    b.test_order = lambda body: db.set_setting(conn, live.KILL_KEY, "1")  # 주문 테스트 응답 기다리는 사이 킬
    with pytest.raises(live.OrderBlocked, match="긴급 정지"):
        t.on_tick(b.price, T0, True, False, BAR)
    assert b.orders == [] and t.pending() is None


def test_unknown_order_not_cleared_on_early_404(conn):
    b = FakeBroker()
    t = trader(conn, b)
    sent = T0.isoformat()
    db.set_setting(conn, pending_key(), json.dumps(
        {"identifier": "lost", "side": "ask", "reason": "손절", "body": {}, "sent_at": sent, "post": "unknown",
         "uuid": None}))
    t.reconcile(T0 + timedelta(seconds=30))
    assert t.pending() is not None  # 조회 지연일 수 있다 → 새 주문 금지 유지
    t.reconcile(T0 + timedelta(seconds=live.UNKNOWN_ORDER_GRACE_SEC + 1))
    assert t.pending() is None


def test_concurrent_reconcile_records_once(conn, tmp_path):
    import threading
    import time
    path = tmp_path / "c.db"
    b = FakeBroker()
    with closing(db.connect(path)) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
        b.fill = False
        with pytest.raises(httpx.HTTPError):
            live.Trader(c, b, sleep=lambda s: None).buy(T0, "매수")
    slow = b.get_order

    def get_order(**kw):
        time.sleep(0.05)  # 두 스레드가 같은 미확인 주문을 동시에 조회하도록
        return slow(**kw)
    b.get_order = get_order

    def worker():
        with closing(db.connect(path)) as c:
            live.Trader(c, b).reconcile(T0)
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    with closing(db.connect(path)) as c:
        assert c.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
        assert c.execute("SELECT quantity FROM positions").fetchone()[0] == pytest.approx(250_000 / b.price)


def test_phantom_position_cleared_and_tick_continues(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.btc = 0  # 엔진 실행 중 직접 전량 매도
    b.price = 90_000_000
    acts = t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    assert acts[0].startswith("손절 보류") and t.position() is None
    assert [o["side"] for o in b.orders] == ["bid"]


def test_failed_order_test_sends_no_order(conn):
    b = FakeBroker()
    b.fail_test = http_error(400, "under_min_total_bid")
    with pytest.raises(live.OrderFailed):
        trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    assert b.orders == []


def test_lost_response_is_reconciled_once_after_restart(conn):
    b = FakeBroker()
    b.fill = False  # 주문은 들어갔는데 응답이 끊김
    with pytest.raises(httpx.HTTPError):
        trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    t = trader(conn, b)
    assert t.pending() is not None and t.position() is None
    # 재시작 후 틱: 새 주문 대신 identifier로 결과를 찾아 기록
    acts = t.on_tick(b.price, T0 + timedelta(minutes=1), True, False, BAR)
    assert acts == []  # 매수는 이미 됨 → 추가 매수 없음
    assert len(b.orders) == 1 and len(trades(conn)) == 1 and t.position() is not None
    assert t.pending() is None


def test_pending_unknown_order_blocks_new_orders(conn):
    b = FakeBroker()
    t = trader(conn, b)
    db.set_setting(conn, pending_key(), '{"identifier": "x", "side": "bid", "reason": "r", "body": {}}')
    b.by_id["x"] = {"side": "bid", "state": "wait"}
    assert t.on_tick(b.price, T0, True, False, BAR) == ["이전 주문 결과 확인 대기"]
    with pytest.raises(live.OrderBlocked, match="이전 주문"):
        t.buy(T0, "수동")
    assert b.orders == []


def test_sync_position_with_real_balance(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.btc = 0  # 직접 전량 매도
    t.sync_position()
    assert t.position() is None


# ---- 엔진·API ----

@pytest.fixture
def tmp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("coin_backend.engine.TICK_INTERVAL", 0)
    monkeypatch.setattr(live, "ORDER_WAIT", (0,))
    monkeypatch.setenv("UPBIT_ACCESS_KEY", "a")
    monkeypatch.setenv("UPBIT_SECRET_KEY", "s")


def fake_feed(prices, hold=False):
    """prices: 숫자(KRW-BTC) 또는 (종목, 가격)."""
    async def feed(markets, status):
        status["connected"] = True
        for p in prices:
            yield p if isinstance(p, tuple) else ("KRW-BTC", p)
            await asyncio.sleep(0)
        if hold:
            await asyncio.Event().wait()
    return feed


def golden_cross_candles(market, bar):
    return candles_from([100.0] * 24 + [130])


def test_engine_buys_on_signal_once(tmp_db):
    b = FakeBroker()
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")

    async def go():
        e = Engine(feed=fake_feed([b.price] * 5), candle_loader=golden_cross_candles, broker=b)
        await e.start()
        await e.task
        return e

    e = asyncio.run(go())
    assert [o["side"] for o in b.orders] == ["bid"]  # 틱 5번, 매수 1번
    assert e.markets["KRW-BTC"]["signal"]["entry"] is True


def test_engine_refuses_start_when_disabled_or_killed(tmp_db):
    from coin_backend.engine import EngineError
    with pytest.raises(EngineError, match="활성화"):
        asyncio.run(Engine(broker=FakeBroker()).start())
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
        db.set_setting(c, live.KILL_KEY, "1")
    with pytest.raises(EngineError, match="긴급 정지"):
        asyncio.run(Engine(broker=FakeBroker()).start())


@pytest.fixture
def api(tmp_db, monkeypatch):
    b = FakeBroker()
    monkeypatch.setattr(main.upbit, "get_balances", b.get_balances)  # 자정 스냅샷 루프용
    monkeypatch.setattr(main.upbit, "get_prices", lambda ms: {"KRW-BTC": b.price})
    monkeypatch.setattr(main, "engine", Engine(feed=fake_feed([b.price], hold=True),
                                               candle_loader=lambda market, bar: candles_from([100.0] * 25), broker=b))
    with TestClient(main.app, base_url="http://localhost", headers={"x-coinbot": "1"}) as c:
        yield c


def test_api_enable_requires_confirm_and_kill_stops(api):
    s = api.get("/api/live/status").json()
    assert not s["enabled"] and not s["running"] and s["config"]["budget_mode"] == "all"
    assert api.get("/api/health").json()["order_enabled"] is False
    assert api.post("/api/live/enable", json={"confirm": "네"}).status_code == 400
    assert api.post("/api/live/enable", json={"confirm": "실거래 시작"}).json()["running"]
    assert api.get("/api/health").json()["order_enabled"] is True
    assert api.put("/api/live/config", json={"budget_mode": "fixed"}).status_code == 409  # 실행 중 변경 불가
    k = api.post("/api/live/kill").json()
    assert k["killed"] and not k["enabled"] and not k["running"]
    assert api.post("/api/live/enable", json={"confirm": "실거래 시작"}).status_code == 409
    assert api.post("/api/live/kill/release", json={"confirm": "정지 해제"}).json()["enabled"] is False


def test_api_config_and_csrf(api):
    assert api.put("/api/live/config", json={"trade_budget_krw": 39_999}).status_code == 422  # 종목당 1만원 미만
    r = api.put("/api/live/config", json={"budget_mode": "fixed", "trade_budget_krw": 70_000}).json()
    assert r["config"]["budget_mode"] == "fixed" and r["config"]["trade_budget_krw"] == 70_000
    assert api.put("/api/live/config", json={"stop_loss_pct": 0}).status_code == 422  # 손절은 끌 수 없음
    ok = {"confirm": "실거래 시작"}
    for origin in ("https://evil.example", "http://localhost:9999", "null"):  # 다른 포트의 로컬 페이지도 차단
        assert api.post("/api/live/enable", json=ok, headers={"origin": origin}).status_code == 403
    assert api.post("/api/live/kill", headers={"x-coinbot": ""}).status_code == 403  # 헤더 없는 쓰기 차단
    r = api.post("/api/live/kill", headers={"origin": "http://localhost:5173"})
    assert r.status_code == 200 and r.json()["killed"]


def test_jwt_query_hash_matches_upbit_spec(monkeypatch):
    import hashlib

    import jwt
    monkeypatch.setenv("UPBIT_ACCESS_KEY", "access")
    monkeypatch.setenv("UPBIT_SECRET_KEY", "x" * 64)
    body = {"market": "KRW-BTC", "side": "bid", "ord_type": "price", "price": "50000", "identifier": "coinbot-1"}
    token = real_auth(body)["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, "x" * 64, algorithms=["HS512"])
    query = "market=KRW-BTC&side=bid&ord_type=price&price=50000&identifier=coinbot-1"
    assert claims["access_key"] == "access" and claims["query_hash_alg"] == "SHA512"
    assert claims["query_hash"] == hashlib.sha512(query.encode()).hexdigest()
    assert "query_hash" not in jwt.decode(real_auth()["Authorization"][7:], "x" * 64, algorithms=["HS512"])


# ---- 다중 종목 ----
# 실거래 기본은 4종목(운영자 결정 2026-12-17). four_markets 픽스처는 기본값이 바뀌어도 다종목 테스트가 유지되게 둔다.

FOUR = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP")


@pytest.fixture
def four_markets(monkeypatch):
    monkeypatch.setattr(live, "MARKETS", FOUR)


def test_default_is_four_markets_ma_5_20():
    assert live.MARKETS == FOUR and live.MA_PARAMS == {"short": 5, "long": 20}


def eth(conn, b, **cfg):
    return trader(conn, b, market="KRW-ETH", **cfg)


@pytest.mark.usefixtures("four_markets")
def test_split4_holds_four_markets_at_once_quarter_each(conn):
    b = FakeBroker(krw=1_000_000)
    btc = trader(conn, b)
    btc.on_tick(b.price, T0, True, False, BAR)
    assert b.orders[0]["price"] == "250000"  # 계좌 자산 100만원의 1/4
    prices = {"KRW-BTC": b.price}
    for m in ("KRW-ETH", "KRW-SOL", "KRW-XRP"):  # 다른 종목 보유 중이어도 각자 슬롯으로 산다
        trader(conn, b, market=m).on_tick(b.eth_price, T0, True, False, BAR, prices=prices)
        prices[m] = b.eth_price
    assert [o["market"] for o in b.orders] == list(FOUR)
    # 계좌 자산(원화 + 보유 평가액)의 1/4: 앞 매수 수수료만큼 조금씩 줄고, 마지막은 남은 원화의 99.9%가 상한
    assert [int(o["price"]) for o in b.orders] == [250_000, 249_968, 249_937, 249_470]
    assert len(btc.positions()) == 4 and b.krw > 0
    with pytest.raises(live.OrderBlocked, match="KRW-BTC 보유 중"):  # 종목당 포지션 하나
        btc.buy(T0, "수동", prices=prices)
    assert btc.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR, prices=prices) == []  # 보유 중 재신호 무시
    assert len(b.orders) == 4


@pytest.mark.usefixtures("four_markets")
def test_split4_sizes_by_equity_and_needs_held_prices(conn):
    b = FakeBroker(krw=1_000_000)
    trader(conn, b).on_tick(b.price, T0, True, False, BAR)  # BTC 250,000원
    et = eth(conn, b)
    with pytest.raises(live.OrderBlocked, match="KRW-BTC 시세 확인 전"):  # 계좌 자산을 모르면 매수 안 함
        et.on_tick(b.eth_price, T0, True, False, BAR)
    b.price *= 2  # BTC 두 배 → 계좌 자산 ≈ 1,249,875
    et.on_tick(b.eth_price, T0, True, False, BAR, prices={"KRW-BTC": b.price})
    assert b.orders[-1]["price"] == "312468"  # floor(1,249,875 / 4)
    assert json.loads(trades(conn)[-1]["detail"])["equity"] == 1_249_875


@pytest.mark.usefixtures("four_markets")
def test_split4_vol_weight_scales_slot(conn):
    b = FakeBroker(krw=1_000_000)
    trader(conn, b, vol_sizing=True).on_tick(b.price, T0, True, False, BAR, ind={"vol20": 80.0})  # 목표 40% → 비중 50%
    assert b.orders[0]["price"] == "125000"  # 100만 × 1/4 × 50%


@pytest.mark.usefixtures("four_markets")
def test_daily_loss_limit_is_account_wide(conn):
    b = FakeBroker()
    btc, et = trader(conn, b), eth(conn, b)
    live.save_config(conn, live.Config(stop_loss_pct=25))
    btc, et = trader(conn, b), eth(conn, b)
    btc.on_tick(b.price, T0, True, False, BAR)  # 기준 운용 자금 100만원, BTC 25만원
    et.on_tick(b.eth_price, T0, True, False, BAR, prices={"KRW-BTC": b.price})  # ETH 약 25만원
    b.price *= 0.9  # BTC -10% ≈ -2.5만원: 종목 하나로는 한도(-5만원) 미달
    assert btc.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR, prices={"KRW-ETH": b.eth_price}) == []
    b.eth_price *= 0.9  # ETH도 -10% → 계좌 합계 -5% 넘음
    acts = et.on_tick(b.eth_price, T0 + timedelta(minutes=3), False, False, BAR, prices={"KRW-BTC": b.price})
    assert acts[0].startswith("일일 손실 한도 -5% 도달 (계좌 전체")
    n = len(b.orders)
    et.on_tick(b.eth_price, T0 + timedelta(minutes=4), False, True, BAR, prices={"KRW-BTC": b.price})  # 전략 매도도 중단
    assert len(b.orders) == n and et.position() is not None


@pytest.mark.usefixtures("four_markets")
def test_daily_loss_waits_for_all_held_prices(conn):
    b = FakeBroker()
    trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    conn.execute("DELETE FROM settings WHERE key=?", (live.DAY_BASE_KEY,))  # 다음 날처럼 기준 없음
    et = eth(conn, b)
    assert et.today_pnl({"KRW-ETH": b.eth_price}, T0) is None  # BTC 시세를 모르면 판단 보류
    assert et.today_pnl({"KRW-ETH": b.eth_price, "KRW-BTC": b.price}, T0) is not None


@pytest.mark.usefixtures("four_markets")
def test_pending_in_one_market_blocks_other_buys_not_stop_loss(conn):
    b = FakeBroker()
    et = eth(conn, b)
    unknown = '{"identifier": "x", "side": "bid", "reason": "r", "body": {}}'
    b.by_id["x"] = {"side": "bid", "state": "wait"}
    db.set_setting(conn, pending_key("KRW-BTC"), unknown)  # BTC 매수 결과 모름 → 보유 여부·원화 미확정
    with pytest.raises(live.OrderBlocked, match="다른 종목"):
        et.on_tick(b.eth_price, T0, True, False, BAR)
    assert b.orders == []
    db.set_setting(conn, pending_key("KRW-BTC"), "")
    et.on_tick(b.eth_price, T0 + timedelta(minutes=1), True, False, BAR)
    db.set_setting(conn, pending_key("KRW-BTC"), '{"identifier": "x", "side": "ask", "reason": "r", "body": {}}')
    b.eth_price *= 0.96  # 다른 종목 주문이 미확인이어도 ETH 손절은 나간다
    assert et.on_tick(b.eth_price, T0 + timedelta(minutes=2), False, False, BAR)[0].startswith("손절")
    assert et.position() is None


@pytest.mark.usefixtures("four_markets")
def test_kill_switch_blocks_every_market(conn):
    b = FakeBroker()
    trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    db.set_setting(conn, live.KILL_KEY, "1")
    assert eth(conn, b).on_tick(b.eth_price, T0, True, False, BAR) == []
    with pytest.raises(live.OrderBlocked, match="긴급 정지"):
        eth(conn, b).buy(T0, "수동")
    assert len(b.orders) == 1


@pytest.mark.usefixtures("four_markets")
def test_lost_eth_response_reconciled_per_market(conn):
    b = FakeBroker()
    b.fill = False
    with pytest.raises(httpx.HTTPError):
        eth(conn, b).on_tick(b.eth_price, T0, True, False, BAR)
    b.fill = True
    assert eth(conn, b).pending() is not None and trader(conn, b).pending() is None
    acts = eth(conn, b).on_tick(b.eth_price, T0 + timedelta(minutes=1), True, False, BAR)  # 재시작 후
    assert acts == [] and eth(conn, b).position() is not None and len(b.orders) == 1
    assert trades(conn)[0]["market"] == "KRW-ETH"


def test_legacy_single_market_keys_move_to_btc(conn):
    db.set_setting(conn, live.PENDING_KEY, '{"identifier": "old"}')
    db.set_setting(conn, live.BUY_BAR_KEY, BAR)
    live.migrate_legacy_keys(conn)
    assert trader(conn, FakeBroker()).pending() == {"identifier": "old"}
    assert db.get_setting(conn, live.key(live.BUY_BAR_KEY, "KRW-BTC")) == BAR
    assert db.get_setting(conn, live.PENDING_KEY) is None


@pytest.mark.usefixtures("four_markets")
def test_engine_trades_both_markets_independently(tmp_db):
    b = FakeBroker()
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
    ticks = [("KRW-BTC", b.price), ("KRW-ETH", b.eth_price)] * 3

    def loader(market, bar):  # BTC만 상향 돌파
        return golden_cross_candles(market, bar) if market == "KRW-BTC" else candles_from([100.0] * 25)

    async def go():
        e = Engine(feed=fake_feed(ticks), candle_loader=loader, broker=b)
        await e.start()
        await e.task
        return e

    e = asyncio.run(go())
    assert [(o["market"], o["side"]) for o in b.orders] == [("KRW-BTC", "bid")]
    assert e.markets["KRW-BTC"]["signal"]["entry"] and not e.markets["KRW-ETH"]["signal"]["entry"]
    assert e.markets["KRW-ETH"]["last_price"] == b.eth_price


@pytest.mark.usefixtures("four_markets")
def test_api_status_per_market(api):
    s = api.get("/api/live/status").json()
    assert [m["market"] for m in s["markets"]] == ["KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP"]
    assert s["rules"]["ma"] == {"short": 5, "long": 20}
    assert "allocation" not in s["config"] and all(m["position"] is None for m in s["markets"])


@pytest.mark.usefixtures("four_markets")
def test_daily_loss_counts_midnight_gain_of_market_sold_today(conn):
    b = FakeBroker()
    et = eth(conn, b, stop_loss_pct=50)
    et.on_tick(b.eth_price, T0 - timedelta(days=2), True, False, "2030-01-13T00:00:00")  # 이틀 전 ETH 25만원 매수
    b.eth_price *= 1.4  # 자정 기준 +40% (미실현 약 +10만원)
    prices = {"KRW-ETH": b.eth_price}
    et.on_tick(b.eth_price, T0, False, False, BAR, prices=prices)  # 오늘 기준값 기록
    b.eth_price = 5_000_000 * 1.1  # 오늘 크게 내린 뒤 +10%에서 매도 → 실현 +2.5만원, 오늘 변화는 약 -7.5만원
    et.sell(b.eth_price, T0 + timedelta(minutes=1), "매도")
    assert et.position() is None and trades(conn)[-1]["realized_pnl"] > 0
    assert et.today_pnl({}, T0 + timedelta(minutes=2)) < -70_000  # 운용 자금 약 110만원의 -5%(-5.5만원) 넘음
    trader(conn, b).on_tick(b.price, T0 + timedelta(minutes=2), True, False, BAR)  # BTC 틱에서 계좌 한도 판단
    assert et.halted(T0) and [o["market"] for o in b.orders] == ["KRW-ETH", "KRW-ETH"]  # BTC 매수 없음


def test_legacy_day_base_keeps_btc_baseline(conn):
    db.set_setting(conn, live.DAY_BASE_KEY, json.dumps({"date": "2030-01-15", "unrealized": -40_000, "capital": 1e6}))
    live.migrate_legacy_keys(conn)
    assert json.loads(db.get_setting(conn, live.DAY_BASE_KEY))["unrealized"] == {"KRW-BTC": -40_000}


@pytest.mark.usefixtures("four_markets")
def test_engine_same_day_signals_buy_both_markets(tmp_db):
    b = FakeBroker()
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
    ticks = [("KRW-ETH", b.eth_price), ("KRW-BTC", b.price)] * 3

    async def go():
        e = Engine(feed=fake_feed(ticks), candle_loader=golden_cross_candles, broker=b)  # 두 종목 모두 상향 돌파
        await e.start()
        await e.task
        return e

    asyncio.run(go())
    assert [(o["market"], o["side"], o["price"]) for o in b.orders] == [
        ("KRW-ETH", "bid", "250000"), ("KRW-BTC", "bid", "249968")]  # 순서와 상관없이 종목마다 1/4


@pytest.mark.usefixtures("four_markets")
def test_unsellable_dust_does_not_freeze_its_slot(conn):
    b = FakeBroker(krw=22_000)
    btc = trader(conn, b)
    btc.on_tick(b.price, T0, True, False, BAR)  # BTC 5,500원어치 (2.2만원의 1/4)
    b.price = 48_000_000  # -52% 갭: 손절하려 해도 약 2,640원 → 최소 주문 미만
    acts = btc.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    assert acts[0].startswith("손절 보류") and btc.position() is None  # 관리에서 제외, 코인은 계좌에 남음
    assert b.btc > 0
    b.krw += 100_000  # 입금
    eth(conn, b).on_tick(b.eth_price, T0 + timedelta(minutes=2), True, False, BAR)
    btc.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR, prices={"KRW-ETH": b.eth_price})  # 슬롯 재사용
    assert [o["market"] for o in b.orders] == ["KRW-BTC", "KRW-ETH", "KRW-BTC"]


@pytest.mark.usefixtures("four_markets")
def test_after_same_bar_stop_loss_eth_may_buy_but_btc_not_again(conn):
    b = FakeBroker()
    btc, et = trader(conn, b), eth(conn, b)
    btc.on_tick(b.price, T0, True, False, BAR)
    b.price = 96_000_000
    btc.on_tick(b.price, T0 + timedelta(minutes=1), True, False, BAR)  # 손절
    assert btc.on_tick(b.price, T0 + timedelta(minutes=2), True, False, BAR) == []  # 같은 신호 재매수 없음
    et.on_tick(b.eth_price, T0 + timedelta(minutes=3), True, False, BAR)
    assert [(o["market"], o["side"]) for o in b.orders] == [("KRW-BTC", "bid"), ("KRW-BTC", "ask"), ("KRW-ETH", "bid")]


# ---- NOT 단기 슬롯 ----

NOT = "KRW-NOT"


def spot(conn, b, **cfg):
    return trader(conn, b, market=NOT, **cfg)


def test_spot_buys_5pct_once_then_take_profit_closes_slot(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    s = spot(conn, b)
    assert s.spot_state() == "waiting"
    s.on_spot_tick(10.0, T0)
    assert b.orders == [{"market": NOT, "side": "bid", "ord_type": "price", "price": "50000",
                         "identifier": b.orders[0]["identifier"]}]  # 계좌 자산 100만원의 5%
    assert s.spot_state() == "holding"
    buy = trades(conn)[-1]
    d = json.loads(buy["detail"])
    assert d["slot"] == "NOT 단기" and d["equity"] == 1_000_000 and d["amount"] == 50_000
    assert d["take_profit_price"] == pytest.approx(10.5) and d["stop_price"] == pytest.approx(9.7)
    assert s.on_spot_tick(10.49, T0) == [] and len(b.orders) == 1  # +5% 전: 아무것도 안 함
    b.eth_price = 10.5  # 가짜 broker는 eth_price로 체결
    acts = s.on_spot_tick(10.5, T0)
    assert acts[0].startswith("[NOT 단기] 익절 +5% 도달") and b.orders[-1]["side"] == "ask"
    assert s.spot_state() == "closed" and s.position() is None
    sell = trades(conn)[-1]
    assert sell["realized_pnl"] > 0 and "익절" in sell["reason"]
    s.on_spot_tick(9.0, T0 + timedelta(hours=1))  # 슬롯 종료 — 다시 사지 않는다
    assert len(b.orders) == 2


def test_spot_stop_loss_minus_3_pct(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    s = spot(conn, b)
    s.on_spot_tick(10.0, T0)
    assert s.on_spot_tick(9.71, T0) == []
    b.eth_price = 9.7
    acts = s.on_spot_tick(9.7, T0)
    assert acts[0].startswith("[NOT 단기] 손절 -3% 도달") and s.spot_state() == "closed"
    assert trades(conn)[-1]["realized_pnl"] < 0
    s.on_spot_tick(9.7, T0)
    assert len(b.orders) == 2


def test_spot_small_5pct_is_raised_to_min_buy(conn):
    b = FakeBroker(krw=60_000, eth_price=10.0)  # 5% = 3,000원 < 최소 주문 → 손절가에서도 팔 수 있는 5,207원으로 올림
    s = spot(conn, b)
    s.on_spot_tick(10.0, T0)
    assert b.orders[0]["price"] == "5207" and s.spot_state() == "holding"
    assert json.loads(trades(conn)[-1]["detail"])["raised_to_min"] is True
    b.eth_price = 9.7  # -3% 손절 때도 5,000원 이상이라 팔 수 있다
    s.on_spot_tick(9.7, T0)
    assert b.orders[-1]["side"] == "ask" and s.spot_state() == "closed"


def test_spot_min_buy_blocked_when_krw_short(conn):
    b = FakeBroker(krw=5_000, eth_price=10.0)  # 원화가 최소 매수보다 적음 → 주문 없이 보류 (기한 안에서 재시도)
    with pytest.raises(live.OrderBlocked, match="원화 부족"):
        spot(conn, b).on_spot_tick(10.0, T0)
    assert b.orders == [] and spot(conn, b).spot_state() == "waiting"


def test_spot_market_rejected_buys_and_sells_with_limit_fok(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    b.reject_market = True
    s = spot(conn, b)
    s.on_spot_tick(10.0, T0)
    buy = b.orders[0]
    assert {k: buy[k] for k in ("ord_type", "side", "price", "volume", "time_in_force")} == {
        "ord_type": "limit", "side": "bid", "price": "10", "volume": "5000.00000000", "time_in_force": "fok"}
    assert s.spot_state() == "holding" and "지정가 FOK" in trades(conn)[-1]["reason"]
    b.eth_price = 10.5
    acts = s.on_spot_tick(10.5, T0)
    sell = b.orders[-1]
    assert acts[0].startswith("[NOT 단기] 익절") and (sell["side"], sell["ord_type"], sell["price"]) == ("ask", "limit", "10.5")
    assert s.spot_state() == "closed" and trades(conn)[-1]["realized_pnl"] > 0


def test_spot_limit_fok_unfilled_retries_buy_and_stop(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    b.reject_market, b.limit_fills = True, False
    s = spot(conn, b)
    with pytest.raises(live.OrderBlocked, match="미체결"):
        s.on_spot_tick(10.0, T0)
    assert s.spot_state() == "waiting" and len(b.orders) == 1  # 슬롯이 끝나지 않고 다시 시도
    b.limit_fills = True
    s.on_spot_tick(10.0, T0 + timedelta(seconds=10))
    assert s.spot_state() == "holding" and len(b.orders) == 2
    b.limit_fills, b.eth_price = False, 9.7
    with pytest.raises(live.OrderFailed, match="미체결"):
        s.on_spot_tick(9.7, T0)
    assert s.spot_state() == "holding"  # 손절 미체결 → 포지션 유지, 다음 시도
    b.limit_fills = True
    s.on_spot_tick(9.7, T0)
    assert s.spot_state() == "closed" and b.orders[-1]["price"] == "9.7"


def test_fmt_price_has_no_exponent():
    assert live.fmt_price(10.0) == "10" and live.fmt_price(0.00012) == "0.00012" and live.fmt_price(1234.5) == "1234.5"


def test_spot_respects_kill_disabled_and_daily_halt(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    db.set_setting(conn, live.KILL_KEY, "1")
    spot(conn, b).on_spot_tick(10.0, T0)
    db.set_setting(conn, live.KILL_KEY, "0")
    db.set_setting(conn, live.ENABLED_KEY, "0")
    spot(conn, b).on_spot_tick(10.0, T0)
    db.set_setting(conn, live.ENABLED_KEY, "1")
    db.set_setting(conn, live.HALT_KEY, live.kst_date(T0))
    spot(conn, b).on_spot_tick(10.0, T0)
    assert b.orders == [] and spot(conn, b).spot_state() == "waiting"


def test_spot_position_counts_in_daily_loss_and_split4_equity(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    live.save_config(conn, live.Config(daily_loss_limit_pct=1))  # 1만원
    s = spot(conn, b)
    s.on_spot_tick(10.0, T0)  # NOT 5만원 보유
    btc = trader(conn, b)
    with pytest.raises(live.OrderBlocked, match="KRW-NOT 시세 확인 전"):  # NOT 평가액 모르면 split4도 매수 안 함
        btc.on_tick(b.price, T0, True, False, BAR)
    # NOT 미실현도 계좌 전체 오늘 손익에 들어간다 (오늘 기준 미실현을 1만원 높여 손실 1만원+α를 만든다)
    base = json.loads(db.get_setting(conn, live.DAY_BASE_KEY))
    base["unrealized"][NOT] = 10_000
    db.set_setting(conn, live.DAY_BASE_KEY, json.dumps(base))
    acts = s.on_spot_tick(9.9, T0 + timedelta(minutes=1))
    assert acts and acts[0].startswith("일일 손실 한도 -1% 도달") and s.halted(T0)


def test_engine_spot_waits_for_listing_then_buys(tmp_db, monkeypatch):
    monkeypatch.setattr("coin_backend.engine.LISTING_POLL_SEC", 0)
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
    polls = []

    def tradable(m):
        polls.append(m)
        return len(polls) >= 3  # 세 번째 확인에서 거래 시작

    b.tradable = tradable
    seen = []

    async def feed(markets, status):
        seen.append(markets)
        if markets == (NOT,):
            for p in (10.0, 10.0, 10.5):
                yield NOT, p
                await asyncio.sleep(0)
        await asyncio.Event().wait()

    async def go():
        e = Engine(feed=feed, candle_loader=lambda m, bar: candles_from([100.0] * 25), broker=b)
        await e.start()
        await asyncio.wait_for(e.spot_task, 5)  # 익절 후 슬롯 종료 → 태스크 끝
        await e.stop()
        return e

    e = asyncio.run(go())
    assert polls == [NOT] * 3 and (NOT,) in seen and live.MARKETS in seen  # split4와 별도 구독
    assert [(o["market"], o["side"]) for o in b.orders] == [(NOT, "bid"), (NOT, "ask")]
    assert e.markets[NOT]["state"] == "closed"


def test_engine_spot_never_orders_before_listing(tmp_db, monkeypatch):
    monkeypatch.setattr("coin_backend.engine.LISTING_POLL_SEC", 0)
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
    subscribed = []

    async def feed(markets, status):
        subscribed.append(markets)
        await asyncio.Event().wait()
        yield  # pragma: no cover

    async def go():
        e = Engine(feed=feed, candle_loader=lambda m, bar: candles_from([100.0] * 25), broker=b)
        await e.start()
        for _ in range(20):
            await asyncio.sleep(0.01)
        await e.stop()
        return e

    e = asyncio.run(go())
    assert b.orders == [] and b.tests == [] and (NOT,) not in subscribed
    assert "거래 시작 대기" in e.markets[NOT]["note"]


def test_spot_buy_window_expires_instead_of_buying_late(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    db.set_setting(conn, live.HALT_KEY, live.kst_date(T0))  # 거래 시작 시점엔 일일 한도로 못 산다
    s = spot(conn, b)
    s.on_spot_tick(10.0, T0)
    assert b.orders == [] and s.spot_state() == "waiting"
    db.set_setting(conn, live.HALT_KEY, "")
    acts = s.on_spot_tick(10.0, T0 + live.SPOT_BUY_WINDOW + timedelta(seconds=1))  # 한도는 풀렸지만 기한 지남
    assert b.orders == [] and s.spot_state() == "expired" and "늦게 사지 않고" in acts[-1]


def test_spot_unfilled_buy_is_not_rebought(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    db.set_setting(conn, live.key(live.SPOT_KEY, NOT), "bought")  # 주문은 나갔지만 체결 기록 없이 끝난 경우
    s = spot(conn, b)
    assert s.spot_state() == "unfilled"
    s.on_spot_tick(10.0, T0)
    assert b.orders == []


def test_spot_listed_long_ago_is_not_bought_late(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    b.old_candles = [{"candle_date_time_utc": "2030-01-13T00:00:00"}]  # 엔진이 꺼져 있던 이틀 전에 이미 거래 시작
    s = spot(conn, b)
    acts = s.on_spot_tick(10.0, T0)
    assert b.orders == [] and s.spot_state() == "expired" and "늦게 사지 않고" in acts[-1]


def test_spot_limit_buy_with_unknown_result_is_not_rebought(conn):
    b = FakeBroker(krw=1_000_000, eth_price=10.0)
    b.reject_market, b.limit_fills, b.fill = True, False, False  # 지정가 접수 응답이 끊김 → 결과 모름
    s = spot(conn, b)
    with pytest.raises(httpx.ReadTimeout):
        s.on_spot_tick(10.0, T0)
    assert db.get_setting(conn, live.key(live.SPOT_KEY, NOT)) == "bought"  # 접수 확인 전엔 'limit'(재시도 허용)을 안 남김
    conn.execute("DELETE FROM settings WHERE key=?", (pending_key(NOT),))  # 결과를 끝내 못 찾은 경우
    assert s.spot_state() == "unfilled"
