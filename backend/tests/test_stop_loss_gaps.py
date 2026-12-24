"""손절 누락·지연 회귀 테스트 (보안팀 재현 A~G). 주문은 FakeBroker로만, DB는 임시 파일·메모리."""

import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException

from coin_backend import db, engine, live, main
from coin_backend.engine import Engine
from coin_backend.pnl import realized_pnl
from test_live import (  # noqa: F401  (conn·tmp_db는 fixture)
    BAR, T0, FakeBroker, candles_from, conn, fake_feed, http_error, set_pending, tmp_db, trader, trades,
)

QTY, AVG = 0.005, 100_000_000.0
LOW = 90_000_000.0  # 손절가(-3%) 아래


def hold(c, b):
    db.set_setting(c, live.ENABLED_KEY, "1")
    b.btc = QTY
    c.execute("INSERT INTO positions(market,quantity,avg_buy_price,entered_at) VALUES('KRW-BTC',?,?,?)",
              (QTY, AVG, T0.isoformat()))
    c.commit()


def raiser(e):
    def f(*a, **k):
        raise e
    return f


def throttled(status, retry_after):
    req = httpx.Request("GET", "https://api.upbit.com/v1/x")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(
        status, headers={"Retry-After": str(retry_after)}, json={"error": {"name": "too_many_requests"}}, request=req))


def flat_candles(market, bar):
    return candles_from([100.0] * 25)  # 매수·매도 신호 없음


def lose_order_result(e, b, price):
    """price에서 주문은 체결됐지만 결과 조회가 끊긴 틱."""
    b.price, lookup = price, b.get_order
    b.get_order = raiser(httpx.ReadTimeout("t"))
    with pytest.raises(httpx.HTTPError):
        e._tick("KRW-BTC", price, T0, False, False, BAR, True, True, False, {})
    b.get_order = lookup


def sync_tick(e, price):
    e._tick("KRW-BTC", price, T0 + timedelta(seconds=2), False, False, BAR, True, True, True, {})


# ---- 1. 잔고 맞춤은 미확인 주문보다 먼저 돌지 않는다 ----

def test_a_sync_does_not_eat_stop_loss_result(tmp_db):
    b = FakeBroker(krw=0.0)
    with closing(db.connect()) as c:
        hold(c, b)
    e = Engine(feed=fake_feed([]), broker=b)
    e._tick("KRW-BTC", AVG, T0, False, False, BAR, True, True, False, {})  # 오늘 기준값
    lose_order_result(e, b, LOW)
    sync_tick(e, LOW)
    with closing(db.connect()) as c:
        assert [t["realized_pnl"] for t in trades(c)] == [pytest.approx(realized_pnl(QTY, LOW, AVG))]
        assert db.get_setting(c, live.HALT_KEY) == live.kst_date(T0)  # -10% 손실이 일일 한도에 잡힌다
        assert live.Trader(c, b).position() is None


def test_b_sync_does_not_double_subtract_partial_sell(tmp_db):
    b = FakeBroker(krw=0.0)
    with closing(db.connect()) as c:
        hold(c, b)
    e = Engine(feed=fake_feed([]), broker=b)
    lose_order_result(e, b, 111_000_000.0)  # 부분 익절
    sync_tick(e, b.price)
    assert 0 < b.btc < QTY
    with closing(db.connect()) as c:
        assert live.Trader(c, b).position()["quantity"] == pytest.approx(b.btc)  # 남은 코인을 계속 손절 감시


def test_start_check_leaves_position_while_order_is_unknown(conn):
    b = FakeBroker(krw=0.0)
    hold(conn, b)
    set_pending(conn, "start-unknown", reason="손절")
    b.btc, b.get_order = 0.0, raiser(http_error(500))  # 팔렸지만 결과 조회 실패
    assert live.start_check(conn, b) == []
    assert trader(conn, b).position()["quantity"] == QTY


def test_start_check_keeps_mismatch_block_while_order_is_unknown(conn):
    b = FakeBroker(krw=0.0)
    hold(conn, b)
    db.set_setting(conn, live.START_MISMATCH_KEY, '{"at": "x", "issues": ["x"]}')
    set_pending(conn, "mismatch-unknown", reason="손절")
    b.get_order = raiser(http_error(500))
    live.start_check(conn, b)
    assert trader(conn, b).start_mismatch()
    trader(conn, b)._set_pending(None)
    live.start_check(conn, b)
    assert trader(conn, b).start_mismatch() is None


