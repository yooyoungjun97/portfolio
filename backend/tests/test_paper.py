import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from coin_backend import db, main, paper
from coin_backend.backtest import Candle
from coin_backend.engine import Engine, EngineError

FEE = 0.0005
# 계좌 시작(현재 시각) 이후여야 잔고에 잡히므로 미래 날짜를 쓴다
T0 = datetime(2030, 1, 15, 1, 0, tzinfo=UTC)  # KST 10:00
BAR = datetime(2030, 1, 15, 0, 0, tzinfo=UTC)  # 일봉 시작 (KST 09:00)


@pytest.fixture
def conn():
    with closing(db.connect(":memory:")) as c:
        yield c


def trader(conn, **kw) -> paper.Trader:
    cfg = paper.Config(**({"slippage_pct": 0, "daily_loss_limit_pct": 0} | kw))
    return paper.Trader(conn, cfg)


def trades(conn):
    return conn.execute("SELECT * FROM trades ORDER BY id").fetchall()


# ---- 가상 체결 ----

def test_default_account_is_one_million(conn):
    t = trader(conn)
    assert t.initial == 1_000_000 and t.cash() == 1_000_000 and t.position() is None


def test_buy_sell_with_fee_and_slippage(conn):
    t = trader(conn, slippage_pct=1)
    assert t.buy(100, T0, "test")
    fill_in = 101
    qty = 1_000_000 / (fill_in * (1 + FEE))
    pos = t.position()
    assert pos["avg_buy_price"] == pytest.approx(fill_in) and pos["quantity"] == pytest.approx(qty)
    assert t.cash() == pytest.approx(0, abs=1e-6)  # 수수료 포함 전액 투입
    assert t.total(100) == pytest.approx(qty * 100)

    assert t.sell(110, T0 + timedelta(hours=1), "test")
    fill_out = 110 * 0.99
    expected = qty * fill_out * (1 - FEE)
    assert t.cash() == pytest.approx(expected)
    sell = trades(conn)[-1]
    assert sell["side"] == "sell" and sell["is_paper"] == 1
    assert sell["price"] == pytest.approx(fill_out) and sell["fee"] == pytest.approx(qty * fill_out * FEE)
    assert sell["realized_pnl"] == pytest.approx(expected - 1_000_000)  # 매수·매도 수수료 모두 차감
    assert t.realized() == pytest.approx(expected - 1_000_000)


def test_position_pct_and_min_order(conn):
    t = trader(conn, position_pct=30)
    t.buy(100, T0, "test")
    assert t.cash() == pytest.approx(700_000)
    assert not t.buy(100, T0, "이미 보유")  # 단일 포지션


def test_min_order_5000(conn):
    db.set_setting(conn, paper.INITIAL_KEY, "400000")
    assert not trader(conn, position_pct=1).buy(100, T0, "4,000원 < 최소 주문 5,000원")


def test_trade_reason_recorded(conn):
    t = trader(conn)
    acts = t.on_tick(100, T0, entry=True, exit_=False, bar_start=BAR)
    assert acts == ["이동평균 교차 매수 신호"]
    assert trades(conn)[0]["reason"] == "이동평균 교차 매수 신호"


# ---- 손절 ----

def test_stop_loss_at_minus_3_pct(conn):
    t = trader(conn)
    t.on_tick(100, T0, True, False, BAR)
    assert t.on_tick(97.1, T0 + timedelta(minutes=1), False, False, BAR) == []  # -2.9%: 유지
    acts = t.on_tick(97, T0 + timedelta(minutes=2), False, False, BAR)
    assert len(acts) == 1 and acts[0].startswith("손절 -3% 도달")
    assert t.position() is None
    assert trades(conn)[-1]["realized_pnl"] < 0


