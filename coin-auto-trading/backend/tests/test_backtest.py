import math
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from coin_backend import backtest as bt
from coin_backend import candles, db, main, upbit
from coin_backend.backtest import Candle

FEE = 0.0005


def bar(o, h, l, c, ts="t"):
    return Candle(ts, o, h, l, c)


def run(cs, entry, exit_, **kw):
    kw = {"stop_loss_pct": 0, "slippage_pct": 0} | kw
    return bt.run(cs, entry, exit_, **kw)


# ---- 엔진: 수수료·슬리피지·수익률 ----

def test_round_trip_fees_and_return():
    cs = [bar(100, 100, 100, 100), bar(110, 110, 110, 110)]
    r = run(cs, [100, None], [None, 110])
    expected = 1_000_000 * 1.1 * (1 - FEE) / (1 + FEE)  # 매수·매도 각 0.05%
    assert r["final_equity"] == pytest.approx(expected)
    assert r["total_return_pct"] == pytest.approx((expected / 1_000_000 - 1) * 100)
    t = r["trades"][0]
    assert t["pnl"] == pytest.approx(expected - 1_000_000)
    qty = 1_000_000 / (100 * (1 + FEE))
    assert r["fees_paid"] == pytest.approx(qty * 100 * FEE + qty * 110 * FEE)
    assert r["trade_count"] == 1 and r["win_rate_pct"] == 100


def test_slippage_is_adverse_both_ways():
    cs = [bar(100, 100, 100, 100), bar(110, 110, 110, 110)]
    r = run(cs, [100, None], [None, 110], slippage_pct=1)
    t = r["trades"][0]
    assert t["entry_price"] == pytest.approx(101) and t["exit_price"] == pytest.approx(108.9)
    assert r["final_equity"] == pytest.approx(1_000_000 / (101 * (1 + FEE)) * 108.9 * (1 - FEE))


def test_flat_price_loses_only_fees():
    cs = [bar(100, 100, 100, 100)] * 2
    r = run(cs, [100, None], [None, 100])
    assert r["total_return_pct"] == pytest.approx(((1 - FEE) / (1 + FEE) - 1) * 100)  # 약 −0.1%
    assert r["win_rate_pct"] == 0


def test_position_pct_keeps_rest_in_cash():
    cs = [bar(100, 100, 100, 100), bar(200, 200, 200, 200)]
    r = run(cs, [100, None], [None, 200], position_pct=50)
    assert r["final_equity"] == pytest.approx(500_000 + 500_000 * 2 * (1 - FEE) / (1 + FEE))


# ---- 엔진: 손절 ----

def test_stop_loss_fills_at_stop_price():
    cs = [bar(100, 101, 96, 98)]
    r = run(cs, [100], [None], stop_loss_pct=3)
    t = r["trades"][0]
    assert t["reason"] == "손절" and t["exit_price"] == pytest.approx(97)
    assert r["final_equity"] == pytest.approx(1_000_000 / (100 * (1 + FEE)) * 97 * (1 - FEE))


def test_stop_loss_gap_down_fills_at_open():
    cs = [bar(100, 100, 99, 100), bar(90, 91, 85, 88)]
    r = run(cs, [100, None], [None, None], stop_loss_pct=3)
    assert r["trades"][0]["exit_price"] == pytest.approx(90)  # 97이 아니라 갭 하락한 시가


def test_stop_loss_uses_fill_price_with_slippage():
    cs = [bar(100, 100, 97.9, 99)]
    # 체결가 101 → 손절가 97.97. 저가 97.9가 닿는다 (신호가 100 기준이면 97로 안 닿음)
    r = run(cs, [100], [None], stop_loss_pct=3, slippage_pct=1)
    assert r["trades"][0]["reason"] == "손절"


def test_no_reentry_on_stop_bar():
    cs = [bar(100, 100, 100, 100), bar(100, 100, 90, 95)]
    r = run(cs, [100, 100], [None, None], stop_loss_pct=3)
    assert r["trade_count"] == 1


def test_open_position_closed_at_end():
    cs = [bar(100, 100, 100, 100), bar(100, 120, 100, 120)]
    r = run(cs, [100, None], [None, None])
    assert r["trades"][0]["reason"] == "기간 종료"
    assert r["equity_curve"][-1]["equity"] == pytest.approx(r["final_equity"])


def test_mdd():
    cs = [bar(100, 100, 100, 100), bar(120, 120, 120, 120), bar(60, 60, 60, 60), bar(60, 60, 60, 60)]
    r = run(cs, [100, None, None, None], [None, None, None, None], fee_rate=0)
    assert r["mdd_pct"] == pytest.approx(-50)
    assert r["buy_hold_return_pct"] == pytest.approx(-40)


