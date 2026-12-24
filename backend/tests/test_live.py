"""실거래 규칙·안전장치 테스트. 모든 주문은 FakeBroker로 — 업비트에 주문을 보내지 않는다 (conftest가 POST 자체도 막음)."""

import asyncio
import json
import threading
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
    """업비트 흉내: 시장가 주문을 현재가에 즉시 체결. price·btc = KRW-BTC, eth_price·eth = KRW-ETH (SOL·XRP도 eth_price로 체결)."""

    def __init__(self, krw=1_000_000.0, btc=0.0, price=100_000_000.0, eth_price=5_000_000.0):
        self.krw, self.btc, self.price = krw, btc, price
        self.eth, self.eth_price = 0.0, eth_price
        self.sol = self.xrp = 0.0
        self.tests, self.orders, self.by_id = [], [], {}
        self.fail_test = self.fail_order = None
        self.fill = True  # False면 주문은 생기지만 응답이 끊긴 것처럼 (네트워크 오류)
        self.open_orders = []  # get_open_orders 결과 (업비트 체결 대기 주문)

    def get_balances(self):
        return [{"currency": "KRW", "balance": str(self.krw), "locked": "0", "avg_buy_price": "0"},
                {"currency": "BTC", "balance": str(self.btc), "locked": "0", "avg_buy_price": "0"},
                *({"currency": c.upper(), "balance": str(getattr(self, c)), "locked": "0", "avg_buy_price": "0"}
                  for c in ("eth", "sol", "xrp"))]

    def test_order(self, body):
        self.tests.append(body)
        if self.fail_test:
            raise self.fail_test

    def create_order(self, body, before_resend=None):
        if self.fail_order:
            raise self.fail_order
        self.orders.append(body)
        coin = body["market"].split("-")[1].lower()
        price = self.price if coin == "btc" else self.eth_price
        if body["side"] == "bid":
            funds = float(body["price"])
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
            "uuid": order_uuid, "side": body["side"], "state": "done" if body["side"] == "ask" else "cancel",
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

    def get_open_orders(self):
        return self.open_orders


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


def test_signal_close_vs_ma5_rising():
    # 진입: 전일 종가 > MA5 이고 MA5 > 전전일 MA5. [100]*4+[130] → MA5 106 > 전전일 MA5 100, 종가 130
    assert live.signal(candles_from([100.0] * 5 + [130]), "now", 1) == (True, False)
    # 종가 > MA5 지만 MA5 하락 중(전전일 MA5 120 → 112)이면 진입 안 함
    falling = candles_from([200, 100, 100, 100, 100, 140.0])
    assert sum([100, 100, 100, 100, 140]) / 5 < sum([200, 100, 100, 100, 100]) / 5 < 140
    assert live.signal(falling, "now", 1) == (False, False)
    # 종가 < MA5 → 청산 (MA5 방향 무관)
    assert live.signal(candles_from([100.0] * 5 + [70]), "now", 1) == (False, True)
    assert live.signal(candles_from([100.0] * 5 + [100, 70]), "now", 1) == (False, True)
    # 종가 == MA5 → 신호 없음
    assert live.signal(candles_from([100.0] * 10), "now", 1) == (False, False)


def test_signal_insufficient_data():
    assert live.signal([], "now", 1) == (False, False)
    assert live.signal(candles_from([100.0, 100, 100, 100, 130]), "now", 1) == (False, False)  # 전전일 MA5 없음
    assert live.signal(candles_from([100.0, 100, 100, 100, 10]), "now", 1) == (False, False)  # 이탈이어도 데이터 부족이면 무시
    assert live.signal(candles_from([100.0] * 5 + [130]), "now", 1) == (True, False)  # 6봉이면 충분


def test_indicators_ma5():
    ind = live.indicators(candles_from([100.0] * 5 + [130]))
    assert ind["close"] == 130 and ind["ma5"] == pytest.approx(106) and ind["ma5_prev"] == 100
    assert live.indicators(candles_from([100.0] * 4))["ma5"] is None


# ---- 운용 자금 상한 ----

def test_buy_amount_is_quarter_of_equity_capped_by_balance():
    assert live.buy_amount(live.Config(), 1_000_000, 1_000_000) == 500_000  # 계좌 자산의 1/2
    assert live.buy_amount(live.Config(), 300_000, 2_000_000) == 299_700  # 원화가 모자라면 잔고의 99.9%
    assert live.buy_amount(live.Config(), 1_000_000, 1_000_000, 0.5) == 250_000  # × 변동성 비중


def test_buy_amount_fixed_mode_caps():
    cfg = live.Config(budget_mode="fixed", trade_budget_krw=50_000)
    assert live.buy_amount(cfg, 10_000_000, 10_000_000) == 25_000  # 돈이 더 있어도 상한의 1/2까지만
    assert live.buy_amount(cfg, 30_000, 30_000) == 15_000  # 자산이 상한보다 적으면 자산의 1/2


def test_buy_all_mode_order_body(conn):
    b = FakeBroker(krw=1_000_000)
    acts = trader(conn, b).on_tick(b.price, T0, True, False, BAR, ind={"btc_close": 1.0, "btc_ma20": 1.0})  # 상승 레짐
    assert acts == ["KRW-BTC 종가 > 5일선·5일선 상승 — 시장가 매수"]
    body = b.orders[0]
    assert {k: body[k] for k in ("market", "side", "ord_type", "price")} == {
        "market": "KRW-BTC", "side": "bid", "ord_type": "price", "price": "500000"}  # 계좌 자산의 1/2
    assert "volume" not in body and body["identifier"].startswith("coinbot-")
    assert b.tests[0]["price"] == "500000"  # 실주문 전에 주문 테스트
    t = trades(conn)[0]
    assert t["side"] == "buy" and t["is_paper"] == 0 and "종가 > 5일선·5일선 상승" in t["reason"]
    assert t["quantity"] == pytest.approx(500_000 / b.price) and t["fee"] == pytest.approx(500_000 * FEE)
    pos = trader(conn, b).position()
    assert pos["avg_buy_price"] == pytest.approx(b.price)


def test_fixed_budget_never_exceeded(conn):
    b = FakeBroker(krw=5_000_000)
    trader(conn, b, budget_mode="fixed", trade_budget_krw=50_000).on_tick(b.price, T0, True, False, BAR)
    assert b.orders[0]["price"] == "25000"  # 상한 50,000원의 1/2
    assert b.krw == pytest.approx(5_000_000 - 25_000 * (1 + FEE))