def test_no_reentry_same_bar_after_stop_loss_but_next_bar_ok(conn):
    t = trader(conn)
    t.on_tick(100, T0, True, False, BAR)
    t.on_tick(96, T0 + timedelta(minutes=1), False, False, BAR)
    assert t.on_tick(96, T0 + timedelta(minutes=2), True, False, BAR) == []  # 같은 봉: 재진입 금지
    next_bar = BAR + timedelta(days=1)
    assert t.on_tick(96, next_bar + timedelta(minutes=1), True, False, next_bar) == ["이동평균 교차 매수 신호"]


def test_stop_loss_configurable_and_off(conn):
    t = trader(conn, stop_loss_pct=0)
    t.on_tick(100, T0, True, False, BAR)
    assert t.on_tick(50, T0 + timedelta(minutes=1), False, False, BAR) == []
    assert t.position() is not None


def test_strategy_exit_only_for_position_from_earlier_bar(conn):
    t = trader(conn, strategy="volatility_breakout", params={"k": 0.5})
    t.on_tick(100, T0, True, True, BAR)
    assert t.position() is not None
    assert t.on_tick(101, T0 + timedelta(minutes=1), False, True, BAR) == []  # 같은 봉에 산 것은 안 판다
    next_bar = BAR + timedelta(days=1)
    assert t.on_tick(102, next_bar, False, True, next_bar) == ["변동성 돌파 매도 신호"]


# ---- 일일 손실 한도 ----

def test_daily_loss_limit_flattens_and_halts_until_next_kst_day(conn):
    t = trader(conn, stop_loss_pct=0, daily_loss_limit_pct=5)
    t.on_tick(100, T0, True, False, BAR)  # 00시 스냅샷 대신 첫 틱 스냅샷 = 1,000,000
    assert t.on_tick(95.5, T0 + timedelta(minutes=1), False, False, BAR) == []  # -4.55%
    acts = t.on_tick(94.9, T0 + timedelta(minutes=2), False, False, BAR)
    assert len(acts) == 1 and acts[0].startswith("일일 손실 한도 -5% 도달")
    assert t.position() is None and t.halted(T0)
    # 같은 날에는 신호가 와도 매매하지 않는다
    assert t.on_tick(90, T0 + timedelta(hours=5), True, False, BAR) == []
    # KST 자정(UTC 15:00) 이후: 새 스냅샷, 매매 재개
    tomorrow = datetime(2030, 1, 15, 15, 1, tzinfo=UTC)
    assert not t.halted(tomorrow)
    next_bar = BAR + timedelta(days=1)
    assert t.on_tick(90, tomorrow + timedelta(hours=9), True, False, next_bar) == ["이동평균 교차 매수 신호"]
    dates = [r["date"] for r in conn.execute("SELECT date FROM daily_snapshots WHERE is_paper=1 ORDER BY date")]
    assert dates == ["2030-01-15", "2030-01-16"]


def test_daily_loss_limit_counts_stop_loss_losses(conn):
    # 손절로 실현된 손실도 하루 손실에 들어간다: 손절 후 남은 손실이 한도 이상이면 중단
    t = trader(conn, stop_loss_pct=3, daily_loss_limit_pct=3)
    t.on_tick(100, T0, True, False, BAR)
    acts = t.on_tick(96, T0 + timedelta(minutes=1), False, False, BAR)
    assert acts[0].startswith("손절") and t.halted(T0)


# ---- 킬 스위치 ----

def test_kill_switch_sells_and_blocks(conn):
    t = trader(conn)
    t.on_tick(100, T0, True, False, BAR)
    assert t.kill(105, T0 + timedelta(minutes=1))
    assert t.position() is None and t.killed()
    assert trades(conn)[-1]["reason"].startswith("긴급 정지")
    assert t.on_tick(100, T0 + timedelta(minutes=2), True, False, BAR) == []  # 신호가 와도 매매 안 함


def test_kill_switch_without_price_keeps_flag(conn):
    t = trader(conn)
    t.on_tick(100, T0, True, False, BAR)
    assert not t.kill(None, T0)
    assert t.killed() and t.position() is not None  # 가격을 모르면 매도는 못 해도 정지는 걸린다


