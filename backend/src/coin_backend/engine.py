"""페이퍼 매매 엔진: 업비트 WebSocket 실시간 시세 → 전략 판단 → 가상 체결 (paper.Trader).

실주문 코드는 없다. 시세(공개 API)만 받는다.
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

from coin_backend import backtest, candles, db, paper, upbit
from coin_backend.backtest import Candle

WS_URL = "wss://api.upbit.com/websocket/v1"
RECV_TIMEOUT = 60  # 이 시간 동안 시세가 없으면 끊긴 것으로 보고 재연결
# shortcut: 거래가 드문 종목은 60초 무체결로도 재연결된다. 그런 종목을 쓰면 ping 기반 생존 확인으로 바꿀 것
MAX_BACKOFF = 60
TICK_INTERVAL = 1.0  # 틱 처리 최소 간격(초). 체결 틱이 초당 여러 번 와도 1초에 한 번만 판단
CANDLE_RETRY = timedelta(seconds=10)
FRESH_PRICE_SEC = 10  # 긴급 정지 때 REST 조회가 실패하면 이 시간 안의 마지막 시세만 쓴다
CRASH_RETRY_SEC = 5  # 예기치 못한 오류 후 엔진 루프 재시작 간격 (손절 감시가 멈춰 있지 않게)
log = logging.getLogger(__name__)


async def ticker_stream(market: str, status: dict) -> AsyncIterator[float]:
    """현재가를 끝없이 내보낸다. 끊기면 1초부터 최대 60초까지 늘려 가며 재연결한다."""
    delay = 1
    while True:
        try:
            async with websockets.connect(WS_URL, ping_interval=20, ping_timeout=20) as ws:
                await ws.send(json.dumps([{"ticket": str(uuid.uuid4())}, {"type": "ticker", "codes": [market]}]))
                status["connected"], status["error"] = True, None
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), RECV_TIMEOUT))
                    if "error" in msg:
                        raise RuntimeError(f"업비트 WebSocket 오류: {msg['error']}")
                    price = float(msg["trade_price"])
                    delay = 1  # 정상 시세를 받은 뒤에만 백오프 초기화 (접속 직후 끊는 서버에 1초마다 붙지 않게)
                    yield price
        except (OSError, TimeoutError, RuntimeError, websockets.WebSocketException, ValueError, KeyError) as e:
            status["connected"] = False
            status["reconnects"] += 1
            status["error"] = f"시세 연결 끊김, {delay}초 후 재연결: {e}"
            log.warning(status["error"])
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_BACKOFF)


def load_bar(cfg: paper.Config, bar: datetime) -> tuple[list[Candle], float | None]:
    """(완성된 캔들, 진행 중인 봉 시가). 동기 — 스레드에서 부른다."""
    upbit_unit, step = candles.UNITS[cfg.unit]
    warm = backtest.warmup_bars(cfg.strategy, cfg.params) + 5
    with closing(db.connect()) as conn:
        completed = candles.load(conn, cfg.market, cfg.unit, bar - step * warm, bar)
    cur = upbit.get_candles(cfg.market, upbit_unit, count=1)
    # 봉이 막 바뀌어 아직 새 캔들이 없으면 None → 첫 시세를 시가로 쓴다
    bar_open = cur[0]["opening_price"] if cur and cur[0]["candle_date_time_utc"] == bar.strftime(candles.TS_FMT) else None
    return completed, bar_open


class EngineError(Exception):
    pass


class Engine:
    def __init__(self, feed: Callable[[str, dict], AsyncIterator[float]] = ticker_stream,
                 bar_loader: Callable = load_bar):
        self.feed, self.bar_loader = feed, bar_loader
        self.task: asyncio.Task | None = None
        self.status = {"connected": False, "reconnects": 0, "error": None}
        self.last_price: float | None = None
        self.last_tick_at: str | None = None
        self.last_tick_mono = 0.0
        self.last_actions: list[str] = []

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def start(self) -> None:
        with closing(db.connect()) as conn:
            if paper.Trader(conn).killed():
                raise EngineError("긴급 정지 상태입니다. 해제한 뒤 시작하세요")
            db.set_setting(conn, paper.RUNNING_KEY, "1")
            if not self.running:
                db.add_log(conn, "info", "엔진 시작")
        if not self.running:
            self.status = {"connected": False, "reconnects": 0, "error": None}
            self.task = asyncio.create_task(self._run())

    async def stop(self, persist: bool = True) -> None:
        """persist=False는 서버 종료용: 다음 서버 시작 때 자동 재개되도록 실행 상태를 남긴다."""
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # 이미 오류로 끝난 태스크면 그 오류는 status에 있다
                pass
            self.task = None
        self.status["connected"] = False
        if persist:
            with closing(db.connect()) as conn:
                db.set_setting(conn, paper.RUNNING_KEY, "0")
                db.add_log(conn, "info", "엔진 정지")

    async def kill(self) -> dict:
        """긴급 정지: 엔진을 멈추고 보유분을 현재가로 전량 매도한다. 정지 상태는 해제 전까지 유지된다."""
        with closing(db.connect()) as conn:
            db.set_setting(conn, paper.KILL_KEY, "1")  # 멈추는 사이에 시작 요청이 와도 막히게 먼저 건다
        await self.stop()
        with closing(db.connect()) as conn:
            trader = paper.Trader(conn)
            price = None
            if pos := trader.position():
                price = await self.fetch_price(pos["market"])
                if price is None and clock.monotonic() - self.last_tick_mono < FRESH_PRICE_SEC:
                    price = self.last_price  # 오래된 시세로는 팔지 않는다 → 정지만 걸고 포지션 유지
            sold = trader.kill(price, datetime.now(UTC))
        return {"sold": sold, "price": price}

    async def fetch_price(self, market: str) -> float | None:
        try:
            return (await asyncio.to_thread(upbit.get_prices, [market])).get(market)
        except httpx.HTTPError as e:
            log.warning("현재가 조회 실패: %s", e)
            return None

    async def _run(self) -> None:
        """루프가 예기치 못한 오류로 죽어도 다시 돈다: 보유 중 손절·한도 감시가 멈추면 안 된다."""
        while True:
            await self._run_once()
            if self.status["error"] == "시세 스트림이 끝났습니다":
                return
            await asyncio.sleep(CRASH_RETRY_SEC)

    async def _run_once(self) -> None:
        conn = db.connect()
        try:
            trader = paper.Trader(conn)
            cfg = trader.cfg
            step = candles.UNITS[cfg.unit][1]
            bar: datetime | None = None
            completed: list[Candle] | None = None
            bar_open: float | None = None
            next_fetch = datetime.min.replace(tzinfo=UTC)
            last = 0.0
            async for price in self.feed(cfg.market, self.status):
                if clock.monotonic() - last < TICK_INTERVAL:
                    continue
                last = clock.monotonic()
                now = datetime.now(UTC)
                self.last_price, self.last_tick_at, self.last_tick_mono = price, now.isoformat(), last
                cur = candles.floor_time(now, step)
                if cur != bar:
                    completed, bar_open, bar = None, None, cur
                if completed is None and now >= next_fetch:
                    try:
                        completed, bar_open = await asyncio.to_thread(self.bar_loader, cfg, cur)
                        self.status["error"] = None
                    except httpx.HTTPError as e:
                        next_fetch = now + CANDLE_RETRY
                        self.status["error"] = f"캔들 조회 실패, 전략 판단 보류 (손절·한도는 계속 감시): {e}"
                        log.warning(self.status["error"])
                if bar_open is None:
                    bar_open = price
                entry = exit_ = False
                if completed is not None:  # 캔들을 못 받았으면 전략 판단은 건너뛰고 리스크 규칙만 적용
                    entry, exit_ = paper.signal(cfg, completed, cur.strftime(candles.TS_FMT), bar_open, price)
                acts = trader.on_tick(price, now, entry, exit_, cur)
                for a in acts:
                    db.add_log(conn, "info", f"[페이퍼 체결] {a} @ {price:,.0f}원")
                self.last_actions = (acts + self.last_actions)[:10]
            self.status["error"] = "시세 스트림이 끝났습니다"
        except asyncio.CancelledError:
            raise
        except Exception as e:  # 엔진이 조용히 죽지 않게 상태에 남긴다
            log.exception("엔진 오류")
            self.status["error"] = f"엔진 오류, {CRASH_RETRY_SEC}초 후 재시작: {e}"
            db.add_log(conn, "error", self.status["error"])
        finally:
            self.status["connected"] = False
            conn.close()