def test_below_min_order_blocked(conn):
    b = FakeBroker(krw=4_000)
    with pytest.raises(live.OrderBlocked, match="최소 매수"):
        trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    assert b.orders == [] and b.tests == []


def test_slot_too_small_to_sell_at_stop_is_not_bought(conn):
    assert live.min_buy_krw(live.Config()) == 5_207  # 5,000 / 0.97 × 1.01
    assert live.min_buy_krw(live.Config(stop_mode="atr")) == 6_313  # ATR 손절은 최대 -20%
    b = FakeBroker(krw=10_400)  # 슬롯 5,200원: -3% 손절 때 5,044원 → 수수료·슬리피지면 못 팔 수 있다
    with pytest.raises(live.OrderBlocked, match="손절 가능 최소 매수"):
        trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    b.krw = 10_500  # 슬롯 5,250원 → 매수, 작은 하락에도 관리에서 빠지지 않는다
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
    assert float(sell["volume"]) == pytest.approx(500_000 / 100_000_000, abs=1e-8)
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
    assert acts == ["KRW-BTC 종가 < 5일선 이탈 — 전량 매도"] and t.position() is None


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
    t.on_tick(b.price, T0 + timedelta(minutes=1), True, False, BAR)  # 손절 후 바로 재매수
    for i in range(3):  # 재매수 후에는 같은 봉에서 중복 매수 없음
        assert t.on_tick(b.price, T0 + timedelta(minutes=2 + i), True, False, BAR) == []
    assert trader(conn, b).on_tick(b.price, T0 + timedelta(hours=1), True, False, BAR) == []
    assert [o["side"] for o in b.orders] == ["bid", "ask", "bid"]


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
        {"identifier": "lost", "side": "ask", "reason": "전략 매도", "body": {}, "sent_at": sent, "post": "unknown",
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
        assert c.execute("SELECT quantity FROM positions").fetchone()[0] == pytest.approx(500_000 / b.price)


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


# ---- 부분 익절 ----

def test_partial_tp_sells_third_once_and_keeps_original_stop(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    qty = t.position()["quantity"]
    b.price = 109_900_000  # +9.9%: 유지
    assert t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR) == []
    b.price = 110_000_000
    acts = t.on_tick(b.price, T0 + timedelta(minutes=2), False, False, BAR)
    assert acts[0].startswith("부분 익절 +10% 도달 KRW-BTC")
    assert float(b.orders[-1]["volume"]) == pytest.approx(qty / 3, abs=1e-8) and b.orders[-1]["ord_type"] == "market"
    pos = t.position()
    assert pos["quantity"] == pytest.approx(qty * 2 / 3, abs=1e-8) and pos["avg_buy_price"] == pytest.approx(100_000_000)
    tr = trades(conn)[-1]
    assert tr["side"] == "sell" and tr["realized_pnl"] > 0 and "부분 익절" in tr["reason"]
    assert json.loads(tr["detail"])["partial_tp"] is True
    for i, p in enumerate((110_000_000, 125_000_000)):  # 다시 +10% 이상이어도 추가 부분 매도 없음
        b.price = p
        assert t.on_tick(b.price, T0 + timedelta(minutes=3 + i), False, False, BAR) == []
    assert len(b.orders) == 2
    b.price = 97_000_000  # 손절은 원래 매수가 기준 -3%
    assert t.on_tick(b.price, T0 + timedelta(minutes=9), False, False, BAR)[0].startswith("손절 -3%")
    assert t.position() is None and b.btc == pytest.approx(0, abs=1e-8)


def test_partial_tp_reapplies_after_rebuy(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.price = 110_000_000
    t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    t.on_tick(b.price, T0 + timedelta(days=1), False, True, NEXT_BAR)  # 5일선 이탈로 전량 매도
    assert t.position() is None
    t.on_tick(b.price, T0 + timedelta(days=2), True, False, "2030-01-17T00:00:00")  # 새 포지션
    b.price = 121_100_000
    acts = t.on_tick(b.price, T0 + timedelta(days=2, minutes=1), False, False, "2030-01-17T00:00:00")
    assert acts[0].startswith("부분 익절") and [o["side"] for o in b.orders] == ["bid", "ask", "ask", "bid", "ask"]


def test_partial_tp_skipped_below_min_order_once(conn):
    b = FakeBroker(krw=10_500)  # 슬롯 5,250원 → +10%에서 1/3은 약 1,900원
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.price = 110_000_000
    acts = t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    assert "부분 익절 건너뜀" in acts[0] and len(b.orders) == 1 and t.position() is not None
    assert t.on_tick(b.price * 1.1, T0 + timedelta(minutes=2), False, False, BAR) == []  # 다시 시도·로그 안 함
    logs = conn.execute("SELECT COUNT(*) FROM logs WHERE message LIKE '%부분 익절 건너뜀%'").fetchone()[0]
    assert logs == 1 and len(b.orders) == 1


def test_partial_tp_not_repeated_after_restart(conn):
    b = FakeBroker()
    trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    b.price, b.fill = 110_000_000, False  # 부분 익절 주문은 들어갔는데 응답이 끊김
    with pytest.raises(httpx.HTTPError):
        trader(conn, b).on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    b.fill = True
    t = trader(conn, b)  # 재시작
    assert t.on_tick(b.price, T0 + timedelta(minutes=2), False, False, BAR) == []  # 결과만 기록
    assert trader(conn, b).on_tick(b.price, T0 + timedelta(minutes=3), False, False, BAR) == []
    assert [o["side"] for o in b.orders] == ["bid", "ask"] and len(trades(conn)) == 2
    assert t.position()["quantity"] == pytest.approx(500_000 / 100_000_000 * 2 / 3, abs=1e-8)


def test_partial_tp_rejected_is_not_retried(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    qty = t.position()["quantity"]
    b.price, b.fail_order = 110_000_000, http_error(400, "insufficient_funds_ask")
    with pytest.raises(live.OrderFailed):
        t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    b.fail_order = None
    assert t.on_tick(b.price, T0 + timedelta(minutes=2), False, False, BAR) == []
    assert len(b.orders) == 1 and t.position()["quantity"] == qty and t.pending() is None


def test_partial_tp_blocked_before_order_can_retry(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.price = 110_000_000
    real_balances = b.get_balances
    b.get_balances = lambda: (db.set_setting(conn, live.KILL_KEY, "1"), real_balances())[1]  # 주문 직전 긴급 정지
    with pytest.raises(live.OrderBlocked):
        t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)
    b.get_balances = real_balances
    db.set_setting(conn, live.KILL_KEY, "0")
    assert t.on_tick(b.price, T0 + timedelta(minutes=2), False, False, BAR)[0].startswith("부분 익절")


def test_old_saved_config_gets_partial_tp_on(conn):
    db.set_setting(conn, live.CONFIG_KEY, json.dumps({"stop_loss_pct": 3.0, "vol_sizing": True}))
    cfg = live.load_config(conn)
    assert cfg.partial_tp and cfg.partial_tp_pct == 10.0 and cfg.partial_tp_fraction == pytest.approx(1 / 3)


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


def buy_signal_candles(market, bar):
    return candles_from([100.0] * 24 + [130])


def test_engine_buys_on_signal_once(tmp_db):
    b = FakeBroker()
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")

    async def go():
        e = Engine(feed=fake_feed([b.price] * 5), candle_loader=buy_signal_candles, broker=b)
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


def test_api_partial_tp_toggle_while_running(api):
    assert api.post("/api/live/enable", json={"confirm": "실거래 시작"}).json()["running"]
    r = api.put("/api/live/config", json={"partial_tp": False})
    assert r.status_code == 200 and r.json()["config"]["partial_tp"] is False
    assert api.get("/api/live/status").json()["config"]["partial_tp"] is False
    for body in ({"partial_tp": True, "stop_loss_pct": 4}, {"partial_tp_pct": 20}, {"partial_tp_fraction": 0.5}):
        assert api.put("/api/live/config", json=body).status_code == 409  # 토글 외 변경은 실행 중 불가
    cfg = api.get("/api/live/status").json()["config"]
    assert cfg["partial_tp"] is False and cfg["stop_loss_pct"] != 4 and cfg["partial_tp_pct"] == 10.0
    api.post("/api/live/disable")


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
    monkeypatch.setattr(live, "ALL_MARKETS", FOUR)
    monkeypatch.setattr(live, "LEGACY_MARKETS", ())


def test_default_is_four_markets_ma_5_20():
    assert live.MARKETS == ("KRW-BTC", "KRW-ETH") and live.LEGACY_MARKETS == ("KRW-SOL", "KRW-XRP") and live.MA_PERIOD == 5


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
    assert btc.buy(T0, "수동", prices=prices) is None  # 이미 목표 금액 — 부족분 없어 주문 안 함
    assert btc.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR, prices=prices) == []  # 보유 중 재신호 무시
    assert len(b.orders) == 4


# ---- 부족분 추가 매수 ----

@pytest.mark.usefixtures("four_markets")
def test_top_up_buys_shortfall_keeps_entry_and_follows_new_avg(conn):
    b = FakeBroker(krw=1_000_000)
    trader(conn, b, vol_sizing=True).on_tick(b.price, T0, True, False, BAR, ind={"vol20": 80.0})  # 비중 50% → 125,000원
    entered = trader(conn, b).position()["entered_at"]
    t = trader(conn, b, vol_sizing=False)  # 비중 조절 끔 → 목표 = 슬롯 전액
    b.price = 98_000_000  # -2% (손절 전). 보유 평가액 122,500원
    acts = t.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR)
    assert acts and "부족분" in acts[0]
    # 계좌 자산 = 원화 874,937.5 + 122,500 = 997,437.5 → 슬롯 249,359.375 − 보유 122,500
    amount = int(b.orders[-1]["price"])
    assert amount == 126_859
    pos = t.position()
    assert pos["entered_at"] == entered  # 같은 포지션: 부분 익절 1회 기록이 초기화되지 않는다
    qty1 = 125_000 / 100_000_000
    qty2 = amount / 98_000_000
    avg = (qty1 * 100_000_000 + amount) / (qty1 + qty2)
    assert pos["quantity"] == pytest.approx(qty1 + qty2) and pos["avg_buy_price"] == pytest.approx(avg)
    assert t.stop_price(pos) == pytest.approx(avg * 0.97)  # 손절은 새 평단 기준
    tr = json.loads(trades(conn)[-1]["detail"])
    assert tr["top_up"] is True and tr["held_value"] == 122_500 and tr["stop_price"] == pytest.approx(avg * 0.97)
    # 목표 도달 후에는 다음 봉에도 재매수 없음
    assert t.on_tick(b.price, T0 + timedelta(days=2), True, False, "2030-01-17T00:00:00") == []
    assert len(b.orders) == 2
    # 부분 익절 기준도 새 평단: 평단 +10% 에서 발동
    b.price = avg * 1.1 + 1
    assert t.on_tick(b.price, T0 + timedelta(days=2, minutes=1), False, False, "2030-01-17T00:00:00")[0].startswith("부분 익절")


@pytest.mark.usefixtures("four_markets")
def test_top_up_skips_small_shortfall(conn):
    b = FakeBroker(krw=1_000_000)
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)  # 250,000원 = 목표 전액
    b.price = 98_000_000  # 부족분 약 5,000원 < 손절 가능 최소 매수
    assert live.min_buy_krw(t.cfg) > 250_000 * 0.02
    assert t.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR) == []
    assert len(b.orders) == 1
    assert db.get_setting(conn, live.key(live.TOPUP_BAR_KEY, "KRW-BTC")) == NEXT_BAR  # 이 봉에선 다시 판단 안 함


