"""실거래 매매 규칙과 주문 안전장치. 네트워크는 broker(기본 upbit 모듈)로만 — 테스트는 가짜 broker를 넣는다.

확정 규칙 (운영자 결정):
- 종목 KRW-BTC·ETH·SOL·XRP 4종목 분산 동시 보유 (split4, 운영자 결정 2026-12-17). 종목마다 따로 판단한다: 일봉(KST 09:00 시작), 5일선이 20일선을 상향 돌파한 다음 봉부터
  시장가 매수 (보유 중이면 추가 매수 없음), 하향 돌파한 다음 봉에 전량 시장가 매도.
- 손절: 종목별 매수 체결 평균가 대비 -3%에 닿으면 즉시 그 종목 전량 시장가 매도 (실시간 시세).
- 일일 손실 한도는 계좌 전체 기준: 오늘(KST) 전 종목 실현 + 미실현 변화가 운용 자금의 -5%에 닿으면
  그날 모든 종목의 신규 매수·전략 매도 중단 (손절만 유지).
- 분산 보유: 종목마다 슬롯 하나 (종목당 포지션 최대 1개 → 동시 최대 4개). 매수 금액 = 계좌 자산 × 1/4 × 변동성 비중.
  계좌 자산 = 원화(대기 포함) + 봇 포지션 평가액, '고정' 모드면 min(자산, trade_budget_krw). 사용 가능 원화의 99.9%도 넘지 않는다.
  (scripts/method_backtest.py split4와 같은 규칙)
- 최소 주문 5,000원 미만은 주문하지 않는다.

안전장치:
- 실거래 활성화(live_enabled)는 기본 꺼짐, 킬 스위치가 걸리면 모든 종목에서 어떤 주문도 나가지 않는다. 주문 직전 DB에서 다시 읽는다.
- 주문 직전 잔고 재조회 + 상한 재확인, /v1/orders/test 검증 후 실주문.
- 중복 주문 방지: (1) 신호가 난 봉을 기록해 같은 신호로 두 번 사지/팔지 않는다 (2) 결과를 모르는 주문(pending)이 있으면
  확인될 때까지 그 종목은 새 주문을, 다른 종목은 새 매수를 내지 않는다 (원화 잔고·계좌 자산이 확정되지 않음)
  (3) 주문마다 새 identifier를 붙여 재시작 후 identifier로 결과를 찾는다. (1)(2)는 종목별 설정 키에 저장한다.
- 출금·주문 취소 API는 없다.

NOT 단기 슬롯 (운영자 승인 2026-12-17, split4와 별개):
- KRW-NOT이 업비트에서 실제 거래가 시작되면(엔진이 확인) 계좌 자산의 5%로 한 번 시장가 매수. 거래 시작 전엔 주문 없음.
- 매수 체결가 대비 +5% 익절, -3% 손절 (실시간). 어느 쪽이든 체결되면 슬롯 종료, 재매수 없음.
- 거래 시작을 처음 확인한 뒤 1시간 안에 매수 주문을 못 내면(한도·원화 부족 등) 나중에 사지 않고 '만료'로 종료.
- 5% 금액이 손절 때도 팔 수 있는 최소 매수(약 5,207원 = 최소 주문 5,000원 ÷ 0.97 + 1%)보다 작으면 그 금액으로 올려서 산다
  (운영자 승인 2026-12-17. 정확히 5,000원이면 -3% 손절가에서 최소 주문 미만이라 팔 수 없다).
- 상장 초기 시장가 주문 제한 대응: 시장가 매수·매도가 거절(4xx, 주문 생성 안 됨)되면 현재가 지정가 FOK로 다시 낸다.
  FOK = 전량 즉시 체결 아니면 업비트가 취소 → 걸린 주문이 다른 종목 주문을 막지 않고(취소 API 없음),
  일부 체결로 5,000원 미만 잔량(팔 수 없음)이 생기지 않는다.
  지정가 매수가 미체결로 끝나면 대기로 돌아가 매수 기한(1시간) 안에서 다시 시도, 매도 미체결은 다음 틱에 다시 시도.
- 킬 스위치·활성화·미확인 주문·일일 손실 한도·드로다운 가드를 split4와 공유하고, 이 포지션도 계좌 손익·자산에 들어간다.
"""

import json
import sqlite3
import threading
import time as clock
import uuid
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from math import ceil, floor
from zoneinfo import ZoneInfo

import httpx

from coin_backend import db, upbit
from coin_backend.backtest import MAX_STOP_PCT, MIN_ORDER_KRW, TREND_MA, Candle, atr, daily_vol, signals, sma, vol_weight
from coin_backend.pnl import FEE_RATE, realized_pnl

KST = ZoneInfo("Asia/Seoul")
MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP")  # 종목마다 계좌 자산의 1/len(MARKETS) 슬롯
SPOT_MARKET = "KRW-NOT"  # 단기 슬롯 (위 docstring)
ALL_MARKETS = MARKETS + (SPOT_MARKET,)  # 포지션·미확인 주문·계좌 손익은 전 슬롯 기준
SPOT_PCT, SPOT_TAKE_PCT, SPOT_STOP_PCT = 5.0, 5.0, 3.0
SPOT_BUY_WINDOW = timedelta(hours=1)  # 거래 시작 확인 후 이 안에 못 사면(한도·원화 부족·엔진 꺼짐) 사지 않고 종료
UNIT = "day"
MA_PARAMS = {"short": 5, "long": 20}
ALL_IN_RATIO = 0.999  # 매수는 사용 가능 원화의 99.9%까지 (수수료 0.05% 여유)

