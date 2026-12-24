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
HOUR_RETRY = timedelta(seconds=60)  # 1시간봉은 선진입에만 쓴다: 조회 실패 후 천천히 재시도
ORDER_RETRY = timedelta(seconds=10)  # 전략 주문 실패·차단 후 다음 시도까지
STOP_RETRY = timedelta(seconds=3)  # 손절 주문 실패 후 재시도 (손절은 전략 대기와 따로)
SYNC_EVERY = timedelta(seconds=60)  # 봇 포지션을 실제 잔고와 맞추는 주기 (직접 매도 대비)
CRASH_RETRY_SEC = 5  # 예기치 못한 오류 후 루프 재시작 (손절 감시가 멈춰 있지 않게)
STEP = candles.UNITS[live.UNIT][1]
HOUR = candles.UNITS["hour"][1]
HOUR_ERROR = "1시간봉 조회 실패, 급등 선진입 판단 보류"
WARMUP = max(live.MA_PERIOD, TREND_MA) + 7  # MA200 추세 필터까지 계산할 수 있게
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
                    if "code" not in msg or "trade_price" not in msg:  # 시세가 아닌 메시지(상태 등)는 건너뛴다
                        continue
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
    """bar 이전의 완성된 일봉. 동기 — 스레드에서 부른다. 전일 봉이 아직 없으면 오류 (그저께 신호로 매매하지 않고 재시도)."""
    with closing(db.connect()) as conn:
        xs = candles.load(conn, market, live.UNIT, bar - STEP * WARMUP, bar)
    if not xs or xs[-1].ts != (bar - STEP).strftime(candles.TS_FMT):
        raise ValueError("전일 일봉이 아직 없음")
    return xs


def load_hours(market: str, start: datetime, end: datetime) -> list[Candle]:
    """[start, end)의 완성된 1시간봉. 동기 — 스레드에서 부른다."""
    with closing(db.connect()) as conn:
        return candles.load(conn, market, "hour", start, end)


class EngineError(Exception):
    pass


