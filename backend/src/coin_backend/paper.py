"""페이퍼 트레이딩: 가상 계좌·가상 체결·리스크 규칙. 네트워크를 쓰지 않는다 — 단위 테스트 대상.

실주문 코드는 없다. 모든 체결은 trades(is_paper=1)에 기록만 한다.

- 가상 체결: 현재가에 슬리피지(불리한 방향)를 적용한 가격, 수수료 0.05%. 백테스트 엔진과 같은 식.
- 원화 잔고는 따로 저장하지 않고 계좌 시작(paper_initial_krw 최신 행의 시각) 이후 페이퍼 체결로 계산한다.
- 단일 포지션: 한 번에 한 종목만 보유한다 (positions 테이블은 페이퍼 계좌 전용).
- 리스크 규칙이 전략보다 먼저다. 틱마다 순서: 킬 스위치 → 오늘 중단 여부 → 손절 → 일일 손실 한도 → 전략.
"""

import json
import sqlite3
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from zoneinfo import ZoneInfo

from coin_backend import backtest, db
from coin_backend.backtest import MIN_ORDER_KRW, Candle
from coin_backend.pnl import FEE_RATE, realized_pnl

KST = ZoneInfo("Asia/Seoul")
CONFIG_KEY = "paper_config"
INITIAL_KEY = "paper_initial_krw"
KILL_KEY = "paper_kill_switch"  # "1"이면 긴급 정지 상태: 해제 전까지 엔진 시작 불가
HALT_KEY = "paper_halted_date"  # 일일 손실 한도에 닿은 KST 날짜: 그날은 매매 중단
RUNNING_KEY = "paper_engine_running"  # 서버 재시작 시 엔진 자동 재개 여부
DEFAULT_INITIAL = 1_000_000
STOP_LOSS_PREFIX = "손절"  # 손절 체결 사유 접두어 (같은 봉 재진입 차단에 쓴다)


@dataclass
class Config:
    strategy: str = "ma_cross"
    params: dict[str, float] = field(default_factory=lambda: {"short": 5, "long": 20})
    market: str = "KRW-BTC"
    unit: str = "day"  # 'day' | 'hour' — 전략 판단 봉
    stop_loss_pct: float = 3.0  # 0이면 끔
    daily_loss_limit_pct: float = 5.0  # 00시 총자산 대비. 0이면 끔
    slippage_pct: float = 0.05
    position_pct: float = 100.0  # 매수 시 원화 잔고 중 투입 비율


def load_config(conn: sqlite3.Connection) -> Config:
    raw = db.get_setting(conn, CONFIG_KEY)
    known = {f.name for f in fields(Config)}
    return Config(**{k: v for k, v in json.loads(raw).items() if k in known}) if raw else Config()


def save_config(conn: sqlite3.Connection, cfg: Config) -> None:
    db.set_setting(conn, CONFIG_KEY, json.dumps(asdict(cfg)))


def account(conn: sqlite3.Connection) -> tuple[float, str]:
    """(가상 원금, 계좌 시작 시각 UTC ISO). 처음이면 기본 원금으로 계좌를 연다."""
    row = conn.execute("SELECT value, changed_at FROM settings WHERE key=? ORDER BY id DESC LIMIT 1",
                       (INITIAL_KEY,)).fetchone()
    if row is None:
        db.set_setting(conn, INITIAL_KEY, str(DEFAULT_INITIAL))
        return account(conn)
    return float(row["value"]), row["changed_at"]


def kst_date(now: datetime) -> str:
    return now.astimezone(KST).date().isoformat()


def signal(cfg: Config, completed: list[Candle], bar_ts: str, bar_open: float, price: float) -> tuple[bool, bool]:
    """(매수 신호, 매도 신호) — 지금 진행 중인 봉 기준. 백테스트와 같은 signals()를 쓴다.
    진행 중인 봉은 시가=bar_open, 고가·저가·종가=현재가로 둔다 (지표 전략은 완성된 봉만 보고,
    변동성 돌파는 '현재가 ≥ 목표가'로 판단)."""
    c = completed + [Candle(bar_ts, bar_open, max(bar_open, price), min(bar_open, price), price)]
    entry, exit_, _ = backtest.signals(cfg.strategy, c, cfg.params)
    return entry[-1] is not None, exit_[-1] is not None