# ---- 재시작 복원 ----

def test_restore_from_db(tmp_path):
    path = tmp_path / "coin.db"
    with closing(db.connect(path)) as c:
        cfg = paper.Config(strategy="rsi_reversal", params={"period": 14, "oversold": 30, "overbought": 70},
                           stop_loss_pct=2)
        paper.save_config(c, cfg)
        t = paper.Trader(c)
        t.buy(100, T0, "test")
        cash, pos = t.cash(), dict(t.position())
    with closing(db.connect(path)) as c:
        t = paper.Trader(c)
        assert t.cfg == cfg
        assert dict(t.position()) == pos and t.cash() == pytest.approx(cash)


def test_migrates_old_snapshot_table(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE daily_snapshots (date TEXT PRIMARY KEY, total_asset REAL NOT NULL, krw REAL NOT NULL,"
                " unrealized_pnl REAL NOT NULL, created_at TEXT NOT NULL)")
    old.execute("INSERT INTO daily_snapshots VALUES ('2026-12-01', 10, 5, 1, 'x')")
    old.commit()
    old.close()
    with closing(db.connect(path)) as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM daily_snapshots")]
    assert rows == [{"date": "2026-12-01", "is_paper": 0, "total_asset": 10, "krw": 5, "unrealized_pnl": 1,
                     "created_at": "x"}]


# ---- 신호 ----

def test_signal_ma_cross_uses_completed_bars_only():
    cfg = paper.Config(params={"short": 2, "long": 3})
    closes = [10, 9, 8, 7, 12]  # 마지막 완성 봉에서 단기 이평이 장기 이평 위로
    cs = [Candle(f"t{i}", c, c, c, c) for i, c in enumerate(closes)]
    assert paper.signal(cfg, cs, "now", 12, 1) == (True, False)  # 현재가와 무관
    assert paper.signal(cfg, cs[:-1], "now", 7, 100) == (False, False)


def test_signal_volatility_breakout_target():
    cfg = paper.Config(strategy="volatility_breakout", params={"k": 0.5})
    cs = [Candle("y", 100, 120, 100, 110)]  # 전일 변동폭 20 → 목표가 = 시가 + 10
    assert paper.signal(cfg, cs, "today", 110, 119.9)[0] is False
    assert paper.signal(cfg, cs, "today", 110, 120)[0] is True


# ---- 엔진 (가짜 시세) ----

def fake_feed(prices, hold=False):
    async def feed(market, status):
        status["connected"] = True
        for p in prices:
            yield p
            await asyncio.sleep(0)
        if hold:
            await asyncio.Event().wait()
    return feed


def flat_bars(cfg, bar):
    return [Candle("t", 100, 100, 100, 100)] * 30, 100.0


@pytest.fixture
def tmp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("coin_backend.engine.TICK_INTERVAL", 0)


def test_engine_runs_feed_and_applies_stop_loss(tmp_db, monkeypatch):
    with closing(db.connect()) as c:
        paper.Trader(c).buy(100, datetime.now(UTC), "기존 포지션")

    async def go():
        e = Engine(feed=fake_feed([100, 99, 96]), bar_loader=flat_bars)
        await e.start()
        await e.task
        return e

    e = asyncio.run(go())
    assert e.last_price == 96 and any(a.startswith("손절") for a in e.last_actions)
    with closing(db.connect()) as c:
        assert paper.Trader(c).position() is None
        assert c.execute("SELECT COUNT(*) FROM daily_snapshots WHERE is_paper=1").fetchone()[0] == 1


def test_engine_start_refused_when_killed(tmp_db):
    with closing(db.connect()) as c:
        paper.Trader(c).kill(None, T0)
    with pytest.raises(EngineError):
        asyncio.run(Engine(feed=fake_feed([])).start())


# ---- API ----

@pytest.fixture
def api(tmp_db, monkeypatch):
    monkeypatch.setattr(main, "engine", Engine(feed=fake_feed([100], hold=True), bar_loader=flat_bars))

    async def no_price(market):
        return None
    monkeypatch.setattr(main.engine, "fetch_price", no_price)
    with TestClient(main.app, base_url="http://localhost") as c:
        yield c


def test_api_start_stop_kill_release(api):
    s = api.get("/api/engine/status").json()
    assert s["mode"] == "paper" and not s["running"] and s["account"]["total_asset"] == 1_000_000
    assert api.post("/api/engine/start").json()["running"]
    assert api.put("/api/engine/config", json={"stop_loss_pct": 2}).status_code == 409  # 실행 중 변경 불가
    assert not api.post("/api/engine/stop").json()["running"]
    k = api.post("/api/engine/kill").json()
    assert k["killed"] and not k["running"]
    assert api.post("/api/engine/start").status_code == 409
    assert not api.post("/api/engine/kill/release").json()["killed"]
    assert api.post("/api/engine/start").json()["running"]


def test_api_config_validation_and_reset(api):
    assert api.get("/api/engine/config").json()["strategy"] == "ma_cross"
    assert api.put("/api/engine/config", json={"params": {"short": 30, "long": 20}}).status_code == 400
    r = api.put("/api/engine/config", json={"strategy": "rsi_reversal", "initial_krw": 500_000}).json()
    assert r["strategy"] == "rsi_reversal" and r["params"]["period"] == 14 and r["initial_krw"] == 500_000
    assert api.get("/api/engine/status").json()["account"]["cash"] == 500_000

    with closing(db.connect()) as c:
        paper.Trader(c).buy(100, T0, "보유")
    assert api.put("/api/engine/config", json={"strategy": "ma_cross"}).status_code == 409
    assert api.put("/api/engine/config", json={"stop_loss_pct": 2}).status_code == 200


def test_api_trades_and_snapshots(api):
    with closing(db.connect()) as c:
        t = paper.Trader(c)
        t.snapshot(None, datetime.now(UTC))
        t.buy(100, T0, "매수 이유")
        t.sell(110, T0 + timedelta(hours=1), "매도 이유")
    r = api.get("/api/trades").json()
    assert r["total"] == 2 and [x["reason"] for x in r["trades"]] == ["매도 이유", "매수 이유"]
    assert len(api.get("/api/engine/snapshots").json()) == 1


def test_api_blocks_cross_site_post(api):
    assert api.post("/api/engine/kill", headers={"origin": "https://evil.example"}).status_code == 403
    assert api.post("/api/engine/stop", headers={"origin": "http://localhost:5173"}).status_code == 200


def test_engine_restarts_loop_after_crash(tmp_db, monkeypatch):
    monkeypatch.setattr("coin_backend.engine.CRASH_RETRY_SEC", 0)
    calls = []

    def flaky_loader(cfg, bar):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")  # HTTP 오류가 아닌 예기치 못한 오류
        return flat_bars(cfg, bar)

    async def go():
        e = Engine(feed=fake_feed([100, 100]), bar_loader=flaky_loader)
        await e.start()
        await e.task
        return e

    e = asyncio.run(go())
    assert len(calls) == 2 and e.status["error"] == "시세 스트림이 끝났습니다"  # 두 번째 루프가 정상 처리


def test_kill_does_not_sell_at_stale_price(tmp_db):
    with closing(db.connect()) as c:
        paper.Trader(c).buy(100, datetime.now(UTC), "보유")
    e = Engine(feed=fake_feed([]))
    e.last_price, e.last_tick_mono = 50.0, 0.0  # 오래전 시세

    async def no_price(market):
        return None
    e.fetch_price = no_price
    assert asyncio.run(e.kill()) == {"sold": False, "price": None}
    with closing(db.connect()) as c:
        t = paper.Trader(c)
        assert t.killed() and t.position() is not None