@pytest.mark.usefixtures("four_markets")
def test_top_up_not_after_partial_tp_and_not_without_signal(conn):
    b = FakeBroker(krw=1_000_000)
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)
    b.price = 110_000_000
    t.on_tick(b.price, T0 + timedelta(minutes=1), False, False, BAR)  # 부분 익절 → 평가액 감소
    b.price = 100_000_000
    assert t.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR) == []  # 판 몫을 다시 사지 않는다
    assert [o["side"] for o in b.orders] == ["bid", "ask"]


@pytest.mark.usefixtures("four_markets")
def test_top_up_capped_by_slot_with_atr_stop_moving_to_new_avg(conn):
    b = FakeBroker(krw=1_000_000)
    trader(conn, b, vol_sizing=True, stop_mode="atr").on_tick(
        b.price, T0, True, False, BAR, ind={"vol20": 80.0, "atr14": 5_000_000})
    t = trader(conn, b, stop_mode="atr")
    assert t.position()["stop_price"] == pytest.approx(90_000_000)
    t.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR, ind={"atr14": 5_000_000})
    # 자산 999,937.5 → 슬롯 249,984.375: 추가 매수 + 기존 평가액 125,000이 슬롯을 넘지 않는다
    assert b.orders[-1]["price"] == "124984"
    pos = t.position()
    assert pos["stop_price"] == pytest.approx(pos["avg_buy_price"] - 10_000_000)
    # 평단을 낮춘 뒤 ATR이 줄어도 손절가가 체결가 기준 새 진입 손절가보다 높아지지 않는다 (즉시 손절 방지)
    b.price = 91_000_000
    t.on_tick(b.price, T0 + timedelta(days=2), True, False, "2030-01-17T00:00:00", ind={"atr14": 1_000_000})
    assert len(b.orders) == 3 and t.position()["stop_price"] <= 91_000_000 - 2_000_000 < b.price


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

    def loader(market, bar):  # BTC만 매수 신호
        return buy_signal_candles(market, bar) if market == "KRW-BTC" else candles_from([100.0] * 25)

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
    assert s["rules"]["ma"] == 5
    assert "allocation" not in s["config"] and all(m["position"] is None for m in s["markets"])