ENABLED_KEY = "live_enabled"  # "1"일 때만 주문. 대시보드에서 확인 후 켠다
KILL_KEY = "live_kill_switch"  # "1"이면 엔진 중단, 해제 전까지 주문 금지
CONFIG_KEY = "live_config"
# 종목별 키: f"{키}:{종목}" (예: live_pending_order:KRW-ETH)
BUY_BAR_KEY = "live_buy_signal_bar"  # 매수 주문을 낸 신호 봉 (같은 신호로 다시 사지 않는다)
SELL_BAR_KEY = "live_sell_signal_bar"
PENDING_KEY = "live_pending_order"  # 결과 확인 전 주문 {"identifier", "side", "reason", "body"}
# 계좌 전체 키
HALT_KEY = "live_halted_date"  # 일일 손실 한도에 닿은 KST 날짜
DAY_BASE_KEY = "live_day_base"  # {"date", "unrealized": {종목: 값}, "capital"} — 그날 기준값
SPOT_KEY = "live_spot_slot"  # key(SPOT_KEY, 종목): ""=대기, "bought"=시장가 매수 주문 보냄(재매수 없음),
# "limit"=지정가 FOK 매수 접수됨(미체결이면 대기로), "skipped"=금액 미달(옛 기록), "expired"
SPOT_OPEN_KEY = "live_spot_opened_at"  # key(…, 종목): 거래 시작을 처음 확인한 시각 (매수 기한 기준)
SPOT_DONE = ("closed", "skipped", "expired", "unfilled")  # 끝난 슬롯 상태
DRAWDOWN_KEY = "live_drawdown"  # {"peak", "equity", "at", "halted"} — 계좌 고점 대비 낙폭 킬스위치. ""=고점 새로 잡음
CONFIRM_PHRASE = "실거래 시작"
STOP_LOSS_PREFIX = "손절"
ORDER_WAIT = (0.3, 0.5, 1.0, 1.5, 2.0)  # 시장가 주문 체결 확인 재조회 간격(초)
UNKNOWN_ORDER_GRACE_SEC = 300  # 결과 모르는 주문이 조회에 404면, 이 시간이 지나야 '생성 안 됨'으로 본다
# 주문·결과 기록은 한 번에 하나만: 엔진 스레드와 긴급 정지 요청이 같은 주문을 두 번 기록하거나,
# 긴급 정지 중에 주문이 나가는 경합을 막는다 (서버 프로세스 하나 기준)
ORDER_LOCK = threading.RLock()


@dataclass
class Config:
    budget_mode: str = "all"  # 'all' = 계좌 자산 전체를 4등분, 'fixed' = min(자산, trade_budget_krw)를 4등분
    trade_budget_krw: float = 50_000
    stop_loss_pct: float = 3.0
    daily_loss_limit_pct: float = 5.0
    # 개선 옵션 (전부 기본 꺼짐 — 켜는 건 운영자 확인 후. 근거는 README '개선 옵션')
    vol_sizing: bool = False  # 매수 비중 = 목표 변동성 / 최근 20일 변동성 (하한~100%, 슬롯 예산에 곱함)
    target_vol_pct: float = 40.0  # 연율 %
    min_weight_pct: float = 25.0
    stop_mode: str = "fixed"  # 'fixed' = 매수가 -stop_loss_pct%, 'atr' = 매수가 - atr_mult × ATR(14)
    atr_mult: float = 2.0
    trend_filter: bool = False  # 전일 종가 < MA200 이면 매수 신호 무시
    drawdown_guard: bool = False  # 계좌 자산이 고점 대비 drawdown_limit_pct% 떨어지면 신규 매수 중단 (손절·매도는 계속)
    drawdown_limit_pct: float = 10.0


def key(base: str, market: str) -> str:
    return f"{base}:{market}"


def migrate_legacy_keys(conn: sqlite3.Connection) -> None:
    """KRW-BTC 단일 종목 시절의 키(접미사 없음)를 KRW-BTC 키로 옮긴다. 미확인 주문 기록을 잃지 않기 위해."""
    for base in (BUY_BAR_KEY, SELL_BAR_KEY, PENDING_KEY):
        old = db.get_setting(conn, base)
        if old is not None:
            if db.get_setting(conn, key(base, "KRW-BTC")) in (None, ""):
                db.set_setting(conn, key(base, "KRW-BTC"), old)
            elif old:
                db.add_log(conn, "error", f"[실거래] 옛 설정 {base}={old} 를 옮기지 못함 (새 키에 값이 있음) "
                                          "— 업비트 주문 내역을 직접 확인하세요")
            conn.execute("DELETE FROM settings WHERE key=?", (base,))
            conn.commit()
    # 옛 일일 기준값 {"unrealized": 숫자}는 KRW-BTC 것 — 형식만 바꿔 그날 손실 기준을 유지한다
    raw = db.get_setting(conn, DAY_BASE_KEY)
    if raw and isinstance((base_ := json.loads(raw)).get("unrealized"), (int, float)):
        base_["unrealized"] = {"KRW-BTC": base_["unrealized"]}
        db.set_setting(conn, DAY_BASE_KEY, json.dumps(base_))


class OrderBlocked(Exception):
    """안전장치 때문에 주문을 내지 않음 (오류 아님)."""


class OrderFailed(Exception):
    """업비트가 주문을 거절했거나 주문 테스트가 실패함 — 주문은 생성되지 않았다."""


def load_config(conn: sqlite3.Connection) -> Config:
    raw = db.get_setting(conn, CONFIG_KEY)
    known = {f.name for f in fields(Config)}
    return Config(**{k: v for k, v in json.loads(raw).items() if k in known}) if raw else Config()


def save_config(conn: sqlite3.Connection, cfg: Config) -> None:
    db.set_setting(conn, CONFIG_KEY, json.dumps(asdict(cfg)))


def kst_date(now: datetime) -> str:
    return now.astimezone(KST).date().isoformat()


def kst_midnight_utc(now: datetime) -> str:
    return now.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC).isoformat()


def signal(completed: list[Candle], bar_ts: str, price: float) -> tuple[bool, bool]:
    """(매수, 매도) 신호 — 진행 중인 봉 기준. 백테스트와 같은 signals('ma_cross')로 완성된 봉만 본다:
    봉 i의 신호 = 봉 i-2 → i-1 종가 사이에 단기선(MA_PARAMS)이 장기선을 상향(매수)·하향(매도) 돌파."""
    c = completed + [Candle(bar_ts, price, price, price, price)]
    entry, exit_, _ = signals("ma_cross", c, MA_PARAMS)
    return entry[-1] is not None, exit_[-1] is not None


def indicators(completed: list[Candle]) -> dict:
    """완성된 봉 기준 최신 지표 (백테스트 enhance()가 봉 i 판단에 쓰는 봉 i-1 값과 같다). 데이터가 모자라면 None."""
    closes = [x.close for x in completed]
    last = lambda xs: xs[-1] if xs else None  # noqa: E731
    return {"close": last(closes), "ma_short": last(sma(closes, MA_PARAMS["short"])),
            "ma_long": last(sma(closes, MA_PARAMS["long"])), "ma200": last(sma(closes, TREND_MA)),
            "vol20": last(daily_vol(closes)), "atr14": last(atr(completed))}