class Engine:
    def __init__(self, feed: Callable[[tuple[str, ...], dict], AsyncIterator[tuple[str, float]]] = ticker_stream,
                 candle_loader: Callable = load_completed, broker=upbit, hour_loader: Callable = load_hours):
        self.feed, self.candle_loader, self.broker, self.hour_loader = feed, candle_loader, broker, hour_loader
        self.task: asyncio.Task | None = None
        self.status = self._fresh_status()
        # 종목별 화면 상태: last_price, last_tick_at, signal {"bar","entry","exit"}, note, error
        self.markets: dict[str, dict] = {m: self._fresh_market() for m in live.ALL_MARKETS}
        self.last_events: list[str] = []

    @staticmethod
    def _fresh_status() -> dict:
        return {"connected": False, "reconnects": 0, "ws_error": None, "error": None}

    @staticmethod
    def _fresh_market() -> dict:
        return {"last_price": None, "last_tick_at": None, "signal": None, "note": None, "error": None}

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def start(self) -> None:
        """실거래 활성화 상태에서만 시작한다. 시작 전에 미확인 주문·포지션을 업비트와 맞춘다."""
        def check(conn):
            t = live.Trader(conn, self.broker)
            if t.killed():
                raise EngineError("긴급 정지 상태입니다. 해제한 뒤 다시 활성화하세요")
            if not t.enabled():
                raise EngineError("실거래가 활성화되지 않았습니다")

        def prepare():
            with closing(db.connect()) as conn:
                live.migrate_legacy_keys(conn)
                check(conn)
                if not upbit.has_keys():
                    raise EngineError("업비트 API 키가 없습니다 (.env)")
                live.start_check(conn, self.broker)  # 불일치면 신규 매수만 막고 엔진은 켠다 (손절 감시 유지)
        if self.running:
            return
        try:
            await asyncio.to_thread(prepare)
            if self.running:  # 준비하는 사이 다른 start(부팅 재시도·대시보드 활성화)가 먼저 켰다 → 루프 두 개 금지
                return
            with closing(db.connect()) as conn:  # 준비하는 사이 긴급 정지·끄기가 눌렸으면 켜지 않는다 (여기부터 await 없음)
                check(conn)
        except EngineError:  # 꺼짐·긴급 정지·키 없음: __cause__ 없음 = 재시도하지 않을 이유
            raise
        except httpx.HTTPError as e:
            raise EngineError(f"업비트 조회 실패: {upbit.error_message(e)}") from e
        except Exception as e:  # JSON 해석 실패·DB 오류 등
            raise EngineError(f"엔진 시작 준비 실패: {upbit.error_message(e)}") from e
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
        never = datetime.min.replace(tzinfo=UTC)
        # 종목별 루프 상태: 봉·캔들 캐시·재시도 시각이 서로 섞이지 않게 (한 종목 실패가 다른 종목을 막지 않는다)
        loop = {m: {"bar": None, "completed": None, "next_candle": never, "next_order": never, "next_stop": never,
                    "next_sync": never, "last": 0.0, "ind": None,
                    "hour": None, "hours": None, "next_hour": never, "hour_task": None} for m in live.ALL_MARKETS}
        prices: dict[str, float] = {}
        try:
            async for market, price in self.feed(live.ALL_MARKETS, self.status):
                st, view = loop.get(market), self.markets.get(market)
                if st is None or clock.monotonic() - st["last"] < TICK_INTERVAL:
                    continue
                st["last"] = clock.monotonic()
                now = datetime.now(UTC)
                prices[market] = price
                view["last_price"], view["last_tick_at"] = price, now.isoformat()
                cur = candles.floor_time(now, STEP)
                # 하락장 판단용 BTC 일봉을 먼저: 다른 종목이 BTC 틱보다 먼저 와도 같은 봉 기준으로 판단한다
                for m in dict.fromkeys((live.REGIME_MARKET, market)):
                    await self._ensure_candles(m, loop[m], self.markets[m], cur, now)
                btc = loop[live.REGIME_MARKET]["ind"] or {}
                ind = st["ind"] and st["ind"] | {"btc_close": btc.get("close"), "btc_ma20": btc.get("ma20")}
                entry = exit_ = False
                bar_ts = cur.strftime(candles.TS_FMT)
                if st["completed"] is not None:
                    entry, exit_ = live.signal(st["completed"], bar_ts, price)
                    view["signal"] = {"bar": bar_ts, "entry": entry, "exit": exit_}
                if market in live.MARKETS and not entry and live.above_rising_ma5(ind, price):  # 선진입 후보일 때만 1시간봉 조회
                    for m in dict.fromkeys((live.REGIME_MARKET, market)):
                        self._ensure_hours(m, loop[m], self.markets[m], cur, now)
                    day_open, hour_close = st["hours"] or (None, None)
                    btc_open = (loop[live.REGIME_MARKET]["hours"] or (None,))[0]
                    ind |= {"day_open": day_open, "hour_close": hour_close, "btc_open": btc_open}
                sync = now >= st["next_sync"]
                if sync:
                    st["next_sync"] = now + SYNC_EVERY
                try:
                    # 직전 실패 뒤에는 잠시 쉰다 (같은 거절을 초마다 반복하지 않게). 손절과 전략 대기는 따로
                    events = await asyncio.to_thread(self._tick, market, price, now, entry, exit_, bar_ts,
                                                     now >= st["next_stop"], now >= st["next_order"], sync,
                                                     dict(prices), ind)
                    view["note"] = events[0] if events else None
                    self.last_events = (events + self.last_events)[:10] if events else self.last_events
                except live.OrderBlocked as e:
                    view["note"] = str(e)
                    st["next_order"] = now + ORDER_RETRY
                except (live.OrderFailed, httpx.HTTPError) as e:
                    view["error"] = f"주문 처리 실패, 잠시 뒤 재시도: {upbit.error_message(e)}"
                    # 요청 수 제한이면 3초마다 다시 때려 제한·차단을 늘리지 않게 쉰다: 전략은 Retry-After(최소 10초), 손절은 throttle_pause
                    cause = e if isinstance(e, httpx.HTTPStatusError) else e.__cause__
                    order_wait, stop_wait = ORDER_RETRY, STOP_RETRY
                    if isinstance(cause, httpx.HTTPStatusError) and (pause := live.throttle_pause(cause.response)):
                        retry_after = timedelta(seconds=upbit.throttle_wait(cause.response))
                        order_wait, stop_wait = max(ORDER_RETRY, live.THROTTLE_RETRY, retry_after), max(STOP_RETRY, pause)
                    st["next_order"], st["next_stop"] = now + order_wait, now + stop_wait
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

    async def _ensure_candles(self, market: str, st: dict, view: dict, cur: datetime, now: datetime) -> None:
        """market의 cur 봉 이전 완성 일봉·지표를 st에 채운다 (봉이 바뀌면 새로). 실패하면 CANDLE_RETRY 뒤 재시도."""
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

    def _ensure_hours(self, market: str, st: dict, view: dict, cur: datetime, now: datetime) -> None:
        """st["hours"] = (당일 시가, 직전 1시간봉 종가). 시간이 바뀌면 새로. 첫 1시간봉이 끝나기 전이나 조회 전·실패면 None.
        조회는 백그라운드로: 느린 응답이 틱 루프(전 종목 손절)를 붙잡지 않게."""
        hour = candles.floor_time(now, HOUR)
        if st["hour_task"] and not st["hour_task"].done():
            return
        if hour != st["hour"]:
            st["hours"], st["hour"], st["next_hour"] = None, hour, now
        if hour != cur and st["hours"] is None and now >= st["next_hour"]:
            st["next_hour"] = now + HOUR_RETRY
            st["hour_task"] = asyncio.create_task(self._load_hours(market, st, view, cur, hour))

    async def _load_hours(self, market: str, st: dict, view: dict, cur: datetime, hour: datetime) -> None:
        try:
            xs = await asyncio.to_thread(self.hour_loader, market, cur, hour)
            if not xs or (xs[0].ts, xs[-1].ts) != (cur.strftime(candles.TS_FMT), (hour - HOUR).strftime(candles.TS_FMT)):
                raise ValueError("당일 첫 봉 또는 직전 봉이 아직 없음")
            st["hours"] = xs[0].open, xs[-1].close
            if (view["error"] or "").startswith(HOUR_ERROR):  # 주문 오류 등 다른 메시지는 지우지 않는다
                view["error"] = None
        except Exception as e:
            view["error"] = view["error"] or f"{HOUR_ERROR}: {e}"

    def _tick(self, market: str, price: float, now: datetime, entry: bool, exit_: bool, bar_ts: str,
              stop_ok: bool, strategy_ok: bool, sync: bool, prices: dict[str, float],
              ind: dict | None = None) -> list[str]:
        with closing(db.connect()) as conn:
            t = live.Trader(conn, self.broker, market=market)
            if sync and t.position() and t.enabled() and not t.killed():
                try:
                    t.sync_position()
                except Exception as e:  # 잔고 맞춤 실패로 이번 틱의 손절 판단을 건너뛰면 안 된다 (SYNC_EVERY 뒤 다시)
                    log.warning("%s 잔고 맞춤 실패: %s", market, upbit.error_message(e))
            events = t.on_tick(price, now, entry, exit_, bar_ts, stop_ok, strategy_ok, prices, ind)
            if sync and t.enabled() and not t.killed():
                # 손절 판단 뒤에, 어떤 실패도 삼킨다: 드로다운 갱신 때문에 손절이 늦거나 루프가 죽으면 안 된다 (매수 직전 재확인)
                try:
                    t.update_drawdown(prices | {market: price}, now)
                except Exception as e:
                    log.warning("드로다운 갱신 실패: %s", e)
            return events