# ---- 엔진: 실거래 가드 ----

def test_drawdown_guard_blocks_later_buys_but_not_exit():
    cs = [bar(100, 100, 100, 100), bar(100, 100, 80, 85, "d1"), bar(85, 85, 85, 85), bar(85, 85, 85, 85), bar(90, 90, 90, 90)]
    entry, exit_ = [100, None, None, 85, None], [None, None, 85, None, None]
    off = run(cs, entry, exit_, fee_rate=0)
    on = run(cs, entry, exit_, fee_rate=0, drawdown_limit_pct=15)
    assert off["trade_count"] == 2 and off["drawdown_halted_at"] is None
    assert on["trade_count"] == 1 and on["trades"][0]["reason"] == "전략 청산"  # 저가 80 = -20% → 재매수 안 함
    assert on["drawdown_halted_at"] == cs[1].ts
    assert run(cs, entry, exit_, fee_rate=0, drawdown_limit_pct=25)["trade_count"] == 2  # 한도 밖이면 그대로


def test_daily_loss_limit_defers_next_open_trade_to_close():
    cs = [bar(100, 100, 100, 100), bar(100, 100, 90, 92), bar(92, 95, 92, 94)]
    exit_ = [None, None, 92]
    r = run(cs, [100, None, None], exit_, fee_rate=0, daily_loss_limit_pct=5)
    assert r["daily_limit_hits"] == 1
    t = r["trades"][0]
    assert t["reason"] == "전략 청산 (일일 한도로 지연)" and t["exit_price"] == pytest.approx(94)
    assert run(cs, [100, None, None], exit_, fee_rate=0)["trades"][0]["exit_price"] == pytest.approx(92)


# ---- 전략 신호 ----

def test_volatility_breakout_target_and_next_open_exit():
    cs = [bar(100, 110, 100, 105), bar(100, 110, 95, 108), bar(107, 107, 107, 107)]
    entry, exit_, intrabar = bt.signals("volatility_breakout", cs, {"k": 0.5})
    assert entry[1] == 105 and intrabar  # 시가 100 + 전일 폭 10 × 0.5
    r = bt.run(cs, entry, exit_, intrabar=True, stop_loss_pct=3, slippage_pct=0)
    # 양봉(시가가 저가에 가까움): 시가→저가→고가→종가. 저가 95는 매수 전이라 손절 아님
    assert [(t["entry_price"], t["exit_price"], t["reason"]) for t in r["trades"]] == [(105, 107, "전략 청산")]


def test_volatility_breakout_entry_bar_stop_when_low_after_entry():
    cs = [bar(100, 110, 100, 105), bar(100, 106, 90, 95)]
    entry, exit_, _ = bt.signals("volatility_breakout", cs, {"k": 0.5})
    r = bt.run(cs, entry, exit_, intrabar=True, stop_loss_pct=3, slippage_pct=0)
    # 시가가 고가에 가까움: 시가→고가→저가. 105에 산 뒤 저가 90 → 101.85 손절
    assert r["trades"][0]["reason"] == "손절" and r["trades"][0]["exit_price"] == pytest.approx(105 * 0.97)


def test_ma_cross_executes_next_open_no_lookahead():
    closes = [10, 10, 10, 12, 13, 9, 8]
    cs = [bar(c - 0.5, c, c - 1, c) for c in closes]
    entry, exit_, _ = bt.signals("ma_cross", cs, {"short": 1, "long": 2})
    # 봉 3 종가에서 골든크로스 → 봉 4 시가 매수. 봉 5 종가 데드크로스 → 봉 6 시가 매도
    assert [i for i, e in enumerate(entry) if e] == [4] and entry[4] == cs[4].open
    assert [i for i, e in enumerate(exit_) if e] == [6]


def test_rsi_values():
    assert bt.rsi([float(i) for i in range(20)], 14)[-1] == 100
    up_down = [100 + (1 if i % 2 else 0) for i in range(40)]
    assert bt.rsi(up_down, 14)[-1] == pytest.approx(50, abs=5)
    assert bt.rsi([100.0] * 20, 14)[-1] == 50  # 변동 없음 = 중립


def test_rsi_reversal_buys_on_recovery_from_oversold():
    closes = [100 - i for i in range(20)] + [81 + 3 * i for i in range(10)]
    cs = [bar(c, c, c, c) for c in closes]
    entry, _, _ = bt.signals("rsi_reversal", cs, {"period": 5, "oversold": 30, "overbought": 70})
    r = bt.rsi(closes, 5)
    first = next(i for i, e in enumerate(entry) if e)
    assert r[first - 2] < 30 <= r[first - 1]