def slot_budget(cfg: Config, equity: float) -> float:
    """종목 하나에 넣을 수 있는 최대 원화 = 운용 자산 ÷ 종목 수. 운용 자산 = 계좌 자산 (고정 모드면 상한까지)."""
    base = min(equity, cfg.trade_budget_krw) if cfg.budget_mode == "fixed" else equity
    return base / len(MARKETS)


def min_buy_krw(cfg: Config) -> int:
    """손절가까지 내려가도 최소 주문(5,000원) 이상으로 팔 수 있는 매수 금액 (+1% 여유: 수수료·슬리피지)."""
    dist = MAX_STOP_PCT if cfg.stop_mode == "atr" else cfg.stop_loss_pct
    return ceil(MIN_ORDER_KRW / (1 - dist / 100) * 1.01)


def buy_amount(cfg: Config, krw_available: float, equity: float, weight: float = 1.0) -> int:
    """이번 매수에 쓸 원화(정수) = 슬롯 예산 × weight(변동성 비중, 0~1). 사용 가능 원화의 99.9%를 넘지 않는다."""
    return max(0, floor(min(slot_budget(cfg, equity) * min(max(weight, 0.0), 1.0), krw_available * ALL_IN_RATIO)))


def fmt_price(p: float) -> str:
    """지정가 문자열. 현재가는 실제 체결가라 호가 단위에 맞는다 (지수 표기 없이)."""
    return format(Decimal(str(p)).normalize(), "f")


def fmt_volume(v: float) -> str:
    """수량을 소수 8자리로 내림 (잔고보다 많이 팔지 않게)."""
    return str(Decimal(str(v)).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN))