@pytest.mark.usefixtures("four_markets")
def test_daily_loss_counts_midnight_gain_of_market_sold_today(conn):
    b = FakeBroker()
    et = eth(conn, b, stop_loss_pct=50, partial_tp=False)  # 일일 한도만 본다 (+40%라 부분 익절이 끼면 안 됨)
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
        e = Engine(feed=fake_feed(ticks), candle_loader=buy_signal_candles, broker=b)  # 두 종목 모두 매수 신호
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
def test_stop_loss_rebuys_immediately_when_entry_signal_on(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR)  # BAR에 매수
    b.price = 96_000_000
    day2 = T0 + timedelta(days=1)
    acts = t.on_tick(b.price, day2, True, False, NEXT_BAR)  # 매수 신호가 켜진 채 손절 → 바로 재매수
    assert acts[0].startswith(live.STOP_LOSS_PREFIX) and t.position() is not None
    assert [o["side"] for o in b.orders] == ["bid", "ask", "bid"]


def test_after_same_bar_stop_loss_btc_rebuys_and_eth_may_buy(conn):
    b = FakeBroker()
    btc, et = trader(conn, b), eth(conn, b)
    btc.on_tick(b.price, T0, True, False, BAR)
    b.price = 96_000_000
    btc.on_tick(b.price, T0 + timedelta(minutes=1), True, False, BAR)  # 손절 후 바로 재매수
    et.on_tick(b.eth_price, T0 + timedelta(minutes=3), True, False, BAR, prices={"KRW-BTC": b.price})
    assert [(o["market"], o["side"]) for o in b.orders] == [
        ("KRW-BTC", "bid"), ("KRW-BTC", "ask"), ("KRW-BTC", "bid"), ("KRW-ETH", "bid")]


# ---- 하락장 절반 (BTC 전일 종가 < BTC 20일선) ----

DOWN = {"btc_close": 90.0, "btc_ma20": 100.0}
UP = {"btc_close": 100.0, "btc_ma20": 100.0}  # 같으면 상승(전액)


def test_indicators_ma20_includes_last_close():
    ind = live.indicators(candles_from([100.0] * 19 + [120.0]))
    assert ind["ma20"] == pytest.approx(101.0)
    assert live.indicators(candles_from([100.0] * 19))["ma20"] is None


@pytest.mark.usefixtures("four_markets")
def test_regime_down_new_entry_is_half(conn):
    b = FakeBroker(krw=1_000_000)
    acts = trader(conn, b).on_tick(b.price, T0, True, False, BAR, ind=DOWN)
    assert b.orders[0]["price"] == "125000"  # 1/4 슬롯 250,000원의 절반
    assert "하락장" in acts[0]
    tr = json.loads(trades(conn)[-1]["detail"])
    assert tr["regime"] == "down" and tr["weight"] == 0.5 and tr["btc_ma20"] == 100.0


@pytest.mark.usefixtures("four_markets")
def test_regime_down_halves_every_market_and_vol_weight(conn):
    b = FakeBroker(krw=1_000_000)
    eth(conn, b, vol_sizing=True).on_tick(b.eth_price, T0, True, False, BAR, ind=DOWN | {"vol20": 80.0})
    assert b.orders[0]["price"] == "62500"  # 250,000 × 변동성 50% × 하락장 50%


@pytest.mark.usefixtures("four_markets")
def test_regime_up_is_full(conn):
    b = FakeBroker(krw=1_000_000)
    acts = trader(conn, b).on_tick(b.price, T0, True, False, BAR, ind=UP)
    assert b.orders[0]["price"] == "250000" and "하락장" not in acts[0]
    assert json.loads(trades(conn)[-1]["detail"])["regime"] == "up"


@pytest.mark.usefixtures("four_markets")
def test_regime_down_with_full_position_no_top_up_no_sell(conn):
    b = FakeBroker(krw=1_000_000)
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR, ind=UP)  # 전액 250,000원 보유
    qty = t.position()["quantity"]
    assert t.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR, ind=DOWN) == []
    assert len(b.orders) == 1 and t.position()["quantity"] == qty  # 추가 매수도 강제 매도도 없음
    assert db.get_setting(conn, live.key(live.TOPUP_BAR_KEY, "KRW-BTC")) == NEXT_BAR


@pytest.mark.usefixtures("four_markets")
def test_regime_down_top_up_only_to_half(conn):
    b = FakeBroker(krw=1_000_000)
    t = trader(conn, b, vol_sizing=True)
    t.on_tick(b.price, T0, True, False, BAR, ind=UP | {"vol20": 160.0})  # 비중 25% → 62,500원
    t = trader(conn, b, vol_sizing=False)
    acts = t.on_tick(b.price, T0 + timedelta(days=1), True, False, NEXT_BAR, ind=DOWN)
    assert "부족분" in acts[0] and "하락장" in acts[0]
    held = 62_500
    equity = b.krw + int(b.orders[-1]["price"]) * (1 + live.FEE_RATE) + held
    assert int(b.orders[-1]["price"]) == int(equity / 4 / 2 - held)  # 절반 목표까지만