class Trader:
    """페이퍼 계좌 하나. 상태는 전부 DB에 있으므로 언제 새로 만들어도 같은 상태로 복원된다."""

    def __init__(self, conn: sqlite3.Connection, cfg: Config | None = None, fee_rate: float = FEE_RATE):
        self.conn, self.fee = conn, fee_rate
        self.cfg = cfg or load_config(conn)
        self.initial, self.started_at = account(conn)
        self._snap: sqlite3.Row | None = None  # 오늘 스냅샷 캐시 (틱마다 쓰지 않게)

    # ---- 조회 ----

    def position(self) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM positions LIMIT 1").fetchone()

    def cash(self) -> float:
        flow = self.conn.execute(
            "SELECT COALESCE(SUM(CASE side WHEN 'buy' THEN -(price*quantity+fee) ELSE price*quantity-fee END), 0) "
            "FROM trades WHERE is_paper=1 AND executed_at>=?", (self.started_at,)).fetchone()[0]
        return self.initial + flow

    def total(self, price: float | None) -> float:
        """원화 + 보유 수량 × 현재가 (현재가를 모르면 평단으로 평가)."""
        pos = self.position()
        return self.cash() + (pos["quantity"] * (price or pos["avg_buy_price"]) if pos else 0)

    def unrealized(self, price: float | None) -> float:
        pos = self.position()
        if not pos or not price:
            return 0.0
        return pos["quantity"] * (price - pos["avg_buy_price"]) - pos["quantity"] * price * self.fee

    def realized(self) -> float:
        return self.conn.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM trades WHERE is_paper=1 AND executed_at>=?",
                                 (self.started_at,)).fetchone()[0]

    def killed(self) -> bool:
        return db.get_setting(self.conn, KILL_KEY) == "1"

    def halted(self, now: datetime) -> bool:
        return db.get_setting(self.conn, HALT_KEY) == kst_date(now)

    # ---- 가상 체결 ----

    def buy(self, price: float, now: datetime, reason: str) -> bool:
        if self.position():
            return False
        budget = self.cash() * self.cfg.position_pct / 100
        if budget < MIN_ORDER_KRW:
            return False
        fill = price * (1 + self.cfg.slippage_pct / 100)
        qty = budget / (fill * (1 + self.fee))
        ts = now.isoformat()
        self.conn.execute("INSERT INTO trades(executed_at, market, side, price, quantity, fee, reason, is_paper) "
                          "VALUES (?,?,'buy',?,?,?,?,1)", (ts, self.cfg.market, fill, qty, qty * fill * self.fee, reason))
        self.conn.execute("INSERT INTO positions(market, quantity, avg_buy_price, entered_at) VALUES (?,?,?,?)",
                          (self.cfg.market, qty, fill, ts))
        self.conn.commit()
        return True

    def sell(self, price: float, now: datetime, reason: str) -> bool:
        pos = self.position()
        if not pos:
            return False
        fill = price * (1 - self.cfg.slippage_pct / 100)
        qty = pos["quantity"]
        pnl = realized_pnl(qty, fill, pos["avg_buy_price"], self.fee)
        self.conn.execute("INSERT INTO trades(executed_at, market, side, price, quantity, fee, realized_pnl, reason, "
                          "is_paper) VALUES (?,?,'sell',?,?,?,?,?,1)",
                          (now.isoformat(), pos["market"], fill, qty, qty * fill * self.fee, pnl, reason))
        self.conn.execute("DELETE FROM positions WHERE market=?", (pos["market"],))
        self.conn.commit()
        return True

    # ---- 스냅샷 ----

    def snapshot(self, price: float | None, now: datetime) -> sqlite3.Row:
        """오늘(KST) 첫 호출 때 총자산을 남긴다. 엔진이 켜져 있으면 자정 직후 첫 틱이 그 시점이다."""
        date = kst_date(now)
        if self._snap is not None and self._snap["date"] == date:
            return self._snap
        self.conn.execute(
            "INSERT OR IGNORE INTO daily_snapshots(date, is_paper, total_asset, krw, unrealized_pnl, created_at) "
            "VALUES (?,1,?,?,?,?)", (date, self.total(price), self.cash(), self.unrealized(price), now.isoformat()))
        self.conn.commit()
        self._snap = self.conn.execute("SELECT * FROM daily_snapshots WHERE date=? AND is_paper=1", (date,)).fetchone()
        return self._snap

    # ---- 틱 처리 ----

    def _entry_blocked(self, bar_start: str) -> bool:
        """이번 봉에 이미 샀거나 손절했으면 같은 봉에서 다시 사지 않는다 (백테스트와 같은 규칙)."""
        return self.conn.execute(
            "SELECT 1 FROM trades WHERE is_paper=1 AND executed_at>=? AND (side='buy' OR reason LIKE ?) LIMIT 1",
            (max(bar_start, self.started_at), STOP_LOSS_PREFIX + "%")).fetchone() is not None

    def on_tick(self, price: float, now: datetime, entry: bool, exit_: bool, bar_start: datetime) -> list[str]:
        """현재가 한 번 처리. 일어난 체결 사유 목록을 돌려준다."""
        snap = self.snapshot(price, now)
        if self.killed() or self.halted(now):
            return []
        done: list[str] = []

        def sell(reason):
            if self.sell(price, now, reason):
                done.append(reason)

        pos = self.position()
        sl = self.cfg.stop_loss_pct
        if pos and sl and price <= pos["avg_buy_price"] * (1 - sl / 100):
            sell(f"{STOP_LOSS_PREFIX} -{sl:g}% 도달 (매수가 {pos['avg_buy_price']:,.0f}원 → 현재가 {price:,.0f}원)")

        lim = self.cfg.daily_loss_limit_pct
        change = self.total(price) / snap["total_asset"] - 1
        if lim and change <= -lim / 100:
            sell(f"일일 손실 한도 -{lim:g}% 도달 (오늘 {change * 100:.2f}%) — 전량 매도, 오늘 매매 중단")
            db.set_setting(self.conn, HALT_KEY, kst_date(now))
            db.add_log(self.conn, "warning", f"일일 손실 한도 도달 ({change * 100:.2f}%) — 오늘 매매 중단")
            return done

        name = backtest.STRATEGIES[self.cfg.strategy]["name"]
        bar_ts = bar_start.isoformat()
        pos = self.position()
        if pos and exit_ and pos["entered_at"] < bar_ts:
            sell(f"{name} 매도 신호")
        elif not pos and entry and not self._entry_blocked(bar_ts):
            reason = f"{name} 매수 신호"
            if self.buy(price, now, reason):
                done.append(reason)
        return done

    def kill(self, price: float | None, now: datetime) -> bool:
        """긴급 정지: 정지 상태를 먼저 기록하고, 현재가를 알면 보유분을 전량 매도한다. 매도했으면 True."""
        db.set_setting(self.conn, KILL_KEY, "1")
        db.add_log(self.conn, "warning", "긴급 정지(킬 스위치) 발동")
        return bool(price) and self.sell(price, now, "긴급 정지(킬 스위치) — 전량 매도")