def test_failed_sync_commit_releases_write_lock(tmp_db):
    b = FakeBroker(krw=0.0)
    with closing(db.connect()) as c, closing(db.connect()) as reader:
        hold(c, b)
        b.btc = 0.0  # 직접 매도
        c.execute("PRAGMA busy_timeout=0")
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM positions").fetchall()  # 읽기 잠금 → 쓰기는 되지만 커밋이 실패한다
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            trader(c, b).sync_position()
        assert not c.in_transaction and trader(c, b).position() is not None


# ---- 2. pending 해제·체결 기록은 한 트랜잭션 ----

@pytest.mark.parametrize("side", ["buy", "sell"])
def test_c_failed_record_rolls_back_and_is_recorded_once(conn, side):
    b = FakeBroker()
    if side == "sell":
        hold(conn, b)
    t = trader(conn, b)
    before = t.position()
    conn.execute("CREATE TRIGGER boom BEFORE INSERT ON trades BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(sqlite3.Error):
        t.buy(T0, "r", prices={}) if side == "buy" else t.sell(b.price, T0, "r")
    assert t.pending() is not None and t.position() == before and trades(conn) == []
    assert not conn.in_transaction
    conn.execute("DROP TRIGGER boom")
    assert live.start_check(conn, b) == []
    t.reconcile(T0)
    assert t.pending() is None and [x["side"] for x in trades(conn)] == [side]
    assert (t.position() is not None) == (side == "buy")


# ---- 3. 자동 재개·활성화 ----

def use_engine(monkeypatch, b, enabled):
    e = Engine(feed=fake_feed([], hold=True), candle_loader=flat_candles, broker=b)
    monkeypatch.setattr(main, "engine", e)
    monkeypatch.setattr(main, "BOOT_RETRY_SEC", (0.01, 0.01))
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, enabled)
    return e


def setting(k):
    with closing(db.connect()) as c:
        return db.get_setting(c, k)


async def until(cond):
    async with asyncio.timeout(3):
        while not cond():
            await asyncio.sleep(0.005)


ENABLE = main.Confirm(confirm=live.CONFIRM_PHRASE)


def test_d_failed_enable_does_not_stop_boot_retry(tmp_db, monkeypatch):
    b = FakeBroker()
    b.get_open_orders = raiser(http_error(503))
    e = use_engine(monkeypatch, b, "1")

    async def go():
        resume = asyncio.create_task(main._resume_engine())
        await until(lambda: e.status["error"])
        with pytest.raises(HTTPException) as x:
            await main.live_enable(ENABLE)
        assert x.value.status_code == 409 and setting(live.ENABLED_KEY) == "1"
        b.get_open_orders = lambda: []  # 업비트 복구
        await asyncio.wait_for(resume, 3)
        assert e.running
        await e.stop()

    asyncio.run(go())


@pytest.mark.parametrize("error", [http_error(503), json.JSONDecodeError("x", "<html>", 0)])
def test_failed_enable_from_off_reverts_to_off(tmp_db, monkeypatch, error):
    b = FakeBroker()
    b.get_open_orders = raiser(error)
    use_engine(monkeypatch, b, "0")
    with pytest.raises(HTTPException) as x:
        asyncio.run(main.live_enable(ENABLE))
    assert x.value.status_code == 409 and setting(live.ENABLED_KEY) == "0"


def test_failed_enable_does_not_disable_engine_started_by_another(tmp_db, monkeypatch):
    b = FakeBroker()
    e = use_engine(monkeypatch, b, "0")
    entered, release = threading.Event(), threading.Event()

    def slow_then_fail():
        entered.set()
        release.wait(3)
        raise http_error(503)
    b.get_open_orders = slow_then_fail

    async def go():
        slow = asyncio.create_task(main.live_enable(ENABLE))
        await until(entered.is_set)
        b.get_open_orders = lambda: []
        await main.live_enable(ENABLE)
        release.set()
        with pytest.raises(HTTPException):
            await slow
        assert e.running and setting(live.ENABLED_KEY) == "1"
        await e.stop()

    asyncio.run(go())


