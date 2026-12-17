"""개선 옵션 5종 테스트: 변동성 비중, ATR 손절, MA200 추세 필터, 드로다운 킬스위치, 거래 근거 기록.
기대값은 손으로 계산한 값 — 구현 함수로 기대값을 만들지 않는다."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from math import sqrt

import pytest

from coin_backend import backtest as bt
from coin_backend import db, live
from coin_backend.backtest import Candle
from test_live import BAR, T0, FakeBroker, api, candles_from, conn, tmp_db, trader, trades  # noqa: F401

FEE = 0.0005


# ---- 지표 ----

def test_daily_vol_annualized():
    closes = [100.0]
    for i in range(20):  # +1%, -1% 반복 → 표준편차(모집단) 정확히 1%
        closes.append(closes[-1] * (1.01 if i % 2 == 0 else 0.99))
    v = bt.daily_vol(closes)
    assert v[19] is None
    assert v[20] == pytest.approx(1.0 * sqrt(365))  # 일 1% → 연 19.1%


def test_atr_wilder():
    # 진폭 10짜리 봉 15개, 갭 없음 → TR=10, ATR(14)=10. 다음 봉은 전 종가 대비 갭 +20 (TR=25)
    c = [Candle(str(i), 100, 105, 95, 100) for i in range(15)] + [Candle("g", 120, 125, 118, 120)]
    a = bt.atr(c)
    assert a[13] is None and a[14] == pytest.approx(10)
    assert a[15] == pytest.approx((10 * 13 + 25) / 14)


def test_vol_weight_bounds():
    assert bt.vol_weight(80, 40, 25) == 0.5
    assert bt.vol_weight(20, 40, 25) == 1.0  # 상한 100% (실거래는 여기에 99.9%가 곱해진다)
    assert bt.vol_weight(400, 40, 25) == 0.25  # 하한
    assert bt.vol_weight(None, 40, 25) == 0.25  # 모르면 보수적으로 하한


def test_enhance_trend_filter_blocks_below_ma200():
    c = candles_from([100.0] * 200 + [90.0, 90.0])  # 봉 200: MA200=99.95 아래 종가 90
    entry = [None] * 202
    entry[201] = 90.0
    e, _, _ = bt.enhance(c, entry, trend_filter=True)
    assert e[201] is None
    up = candles_from([100.0] * 200 + [110.0, 110.0])
    e, _, _ = bt.enhance(up, entry, trend_filter=True)
    assert e[201] == 90.0
    short = candles_from([100.0] * 50)  # MA200 계산 불가 → 매수 안 함
    entry2 = [None] * 49 + [100.0]
    assert bt.enhance(short, entry2, trend_filter=True)[0][49] is None


def test_run_with_size_and_atr_stop():
    cs = [Candle("a", 100, 100, 100, 100), Candle("b", 100, 100, 90, 95), Candle("c", 95, 95, 95, 95)]
    r = bt.run(cs, [100, None, None], [None] * 3, stop_loss_pct=3, slippage_pct=0,
               size=[0.5, 1, 1], stop_dist=[8, None, None])
    # 50만 원만 투입, 손절가 92 (고정 3%라면 97). 봉 b 저가 90 → 92에 손절
    t = r["trades"][0]
    assert t["exit_price"] == 92 and t["reason"] == "손절"
    qty = 500_000 / (100 * (1 + FEE))
    assert r["final_equity"] == pytest.approx(500_000 + qty * 92 * (1 - FEE))


# ---- 실거래: 변동성 비중 · 추세 필터 · ATR 손절 · 근거 기록 ----

IND = {"close": 100_000_000.0, "ma_short": 101e6, "ma_long": 99e6, "ma200": 80e6, "vol20": 80.0, "atr14": 2e6}


def test_buy_amount_weight_never_exceeds_caps():
    assert live.buy_amount(live.Config(), 1_000_000, 1_000_000, 0.5) == 125_000
    assert live.buy_amount(live.Config(), 1_000_000, 1_000_000, 1.7) == 250_000  # 1 초과 비중도 슬롯(1/4)까지
    assert live.buy_amount(live.Config(budget_mode="fixed", trade_budget_krw=50_000), 10_000_000, 10_000_000, 0.5) == 6_250


def test_vol_sizing_buy_records_detail(conn):
    b = FakeBroker(krw=1_000_000)
    acts = trader(conn, b, vol_sizing=True, target_vol_pct=40).on_tick(b.price, T0, True, False, BAR, ind=IND)
    assert "변동성 비중 50%" in acts[0]
    assert b.orders[0]["price"] == "125000"  # 자산 1/4 × 50%
    d = json.loads(trades(conn)[0]["detail"])
    assert d["weight"] == 0.5 and d["amount"] == 125_000 and d["ma_short"] == 101e6 and d["vol20"] == 80.0
    assert d["stop_mode"] == "fixed" and d["stop_price"] == pytest.approx(b.price * 0.97)


def test_default_config_quarter_buy_with_detail(conn):
    b = FakeBroker(krw=1_000_000)
    trader(conn, b).on_tick(b.price, T0, True, False, BAR, ind=IND)
    assert b.orders[0]["price"] == "250000"  # 옵션 기본 꺼짐 → 비중 100% = 자산의 1/4
    assert json.loads(trades(conn)[0]["detail"])["weight"] == 1.0


def test_trend_filter_ignores_buy_below_ma200(conn):
    b = FakeBroker()
    t = trader(conn, b, trend_filter=True)
    acts = t.on_tick(b.price, T0, True, False, BAR, ind=IND | {"close": 70e6})
    assert not b.orders and "장기 추세 필터" in acts[0]
    assert t.on_tick(b.price, T0, True, False, BAR, ind=IND) == []  # 걸러진 신호는 그 봉에서 다시 안 씀
    nxt = "2030-01-16T00:00:00"
    assert "장기 추세 필터" in t.on_tick(b.price, T0, True, False, nxt, ind=None)[0]  # 지표 모르면 매수 안 함
    t.on_tick(b.price, T0, True, False, "2030-01-17T00:00:00", ind=IND)  # 종가 1억 > MA200 8천만
    assert len(b.orders) == 1


def test_atr_stop_fixed_at_entry_and_triggers(conn):
    b = FakeBroker()
    t = trader(conn, b, stop_mode="atr", atr_mult=2.0)
    t.on_tick(b.price, T0, True, False, BAR, ind=IND)
    pos = t.position()
    assert pos["stop_price"] == pytest.approx(b.price - 4e6)  # 1억 - 2×200만
    assert t.stop_price(pos) == pytest.approx(96e6)
    later = T0 + timedelta(minutes=1)
    assert t.on_tick(96.5e6, later, False, False, BAR) == []  # 고정 3%(9,700만)면 손절됐을 가격 — ATR은 유지
    b.price = 95.9e6
    acts = t.on_tick(b.price, later, False, False, BAR)
    assert "손절 ATR 2×" in acts[0] and t.position() is None
    sell = trades(conn)[-1]
    assert sell["side"] == "sell" and json.loads(sell["detail"])["stop_price"] == pytest.approx(96e6)


def test_atr_mode_without_atr_falls_back_to_fixed(conn):
    b = FakeBroker()
    t = trader(conn, b, stop_mode="atr")
    t.on_tick(b.price, T0, True, False, BAR, ind=IND | {"atr14": None})
    pos = t.position()
    assert pos["stop_price"] is None and t.stop_price(pos) == pytest.approx(b.price * 0.97)


def test_strategy_sell_records_ma(conn):
    b = FakeBroker()
    t = trader(conn, b)
    t.on_tick(b.price, T0, True, False, BAR, ind=IND)
    t.on_tick(b.price, T0 + timedelta(days=1), False, True, "2030-01-16T00:00:00",
              ind=IND | {"ma_short": 98e6})
    assert json.loads(trades(conn)[-1]["detail"]) == {"close": 1e8, "ma_short": 98e6, "ma_long": 99e6}


# ---- 드로다운 킬스위치 ----

def test_drawdown_guard_blocks_new_buys_but_stop_loss_still_runs(conn):
    b = FakeBroker(krw=1_000_000)
    t = trader(conn, b, drawdown_guard=True, drawdown_limit_pct=2)  # 자산 1/4만 들어가므로 한도를 작게
    t.update_drawdown({}, T0)
    assert t.drawdown()["peak"] == 1_000_000 and not t.drawdown()["halted"]
    t.on_tick(b.price, T0, True, False, BAR)  # 매수
    b.price = 89e6  # BTC -11% → 계좌 자산 약 -2.8% → 한도 도달
    t.update_drawdown({"KRW-BTC": b.price}, T0)
    assert t.drawdown()["halted"]
    acts = t.on_tick(b.price, T0, False, False, BAR)  # 보유분 손절은 계속
    assert acts[0].startswith("손절") and t.position() is None
    b.price = 100e6
    with pytest.raises(live.OrderBlocked, match="드로다운"):  # 신규 매수는 막힘
        t.on_tick(b.price, T0 + timedelta(days=1), True, False, "2030-01-16T00:00:00")
    assert [o["side"] for o in b.orders] == ["bid", "ask"]
    assert t.drawdown()["halted"]  # 자산이 그대로면 저절로 풀리지 않는다


def test_drawdown_guard_off_by_default(conn):
    t = trader(conn, FakeBroker())
    assert t.update_drawdown({}, T0) is None and t.drawdown() is None


def test_api_drawdown_status_and_reset(api):
    r = api.put("/api/live/config", json={"drawdown_guard": True, "stop_mode": "atr", "vol_sizing": True}).json()
    assert r["config"]["drawdown_guard"] and r["config"]["stop_mode"] == "atr"
    assert api.put("/api/live/config", json={"stop_mode": "trailing"}).status_code == 422
    with closing(db.connect()) as c:
        db.set_setting(c, live.DRAWDOWN_KEY, json.dumps({"peak": 1e6, "equity": 8e5, "at": "x", "halted": True}))
    assert api.get("/api/live/status").json()["drawdown"]["halted"]
    assert api.post("/api/live/drawdown/reset", json={"confirm": "네"}).status_code == 400
    assert api.post("/api/live/drawdown/reset", json={"confirm": "고점 재설정"}).json()["drawdown"] is None


# ---- DB 마이그레이션 ----

def test_old_db_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as c:
        c.executescript("""
            CREATE TABLE trades (id INTEGER PRIMARY KEY, executed_at TEXT NOT NULL, market TEXT NOT NULL,
                side TEXT NOT NULL, price REAL NOT NULL, quantity REAL NOT NULL, fee REAL NOT NULL DEFAULT 0,
                realized_pnl REAL, reason TEXT, is_paper INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE positions (market TEXT PRIMARY KEY, quantity REAL NOT NULL, avg_buy_price REAL NOT NULL,
                entered_at TEXT NOT NULL);
            INSERT INTO trades(executed_at, market, side, price, quantity) VALUES ('t', 'KRW-BTC', 'buy', 1, 1);
        """)
    with closing(db.connect(path)) as c:
        assert c.execute("SELECT detail FROM trades").fetchone()["detail"] is None  # 기존 행 보존
        assert "stop_price" in {r["name"] for r in c.execute("PRAGMA table_info(positions)")}


def test_atr_stop_capped_at_20pct(conn):
    b = FakeBroker()
    t = trader(conn, b, stop_mode="atr", atr_mult=5.0)
    t.on_tick(b.price, T0, True, False, BAR, ind=IND | {"atr14": 10e6})  # 5×1천만 = -50% → -20%로 제한
    assert t.position()["stop_price"] == pytest.approx(80e6)


def test_backtest_atr_capped_and_fallback():
    cs = [Candle("a", 100, 100, 100, 100), Candle("b", 100, 100, 50, 60)]
    r = bt.run(cs, [100, None], [None] * 2, stop_loss_pct=3, slippage_pct=0, stop_dist=[50, None])
    assert r["trades"][0]["exit_price"] == 80  # 거리 50이어도 -20%에서 손절
    r = bt.run(cs, [100, None], [None] * 2, stop_loss_pct=3, slippage_pct=0, stop_dist=[150, None])
    assert r["trades"][0]["exit_price"] == 97  # 진입가보다 큰 거리 → 고정 3%


def test_drawdown_skips_while_order_pending(conn):
    b = FakeBroker()
    t = trader(conn, b, drawdown_guard=True)
    t.update_drawdown({}, T0)
    db.set_setting(conn, live.key(live.PENDING_KEY, "KRW-BTC"), json.dumps({"identifier": "x", "side": "ask"}))
    b.krw = 2_000_000  # 체결됐지만 기록 전 → 자산이 부풀려 보임
    assert t.update_drawdown({}, T0)["peak"] == 1_000_000