def test_resolve_params():
    assert bt.resolve_params("ma_cross", {}) == {"short": 5, "long": 20}
    for strategy, given in [("ma_cross", {"short": 30, "long": 20}), ("ma_cross", {"x": 1}),
                            ("ma_cross", {"short": 5.5, "long": 5.9}),
                            ("volatility_breakout", {"k": 5}), ("nope", {})]:
        with pytest.raises(ValueError):
            bt.resolve_params(strategy, given)


# ---- 캔들 수집·캐시 ----

LISTED = datetime(2025, 1, 1, tzinfo=UTC)


def fake_upbit_candles(calls):
    """LISTED부터 존재하는 일봉. 업비트처럼 to 이전 최신순 최대 count개."""

    def get_candles(market, unit, count, to):
        calls.append(to)
        end = datetime.strptime(to, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        out = []
        d = end - timedelta(days=1)
        while d >= LISTED and len(out) < count:
            i = (d - LISTED).days
            p = 100 + 20 * math.sin(i / 7)
            out.append({"candle_date_time_utc": d.strftime(candles.TS_FMT), "opening_price": p,
                        "high_price": p * 1.03, "low_price": p * 0.97, "trade_price": p * 1.01,
                        "candle_acc_trade_volume": 1.0})
            d -= timedelta(days=1)
        return out

    return get_candles


def test_candles_load_paginates_caches_and_skips_open_candle(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(upbit, "get_candles", fake_upbit_candles(calls))
    monkeypatch.setattr(candles.time, "sleep", lambda s: None)
    now = datetime(2026, 1, 1, 15, tzinfo=UTC)
    with closing(db.connect(tmp_path / "c.db")) as conn:
        got = candles.load(conn, "KRW-BTC", "day", datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC), now)
        assert len(got) == 365 and got[0].ts == "2025-01-01T00:00:00" and got[-1].ts == "2025-12-31T00:00:00"
        assert len(calls) == 2  # 200개 + 나머지 165개 (시작일 도달)
        candles.load(conn, "KRW-BTC", "day", datetime(2025, 3, 1, tzinfo=UTC), datetime(2025, 6, 1, tzinfo=UTC), now)
        assert len(calls) == 2  # 캐시 적중


# ---- API ----

@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(upbit, "get_candles", fake_upbit_candles([]))
    monkeypatch.setattr(candles.time, "sleep", lambda s: None)
    return TestClient(main.app, base_url="http://localhost")


def test_strategies_api(client):
    d = client.get("/api/strategies").json()
    assert [s["id"] for s in d["strategies"]] == ["volatility_breakout", "ma_cross", "rsi_reversal"]
    assert {p["key"] for p in d["common_params"]} == {"stop_loss_pct", "slippage_pct", "position_pct"}


@pytest.mark.parametrize("strategy", ["volatility_breakout", "ma_cross", "rsi_reversal"])
def test_backtest_api_with_split(client, strategy):
    r = client.post("/api/backtest", json={"strategy": strategy, "start": "2025-03-01", "end": "2025-08-31",
                                            "split_date": "2025-07-01"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["full"]["start"] == "2025-03-01T00:00:00" and d["full"]["end"] == "2025-08-31T00:00:00"
    assert len(d["full"]["equity_curve"]) == 184
    assert d["train"]["end"] == "2025-06-30T00:00:00" and d["test"]["start"] == "2025-07-01T00:00:00"


@pytest.mark.parametrize("body", [
    {"strategy": "ma_cross", "params": {"short": 50, "long": 20}},
    {"strategy": "ma_cross", "start": "2025-05-01"},
    {"strategy": "ma_cross", "split_date": "2025-01-01"},
    {"strategy": "ma_cross", "start": "2023-01-01", "end": "2023-02-01"},  # 상장 전: 캔들 없음
])
def test_backtest_api_rejects_bad_input(client, body):
    body = {"start": "2025-03-01", "end": "2025-04-30"} | body
    assert client.post("/api/backtest", json=body).status_code == 400


def test_backtest_api_rejects_bad_market(client):
    body = {"strategy": "ma_cross", "market": "KRW-BTC&x=1", "start": "2025-03-01", "end": "2025-04-30"}
    assert client.post("/api/backtest", json=body).status_code == 422


def test_guards_use_low_after_entry_on_intrabar_entry_bar():
    # 시가가 고가에 가까우면 저가(90)는 진입(110) 전 → 가드가 그 저가로 걸리면 안 된다
    cs = [bar(100, 100, 100, 100), bar(100, 120, 90, 111)]
    r = run(cs, [None, 110], [None, None], intrabar=True, daily_loss_limit_pct=5, drawdown_limit_pct=10)
    assert r["drawdown_halted_at"] is None and r["daily_limit_hits"] == 0
