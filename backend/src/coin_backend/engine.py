"""실거래 엔진 루프: 업비트 WebSocket 실시간 시세 → 일봉 신호 → live.Trader (주문·안전장치).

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
from coin_backend.backtest import Candle

WS_URL = "wss://api.upbit.com/websocket/v1"
RECV_TIMEOUT = 60  # 이 시간 동안 시세가 없으면 끊긴 것으로 보고 재연결 (BTC는 체결이 끊이지 않는다)
MAX_BACKOFF = 60
TICK_INTERVAL = 1.0  # 틱 처리 최소 간격(초)
CANDLE_RETRY = timedelta(seconds=10)
ORDER_RETRY = timedelta(seconds=10)  # 전략 주문 실패·차단 후 다음 시도까지
STOP_RETRY = timedelta(seconds=3)  # 손절 주문 실패 후 재시도 (손절은 전략 대기와 따로)
SYNC_EVERY = timedelta(seconds=60)  # 봇 포지션을 실제 잔고와 맞추는 주기 (직접 매도 대비)
CRASH_RETRY_SEC = 5  # 예기치 못한 오류 후 루프 재시작 (손절 감시가 멈춰 있지 않게)
STEP = candles.UNITS[live.UNIT][1]
WARMUP = live.MA_PARAMS["long"] + 7
log = logging.getLogger(__name__)


async def ticker_stream(market: str, status: dict) -> AsyncIterator[float]:
    """현재가를 끝없이 내보낸다. 끊기면 1초부터 최대 60초까지 늘려 가며 재연결한다."""
    delay = 1
    while True:
        try:
            async with websockets.connect(WS_URL, ping_interval=20, ping_timeout=20) as ws:
                await ws.send(json.dumps([{"ticket": str(uuid.uuid4())}, {"type": "ticker", "codes": [market]}]))
                status["connected"], status["ws_error"] = True, None
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), RECV_TIMEOUT))
                    if "error" in msg:
                        raise RuntimeError(f"업비트 WebSocket 오류: {msg['error']}")
                    price = float(msg["trade_price"])
                    delay = 1  # 정상 시세를 받은 뒤에만 백오프 초기화
                    yield price
        except (OSError, TimeoutError, RuntimeError, websockets.WebSocketException, ValueError, KeyError) as e:
            status["connected"] = False
            status["reconnects"] += 1
            status["ws_error"] = f"시세 연결 끊김, {delay}초 후 재연결: {e}"
            log.warning(status["ws_error"])
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_BACKOFF)


def load_completed(bar: datetime) -> list[Candle]:
    """bar 이전의 완성된 일봉. 동기 — 스레드에서 부른다."""
    with closing(db.connect()) as conn:
        return candles.load(conn, live.MARKET, live.UNIT, bar - STEP * WARMUP, bar)


class EngineError(Exception):
    pass


class Engine:
    def __init__(self, feed: Callable[[str, dict], AsyncIterator[float]] = ticker_stream,
                 candle_loader: Callable = load_completed, broker=upbit):
        self.feed, self.candle_loader, self.broker = feed, candle_loader, broker
        self.task: asyncio.Task | None = None
        self.status = self._fresh_status()
        self.last_price: float | None = None
        self.last_tick_at: str | None = None
        self.signal: dict | None = None  # {"bar", "entry", "exit"}
        self.last_events: list[str] = []

    @staticmethod
    def _fresh_status() -> dict:
        return {"connected": False, "reconnects": 0, "ws_error": None, "error": None, "note": None}

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def start(self) -> None:
        """실거래 활성화 상태에서만 시작한다. 시작 전에 미확인 주문·포지션을 업비트와 맞춘다."""
        def prepare():
            with closing(db.connect()) as conn:
                t = live.Trader(conn, self.broker)
                if t.killed():
                    raise EngineError("긴급 정지 상태입니다. 해제한 뒤 다시 활성화하세요")
                if not t.enabled():
                    raise EngineError("실거래가 활성화되지 않았습니다")
                if not upbit.has_keys():
                    raise EngineError("업비트 API 키가 없습니다 (.env)")
                t.reconcile()
                t.sync_position()
        if self.running:
            return
        try:
            await asyncio.to_thread(prepare)
        except httpx.HTTPError as e:
            raise EngineError(f"업비트 조회 실패: {upbit.error_message(e)}") from e
        self.status = self._fresh_status()
        self.task = asyncio.create_task(self._run())

    async def stop(self) -> None:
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
        bar: datetime | None = None
        completed: list[Candle] | None = None
        next_candle = next_order = next_stop = next_sync = datetime.min.replace(tzinfo=UTC)
        last = 0.0
        try:
            async for price in self.feed(live.MARKET, self.status):
                if clock.monotonic() - last < TICK_INTERVAL:
                    continue
                last = clock.monotonic()
                now = datetime.now(UTC)
                self.last_price, self.last_tick_at = price, now.isoformat()
                cur = candles.floor_time(now, STEP)
                if cur != bar:
                    completed, bar = None, cur
                if completed is None and now >= next_candle:
                    try:
                        completed = await asyncio.to_thread(self.candle_loader, cur)
                        self.status["error"] = None
                    except Exception as e:  # 어떤 오류든 손절 감시는 멈추지 않는다
                        next_candle = now + CANDLE_RETRY
                        self.status["error"] = f"캔들 조회 실패, 전략 판단 보류 (손절은 계속 감시): {e}"
                entry = exit_ = False
                bar_ts = cur.strftime(candles.TS_FMT)
                if completed is not None:
                    entry, exit_ = live.signal(completed, bar_ts, price)
                    self.signal = {"bar": bar_ts, "entry": entry, "exit": exit_}
                sync = now >= next_sync
                if sync:
                    next_sync = now + SYNC_EVERY
                try:
                    # 직전 실패 뒤에는 잠시 쉰다 (같은 거절을 초마다 반복하지 않게). 손절과 전략 대기는 따로
                    events = await asyncio.to_thread(self._tick, price, now, entry, exit_, bar_ts,
                                                     now >= next_stop, now >= next_order, sync)
                    self.status["note"] = events[0] if events else None
                    self.last_events = (events + self.last_events)[:10] if events else self.last_events
                except live.OrderBlocked as e:
                    self.status["note"] = str(e)
                    next_order = now + ORDER_RETRY
                except (live.OrderFailed, httpx.HTTPError) as e:
                    self.status["error"] = f"주문 처리 실패, 잠시 뒤 재시도: {upbit.error_message(e)}"
                    next_order, next_stop = now + ORDER_RETRY, now + STOP_RETRY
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

    def _tick(self, price: float, now: datetime, entry: bool, exit_: bool, bar_ts: str,
              stop_ok: bool, strategy_ok: bool, sync: bool) -> list[str]:
        with closing(db.connect()) as conn:
            t = live.Trader(conn, self.broker)
            if sync and t.position() and t.enabled() and not t.killed():
                t.sync_position()
            return t.on_tick(price, now, entry, exit_, bar_ts, stop_ok, strategy_ok)