class Trader:
    """실거래 계좌에서 한 종목의 봇 몫. 상태는 DB(settings·positions·trades)에 있으므로 재시작해도 그대로다.
    positions의 종목 행 = 이 봇이 산 수량 (운영자가 직접 산 코인은 건드리지 않는다).
    킬 스위치·활성화·일일 손실 한도는 계좌 전체 공통이다."""

    def __init__(self, conn: sqlite3.Connection, broker=upbit, sleep=clock.sleep, market: str = MARKETS[0]):
        if market not in ALL_MARKETS:
            raise ValueError(f"지원하지 않는 종목: {market}")
        self.conn, self.broker, self.sleep, self.market = conn, broker, sleep, market
        self.coin = market.split("-")[1]
        self.cfg = load_config(conn)

    # ---- 상태 ----

    def enabled(self) -> bool:
        return db.get_setting(self.conn, ENABLED_KEY) == "1"

    def killed(self) -> bool:
        return db.get_setting(self.conn, KILL_KEY) == "1"

    def halted(self, now: datetime) -> bool:
        return db.get_setting(self.conn, HALT_KEY) == kst_date(now)

    def drawdown(self) -> dict | None:
        raw = db.get_setting(self.conn, DRAWDOWN_KEY)
        return json.loads(raw) if raw else None

    def update_drawdown(self, prices: dict[str, float], now: datetime) -> dict | None:
        """계좌 자산(원화 대기 포함 + 봇 포지션 평가액)으로 고점·낙폭을 갱신한다. 꺼져 있거나 보유 종목 시세를 모르면 그대로.
        한도에 닿으면 halted — 고점 재설정(대시보드) 전까지 신규 매수 금지. 고점·상태가 바뀔 때만 기록한다."""
        if not self.cfg.drawdown_guard:
            return None
        with ORDER_LOCK:  # split4·NOT 두 스레드가 읽고-쓰기를 겹쳐 halted를 덮어쓰지 않게
            return self._update_drawdown(prices, now)

    def _update_drawdown(self, prices: dict[str, float], now: datetime) -> dict | None:
        st = self.drawdown()
        if self.any_pending():  # 체결됐지만 기록 전인 주문이 있으면 원화·포지션이 어긋나 자산을 잘못 잰다
            return st
        pos = self.positions()
        if any(not prices.get(m) for m in pos):
            return st
        _, _, krw_total = self.balances()
        equity = krw_total + sum(p["quantity"] * prices[m] for m, p in pos.items())
        peak = max(st["peak"], equity) if st else equity
        halted = bool(st and st["halted"]) or equity <= peak * (1 - self.cfg.drawdown_limit_pct / 100)
        new = {"peak": peak, "equity": equity, "at": now.isoformat(), "halted": halted}
        if not st or peak != st["peak"] or halted != st["halted"]:
            db.set_setting(self.conn, DRAWDOWN_KEY, json.dumps(new))
            if halted and not (st and st["halted"]):
                self._log("warning", f"드로다운 한도 -{self.cfg.drawdown_limit_pct:g}% 도달 (자산 {equity:,.0f}원 / "
                                     f"고점 {peak:,.0f}원) — 신규 매수 중단, 손절·매도는 계속. 대시보드에서 고점 재설정 시 해제")
        return new

    def stop_price(self, pos: sqlite3.Row) -> float | None:
        """손절가. ATR 모드면 진입 때 고정한 ATR 손절가(없으면 고정 %로 대체). None = 손절 없음."""
        if self.cfg.stop_mode == "atr" and pos["stop_price"]:
            return pos["stop_price"]
        sl = self.cfg.stop_loss_pct
        return pos["avg_buy_price"] * (1 - sl / 100) if sl else None

    def buy_plan(self, ind: dict | None) -> tuple[str | None, dict]:
        """(매수 안 하는 이유 | None, 기록할 근거). 추세 필터·변동성 비중·ATR 손절 거리를 정한다."""
        ind = ind or {}
        meta = {k: ind.get(k) for k in ("close", "ma_short", "ma_long", "ma200", "vol20", "atr14")}
        cfg = self.cfg
        if cfg.trend_filter and (ind.get("ma200") is None or ind["close"] < ind["ma200"]):
            ma200 = "데이터 부족" if ind.get("ma200") is None else f"{ind['ma200']:,.0f}원"
            return f"{self.market} 장기 추세 필터: 전일 종가가 MA{TREND_MA}({ma200}) 아래 — 매수 신호 무시", meta
        meta["weight"] = vol_weight(ind.get("vol20"), cfg.target_vol_pct, cfg.min_weight_pct) if cfg.vol_sizing else 1.0
        meta["stop_mode"] = cfg.stop_mode
        if cfg.stop_mode == "atr" and ind.get("atr14"):
            meta["atr_dist"] = cfg.atr_mult * ind["atr14"]
        return None, meta

    def pending(self, market: str | None = None) -> dict | None:
        raw = db.get_setting(self.conn, key(PENDING_KEY, market or self.market))
        return json.loads(raw) if raw else None

    def any_pending(self) -> bool:
        return any(self.pending(m) for m in ALL_MARKETS)

    def _set_pending(self, value: dict | None) -> None:
        db.set_setting(self.conn, key(PENDING_KEY, self.market), json.dumps(value) if value else "")

    def position(self, market: str | None = None) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM positions WHERE market=?", (market or self.market,)).fetchone()

    def positions(self) -> dict[str, sqlite3.Row]:
        return {m: p for m in ALL_MARKETS if (p := self.position(m))}

    def balances(self) -> tuple[float, float, float]:
        """(사용 가능 원화, 사용 가능 이 종목 코인, 주문 대기 포함 원화)."""
        krw = coin = krw_total = 0.0
        for b in self.broker.get_balances():
            if b["currency"] == "KRW":
                krw, krw_total = float(b["balance"]), float(b["balance"]) + float(b["locked"])
            elif b["currency"] == self.coin:
                coin = float(b["balance"])
        return krw, coin, krw_total

    @staticmethod
    def _unrealized(pos: sqlite3.Row, price: float) -> float:
        return pos["quantity"] * (price - pos["avg_buy_price"]) - pos["quantity"] * price * FEE_RATE

    def unrealized(self, price: float) -> float:
        """이 종목 미실현 손익."""
        pos = self.position()
        return self._unrealized(pos, price) if pos else 0.0

    def unrealized_all(self, prices: dict[str, float]) -> dict[str, float] | None:
        """종목별 미실현 손익. 보유 종목 중 시세를 아직 모르는 것이 있으면 None."""
        out = {}
        for m, pos in self.positions().items():
            if not prices.get(m):
                return None
            out[m] = self._unrealized(pos, prices[m])
        return out

    def today_realized(self, now: datetime) -> float:
        """오늘(KST) 전 종목 실현 손익."""
        return self.conn.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM trades WHERE is_paper=0 "
                                 "AND executed_at>=?", (kst_midnight_utc(now),)).fetchone()[0]

    def day_base(self, prices: dict[str, float], now: datetime) -> dict | None:
        """오늘(KST) 첫 호출 때 계좌 전체 기준값을 남긴다: 종목별 미실현 손익, 운용 자금(일일 손실 한도의 기준).
        보유 종목의 시세를 다 모르면 None (아직 판단하지 않음)."""
        raw = db.get_setting(self.conn, DAY_BASE_KEY)
        base = json.loads(raw) if raw else None
        if base and base["date"] == kst_date(now) and isinstance(base.get("unrealized"), dict):
            return base
        unreal = self.unrealized_all(prices)
        if unreal is None:
            return None
        if self.cfg.budget_mode == "fixed":
            capital = self.cfg.trade_budget_krw
        else:
            _, _, krw_total = self.balances()
            capital = krw_total + sum(p["quantity"] * prices[m] for m, p in self.positions().items())
        base = {"date": kst_date(now), "unrealized": unreal, "capital": capital}
        db.set_setting(self.conn, DAY_BASE_KEY, json.dumps(base))
        return base

    def today_pnl(self, prices: dict[str, float], now: datetime) -> float | None:
        """계좌 전체: 오늘 실현 + Σ(현재 미실현 − 오늘 기준 미실현). 입금은 손익이 아니므로 영향 없음.
        기준 이후 새로 산 종목의 기준 미실현은 0 (매수 수수료만큼 손실로 잡힌다)."""
        base = self.day_base(prices, now)
        unreal = self.unrealized_all(prices)
        if base is None or unreal is None:
            return None
        # 기준 미실현은 오늘 판 종목 것까지 모두 뺀다: 실현 손익엔 진입 이후 전체가 들어가므로 어제까지 몫을 덜어야 한다
        return self.today_realized(now) + sum(unreal.values()) - sum(base["unrealized"].values())

    # ---- 주문 ----

    def _guard(self) -> None:
        # 주문 직전에 DB에서 다시 읽는다: 킬 스위치·비활성화는 다른 요청이 언제든 바꿀 수 있다
        if self.killed():
            raise OrderBlocked("긴급 정지 상태 — 주문 금지")
        if not self.enabled():
            raise OrderBlocked("실거래 비활성화 상태 — 주문 안 함")
        if self.pending():
            raise OrderBlocked(f"{self.market} 결과를 확인하지 못한 이전 주문이 있음 — 확인 전 새 주문 금지")

    def buy(self, now: datetime, reason: str, mark: tuple[str, str] | None = None,
            meta: dict | None = None, prices: dict[str, float] | None = None) -> dict | None:
        """prices = 보유 종목 시세 (계좌 자산 계산용). 보유 종목 시세를 모르면 매수하지 않는다."""
        with ORDER_LOCK:
            self._buy(now, reason, mark, dict(meta or {}), prices or {})
        return self._await_fill(now)  # 잠금 밖에서 기다린다: 다른 종목 손절·긴급 정지가 막히지 않게

    def _buy(self, now: datetime, reason: str, mark: tuple[str, str] | None, meta: dict,
             prices: dict[str, float]) -> None:
        self._guard()
        if self.position():  # 종목당 슬롯 하나: 보유 중이면 추가 매수 없음
            raise OrderBlocked(f"{self.market} 보유 중 — 추가 매수 안 함")
        if self.any_pending():  # 다른 종목 주문 결과를 모르면 원화 잔고·계좌 자산이 확정되지 않는다
            raise OrderBlocked("다른 종목의 주문 결과 확인 대기 — 매수 보류")
        held = self.positions()
        if missing := [m for m in held if not prices.get(m)]:
            raise OrderBlocked(f"{', '.join(missing)} 시세 확인 전 — 계좌 자산을 몰라 {self.market} 매수 보류")
        if (dd := self.update_drawdown(prices, now)) and dd["halted"]:
            raise OrderBlocked(f"드로다운 한도 -{self.cfg.drawdown_limit_pct:g}% 도달 — 신규 매수 중단 (고점 재설정 전까지)")
        krw, _, krw_total = self.balances()  # 주문 직전 잔고 재확인
        equity = krw_total + sum(p["quantity"] * prices[m] for m, p in held.items())
        amount = buy_amount(self.cfg, krw, equity, meta.get("weight", 1.0))
        if amount < (low := min_buy_krw(self.cfg)):  # 그보다 작으면 손절 때 최소 주문 미만이라 못 판다
            raise OrderBlocked(f"{self.market} 매수 가능 금액 {amount:,}원 < 손절 가능 최소 매수 {low:,}원")
        # 상한 재확인 (buy_amount가 지켜도 한 번 더: 이 줄이 마지막 방어선. 고정 모드는 자산 계산과 무관하게 상한/4)
        if amount > krw * ALL_IN_RATIO or amount > slot_budget(self.cfg, equity) or (
                self.cfg.budget_mode == "fixed" and amount > self.cfg.trade_budget_krw / len(MARKETS)):
            raise OrderBlocked(f"{self.market} 매수 금액 {amount:,}원이 상한을 넘음")
        body = {"market": self.market, "side": "bid", "ord_type": "price", "price": str(amount)}
        self._send(body, reason, now, mark, meta | {"amount": amount, "equity": round(equity)})

    def sell(self, price: float, now: datetime, reason: str, mark: tuple[str, str] | None = None,
             meta: dict | None = None, limit_fallback: bool = False) -> dict | None:
        with ORDER_LOCK:
            self._sell(price, now, reason, mark, meta, limit_fallback)
        return self._await_fill(now)

    def _sell(self, price: float, now: datetime, reason: str, mark: tuple[str, str] | None,
              meta: dict | None = None, limit_fallback: bool = False) -> None:
        self._guard()
        pos = self.position()
        if not pos:
            raise OrderBlocked(f"{self.market} 보유 포지션 없음")
        _, coin, _ = self.balances()
        volume = fmt_volume(min(pos["quantity"], coin))  # 봇이 산 수량까지만, 실제 잔고를 넘지 않게
        if float(volume) * price < MIN_ORDER_KRW:
            self.sync_position()  # 직접 팔아 잔고가 없으면 유령 포지션을 정리
            self.drop_dust({self.market: price})  # 팔 수 없는 잔량이 이 종목 슬롯을 영원히 막지 않게
            raise OrderBlocked(f"매도 금액 {float(volume) * price:,.0f}원 < 최소 주문 {MIN_ORDER_KRW:,}원 — 매도 불가")
        body = {"market": self.market, "side": "ask", "ord_type": "market", "volume": volume}
        if limit_fallback:
            self._send_or_limit(body, price, reason, now, mark, mark, meta)
        else:
            self._send(body, reason, now, mark, meta)

    def _send_or_limit(self, body: dict, price: float, reason: str, now: datetime, mark: tuple[str, str] | None,
                       limit_mark: tuple[str, str] | None, meta: dict | None) -> None:
        """시장가로 내고, 거절(OrderFailed = 주문 생성 안 됨)되면 현재가 지정가 FOK로 한 번 더 낸다 (상장 초기 시장가 제한).
        limit_mark는 접수(2xx) 뒤에만 남긴다: 결과 모르는 주문은 mark 그대로(재매수 없음)."""
        try:
            return self._send(body, reason, now, mark, meta)
        except OrderFailed as e:
            first = e
        limit = {"market": self.market, "side": body["side"], "ord_type": "limit", "price": fmt_price(price),
                 "volume": body.get("volume") or fmt_volume(float(body["price"]) / price), "time_in_force": "fok"}
        self._log("warning", f"시장가 주문 거절({first}) — 현재가 {limit['price']}원 지정가(FOK)로 다시 주문")
        self._send(limit, f"{reason} [지정가 FOK {limit['price']}원]", now, mark,
                   (meta or {}) | {"order_type": "limit_fok", "market_rejected": str(first)})
        self._mark(limit_mark)

    def _send(self, body: dict, reason: str, now: datetime, mark: tuple[str, str] | None,
              meta: dict | None = None) -> None:
        try:
            self.broker.test_order(body)  # 형식·주문 가능 여부 검증. 주문은 생성되지 않는다
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 404:  # 404 = 테스트 API 없음 → 실주문에서 검증
                self._log("warning", f"주문 테스트 실패 — 주문 안 함: {upbit.error_message(e)} ({reason})")
                raise OrderFailed(upbit.error_message(e)) from e
        # 마지막 확인: 주문 테스트(네트워크)를 기다리는 사이 긴급 정지·끄기가 눌렸을 수 있다
        if self.killed() or not self.enabled():
            raise OrderBlocked("주문 직전 긴급 정지·비활성화 확인 — 주문 안 함")
        body = body | {"identifier": f"coinbot-{uuid.uuid4()}"}  # 시도마다 새 값 (재사용 불가)
        pending = {"identifier": body["identifier"], "side": body["side"], "reason": reason, "body": body,
                   "sent_at": datetime.now(UTC).isoformat(), "post": "unknown", "uuid": None, "meta": meta}
        # 보내기 전에 기록: 응답을 못 받아도(네트워크·재시작) identifier로 결과를 찾아 중복 주문을 막는다
        self._set_pending(pending)
        try:
            res = self.broker.create_order(body)
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500:  # 4xx = 거절, 주문 생성 안 됨 → 신호도 남겨 두지 않는다 (재시도 가능)
                self._set_pending(None)
                self._log("error", f"주문 거절: {upbit.error_message(e)} ({reason})")
                raise OrderFailed(upbit.error_message(e)) from e
            self._mark(mark)  # 주문이 들어갔을 수 있다 → 같은 신호로 다시 내지 않는다
            self._log("error", f"주문 응답 오류, 결과 확인 대기: {upbit.error_message(e)} ({reason})")
            raise
        except httpx.HTTPError as e:
            self._mark(mark)
            self._log("error", f"주문 응답 없음, 결과 확인 대기: {upbit.error_message(e)} ({reason})")
            raise
        self._mark(mark)
        self._set_pending(pending | {"post": "accepted", "uuid": res.get("uuid")})
        self._log("info", f"주문 접수: {body} ({reason})")

    def _await_fill(self, now: datetime) -> dict | None:
        """접수된 주문의 체결을 잠시 기다려 기록한다. reconcile이 잠금 안에서 pending을 다시 읽으므로 중복 기록 없음."""
        for wait in ORDER_WAIT:
            self.sleep(wait)
            if (result := self.reconcile(now)) is not None or not self.pending():
                return result
        return None  # 아직 체결 중 — 다음 틱에 reconcile

    def _mark(self, mark: tuple[str, str] | None) -> None:
        if mark:
            db.set_setting(self.conn, key(mark[0], self.market), mark[1])

    def reconcile(self, now: datetime | None = None) -> dict | None:
        """결과를 모르는 주문을 조회해 끝났으면 trades·positions에 기록한다. 기록한 trade를 돌려준다.
        잠금 안에서 pending을 다시 읽으므로 같은 주문을 두 번 기록하지 않는다."""
        with ORDER_LOCK:
            p = self.pending()
            if not p:
                return None
            try:
                order = (self.broker.get_order(uuid_=p["uuid"]) if p.get("uuid")
                         else self.broker.get_order(identifier=p["identifier"]))
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:
                    return None
                # 접수 응답을 받았거나 결과를 모르는 주문은 조회 지연일 수 있어 바로 지우지 않는다
                sent = datetime.fromisoformat(p.get("sent_at") or "1970-01-01T00:00:00+00:00")
                if p.get("post") == "accepted" or (now or datetime.now(UTC)) - sent < timedelta(
                        seconds=UNKNOWN_ORDER_GRACE_SEC):
                    return None
                self._set_pending(None)
                self._log("error", f"주문이 {UNKNOWN_ORDER_GRACE_SEC}초 넘게 조회되지 않아 생성 안 됨으로 판단: "
                                   f"{p['reason']} — 업비트 주문 내역을 직접 확인하세요")
                return None
            return self._finish(p, order, now)

    def _finish(self, p: dict, order: dict, now: datetime | None) -> dict | None:
        if order["state"] in ("wait", "watch"):
            return None
        self._set_pending(None)
        return self._record(order, p["reason"], now or datetime.now(UTC), p.get("meta"))

    def _record(self, order: dict, reason: str, now: datetime, meta: dict | None = None) -> dict | None:
        volume = float(order.get("executed_volume") or 0)
        if volume <= 0:
            self._log("warning", f"주문 미체결 종료 (state={order['state']}): {reason}")
            return None
        funds = sum(float(t["funds"]) for t in order.get("trades", []))
        price = funds / volume if funds else float(order.get("price") or 0)
        fee = float(order.get("paid_fee") or 0)
        ts = order.get("created_at") or now.isoformat()
        ts = datetime.fromisoformat(ts).astimezone(UTC).isoformat()
        pos = self.position()
        realized = None
        detail = dict(meta or {})
        if order["side"] == "bid" and "atr_dist" in detail and detail["atr_dist"] < price:
            # ATR 손절가는 체결가 기준으로 진입 때 고정. -20%보다 멀지 않게 (고정 손절 상한과 같음)
            detail["stop_price"] = max(price - detail["atr_dist"], price * (1 - MAX_STOP_PCT / 100))
        elif order["side"] == "bid" and self.market == SPOT_MARKET:
            detail |= {"stop_price": price * (1 - SPOT_STOP_PCT / 100), "take_profit_price": price * (1 + SPOT_TAKE_PCT / 100)}
        elif order["side"] == "bid":
            detail["stop_price"] = price * (1 - self.cfg.stop_loss_pct / 100) if self.cfg.stop_loss_pct else None
        if order["side"] == "bid":
            if pos:  # 정상 흐름에선 없음. 있으면 평단 합산
                qty = pos["quantity"] + volume
                avg = (pos["quantity"] * pos["avg_buy_price"] + funds) / qty
                self.conn.execute("UPDATE positions SET quantity=?, avg_buy_price=? WHERE market=?", (qty, avg, self.market))
            else:
                self.conn.execute("INSERT INTO positions(market, quantity, avg_buy_price, entered_at, stop_price) "
                                  "VALUES (?,?,?,?,?)", (self.market, volume, price, ts,
                                                         detail["stop_price"] if "atr_dist" in detail else None))
        else:
            if pos:
                realized = realized_pnl(volume, price, pos["avg_buy_price"])
                left = pos["quantity"] - volume
                if left * price < 1:  # 1원 미만 잔량은 포지션 종료로 본다
                    self.conn.execute("DELETE FROM positions WHERE market=?", (self.market,))
                else:
                    self.conn.execute("UPDATE positions SET quantity=? WHERE market=?", (left, self.market))
        self.conn.execute("INSERT INTO trades(executed_at, market, side, price, quantity, fee, realized_pnl, reason, "
                          "is_paper, detail) VALUES (?,?,?,?,?,?,?,?,0,?)",
                          (ts, self.market, "buy" if order["side"] == "bid" else "sell", price, volume, fee, realized,
                           reason, json.dumps(detail) if detail else None))
        self.conn.commit()
        self._log("info", f"체결 기록: {order['side']} {volume} @ {price:,.0f}원, 수수료 {fee:,.0f}원 ({reason})")
        return {"side": order["side"], "price": price, "volume": volume, "fee": fee, "reason": reason}

    def drop_dust(self, prices: dict[str, float]) -> list[str]:
        """시세 기준 최소 주문(5,000원) 미만이라 팔 수 없는 봇 잔량을 관리에서 뺀다 (코인은 계좌에 그대로).
        이런 잔량이 '보유 중'으로 남으면 그 종목 슬롯이 영원히 막히기 때문이다."""
        dropped = []
        for m, pos in self.positions().items():
            if prices.get(m) and pos["quantity"] * prices[m] < MIN_ORDER_KRW:
                self.conn.execute("DELETE FROM positions WHERE market=?", (m,))
                self.conn.commit()
                self._log("warning", f"{m} 잔량 {pos['quantity']} (약 {pos['quantity'] * prices[m]:,.0f}원)은 최소 주문 "
                                     f"{MIN_ORDER_KRW:,}원 미만이라 팔 수 없음 — 봇 관리에서 제외 (계좌에는 남음)")
                dropped.append(m)
        return dropped

    def sync_position(self) -> None:
        """봇 포지션 수량이 실제 코인 잔고(대기 포함)보다 많으면 잔고에 맞춘다 (직접 매도한 경우)."""
        pos = self.position()
        if not pos:
            return
        held = sum(float(b["balance"]) + float(b["locked"]) for b in self.broker.get_balances()
                   if b["currency"] == self.coin)
        if held + 1e-12 < pos["quantity"]:
            if held <= 0:
                self.conn.execute("DELETE FROM positions WHERE market=?", (self.market,))
            else:
                self.conn.execute("UPDATE positions SET quantity=? WHERE market=?", (held, self.market))
            self.conn.commit()
            self._log("warning", f"봇 포지션 {pos['quantity']} {self.coin} > 실제 잔고 {held} {self.coin} — 잔고에 맞춤")

    # ---- 틱 ----

    def on_tick(self, price: float, now: datetime, entry: bool, exit_: bool, bar_ts: str,
                stop_ok: bool = True, strategy_ok: bool = True, prices: dict[str, float] | None = None,
                ind: dict | None = None) -> list[str]:
        """이 종목 시세 한 번 처리. 순서: 킬·비활성 → 미확인 주문 → 손절 → 일일 손실 한도(계좌 전체) → 전략.
        ind = 완성된 봉 지표 (indicators(), 매매 근거 기록·개선 옵션용. 없으면 옵션은 보수적으로 동작).
        prices = 다른 종목 최근 시세 (계좌 전체 손실·계좌 자산 계산용).
        일어난 일 목록."""
        prices = (prices or {}) | {self.market: price}
        if self.killed() or not self.enabled():
            return []
        if self.pending():
            self.reconcile(now)
            if self.pending():
                return ["이전 주문 결과 확인 대기"]
        done: list[str] = []
        pos = self.position()
        if pos and (stop := self.stop_price(pos)) and price <= stop:
            if self.cfg.stop_mode == "atr" and pos["stop_price"]:
                reason = (f"{STOP_LOSS_PREFIX} ATR {self.cfg.atr_mult:g}× 도달 {self.market} (매수가 "
                          f"{pos['avg_buy_price']:,.0f}원 → 현재가 {price:,.0f}원, 손절가 {stop:,.0f}원)")
            else:  # 기존 문구 그대로
                reason = (f"{STOP_LOSS_PREFIX} -{self.cfg.stop_loss_pct:g}% 도달 {self.market} (매수가 "
                          f"{pos['avg_buy_price']:,.0f}원 → 현재가 {price:,.0f}원)")
            if stop_ok:
                try:
                    self.sell(price, now, reason, meta={"stop_mode": self.cfg.stop_mode, "stop_price": stop})
                    done.append(reason)
                except OrderBlocked as e:  # 팔 수 없어도(최소 금액 등) 한도 판단은 계속
                    done.append(f"손절 보류: {e}")
            pos = self.position()

        done += self.check_daily_limit(prices, now)
        if self.halted(now) or self.pending() or not strategy_ok:
            return done

        if pos and exit_ and db.get_setting(self.conn, key(SELL_BAR_KEY, self.market)) != bar_ts:
            reason = f"{self.market} 이동평균 하향 돌파 ({MA_PARAMS["short"]}일선 < {MA_PARAMS["long"]}일선) — 전량 매도"
            meta = {k: (ind or {}).get(k) for k in ("close", "ma_short", "ma_long")}
            self.sell(price, now, reason, mark=(SELL_BAR_KEY, bar_ts), meta=meta)
            done.append(reason)
        elif not pos and entry and db.get_setting(self.conn, key(BUY_BAR_KEY, self.market)) != bar_ts:
            skip, meta = self.buy_plan(ind)
            if skip:  # 이 봉 신호는 쓴 것으로 기록: 같은 필터 로그를 초마다 남기지 않게
                self._mark((BUY_BAR_KEY, bar_ts))
                self._log("info", skip)
                return done + [skip]
            reason = f"{self.market} 이동평균 상향 돌파 ({MA_PARAMS["short"]}일선 > {MA_PARAMS["long"]}일선) — 시장가 매수"
            if meta["weight"] < 1:
                reason += f" (변동성 비중 {meta['weight'] * 100:.0f}%)"
            self.buy(now, reason, mark=(BUY_BAR_KEY, bar_ts), meta=meta, prices=prices)
            done.append(reason)
        return done

    def check_daily_limit(self, prices: dict[str, float], now: datetime) -> list[str]:
        """계좌 전체 오늘 손익이 한도에 닿으면 오늘 날짜로 중단을 기록한다."""
        if self.halted(now) or (pnl := self.today_pnl(prices, now)) is None:
            return []
        capital = self.day_base(prices, now)["capital"]
        lim = self.cfg.daily_loss_limit_pct
        if not (lim and capital > 0 and pnl <= -capital * lim / 100):
            return []
        db.set_setting(self.conn, HALT_KEY, kst_date(now))
        msg = (f"일일 손실 한도 -{lim:g}% 도달 (계좌 전체 오늘 {pnl:,.0f}원 / 운용 자금 {capital:,.0f}원) "
               "— 오늘 전 종목 매매 중단, 보유분은 손절만 적용")
        self._log("warning", msg)
        return [msg]

    # ---- NOT 단기 슬롯 (self.market == SPOT_MARKET) ----

    def spot_state(self) -> str:
        """waiting(상장·매수 대기) | ordering(주문 결과 확인 중) | holding | closed(매도 끝, 재매수 없음)
        | unfilled(매수 주문을 냈지만 체결 기록 없음, 재매수 없음) | skipped(금액 미달) | expired(매수 기한 지남)."""
        mark = db.get_setting(self.conn, key(SPOT_KEY, self.market))
        if mark in ("skipped", "expired"):
            return mark
        if self.pending():
            return "ordering"
        if self.position():
            return "holding"
        if mark not in ("bought", "limit"):
            return "waiting"
        bought = self.conn.execute("SELECT 1 FROM trades WHERE is_paper=0 AND market=? AND side='buy'",
                                   (self.market,)).fetchone()
        return "closed" if bought else "unfilled" if mark == "bought" else "waiting"  # FOK 미체결 → 다시 시도

    def on_spot_tick(self, price: float, now: datetime, prices: dict[str, float] | None = None,
                     order_ok: bool = True) -> list[str]:
        """KRW-NOT 시세 한 번 처리 (엔진은 실제 거래가 시작된 뒤에만 부른다).
        순서: 킬·비활성 → 미확인 주문 → 익절·손절 → 일일 손실 한도 → (대기 상태면) 1회 매수."""
        prices = (prices or {}) | {self.market: price}
        if self.killed() or not self.enabled():
            return []
        if self.pending():
            self.reconcile(now)
            if self.pending():
                return ["이전 주문 결과 확인 대기"]
        done: list[str] = []
        label = None
        if pos := self.position():
            avg = pos["avg_buy_price"]
            take, stop = avg * (1 + SPOT_TAKE_PCT / 100), avg * (1 - SPOT_STOP_PCT / 100)
            label = (f"익절 +{SPOT_TAKE_PCT:g}%" if price >= take else
                     f"{STOP_LOSS_PREFIX} -{SPOT_STOP_PCT:g}%" if price <= stop else None)
            if label and order_ok:
                reason = (f"[NOT 단기] {label} 도달 {self.market} (매수가 {avg:,.2f}원 → 현재가 {price:,.2f}원) "
                          "— 전량 시장가 매도, 슬롯 종료")
                try:  # 익절·손절은 일일 한도·드로다운 중에도 낸다 (위험을 줄이는 주문)
                    self.sell(price, now, reason, meta={"slot": "NOT 단기", "trigger_price": price,
                                                        "take_profit_price": take, "stop_price": stop},
                              limit_fallback=True)
                    done.append(reason)
                except OrderBlocked as e:
                    done.append(f"NOT 매도 보류: {e}")
        done += self.check_daily_limit(prices, now)
        if label and order_ok and self.position() and not self.pending():  # 지정가 FOK 미체결 → 엔진이 3초 뒤 다시
            raise OrderFailed(f"NOT {label} 지정가 미체결 — 다시 시도")
        if self.spot_state() != "waiting":
            return done
        opened = db.get_setting(self.conn, key(SPOT_OPEN_KEY, self.market)) or self._first_open(now)
        if now - datetime.fromisoformat(opened) > SPOT_BUY_WINDOW:
            db.set_setting(self.conn, key(SPOT_KEY, self.market), "expired")
            msg = (f"[NOT 단기] 거래 시작 확인({opened}) 후 {SPOT_BUY_WINDOW} 안에 매수하지 못함 "
                   "(한도·원화 부족·엔진 꺼짐 등) — 늦게 사지 않고 슬롯 종료")
            self._log("warning", msg)
            return done + [msg]
        if self.halted(now) or not order_ok:
            return done
        reason = (f"[NOT 단기] {self.market} 거래 시작 확인 — 계좌 자산의 {SPOT_PCT:g}% 시장가 매수 "
                  f"(익절 +{SPOT_TAKE_PCT:g}%, 손절 -{SPOT_STOP_PCT:g}%, 1회)")
        with ORDER_LOCK:
            self._spot_buy(now, reason, prices)
        self._await_fill(now)
        if self.spot_state() == "waiting":  # 지정가 FOK가 체결 없이 끝남 — 기한 안에서 잠시 뒤 다시
            raise OrderBlocked("NOT 지정가 매수 미체결 — 잠시 뒤 다시 시도")
        return done + [reason]

    def _first_open(self, now: datetime) -> str:
        """거래 시작 시각을 처음 한 번 기록. 엔진이 꺼져 있어 늦게 확인했더라도, 기한보다 오래전 체결(1분봉)이 있으면
        그 시각으로 남긴다 → 바로 기한 지남 처리 (며칠 뒤 늦게 사지 않게)."""
        to = (now - SPOT_BUY_WINDOW).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = self.broker.get_candles(self.market, "1", 1, to)
        opened = (datetime.fromisoformat(old[0]["candle_date_time_utc"]).replace(tzinfo=UTC) if old else now).isoformat()
        db.set_setting(self.conn, key(SPOT_OPEN_KEY, self.market), opened)
        return opened

    def _spot_buy(self, now: datetime, reason: str, prices: dict[str, float]) -> None:
        self._guard()
        if self.spot_state() != "waiting":
            raise OrderBlocked(f"{self.market} 단기 슬롯 이미 사용 — 재매수 없음")
        if self.any_pending():
            raise OrderBlocked("다른 종목의 주문 결과 확인 대기 — NOT 매수 보류")
        held = self.positions()
        if missing := [m for m in held if not prices.get(m)]:
            raise OrderBlocked(f"{', '.join(missing)} 시세 확인 전 — 계좌 자산을 몰라 NOT 매수 보류")
        if (dd := self.update_drawdown(prices, now)) and dd["halted"]:
            raise OrderBlocked(f"드로다운 한도 -{self.cfg.drawdown_limit_pct:g}% 도달 — NOT 신규 매수 중단")
        krw, _, krw_total = self.balances()  # 주문 직전 잔고 재확인
        equity = krw_total + sum(p["quantity"] * prices[m] for m, p in held.items())
        low = ceil(MIN_ORDER_KRW / (1 - SPOT_STOP_PCT / 100) * 1.01)  # 손절가에서도 5,000원 이상으로 팔 수 있게
        target = max(equity * SPOT_PCT / 100, low)  # 5%가 최소 매수보다 작으면 최소 매수로 올림
        amount = floor(min(target, krw * ALL_IN_RATIO))
        if amount < low:  # 자산은 충분하지만 원화가 다른 슬롯에 묶임 — 다음 시도에
            raise OrderBlocked(f"NOT 매수 가능 원화 {amount:,}원 < 최소 매수 {low:,}원 — 원화 부족, 보류")
        if amount > target or amount > krw * ALL_IN_RATIO:  # 마지막 방어선
            raise OrderBlocked(f"NOT 매수 금액 {amount:,}원이 상한을 넘음")
        body = {"market": self.market, "side": "bid", "ord_type": "price", "price": str(amount)}
        self._send_or_limit(body, prices[self.market], reason, now, (SPOT_KEY, "bought"), (SPOT_KEY, "limit"),
                            {"slot": "NOT 단기", "equity": round(equity), "amount": amount, "pct_of_equity": SPOT_PCT,
                             "raised_to_min": amount > equity * SPOT_PCT / 100, "take_profit_pct": SPOT_TAKE_PCT,
                             "stop_loss_pct": SPOT_STOP_PCT, "signal_price": prices[self.market]})

    def _log(self, level: str, msg: str) -> None:
        db.add_log(self.conn, level, f"[실거래] {msg}")
