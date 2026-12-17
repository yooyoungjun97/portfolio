"""실거래 엔진 루프: 업비트 WebSocket 실시간 시세(전 종목 한 연결) → 종목별 일봉 신호 → 종목별 live.Trader.

엔진은 실거래가 활성화(live_enabled=1)되고 킬 스위치가 꺼져 있을 때만 돈다. 주문 여부는 Trader가 주문 직전에 다시 확인한다.
"""

import asyncio
import json
import logging
import time as clock
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta

import httpx
import websockets

from coin_backend import candles, db, live, upbit
from coin_backend.backtest import TREND_MA, Candle

WS_URL = "wss://api.upbit.com/websocket/v1"
RECV_TIMEOUT = 60  # 이 시간 동안 시세가 없으면 끊긴 것으로 보고 재연결 (대상 종목은 모두 체결이 끊이지 않는다)
MAX_BACKOFF = 60
TICK_INTERVAL = 1.0  # 틱 처리 최소 간격(초)
CANDLE_RETRY = timedelta(seconds=10)
ORDER_RETRY = timedelta(seconds=10)  # 전략 주문 실패·차단 후 다음 시도까지
STOP_RETRY = timedelta(seconds=3)  # 손절 주문 실패 후 재시도 (손절은 전략 대기와 따로)
SYNC_EVERY = timedelta(seconds=60)  # 봇 포지션을 실제 잔고와 맞추는 주기 (직접 매도 대비)
LISTING_POLL_SEC = 30  # NOT 거래 시작 확인 주기 (거래 시작 전엔 시세 구독·주문 없음)
CRASH_RETRY_SEC = 5  # 예기치 못한 오류 후 루프 재시작 (손절 감시가 멈춰 있지 않게)
STEP = candles.UNITS[live.UNIT][1]
WARMUP = max(live.MA_PARAMS["long"], TREND_MA) + 7  # MA200 추세 필터까지 계산할 수 있게
log = logging.getLogger(__name__)


async def ticker_stream(markets: tuple[str, ...], status: dict) -> AsyncIterator[tuple[str, float]]:
    """(종목, 현재가)를 끝없이 내보낸다. 끊기면 1초부터 최대 60초까지 늘려 가며 재연결한다."""
    delay = 1
    while True:
        try:
            async with websockets.connect(WS_URL, ping_interval=20, ping_timeout=20) as ws:
                await ws.send(json.dumps([{"ticket": str(uuid.uuid4())}, {"type": "ticker", "codes": list(markets)}]))
                status["connected"], status["ws_error"] = True, None
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), RECV_TIMEOUT))
                    if "error" in msg:
                        raise RuntimeError(f"업비트 WebSocket 오류: {msg['error']}")
                    tick = msg["code"], float(msg["trade_price"])
                    delay = 1  # 정상 시세를 받은 뒤에만 백오프 초기화
                    yield tick
        except (OSError, TimeoutError, RuntimeError, websockets.WebSocketException, ValueError, KeyError) as e:
            status["connected"] = False
            status["reconnects"] += 1
            status["ws_error"] = f"시세 연결 끊김, {delay}초 후 재연결: {e}"
            log.warning(status["ws_error"])
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_BACKOFF)


def load_completed(market: str, bar: datetime) -> list[Candle]:
    """bar 이전의 완성된 일봉. 동기 — 스레드에서 부른다."""
    with closing(db.connect()) as conn:
        return candles.load(conn, market, live.UNIT, bar - STEP * WARMUP, bar)


class EngineError(Exception):
    pass