@pytest.mark.usefixtures("four_markets")
@pytest.mark.parametrize("ind", [None, {}, {"btc_close": 90.0, "btc_ma20": None}])
def test_regime_unknown_falls_back_to_full_and_logs(conn, ind):
    b = FakeBroker(krw=1_000_000)
    acts = trader(conn, b).on_tick(b.price, T0, True, False, BAR, ind=ind)
    assert b.orders[0]["price"] == "250000" and "판단 불가" in acts[0]
    assert conn.execute("SELECT 1 FROM logs WHERE message LIKE '%하락장 판단 불가%'").fetchone()


@pytest.mark.usefixtures("four_markets")
def test_regime_half_off_is_full(conn):
    b = FakeBroker(krw=1_000_000)
    trader(conn, b, regime_half=False).on_tick(b.price, T0, True, False, BAR, ind=DOWN)
    assert b.orders[0]["price"] == "250000"


def test_old_saved_config_gets_regime_half_on(conn):
    db.set_setting(conn, live.CONFIG_KEY, json.dumps({"stop_loss_pct": 3.0}))
    assert live.load_config(conn).regime_half is True


def btc_down_candles(market, bar):
    # BTC: 전일 종가 110 < 20일선 175.5 / 다른 종목: 매수 신호
    return candles_from([200.0] * 21 + [100.0] * 4 + [110.0]) if market == "KRW-BTC" else buy_signal_candles(market, bar)


@pytest.mark.usefixtures("four_markets")
@pytest.mark.parametrize("loader,amount", [
    (btc_down_candles, "125000"),
    (lambda m, bar: (_ for _ in ()).throw(RuntimeError("조회 실패")) if m == "KRW-BTC" else buy_signal_candles(m, bar),
     "250000"),  # BTC 일봉 조회 실패 → 매매는 멈추지 않고 전액
])
def test_engine_uses_btc_regime_even_if_other_market_ticks_first(tmp_db, loader, amount):
    b = FakeBroker()
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")

    async def go():
        e = Engine(feed=fake_feed([("KRW-ETH", b.eth_price)] * 2), candle_loader=loader, broker=b)
        await e.start()
        await e.task
        return e

    asyncio.run(go())
    assert [(o["market"], o["price"]) for o in b.orders] == [("KRW-ETH", amount)]


# ---- 리뷰 지적 보강: 결과 확인 대기·요청 수 제한·부팅 재개 ----

def set_pending(conn, identifier, side="ask", reason="전략 매도", post="unknown", uuid_=None):
    db.set_setting(conn, pending_key(), json.dumps(
        {"identifier": identifier, "side": side, "reason": reason, "body": {}, "sent_at": T0.isoformat(),
         "post": post, "uuid": uuid_}))


def error_logs(conn, like):
    return conn.execute("SELECT COUNT(*) FROM logs WHERE level='error' AND message LIKE ?", (f"%{like}%",)).fetchone()[0]


def test_stop_loss_unknown_order_has_short_grace(conn):
    t = trader(conn, FakeBroker())
    set_pending(conn, "lost-stop", reason="손절 -3% 도달 KRW-BTC")
    t.reconcile(T0 + timedelta(seconds=30))
    assert t.pending() is not None
    t.reconcile(T0 + timedelta(seconds=live.STOP_UNKNOWN_GRACE_SEC + 1))
    assert t.pending() is None  # 300초가 아니라 60초 뒤 해제 → 손절이 다시 가능


def test_accepted_but_404_order_is_cleared_after_long_grace(conn):
    t = trader(conn, FakeBroker())
    set_pending(conn, "acc-404", post="accepted", uuid_="gone")
    t.reconcile(T0 + timedelta(seconds=live.UNKNOWN_ORDER_GRACE_SEC + 1))
    assert t.pending() is not None  # 접수된 주문은 더 오래 기다린다
    t.reconcile(T0 + timedelta(seconds=live.ACCEPTED_ORDER_GRACE_SEC + 1))
    assert t.pending() is None and error_logs(conn, "접수됐던 주문") == 1


def test_non_404_lookup_error_is_logged_rate_limited(conn):
    b = FakeBroker()
    b.get_order = lambda uuid_=None, identifier=None: (_ for _ in ()).throw(http_error(500, "server_error"))
    t = trader(conn, b)
    set_pending(conn, "err-500", post="accepted", uuid_="u")
    for s in (0, 5, 30):
        assert t.reconcile(T0 + timedelta(seconds=s)) is None
    assert error_logs(conn, "주문 결과 조회 실패") == 1  # 틱마다 쌓이지 않는다
    t.reconcile(T0 + timedelta(seconds=live.PENDING_ALERT_SEC + 1))
    assert error_logs(conn, "주문 결과 조회 실패") == 2 and t.pending() is not None


def test_long_pending_order_logs_error(conn):
    b = FakeBroker()
    t = trader(conn, b)
    set_pending(conn, "slow", side="bid", reason="매수")
    b.by_id["slow"] = {"side": "bid", "state": "wait"}
    t.reconcile(T0 + timedelta(seconds=10))
    assert error_logs(conn, "결과 확인 대기") == 0
    t.reconcile(T0 + timedelta(seconds=live.PENDING_ALERT_SEC + 1))
    assert error_logs(conn, "state=wait") == 1


def test_market_buy_without_trades_uses_executed_funds_or_waits(conn):
    b = FakeBroker()
    t = trader(conn, b)
    set_pending(conn, "mb", side="bid", reason="매수")
    b.by_id["mb"] = {"side": "bid", "ord_type": "price", "state": "cancel", "price": "1000000",
                     "executed_volume": "0.01", "paid_fee": "500", "created_at": T0.isoformat(), "trades": []}
    assert t.reconcile(T0) is None and t.pending() is not None  # 주문 총액을 단가로 기록하지 않는다
    b.by_id["mb"]["executed_funds"] = "1000000"
    t.reconcile(T0)
    assert t.pending() is None and t.position()["avg_buy_price"] == pytest.approx(100_000_000)


def fake_response(status, headers=None):
    return httpx.Response(status, json={} if status == 200 else {"error": {"name": "too_many_requests"}},
                          headers=headers, request=httpx.Request("GET", "https://api.upbit.com/v1/x"))


