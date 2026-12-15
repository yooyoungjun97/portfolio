"""과거 캔들 수집·캐시 (candles 테이블). 업비트 공개 시세 API만 쓴다."""

import sqlite3
import time
from datetime import UTC, datetime, timedelta

from coin_backend import upbit
from coin_backend.backtest import Candle

# 우리 단위 -> (업비트 캔들 단위, 캔들 길이). 일봉은 UTC 00:00(KST 09:00)에 시작한다.
UNITS = {"day": ("days", timedelta(days=1)), "hour": ("60", timedelta(hours=1))}
PAGE = 200  # 업비트 캔들 1회 최대 개수
TS_FMT = "%Y-%m-%dT%H:%M:%S"


def floor_time(dt: datetime, step: timedelta) -> datetime:
    s = step.total_seconds()
    return datetime.fromtimestamp(dt.timestamp() // s * s, UTC)


def load(conn: sqlite3.Connection, market: str, unit: str, start: datetime, end: datetime,
         now: datetime | None = None) -> list[Candle]:
    """[start, end) 구간의 완성된 캔들(오래된 순). 캐시에 빠진 게 있으면 업비트에서 받아 채운다."""
    upbit_unit, step = UNITS[unit]
    start = floor_time(start, step)
    end = min(end, floor_time(now or datetime.now(UTC), step))  # 진행 중인 캔들은 제외
    if end <= start:
        return []
    a, b = start.strftime(TS_FMT), end.strftime(TS_FMT)
    cached = conn.execute("SELECT COUNT(*) FROM candles WHERE market=? AND unit=? AND ts>=? AND ts<?",
                          (market, unit, a, b)).fetchone()[0]
    # 업비트는 거래 없는 캔들을 주지 않는다. 빈 봉은 채우지 않고 건너뛴다 (지표 기간이 그만큼 길어짐)
    # shortcut: 거래 없는 캔들이나 상장 전 구간이 있으면 매번 다시 받는다. 잦아지면 받아 본 구간을 따로 기록
    if cached < (end - start) / step:
        _fetch(conn, market, unit, upbit_unit, a, end)
    rows = conn.execute("SELECT ts, open, high, low, close FROM candles WHERE market=? AND unit=? AND ts>=? AND ts<? "
                        "ORDER BY ts", (market, unit, a, b)).fetchall()
    return [Candle(*r) for r in rows]


def _fetch(conn, market, unit, upbit_unit, a: str, end: datetime) -> None:
    b, to = end.strftime(TS_FMT), end
    while True:
        batch = upbit.get_candles(market, upbit_unit, count=PAGE, to=to.strftime(TS_FMT) + "Z")
        conn.executemany(
            "INSERT OR REPLACE INTO candles(market, unit, ts, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?,?)",
            [(market, unit, c["candle_date_time_utc"], c["opening_price"], c["high_price"], c["low_price"],
              c["trade_price"], c["candle_acc_trade_volume"])
             for c in batch if a <= c["candle_date_time_utc"] < b])
        conn.commit()
        if not batch:  # 상장 이전 (거래 없는 캔들은 빠지므로 200개 미만이어도 끝이 아니다)
            return
        oldest = min(c["candle_date_time_utc"] for c in batch)
        if oldest <= a:
            return
        to = datetime.strptime(oldest, TS_FMT).replace(tzinfo=UTC)
        time.sleep(0.12)  # 시세 조회 제한: 초당 10회