class Engine:
    def __init__(self, feed: Callable[[tuple[str, ...], dict], AsyncIterator[tuple[str, float]]] = ticker_stream,
                 candle_loader: Callable = load_completed, broker=upbit):
        self.feed, self.candle_loader, self.broker = feed, candle_loader, broker
        self.task: asyncio.Task | None = None
        self.status = self._fresh_status()
        # 종목별 화면 상태: last_price, last_tick_at, signal {"bar","entry","exit"}, note, error
        self.markets: dict[str, dict] = {m: self._fresh_market() for m in live.ALL_MARKETS}
        self.last_events: list[str] = []
        self.prices: dict[str, float] = {}  # 전 슬롯 공유 최근 시세 (계좌 자산·손익 계산용)
        self.spot_task: asyncio.Task | None = None
        self.spot_status = self._fresh_status()

    @staticmethod
    def _fresh_status() -> dict:
        return {"connected": False, "reconnects": 0, "ws_error": None, "error": None}

    @staticmethod
    def _fresh_market() -> dict:
        return {"last_price": None, "last_tick_at": None, "signal": None, "note": None, "error": None}

    @property
    def running(self) -> bool:
        return any(t is not None and not t.done() for t in (self.task, self.spot_task))

    async def start(self) -> None:
        """실거래 활성화 상태에서만 시작한다. 시작 전에 미확인 주문·포지션을 업비트와 맞춘다."""
        def prepare():
            with closing(db.connect()) as conn:
                live.migrate_legacy_keys(conn)
                t = live.Trader(conn, self.broker)
                if t.killed():
                    raise EngineError("긴급 정지 상태입니다. 해제한 뒤 다시 활성화하세요")
                if not t.enabled():
                    raise EngineError("실거래가 활성화되지 않았습니다")
                if not upbit.has_keys():
                    raise EngineError("업비트 API 키가 없습니다 (.env)")
                for m in live.ALL_MARKETS:
                    tm = live.Trader(conn, self.broker, market=m)
                    tm.reconcile()
                    tm.sync_position()
        if self.running:
            return
        try:
            await asyncio.to_thread(prepare)
        except httpx.HTTPError as e:
            raise EngineError(f"업비트 조회 실패: {upbit.error_message(e)}") from e
        self.status = self._fresh_status()
        self.task = asyncio.create_task(self._run())
        self.spot_task = asyncio.create_task(self._run_spot())  # 별도 연결: NOT 쪽 문제가 split4 손절 감시를 막지 않게

    async def stop(self) -> None:
        if self.spot_task:
            self.spot_task.cancel()
            try:
                await self.spot_task
            except (asyncio.CancelledError, Exception):
                pass
            self.spot_task = None
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
            self.task = None
        self.status["connected"] = False

    async def _run(self) -> None:
        """예기치 못한 오류로 루프가 죽어도 다시 돈다: 보유 중 손절 감시가 멈추면 안 된다."""
        while True:
            await self._run_once()
            if self.status["error"] == "시세 스트림이 끝났습니다":
                return
            await asyncio.sleep(CRASH_RETRY_SEC)

    async def _run_once(self) -> None:
        never = datetime.min.replace(tzinfo=UTC)
        # 종목별 루프 상태: 봉·캔들 캐시·재시도 시각이 서로 섞이지 않게 (한 종목 실패가 다른 종목을 막지 않는다)
        loop = {m: {"bar": None, "completed": None, "next_candle": never, "next_order": never, "next_stop": never,
                    "next_sync": never, "last": 0.0, "ind": None} for m in live.MARKETS}
        prices = self.prices
        try:
            async for market, price in self.feed(live.MARKETS, self.status):
                st, view = loop.get(market), self.markets.get(market)
                if st is None or clock.monotonic() - st["last"] < TICK_INTERVAL:
                    continue
                st["last"] = clock.monotonic()
                now = datetime.now(UTC)
                prices[market] = price
                view["last_price"], view["last_tick_at"] = price, now.isoformat()
                cur = candles.floor_time(now, STEP)
                if cur != st["bar"]:
                    st["completed"], st["ind"], st["bar"] = None, None, cur
                if st["completed"] is None and now >= st["next_candle"]:
                    try:
                        st["completed"] = await asyncio.to_thread(self.candle_loader, market, cur)
                        st["ind"] = live.indicators(st["completed"])
                        view["error"] = None
                    except Exception as e:  # 어떤 오류든 손절 감시는 멈추지 않는다
                        st["next_candle"] = now + CANDLE_RETRY
                        view["error"] = f"캔들 조회 실패, 전략 판단 보류 (손절은 계속 감시): {e}"
                entry = exit_ = False
                bar_ts = cur.strftime(candles.TS_FMT)
                if st["completed"] is not None:
                    entry, exit_ = live.signal(st["completed"], bar_ts, price)
                    view["signal"] = {"bar": bar_ts, "entry": entry, "exit": exit_}
                sync = now >= st["next_sync"]
                if sync:
                    st["next_sync"] = now + SYNC_EVERY
                try:
                    # 직전 실패 뒤에는 잠시 쉰다 (같은 거절을 초마다 반복하지 않게). 손절과 전략 대기는 따로
                    events = await asyncio.to_thread(self._tick, market, price, now, entry, exit_, bar_ts,
                                                     now >= st["next_stop"], now >= st["next_order"], sync,
                                                     dict(prices), st["ind"])
                    view["note"] = events[0] if events else None
                    self.last_events = (events + self.last_events)[:10] if events else self.last_events
                except live.OrderBlocked as e:
                    view["note"] = str(e)
                    st["next_order"] = now + ORDER_RETRY
                except (live.OrderFailed, httpx.HTTPError) as e:
                    view["error"] = f"주문 처리 실패, 잠시 뒤 재시도: {upbit.error_message(e)}"
                    st["next_order"], st["next_stop"] = now + ORDER_RETRY, now + STOP_RETRY
            self.status["error"] = "시세 스트림이 끝났습니다"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("엔진 오류")
            self.status["error"] = f"엔진 오류, {CRASH_RETRY_SEC}초 후 재시작: {e}"
            try:
                with closing(db.connect()) as conn:
                    db.add_log(conn, "error", f"[실거래] {self.status['error']}")
            except Exception:  # 기록 실패로 루프 재시작이 막히면 안 된다
                log.exception("엔진 오류 기록 실패")
        finally:
            self.status["connected"] = False

    async def _run_spot(self) -> None:
        """KRW-NOT 슬롯: 실제 거래가 시작될 때까지 주기적으로 확인만 하고, 시작되면 그 종목만 따로 구독한다.
        슬롯이 끝나면(익절·손절 체결, 금액 미달) 태스크도 끝난다."""
        m, view = live.SPOT_MARKET, self.markets[live.SPOT_MARKET]
        never = datetime.min.replace(tzinfo=UTC)
        while True:
            try:
                state = await asyncio.to_thread(self._spot_state)
                view["state"] = state
                if state in live.SPOT_DONE:
                    view["note"] = "슬롯 종료 — 재매수 없음"
                    return
                if state == "waiting" and not await asyncio.to_thread(self.broker.tradable, m):
                    view["note"] = f"{m} 거래 시작 대기 중 ({LISTING_POLL_SEC}초마다 확인) — 시작 전 주문 없음"
                    await asyncio.sleep(LISTING_POLL_SEC)
                    continue
                last, next_order, next_sync = 0.0, never, never
                async for market, price in self.feed((m,), self.spot_status):
                    if market != m or clock.monotonic() - last < TICK_INTERVAL:
                        continue
                    last, now = clock.monotonic(), datetime.now(UTC)
                    self.prices[m] = price
                    view["last_price"], view["last_tick_at"] = price, now.isoformat()
                    sync = now >= next_sync
                    if sync:
                        next_sync = now + SYNC_EVERY
                    try:
                        events, state = await asyncio.to_thread(self._spot_tick, price, now, now >= next_order, sync,
                                                                dict(self.prices))
                        view["state"], view["note"], view["error"] = state, events[0] if events else view["note"], None
                        self.last_events = (events + self.last_events)[:10] if events else self.last_events
                    except live.OrderBlocked as e:
                        view["note"], next_order = str(e), now + ORDER_RETRY
                    except (live.OrderFailed, httpx.HTTPError) as e:
                        view["error"] = f"NOT 주문 처리 실패, 잠시 뒤 재시도: {upbit.error_message(e)}"
                        # 보유 중(익절·손절)이면 빨리, 매수 실패(상장 직후 주문 제한 등)는 천천히 재시도
                        next_order = now + (STOP_RETRY if view.get("state") == "holding" else ORDER_RETRY)
                    if view.get("state") in live.SPOT_DONE:
                        return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # 상장 확인·시세 연결 실패 등 — 다시 시도 (보유 중이면 손절 감시가 멈추면 안 된다)
                log.exception("NOT 슬롯 오류")
                view["error"] = f"NOT 슬롯 오류, {CRASH_RETRY_SEC}초 후 재시도: {e}"
            await asyncio.sleep(CRASH_RETRY_SEC)

    def _spot_state(self) -> str:
        with closing(db.connect()) as conn:
            return live.Trader(conn, self.broker, market=live.SPOT_MARKET).spot_state()

    def _spot_tick(self, price: float, now: datetime, order_ok: bool, sync: bool,
                   prices: dict[str, float]) -> tuple[list[str], str]:
        with closing(db.connect()) as conn:
            t = live.Trader(conn, self.broker, market=live.SPOT_MARKET)
            if sync and t.position() and t.enabled() and not t.killed():
                t.sync_position()
            return t.on_spot_tick(price, now, prices, order_ok), t.spot_state()

    def _tick(self, market: str, price: float, now: datetime, entry: bool, exit_: bool, bar_ts: str,
              stop_ok: bool, strategy_ok: bool, sync: bool, prices: dict[str, float],
              ind: dict | None = None) -> list[str]:
        with closing(db.connect()) as conn:
            t = live.Trader(conn, self.broker, market=market)
            if sync and t.position() and t.enabled() and not t.killed():
                t.sync_position()
            events = t.on_tick(price, now, entry, exit_, bar_ts, stop_ok, strategy_ok, prices, ind)
            if sync and t.enabled() and not t.killed():
                # 손절 판단 뒤에, 어떤 실패도 삼킨다: 드로다운 갱신 때문에 손절이 늦거나 루프가 죽으면 안 된다 (매수 직전 재확인)
                try:
                    t.update_drawdown(prices | {market: price}, now)
                except Exception as e:
                    log.warning("드로다운 갱신 실패: %s", e)
            return events