def test_upbit_429_waits_retry_after_then_retries_once(monkeypatch):
    from coin_backend import upbit
    responses = [fake_response(429, {"Retry-After": "1.5"}), fake_response(200)]
    waits = []
    monkeypatch.setattr(upbit._client, "get", lambda *a, **kw: responses.pop(0))
    monkeypatch.setattr(upbit.time, "sleep", waits.append)
    assert upbit.get_candles("KRW-BTC") == {}
    assert waits == [1.5] and responses == []


def test_upbit_418_raises_without_retry(monkeypatch):
    from coin_backend import upbit
    calls = []
    monkeypatch.setattr(upbit._client, "get", lambda *a, **kw: calls.append(1) or fake_response(418))
    monkeypatch.setattr(upbit.time, "sleep", lambda s: pytest.fail("차단(418)은 기다리며 재시도하지 않는다"))
    with pytest.raises(httpx.HTTPStatusError):
        upbit.get_candles("KRW-BTC")
    assert len(calls) == 1


def test_engine_stop_retry_backs_off_while_throttled(tmp_db, monkeypatch):
    monkeypatch.setattr("coin_backend.engine.STOP_RETRY", timedelta(0))
    monkeypatch.setattr("coin_backend.engine.ORDER_RETRY", timedelta(0))
    b = FakeBroker()
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
        trader(c, b).on_tick(b.price, T0, True, False, BAR)  # 보유
    b.fail_test = http_error(429, "too_many_requests")
    low = b.price * 0.9  # 손절가 아래

    async def go():
        e = Engine(feed=fake_feed([low] * 5), candle_loader=lambda m, bar: candles_from([100.0] * 25), broker=b)
        await e.start()
        await e.task

    tests_before = len(b.tests)
    asyncio.run(go())
    assert len(b.tests) - tests_before == 1  # 제한 중에는 틱마다 다시 때리지 않는다


class FlakyBroker(FakeBroker):
    def __init__(self, failures):
        super().__init__()
        self.failures = failures

    def get_balances(self):
        if self.failures:
            self.failures -= 1
            raise httpx.ConnectError("업비트 점검")
        return super().get_balances()


def test_boot_resume_retries_until_upbit_reachable(tmp_db, monkeypatch):
    b = FlakyBroker(failures=0)
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
        trader(c, b).on_tick(b.price, T0, True, False, BAR)  # 보유 → 시작 때 잔고 조회
    b.failures = 2
    e = Engine(feed=fake_feed([], hold=True), candle_loader=lambda m, bar: candles_from([100.0] * 25), broker=b)
    monkeypatch.setattr(main, "engine", e)
    monkeypatch.setattr(main, "BOOT_RETRY_SEC", (0, 0))

    async def go():
        await main._resume_engine()
        running = e.running
        await e.stop()
        return running

    assert asyncio.run(go()) is True and b.failures == 0


def test_boot_resume_does_not_retry_when_disabled(tmp_db, monkeypatch):
    e = Engine(broker=FakeBroker())
    calls = []
    real_start = e.start

    async def start():
        calls.append(1)
        await real_start()

    monkeypatch.setattr(e, "start", start)
    monkeypatch.setattr(main, "engine", e)
    asyncio.run(main._resume_engine())  # 비활성 → 한 번 확인하고 끝 (재시도 루프에 갇히지 않는다)
    assert calls == [1] and not e.running


# ---- 시작 대조 ----

def test_start_check_clean_allows_buy_and_clears_old_flag(conn):
    b = FakeBroker()
    db.set_setting(conn, live.START_MISMATCH_KEY, json.dumps({"at": "x", "issues": ["예전"]}))
    assert live.start_check(conn, b) == []
    assert trader(conn, b).start_mismatch() is None
    trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    assert [o["side"] for o in b.orders] == ["bid"]


def test_start_check_position_above_balance_blocks_buy_not_stop_loss(conn):
    b = FakeBroker()
    trader(conn, b).on_tick(b.price, T0, True, False, BAR)  # BTC 보유
    trader(conn, b, market="KRW-ETH").on_tick(b.eth_price, T0, True, False, BAR,
                                                prices={"KRW-BTC": b.price})  # ETH 보유
    b.eth = 0.0  # 운영자가 ETH를 직접 팔았다 → 봇 기록 > 실제 잔고
    issues = live.start_check(conn, b)
    assert len(issues) == 1 and "KRW-ETH" in issues[0]
    assert trader(conn, b, market="KRW-ETH").position() is None  # 기존 동작: 잔고에 맞춤
    with pytest.raises(live.OrderBlocked, match="시작 대조"):
        trader(conn, b, market="KRW-ETH").on_tick(b.eth_price, T0, True, False, NEXT_BAR,
                                                  prices={"KRW-BTC": b.price})
    logs = [r[0] for r in conn.execute("SELECT message FROM logs WHERE level='error'")]
    assert any("시작 대조 불일치" in m for m in logs)
    # 손절 매도는 막지 않는다
    n = len(b.orders)
    events = trader(conn, b).on_tick(b.price * 0.96, T0, False, False, NEXT_BAR)
    assert b.orders[n]["side"] == "ask" and events[0].startswith(live.STOP_LOSS_PREFIX)
    assert trader(conn, b).position() is None


def test_start_check_unknown_open_order_flags_but_own_pending_does_not(conn):
    b = FakeBroker()
    b.open_orders = [{"market": "KRW-BTC", "uuid": "mine", "identifier": "coinbot-1", "side": "bid"}]
    db.set_setting(conn, pending_key(), json.dumps({"identifier": "coinbot-1", "uuid": "mine", "side": "bid",
                                                    "reason": "r", "post": "accepted", "sent_at": T0.isoformat()}))
    b.by_id["mine"] = {"uuid": "mine", "side": "bid", "state": "wait"}  # 아직 체결 대기
    assert live.start_check(conn, b) == []
    b.open_orders.append({"market": "KRW-ETH", "uuid": "other", "side": "ask"})  # 봇 기록에 없는 주문
    b.open_orders.append({"market": "KRW-DOGE", "uuid": "manual", "side": "bid"})  # 봇 종목 아님 → 무시
    issues = live.start_check(conn, b)
    assert len(issues) == 1 and "KRW-ETH" in issues[0]
    assert trader(conn, b).start_mismatch()["issues"] == issues