@pytest.mark.parametrize("stop", [main.live_kill, main.live_disable])
@pytest.mark.parametrize("via", ["enable", "resume"])
def test_stop_pressed_while_starting_always_wins(tmp_db, monkeypatch, stop, via):
    entered, release, b = threading.Event(), threading.Event(), FakeBroker()

    def slow_open_orders():
        entered.set()
        release.wait(3)
        return []
    b.get_open_orders = slow_open_orders
    e = use_engine(monkeypatch, b, "1")

    async def go():
        start = asyncio.create_task(main.live_enable(ENABLE) if via == "enable" else main._resume_engine())
        await until(entered.is_set)
        await stop()
        release.set()
        await asyncio.wait([start], timeout=3)
        assert start.done()
        start.exception()
        running = e.running
        await e.stop()
        assert not running and setting(live.ENABLED_KEY) == "0"

    asyncio.run(go())


@pytest.mark.parametrize("error", [json.JSONDecodeError("x", "<html>", 0), sqlite3.OperationalError("database is locked")])
def test_e_resume_survives_non_http_errors(tmp_db, monkeypatch, error):
    b = FakeBroker()
    b.get_open_orders = raiser(error)
    e = use_engine(monkeypatch, b, "1")

    async def go():
        resume = asyncio.create_task(main._resume_engine())
        await until(lambda: resume.done() or e.status["error"])
        assert not resume.done() and "자동 재개 실패" in e.status["error"]
        b.get_open_orders = lambda: []
        await asyncio.wait_for(resume, 3)
        assert e.running
        await e.stop()

    asyncio.run(go())


# ---- 4. 요청 수 제한 중 손절 ----

def run_at(monkeypatch, b, seconds, candles=flat_candles):
    """seconds 시각마다 틱 하나씩 돌린다 (엔진 시계 고정)."""
    clock = [T0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    monkeypatch.setattr("coin_backend.engine.datetime", Clock)

    async def feed(markets, status):
        for s in seconds:
            clock[0] = T0 + timedelta(seconds=s)
            yield "KRW-BTC", b.price
    e = Engine(feed=feed, candle_loader=candles, broker=b)
    asyncio.run(e._run_once())
    assert e.status["error"] == "시세 스트림이 끝났습니다"


def elapsed():
    return (engine.datetime.now() - T0).total_seconds()


@pytest.mark.parametrize("status,looked_up", [(429, [0, 10, 20, 30]), (418, [0, 30])])
def test_f_throttled_lookup_pauses(tmp_db, monkeypatch, status, looked_up):
    b, at = FakeBroker(krw=0.0), []
    with closing(db.connect()) as c:
        hold(c, b)
        set_pending(c, f"throttled-{status}", reason="손절")
    ticks = [0, 1, 5, 9, 10, 11, 20, 29, 30]

    def lookup(**k):
        at.append(elapsed())
        raise throttled(status, 30)
    b.get_order = lookup
    run_at(monkeypatch, b, ticks)
    assert at == looked_up


def test_g_sync_failure_does_not_skip_stop_loss(tmp_db, monkeypatch):
    b = FakeBroker(krw=0.0, price=LOW)
    with closing(db.connect()) as c:
        hold(c, b)
    real, calls = b.get_balances, []

    def balances():
        calls.append(1)
        if len(calls) == 1:
            raise http_error(429)
        return real()
    b.get_balances = balances
    run_at(monkeypatch, b, [0])
    assert [o["side"] for o in b.orders] == ["ask"]  # 같은 틱에 손절


@pytest.mark.parametrize("status,tried", [(429, [0, 10, 20]), (418, [0, 120])])
def test_stop_loss_wait_is_capped_for_429_only(tmp_db, monkeypatch, status, tried):
    b, at = FakeBroker(krw=0.0, price=LOW), []
    with closing(db.connect()) as c:
        hold(c, b)

    def test_order(body):
        at.append(elapsed())
        raise throttled(status, 120)
    b.test_order = test_order
    run_at(monkeypatch, b, [0, 5, 10, 15, 20] + ([119, 120] if status == 418 else []))
    assert at == tried


def test_strategy_wait_still_follows_retry_after(tmp_db, monkeypatch):
    b, at = FakeBroker(), []
    with closing(db.connect()) as c:
        db.set_setting(c, live.ENABLED_KEY, "1")

    def test_order(body):
        at.append(elapsed())
        raise throttled(429, 120)
    b.test_order = test_order
    run_at(monkeypatch, b, [0, 10, 60, 119, 120], candles=lambda m, bar: candles_from([100.0] * 24 + [130]))
    assert at == [0, 120]
