"""SQLite 스키마 (제안서 7장)."""

import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

DB_PATH = Path(os.getenv("DB_PATH", Path(__file__).resolve().parents[2] / "data" / "coin.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id            INTEGER PRIMARY KEY,
    executed_at   TEXT NOT NULL,              -- ISO8601 (UTC)
    market        TEXT NOT NULL,              -- 예: KRW-BTC
    side          TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    price         REAL NOT NULL,
    quantity      REAL NOT NULL,
    fee           REAL NOT NULL DEFAULT 0,
    realized_pnl  REAL,                       -- 매도일 때만
    reason        TEXT,                       -- 매매 이유
    is_paper      INTEGER NOT NULL DEFAULT 1, -- 1=페이퍼, 0=실거래
    detail        TEXT                        -- 신호 근거 JSON (MA·변동성·비중·손절 기준)
);
CREATE TABLE IF NOT EXISTS positions (
    market        TEXT PRIMARY KEY,
    quantity      REAL NOT NULL,
    avg_buy_price REAL NOT NULL,
    entered_at    TEXT NOT NULL,
    stop_price    REAL                        -- ATR 손절가 (진입 때 고정). NULL이면 고정 % 손절
);
CREATE TABLE IF NOT EXISTS daily_snapshots (
    date             TEXT NOT NULL,           -- KST 날짜 YYYY-MM-DD
    is_paper         INTEGER NOT NULL,        -- 0=실계좌 (1=페이퍼는 현재 미사용)
    total_asset      REAL NOT NULL,
    krw              REAL NOT NULL,
    unrealized_pnl   REAL NOT NULL,
    created_at       TEXT NOT NULL,
    PRIMARY KEY (date, is_paper)
);
-- 설정과 변경 이력을 한 테이블에: 키별 최신 행이 현재 값
CREATE TABLE IF NOT EXISTS settings (
    id         INTEGER PRIMARY KEY,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_settings_key ON settings(key, id);
CREATE TABLE IF NOT EXISTS logs (
    id         INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    level      TEXT NOT NULL,
    message    TEXT NOT NULL
);
-- 백테스트용 과거 캔들 캐시. unit: 'day' | 'hour'
CREATE TABLE IF NOT EXISTS candles (
    market TEXT NOT NULL,
    unit   TEXT NOT NULL,
    ts     TEXT NOT NULL,                     -- 캔들 시작 시각 UTC (YYYY-MM-DDTHH:MM:SS)
    open   REAL NOT NULL,
    high   REAL NOT NULL,
    low    REAL NOT NULL,
    close  REAL NOT NULL,
    volume REAL NOT NULL,
    PRIMARY KEY (market, unit, ts)
);
"""


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn: sqlite3.Connection) -> None:
    """옛 DB에 새 열을 붙인다. 3단계까지의 daily_snapshots(date만 PK, 실계좌 전용)에는 is_paper를 붙인다."""
    for table, col, typ in (("trades", "detail", "TEXT"), ("positions", "stop_price", "REAL")):
        if col not in _cols(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            conn.commit()
    cols = _cols(conn, "daily_snapshots")
    if "is_paper" in cols:
        return
    conn.executescript(
        "BEGIN; ALTER TABLE daily_snapshots RENAME TO daily_snapshots_v1;"
        + SCHEMA  # 새 daily_snapshots 생성 (나머지는 IF NOT EXISTS라 그대로)
        + "INSERT INTO daily_snapshots SELECT date, 0, total_asset, krw, unrealized_pnl, created_at FROM daily_snapshots_v1;"
        "DROP TABLE daily_snapshots_v1; COMMIT;"  # 중간에 죽어도 반쯤 옮겨진 상태로 남지 않게
    )


def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str, commit: bool = True) -> None:
    """commit=False면 호출한 쪽의 트랜잭션에 묶는다 (다른 변경과 함께 커밋·롤백)."""
    conn.execute("INSERT INTO settings(key, value, changed_at) VALUES (?,?,?)",
                 (key, value, datetime.now(UTC).isoformat()))
    if commit:
        conn.commit()


def add_log(conn: sqlite3.Connection, level: str, message: str) -> None:
    conn.execute("INSERT INTO logs(created_at, level, message) VALUES (?,?,?)",
                 (datetime.now(UTC).isoformat(), level, message))
    conn.commit()