def test_engine_start_with_mismatch_runs_but_does_not_buy(tmp_db):
    b = FakeBroker()
    b.open_orders = [{"market": "KRW-BTC", "uuid": "x", "side": "bid"}]
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")

    async def go():
        e = Engine(feed=fake_feed([b.price] * 5), candle_loader=buy_signal_candles, broker=b)
        await e.start()
        await e.task
        return e

    e = asyncio.run(go())
    assert e.task.done() and b.orders == []  # 엔진은 돌았고(손절 감시 유지) 매수는 없다
    with closing(db.connect()) as c:
        assert live.Trader(c, b).start_mismatch()["issues"]


def test_start_check_open_orders_failure_leaves_db_untouched(conn):
    b = FakeBroker()
    trader(conn, b).on_tick(b.price, T0, True, False, BAR)
    b.btc = 0.0

    def fail():
        raise httpx.ReadTimeout("응답 없음")
    b.get_open_orders = fail
    with pytest.raises(httpx.HTTPError):
        live.start_check(conn, b)
    assert trader(conn, b).position() is not None  # 고치기 전에 멈춤 → 다음 시작 때 불일치로 잡힌다
    b.get_open_orders = lambda: []
    assert len(live.start_check(conn, b)) == 1


# ---- 급등 절반 선진입 ----

# 전일 종가 신호 꺼짐(종가 99 < MA5 100, MA5 상승) + 1시간봉 종가 +2% + BTC +2%. BTC는 상승장(전액 목표)
SURGE = UP | {"close": 99e6, "ma5": 100e6, "ma5_prev": 99e6, "day_open": 100e6, "hour_close": 102e6, "btc_open": 100e6}
SURGE_PRICE = 102e6
DAY2 = T0 + timedelta(days=1)


def early_tick(conn, b, ind=SURGE, now=T0, bar=BAR, entry=False, exit_=True, **cfg):
    """선진입하는 날은 대개 전일 종가 < MA5라 exit_도 켜져 있다."""
    return trader(conn, b, **cfg).on_tick(b.price, now, entry, exit_, bar, ind=ind)


def test_early_entry_buys_half_once_and_same_day_exit_signal_does_not_sell(conn):
    b = FakeBroker(price=SURGE_PRICE)
    acts = early_tick(conn, b)
    assert [o["price"] for o in b.orders] == ["250000"] and "선진입" in acts[0]  # 슬롯 500,000원의 절반
    assert trader(conn, b).early_bar() == BAR
    for _ in range(3):  # 중복 매수도, 당일 exit 신호로 되파는 일도 없다
        assert early_tick(conn, b) == []
    assert len(b.orders) == 1


def test_early_entry_in_down_regime_is_quarter(conn):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b, ind=SURGE | DOWN)
    assert b.orders[0]["price"] == "125000"


@pytest.mark.parametrize("change", [
    {"hour_close": 101.99e6}, {"hour_close": None}, {"day_open": None}, {"ma5": 102e6}, {"ma5_prev": 100e6},
    {"ma5_prev": None}, {"btc_open": 100.01e6}, {"btc_open": None},
])
def test_early_entry_needs_every_condition(conn, change):
    b = FakeBroker(price=SURGE_PRICE)
    assert early_tick(conn, b, ind=SURGE | change) == [] and b.orders == []


def test_early_entry_other_market_needs_btc_price(conn):
    b = FakeBroker(eth_price=SURGE_PRICE)
    t = trader(conn, b, market="KRW-ETH")
    for prices in ({}, {"KRW-BTC": 101.9e6}):
        assert t.on_tick(b.eth_price, T0, False, True, BAR, prices=prices, ind=SURGE) == []
    t.on_tick(b.eth_price, T0, False, True, BAR, prices={"KRW-BTC": 102e6}, ind=SURGE)
    assert [(o["market"], o["price"]) for o in b.orders] == [("KRW-ETH", "250000")]


def test_early_entry_toggle_off_and_default_on(conn):
    db.set_setting(conn, live.CONFIG_KEY, json.dumps({"stop_loss_pct": 3.0}))
    assert live.load_config(conn).early_entry is True  # 옛 저장 설정에도 기본 켜짐
    b = FakeBroker(price=SURGE_PRICE)
    assert early_tick(conn, b, early_entry=False) == [] and b.orders == []


def test_early_entry_below_min_order_is_skipped(conn):
    b = FakeBroker(krw=20_000, price=SURGE_PRICE)  # 슬롯 10,000원의 절반 = 5,000원 < 손절 가능 최소 매수
    with pytest.raises(live.OrderBlocked, match="최소"):
        early_tick(conn, b)
    assert b.orders == []


def test_early_confirmed_next_day_fills_rest_and_becomes_normal(conn):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b)
    acts = early_tick(conn, b, now=DAY2, bar=NEXT_BAR, entry=True, exit_=False)
    assert "부족분" in acts[0] and [o["side"] for o in b.orders] == ["bid", "bid"]
    t = trader(conn, b)
    assert t.position()["quantity"] * b.price == pytest.approx(500_000, rel=1e-3)
    assert t.early_bar() is None
    # 확정 뒤에는 일반 포지션: 신호가 꺼져도 5일선 이탈(exit) 전에는 팔지 않는다
    assert early_tick(conn, b, now=T0 + timedelta(days=2), bar="2030-01-17T00:00:00", exit_=False) == []


@pytest.mark.parametrize("exit_", [True, False])
def test_early_unconfirmed_next_day_sells_all_even_if_toggled_off(conn, exit_):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b)
    quiet = SURGE | {"hour_close": None}
    acts = early_tick(conn, b, ind=quiet, now=DAY2, bar=NEXT_BAR, exit_=exit_, early_entry=False)
    assert "미확정" in acts[0] and b.orders[-1]["side"] == "ask"
    assert trader(conn, b).position() is None and b.btc == pytest.approx(0, abs=1e-8)


def test_early_not_sold_while_daily_candles_unknown(conn):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b)
    assert early_tick(conn, b, ind=None, now=DAY2, bar=NEXT_BAR, exit_=False) == []  # 캔들 조회 실패 ≠ 미확정
    assert trader(conn, b).early_bar() == BAR  # 조회되면 그때 판단


def test_early_unconfirmed_sell_retries_after_rejection(conn):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b)
    b.fail_order = http_error(400)
    with pytest.raises(live.OrderFailed):
        early_tick(conn, b, now=DAY2, bar=NEXT_BAR)
    b.fail_order = None
    early_tick(conn, b, now=DAY2, bar=NEXT_BAR)
    assert trader(conn, b).position() is None


def test_early_stop_loss_and_no_reentry_same_day(conn):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b)
    b.price = SURGE_PRICE * 0.97
    assert early_tick(conn, b)[0].startswith(live.STOP_LOSS_PREFIX)
    b.price = SURGE_PRICE
    assert early_tick(conn, b) == [] and [o["side"] for o in b.orders] == ["bid", "ask"]


def test_early_partial_take_profit_still_works(conn):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b)
    b.price = SURGE_PRICE * 1.101
    assert live.PARTIAL_TP_PREFIX in early_tick(conn, b)[0]
    assert trader(conn, b).early_bar() == BAR  # 남은 수량은 여전히 선진입 포지션


def test_early_flag_restored_from_pending_after_crash_before_mark(conn, monkeypatch):
    b = FakeBroker(price=SURGE_PRICE)
    monkeypatch.setattr(live.Trader, "_mark", lambda self, mark: None)  # 주문 직후 표시를 남기기 전에 죽은 상황
    b.fill = False
    with pytest.raises(httpx.HTTPError):
        early_tick(conn, b)
    monkeypatch.undo()
    b.fill = True
    assert trader(conn, b).position() is None
    assert early_tick(conn, b) == [] and len(b.orders) == 1  # 재시작 후 체결 기록, 재매수·당일 매도 없음
    assert trader(conn, b).early_bar() == BAR
    early_tick(conn, b, now=DAY2, bar=NEXT_BAR, ind=SURGE | {"hour_close": None})
    assert trader(conn, b).position() is None


def test_early_flag_does_not_leak_to_later_normal_position(conn):
    b = FakeBroker(price=SURGE_PRICE)
    early_tick(conn, b)
    b.price = SURGE_PRICE * 0.97
    early_tick(conn, b)  # 손절
    early_tick(conn, b, now=DAY2, bar=NEXT_BAR, entry=True, exit_=False)  # 다음날 일반 매수
    assert trader(conn, b).position() is not None and trader(conn, b).early_bar() is None


def surge_day_candles(market, bar):
    return candles_from([90e6] * 20 + [96e6, 104e6, 104e6, 104e6, 99e6])  # MA5 101.4 상승 중, 종가 99 < MA5


@pytest.mark.parametrize("hours,bought", [
    ([(0, 100e6, 101e6), (1, 101e6, 102e6), (2, 102e6, 102.5e6)], True),
    ([(0, 100e6, 101e6), (1, 101e6, 103e6), (2, 103e6, 101.9e6)], False),  # 직전 1시간봉이 +2% 미만
    ([(0, 100e6, 101e6), (1, 101e6, 103e6)], False),  # 직전 1시간봉이 아직 없음 → 옛 봉으로 판단하지 않는다
    ([(1, 100e6, 102e6), (2, 102e6, 103e6)], False),  # 첫 봉이 없으면 당일 시가를 모른다
])
def test_engine_early_entry_from_hourly_candles(tmp_db, monkeypatch, hours, bought):
    now = datetime(2030, 1, 15, 3, 30, tzinfo=UTC)

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr("coin_backend.engine.datetime", FixedTime)
    calls = []

    def hour_loader(market, start, end):
        calls.append((market, start.isoformat(), end.isoformat()))
        return [Candle(f"2030-01-15T{h:02}:00:00", o, max(o, c), min(o, c), c) for h, o, c in hours]

    b = FakeBroker(price=103e6)
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")

    async def feed(markets, status):
        for _ in range(5):
            yield "KRW-BTC", b.price
            await asyncio.sleep(0.02)  # 1시간봉은 백그라운드로 불러온다

    async def go():
        e = Engine(feed=feed, candle_loader=surge_day_candles, hour_loader=hour_loader, broker=b)
        await e.start()
        await e.task
        monkeypatch.setattr(main, "engine", e)
        return await main.live_status()

    status = asyncio.run(go())
    assert [o["side"] for o in b.orders] == (["bid"] if bought else [])
    assert calls == [("KRW-BTC", "2030-01-15T00:00:00+00:00", "2030-01-15T03:00:00+00:00")]  # 시간당 한 번만 조회
    assert ("선진입" in (status["markets"][0]["note"] or "")) is bought  # 대시보드 상태 표시


def test_engine_slow_hourly_fetch_does_not_delay_stop_loss(tmp_db, monkeypatch):
    now = datetime(2030, 1, 15, 3, 30, tzinfo=UTC)

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr("coin_backend.engine.datetime", FixedTime)
    release = threading.Event()
    b = FakeBroker(price=110e6)
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")
        trader(c, b).on_tick(b.price, T0, True, False, BAR)
    b.price = 103e6  # 손절가 아래지만 5일선 위 → 1시간봉 조회 후보이기도 하다

    async def go():
        e = Engine(feed=fake_feed([b.price]), candle_loader=surge_day_candles,
                   hour_loader=lambda *a: release.wait(5) and [], broker=b)
        await e.start()
        await e.task
        sold_while_fetching = [o["side"] for o in b.orders] == ["bid", "ask"]
        release.set()
        return sold_while_fetching

    assert asyncio.run(go())


def test_daily_loader_rejects_missing_previous_day(tmp_db, monkeypatch):
    from coin_backend import engine
    bar = datetime(2030, 1, 15, tzinfo=UTC)
    day = lambda d: Candle(f"2030-01-{d:02}T00:00:00", 1, 1, 1, 1)  # noqa: E731
    monkeypatch.setattr(engine.candles, "load", lambda *a: [day(12), day(13)])
    with pytest.raises(ValueError, match="전일"):  # 그저께 신호로 선진입을 '미확정' 청산하지 않게
        engine.load_completed("KRW-BTC", bar)
    monkeypatch.setattr(engine.candles, "load", lambda *a: [day(13), day(14)])
    assert engine.load_completed("KRW-BTC", bar)[-1].ts == "2030-01-14T00:00:00"


def test_api_early_entry_toggle(api):
    assert api.get("/api/live/status").json()["config"]["early_entry"] is True
    assert api.put("/api/live/config", json={"early_entry": False}).json()["config"]["early_entry"] is False
