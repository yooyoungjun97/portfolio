"""실거래 매매 규칙과 주문 안전장치. 네트워크는 broker(기본 upbit 모듈)로만 — 테스트는 가짜 broker를 넣는다.

확정 규칙 (운영자 결정):
- 종목 KRW-BTC·ETH 2종목 분산 동시 보유 (운영자 결정 2026-12-21). SOL·XRP는 신규 매수 중단, 기존 보유분은 정리 전용. 종목마다 따로 판단한다: 일봉(KST 09:00 시작), 완성된 전일 봉 기준
  전일 종가 > 5일선(전일 포함 5일 종가 평균) 이고 5일선이 전전일 5일선보다 높으면 시장가 매수 (보유 중이면 추가 매수 없음),
  전일 종가 < 5일선이면 전량 시장가 매도. 같거나 5일선을 계산할 데이터가 모자라면 신호 없음 (백테스트 above_ma5와 같은 규칙).
- 손절: 종목별 매수 체결 평균가 대비 -3%에 닿으면 즉시 그 종목 전량 시장가 매도 (실시간 시세).
- 일일 손실 한도는 계좌 전체 기준: 오늘(KST) 전 종목 실현 + 미실현 변화가 운용 자금의 -5%에 닿으면
  그날 모든 종목의 신규 매수·전략 매도 중단 (손절만 유지).
- 분산 보유: 종목마다 슬롯 하나 (종목당 포지션 최대 1개 → 동시 최대 2개). 매수 금액 = 계좌 자산 × 1/2 × 변동성 비중.
  계좌 자산 = 원화(대기 포함) + 봇 포지션 평가액, '고정' 모드면 min(자산, trade_budget_krw). 사용 가능 원화의 99.9%도 넘지 않는다.
  (scripts/method_backtest.py split4와 같은 규칙)
- 최소 주문 5,000원 미만은 주문하지 않는다.
- 부분 익절 (운영자 결정 2026-12-20, 기본 켜짐): 평균 매수가 대비 +10% 도달 시 보유 수량의 1/3 시장가 매도, 포지션당 1회.
  나머지는 기존 규칙(5일선 이탈 매도·손절) 그대로이고 손절가는 원래 매수가 기준. 전략 매도로 취급 (일일 한도 중단 중엔 안 함).
- 하락장 절반 (운영자 결정 2026-12-21, 기본 켜짐): BTC 전일 종가 < BTC 20일선(전일 포함 20일 종가 평균)이면 모든 종목의
  목표 금액을 슬롯 예산의 절반으로 (신규 진입·부족분 추가 매수 모두). 보유분은 강제 매도하지 않는다.
  BTC 데이터 부족·조회 실패면 전액 목표로 동작하고 매수 사유·엔진 기록에 남긴다.
- 급등 절반 선진입 (운영자 결정 2026-12-23, 기본 켜짐): 매수 신호가 꺼진 날 보유가 없는 종목이 직전 1시간봉 종가 ≥ 당일 시가 +2%,
  현재가 > 5일선, 5일선 상승, BTC 현재가 ≥ BTC 당일 시가 +2% 를 모두 만족하면 목표 금액의 절반 매수 (하락장 절반과 겹치면 1/4). 종목당 하루 1회.
  다음 봉에서 매수 신호가 켜지면 일반 포지션이 되어 부족분을 채우고, 꺼져 있으면 첫 점검에 전량 매도한다.
  산 날에는 5일선 이탈 매도를 적용하지 않는다 (신호가 꺼진 날이라 대개 이미 이탈 상태다). 손절·부분 익절은 그대로.

안전장치:
- 실거래 활성화(live_enabled)는 기본 꺼짐, 킬 스위치가 걸리면 모든 종목에서 어떤 주문도 나가지 않는다. 주문 직전 DB에서 다시 읽는다.
- 주문 직전 잔고 재조회 + 상한 재확인, /v1/orders/test 검증 후 실주문.
- 중복 주문 방지: (1) 신호가 난 봉을 기록해 같은 신호로 두 번 사지/팔지 않는다 (2) 결과를 모르는 주문(pending)이 있으면
  확인될 때까지 그 종목은 새 주문을, 다른 종목은 새 매수를 내지 않는다 (원화 잔고·계좌 자산이 확정되지 않음)
  (3) 주문마다 새 identifier를 붙여 재시작 후 identifier로 결과를 찾는다. (1)(2)는 종목별 설정 키에 저장한다.
- 시작 대조 (start_check): 엔진 시작 때 봇 포지션·미확인 주문을 업비트 잔고·대기 주문과 맞춰 보고, 어긋나면
  신규 매수만 막는다 (매도·손절은 계속). 다음 시작 때 다시 대조해 맞으면 해제.
- 출금·주문 취소 API는 없다.
"""

import json
import logging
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
from coin_backend.backtest import MAX_STOP_PCT, MIN_ORDER_KRW, TREND_MA, Candle, atr, daily_vol, sma, vol_weight
from coin_backend.pnl import FEE_RATE, realized_pnl

log = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")
MARKETS = ("KRW-BTC", "KRW-ETH")  # 신규 매수 종목, 종목마다 계좌 자산의 1/len(MARKETS) 슬롯
LEGACY_MARKETS = ("KRW-SOL", "KRW-XRP")  # 신규 매수 중단, 기존 보유분 정리 전용 (SOL은 매수가 위 오면 전량 매도, 손절 유지)
ALL_MARKETS = MARKETS + LEGACY_MARKETS
UNIT = "day"
MA_PERIOD = 5  # 신호: 전일 종가와 이 기간 이동평균(5일선)을 비교
REGIME_MARKET, REGIME_MA = "KRW-BTC", 20  # 하락장 판단: BTC 전일 종가 < BTC 20일선
EARLY_SURGE_PCT = 2.0  # 급등 선진입: 종목 1시간봉 종가와 BTC 현재가가 각각 당일 시가 대비 이만큼 이상
assert REGIME_MARKET in MARKETS  # 엔진이 이 종목 일봉 상태를 MARKETS 루프에서 꺼내 쓴다
ALL_IN_RATIO = 0.999  # 매수는 사용 가능 원화의 99.9%까지 (수수료 0.05% 여유)

ENABLED_KEY = "live_enabled"  # "1"일 때만 주문. 대시보드에서 확인 후 켠다
KILL_KEY = "live_kill_switch"  # "1"이면 엔진 중단, 해제 전까지 주문 금지
CONFIG_KEY = "live_config"
# 종목별 키: f"{키}:{종목}" (예: live_pending_order:KRW-ETH)
BUY_BAR_KEY = "live_buy_signal_bar"  # 매수 주문을 낸 신호 봉 (같은 신호로 다시 사지 않는다)
SELL_BAR_KEY = "live_sell_signal_bar"
PENDING_KEY = "live_pending_order"  # 결과 확인 전 주문 {"identifier", "side", "reason", "body"}
TOPUP_BAR_KEY = "live_topup_signal_bar"  # 부족분 추가 매수를 판단한 신호 봉 (봉당 한 번만 판단)
PARTIAL_TP_KEY = "live_partial_tp"  # 부분 익절을 시도한 포지션의 entered_at (새 포지션이면 값이 달라 다시 적용)
EARLY_KEY = "live_early_entry_bar"  # 급등 선진입을 한 봉 (하루 1회 제한 + 지금 포지션이 선진입인지). 신호 확정·일반 매수면 ""
# 계좌 전체 키
HALT_KEY = "live_halted_date"  # 일일 손실 한도에 닿은 KST 날짜
DAY_BASE_KEY = "live_day_base"  # {"date", "unrealized": {종목: 값}, "capital"} — 그날 기준값
DRAWDOWN_KEY = "live_drawdown"  # {"peak", "equity", "at", "halted"} — 계좌 고점 대비 낙폭 킬스위치. ""=고점 새로 잡음
START_MISMATCH_KEY = "live_start_mismatch"  # {"at", "issues"} — 시작 대조 불일치. 값이 있으면 신규 매수 금지 (매도·손절은 그대로)
CONFIRM_PHRASE = "실거래 시작"
STOP_LOSS_PREFIX = "손절"
PARTIAL_TP_PREFIX = "부분 익절"
# 시장가 주문 체결 확인 재조회 간격(초). 짧게: 기다리는 동안 전 종목 틱 루프가 멈춘다. 못 본 체결은 다음 틱 reconcile이 기록
ORDER_WAIT = (0.3, 0.7)
UNKNOWN_ORDER_GRACE_SEC = 300  # 결과 모르는 주문이 조회에 404면, 이 시간이 지나야 '생성 안 됨'으로 본다
STOP_UNKNOWN_GRACE_SEC = 60  # 손절 매도는 더 짧게: 대기 중에는 이 종목 손절이 막힌다
ACCEPTED_ORDER_GRACE_SEC = 1800  # 접수 응답(uuid)까지 받은 주문이 계속 404면, 이 시간 뒤 대기 해제 (운영자 확인 필요)
PENDING_ALERT_SEC = 60  # 결과 확인 대기가 이보다 길면 error 로그 (같은 주문은 이 간격으로만 다시 기록)
THROTTLE_RETRY = timedelta(seconds=10)  # 업비트 요청 수 제한(429/418) 중에는 이만큼 이상 쉰다
_lookup_paused: dict[str, datetime] = {}  # identifier → 이 시각까지 틱에서 결과 조회를 쉰다 (429/418을 받은 주문)
_never_sent: set[str] = set()  # 생성되지 않은 것이 확실한데 DB 오류로 pending을 못 비운 주문의 identifier → reconcile이 조회 없이 비운다
_pending_alerted: dict[str, datetime] = {}  # identifier → 마지막 경고 시각 (Trader는 틱마다 새로 만들어진다)
# 주문·결과 기록은 한 번에 하나만: 엔진 스레드와 긴급 정지 요청이 같은 주문을 두 번 기록하거나,
# 긴급 정지 중에 주문이 나가는 경합을 막는다 (서버 프로세스 하나 기준)
ORDER_LOCK = threading.RLock()


@dataclass
class Config:
    budget_mode: str = "all"  # 'all' = 계좌 자산 전체를 2등분, 'fixed' = min(자산, trade_budget_krw)를 2등분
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
    partial_tp: bool = True  # 운영자 승인으로 기본 켜짐: +partial_tp_pct% 도달 시 보유 수량 × partial_tp_fraction 매도, 포지션당 1회
    partial_tp_pct: float = 10.0
    partial_tp_fraction: float = 1 / 3
    regime_half: bool = True  # 운영자 승인으로 기본 켜짐: BTC 전일 종가 < BTC 20일선이면 목표 금액 절반
    early_entry: bool = True  # 운영자 승인으로 기본 켜짐: 매수 신호 없는 날 급등하면 목표 금액 절반 선진입


def throttle_pause(r: httpx.Response) -> timedelta | None:
    """요청 수 제한 응답이면 손절·주문 결과 조회가 쉴 시간. 429는 길어도 10초 (손절이 막히는 시간), 418(차단)은 업비트가 준 시간(최소 10초)."""
    if (wait := upbit.throttle_wait(r)) is None:
        return None
    return max(THROTTLE_RETRY, timedelta(seconds=wait)) if r.status_code == 418 else THROTTLE_RETRY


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
    """(매수, 매도) 신호 — 진행 중인 봉 기준, 완성된 봉만 본다 (백테스트 above_ma5와 같은 규칙. bar_ts·price는 안 씀).
    매수: 전일 종가 > 5일선 이고 5일선 > 전전일 5일선. 매도: 전일 종가 < 5일선. 같거나 데이터 부족이면 신호 없음."""
    closes = [x.close for x in completed]
    ma = sma(closes, MA_PERIOD)
    if len(ma) < 2 or ma[-2] is None:
        return False, False
    return closes[-1] > ma[-1] > ma[-2], closes[-1] < ma[-1]


def indicators(completed: list[Candle]) -> dict:
    """완성된 봉 기준 최신 지표 (백테스트 enhance()가 봉 i 판단에 쓰는 봉 i-1 값과 같다). 데이터가 모자라면 None."""
    closes = [x.close for x in completed]
    last = lambda xs: xs[-1] if xs else None  # noqa: E731
    ma = sma(closes, MA_PERIOD)
    return {"close": last(closes), "ma5": last(ma), "ma5_prev": ma[-2] if len(ma) > 1 else None,
            "ma200": last(sma(closes, TREND_MA)), "ma20": last(sma(closes, REGIME_MA)),
            "vol20": last(daily_vol(closes)), "atr14": last(atr(completed))}


def above_rising_ma5(ind: dict | None, price: float) -> bool:
    ma, prev = (ind or {}).get("ma5"), (ind or {}).get("ma5_prev")
    return ma is not None and prev is not None and price > ma > prev


def early_signal(ind: dict | None, price: float, btc_price: float | None) -> bool:
    """급등 선진입 조건. ind의 day_open·hour_close·btc_open(엔진이 1시간봉에서 채움)을 하나라도 모르면 False."""
    day_open, hour_close, btc_open = ((ind or {}).get(k) for k in ("day_open", "hour_close", "btc_open"))
    if not (day_open and hour_close and btc_open and btc_price):
        return False
    up = 100 + EARLY_SURGE_PCT
    return hour_close * 100 >= day_open * up and btc_price * 100 >= btc_open * up and above_rising_ma5(ind, price)


def slot_budget(cfg: Config, equity: float) -> float:
    """종목 하나에 넣을 수 있는 최대 원화 = 운용 자산 ÷ 종목 수. 운용 자산 = 계좌 자산 (고정 모드면 상한까지)."""
    base = min(equity, cfg.trade_budget_krw) if cfg.budget_mode == "fixed" else equity
    return base / len(MARKETS)


def min_buy_krw(cfg: Config) -> int:
    """손절가까지 내려가도 최소 주문(5,000원) 이상으로 팔 수 있는 매수 금액 (+1% 여유: 수수료·슬리피지)."""
    dist = MAX_STOP_PCT if cfg.stop_mode == "atr" else cfg.stop_loss_pct
    return ceil(MIN_ORDER_KRW / (1 - dist / 100) * 1.01)


def buy_amount(cfg: Config, krw_available: float, equity: float, weight: float = 1.0, held: float = 0.0) -> int:
    """이번 매수에 쓸 원화(정수) = 슬롯 예산 × weight(변동성 비중, 0~1) − held(이미 보유한 평가액).
    사용 가능 원화의 99.9%를 넘지 않는다."""
    target = slot_budget(cfg, equity) * min(max(weight, 0.0), 1.0)
    return max(0, floor(min(target - held, krw_available * ALL_IN_RATIO)))


def start_check(conn: sqlite3.Connection, broker=upbit) -> list[str]:
    """엔진 시작 때 DB 기록(포지션·미확인 주문)을 업비트 잔고·대기 주문과 대조한다. 불일치 목록을 돌려준다.
    불일치면 START_MISMATCH_KEY를 남겨 신규 매수를 막고, 다음 시작 때 다시 대조해 맞으면 해제한다.
    잔고가 봇 기록보다 많은 것은 불일치가 아니다 (운영자가 직접 산 코인). 로그에 수량·금액은 남기지 않는다."""
    # 조회부터: 대기 주문 조회가 실패하면 DB를 고치기(sync_position) 전에 멈춰, 다음 시작 때 불일치를 놓치지 않게
    known = {v for m in ALL_MARKETS if (p := Trader(conn, broker, market=m).pending())
             for v in (p.get("uuid"), p.get("identifier")) if v}
    open_orders = broker.get_open_orders()
    issues = [f"{o['market']} 봇 기록에 없는 업비트 대기 주문 ({o.get('side')})" for o in open_orders
              if o.get("market") in ALL_MARKETS and not ({o.get("uuid"), o.get("identifier")} & known)]
    for m in ALL_MARKETS:
        t = Trader(conn, broker, market=m)
        t.reconcile()  # 결과를 모르던 주문부터 기록해야 포지션을 제대로 비교한다
        before = t.position()
        t.sync_position()  # 봇 기록 > 실제 잔고면 잔고에 맞춘다 (기존 동작). 맞췄다면 불일치로 알린다
        after = t.position()
        if before and (not after or after["quantity"] < before["quantity"]):
            issues.append(f"{m} 봇 포지션 기록이 실제 잔고보다 많았음 (잔고에 맞춤)")
    prev = db.get_setting(conn, START_MISMATCH_KEY)
    if issues:
        db.set_setting(conn, START_MISMATCH_KEY, json.dumps({"at": datetime.now(UTC).isoformat(), "issues": issues}))
        db.add_log(conn, "error", "[실거래] 시작 대조 불일치 — 신규 매수 중단 (매도·손절은 계속): " + "; ".join(issues)
                   + " — 업비트를 확인·정리한 뒤 실거래를 껐다 켜면 다시 대조")
    elif prev and not t.any_pending():  # 미확인 주문이 남은 종목은 대조하지 못했다 → 해제하지 않는다
        db.set_setting(conn, START_MISMATCH_KEY, "")
        db.add_log(conn, "info", "[실거래] 시작 대조 일치 — 신규 매수 중단 해제")
    return issues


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

    def start_mismatch(self) -> dict | None:
        raw = db.get_setting(self.conn, START_MISMATCH_KEY)
        return json.loads(raw) if raw else None

    def drawdown(self) -> dict | None:
        raw = db.get_setting(self.conn, DRAWDOWN_KEY)
        return json.loads(raw) if raw else None

    def update_drawdown(self, prices: dict[str, float], now: datetime) -> dict | None:
        """계좌 자산(원화 대기 포함 + 봇 포지션 평가액)으로 고점·낙폭을 갱신한다. 꺼져 있거나 보유 종목 시세를 모르면 그대로.
        한도에 닿으면 halted — 고점 재설정(대시보드) 전까지 신규 매수 금지. 고점·상태가 바뀔 때만 기록한다."""
        if not self.cfg.drawdown_guard:
            return None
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
        meta = {k: ind.get(k) for k in ("close", "ma5", "ma5_prev", "ma200", "vol20", "atr14")}
        cfg = self.cfg
        if cfg.trend_filter and (ind.get("ma200") is None or ind["close"] < ind["ma200"]):
            ma200 = "데이터 부족" if ind.get("ma200") is None else f"{ind['ma200']:,.0f}원"
            return f"{self.market} 장기 추세 필터: 전일 종가가 MA{TREND_MA}({ma200}) 아래 — 매수 신호 무시", meta
        meta["weight"] = vol_weight(ind.get("vol20"), cfg.target_vol_pct, cfg.min_weight_pct) if cfg.vol_sizing else 1.0
        if cfg.regime_half:
            btc, ma20 = ind.get("btc_close"), ind.get("btc_ma20")
            meta |= {"btc_close": btc, "btc_ma20": ma20}
            if btc is None or ma20 is None:  # 판단 못 하면 매매를 멈추지 않고 전액 목표
                meta["regime"] = "unknown"
            elif btc < ma20:
                meta["regime"], meta["weight"] = "down", meta["weight"] * 0.5
            else:
                meta["regime"] = "up"
        meta["stop_mode"] = cfg.stop_mode
        if cfg.stop_mode == "atr" and ind.get("atr14"):
            meta["atr_dist"] = cfg.atr_mult * ind["atr14"]
        return None, meta

    def pending(self, market: str | None = None) -> dict | None:
        raw = db.get_setting(self.conn, key(PENDING_KEY, market or self.market))
        return json.loads(raw) if raw else None

    def any_pending(self) -> bool:
        return any(self.pending(m) for m in ALL_MARKETS)

    def _set_pending(self, value: dict | None, commit: bool = True) -> None:
        db.set_setting(self.conn, key(PENDING_KEY, self.market), json.dumps(value) if value else "", commit)

    def position(self, market: str | None = None) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM positions WHERE market=?", (market or self.market,)).fetchone()

    def early_bar(self) -> str | None:
        """지금 포지션이 신호 확정 전 선진입이면 산 봉, 아니면 None."""
        return (db.get_setting(self.conn, key(EARLY_KEY, self.market)) or None) if self.position() else None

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
        return self._await_fill(now) if self.pending() else None  # 부족분이 작아 주문을 안 냈으면 기다릴 것 없음  # 잠금 밖에서 기다린다: 다른 종목 손절·긴급 정지가 막히지 않게

    def _buy(self, now: datetime, reason: str, mark: tuple[str, str] | None, meta: dict,
             prices: dict[str, float]) -> None:
        if self.market in LEGACY_MARKETS:
            raise OrderBlocked(f"{self.market} 신규 매수 중단 종목 — 기존 보유분 정리만")
        self._guard()
        if self.start_mismatch():
            raise OrderBlocked("시작 대조에서 DB·업비트 불일치 — 신규 매수 중단 (확인 후 실거래를 껐다 켜면 다시 대조)")
        pos = self.position()  # 보유 중이면 목표 금액까지 부족분만 추가 매수 (종목당 슬롯 하나는 그대로)
        if self.any_pending():  # 다른 종목 주문 결과를 모르면 원화 잔고·계좌 자산이 확정되지 않는다
            raise OrderBlocked("다른 종목의 주문 결과 확인 대기 — 매수 보류")
        held = self.positions()
        if missing := [m for m in held if not prices.get(m)]:
            raise OrderBlocked(f"{', '.join(missing)} 시세 확인 전 — 계좌 자산을 몰라 {self.market} 매수 보류")
        if (dd := self.update_drawdown(prices, now)) and dd["halted"]:
            raise OrderBlocked(f"드로다운 한도 -{self.cfg.drawdown_limit_pct:g}% 도달 — 신규 매수 중단 (고점 재설정 전까지)")
        krw, _, krw_total = self.balances()  # 주문 직전 잔고 재확인
        equity = krw_total + sum(p["quantity"] * prices[m] for m, p in held.items())
        held_value = pos["quantity"] * prices[self.market] if pos else 0.0
        amount = buy_amount(self.cfg, krw, equity, meta.get("weight", 1.0), held_value)
        low = min_buy_krw(self.cfg)
        if pos and amount < low:  # 부족분이 작으면 안 산다 (잦은 소액 주문 방지). 이 봉에선 다시 판단 안 함
            self._mark(mark)
            return
        if amount < low:  # 그보다 작으면 손절 때 최소 주문 미만이라 못 판다
            raise OrderBlocked(f"{self.market} 매수 가능 금액 {amount:,}원 < 손절 가능 최소 매수 {low:,}원")
        # 상한 재확인 (buy_amount가 지켜도 한 번 더: 이 줄이 마지막 방어선. 고정 모드는 자산 계산과 무관하게 상한/4)
        # 추가 매수는 기존 평가액 + 매수 금액이 슬롯 예산을 넘지 않게
        if amount > krw * ALL_IN_RATIO or amount + held_value > slot_budget(self.cfg, equity) or (
                self.cfg.budget_mode == "fixed" and amount + held_value > self.cfg.trade_budget_krw / len(MARKETS)):
            raise OrderBlocked(f"{self.market} 매수 금액 {amount:,}원(보유 {held_value:,.0f}원)이 상한을 넘음")
        body = {"market": self.market, "side": "bid", "ord_type": "price", "price": str(amount)}
        extra = {"top_up": True, "held_value": round(held_value)} if pos else {}
        self._send(body, reason, now, mark, meta | {"amount": amount, "equity": round(equity)} | extra)

    def sell(self, price: float, now: datetime, reason: str, mark: tuple[str, str] | None = None,
             meta: dict | None = None, volume: float | None = None) -> dict | None:
        """volume = 팔 수량 (None이면 봇 포지션 전량)."""
        with ORDER_LOCK:
            self._sell(price, now, reason, mark, meta, volume)
        return self._await_fill(now)

    def _sell(self, price: float, now: datetime, reason: str, mark: tuple[str, str] | None,
              meta: dict | None = None, qty: float | None = None) -> None:
        self._guard()
        pos = self.position()
        if not pos:
            raise OrderBlocked(f"{self.market} 보유 포지션 없음")
        _, coin, _ = self.balances()
        volume = fmt_volume(min(pos["quantity"] if qty is None else qty, pos["quantity"], coin))  # 봇이 산 수량까지만, 실제 잔고를 넘지 않게
        if float(volume) * price < MIN_ORDER_KRW:
            self.sync_position()  # 직접 팔아 잔고가 없으면 유령 포지션을 정리
            self.drop_dust({self.market: price})  # 팔 수 없는 잔량이 이 종목 슬롯을 영원히 막지 않게
            raise OrderBlocked(f"매도 금액 {float(volume) * price:,.0f}원 < 최소 주문 {MIN_ORDER_KRW:,}원 — 매도 불가")
        body = {"market": self.market, "side": "ask", "ord_type": "market", "volume": volume}
        self._send(body, reason, now, mark, meta)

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
            res = self.broker.create_order(body, before_resend=self._check_resend)
        except OrderBlocked:  # 429(생성 안 됨) 뒤 재전송하지 않음 → 결과를 확인할 주문이 없다. 신호도 남기지 않는다
            _never_sent.add(body["identifier"])
            try:
                self._set_pending(None)
            except sqlite3.Error as e:
                log.warning("보내지 않은 주문의 대기 해제 실패, 다음 reconcile에서 해제: %s", e)
            raise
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

    def _check_resend(self) -> None:
        """429로 쉬는 사이 긴급 정지·끄기가 눌렸으면 재전송을 막는다. 확인하지 못해도 보내지 않는다."""
        try:
            stopped = self.killed() or not self.enabled()
        except Exception as e:
            raise OrderBlocked(f"재전송 직전 긴급 정지 확인 실패 — 주문 안 함: {e}") from e
        if stopped:
            raise OrderBlocked("재전송 직전 긴급 정지·비활성화 확인 — 주문 안 함")

    def _await_fill(self, now: datetime) -> dict | None:
        """접수된 주문의 체결을 잠시 기다려 기록한다. reconcile이 잠금 안에서 pending을 다시 읽으므로 중복 기록 없음."""
        for wait in ORDER_WAIT:
            self.sleep(wait)
            if (result := self.reconcile(now)) is not None or not self.pending():
                return result
        return None  # 아직 체결 중 — 다음 틱에 reconcile

    def _mark(self, mark: tuple[str, str] | None, commit: bool = True) -> None:
        if mark:
            db.set_setting(self.conn, key(mark[0], self.market), mark[1], commit)

    def reconcile(self, now: datetime | None = None) -> dict | None:
        """결과를 모르는 주문을 조회해 끝났으면 trades·positions에 기록한다. 기록한 trade를 돌려준다.
        잠금 안에서 pending을 다시 읽으므로 같은 주문을 두 번 기록하지 않는다."""
        with ORDER_LOCK:
            p = self.pending()
            if not p:
                return None
            if p["identifier"] in _never_sent:
                self._set_pending(None)
                return None
            at = now or datetime.now(UTC)
            if now and now < _lookup_paused.get(p["identifier"], now):  # 틱에서만 쉰다. 시작 대조·긴급 정지(now 없음)는 한 번 조회
                return None
            age = (at - datetime.fromisoformat(p.get("sent_at") or "1970-01-01T00:00:00+00:00")).total_seconds()
            try:
                order = (self.broker.get_order(uuid_=p["uuid"]) if p.get("uuid")
                         else self.broker.get_order(identifier=p["identifier"]))
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:
                    if pause := throttle_pause(e.response):
                        _lookup_paused[p["identifier"]] = at + pause
                    self._pending_alert(p, at, age, f"주문 결과 조회 실패: {upbit.error_message(e)}", immediate=True)
                    return None
                # 접수 응답을 받았거나 결과를 모르는 주문은 조회 지연일 수 있어 바로 지우지 않는다
                accepted = p.get("post") == "accepted"
                grace = (ACCEPTED_ORDER_GRACE_SEC if accepted
                         else STOP_UNKNOWN_GRACE_SEC if p.get("side") == "ask" and p["reason"].startswith(STOP_LOSS_PREFIX)
                         else UNKNOWN_ORDER_GRACE_SEC)
                if age < grace:
                    self._pending_alert(p, at, age, "주문이 조회되지 않음(404)")
                    return None
                self._set_pending(None)
                verdict = "접수됐던 주문인데 조회되지 않아 대기 해제 (체결 기록 없음)" if accepted else "생성 안 됨으로 판단"
                self._log("error", f"주문이 {grace}초 넘게 조회되지 않아 {verdict}: "
                                   f"{p['reason']} — 업비트 주문 내역을 직접 확인하세요")
                return None
            result = self._finish(p, order, now)
            if self.pending():
                self._pending_alert(p, at, age, f"주문 미완료 (state={order.get('state')})")
            return result

    def _pending_alert(self, p: dict, at: datetime, age: float, msg: str, immediate: bool = False) -> None:
        """오래 걸리는(immediate=True면 바로) 결과 확인 대기를 error로 남긴다. 같은 주문은 PENDING_ALERT_SEC마다 한 번만."""
        last = _pending_alerted.get(p["identifier"])
        if (age < PENDING_ALERT_SEC and not immediate) or (last and at - last < timedelta(seconds=PENDING_ALERT_SEC)):
            return
        _pending_alerted[p["identifier"]] = at
        self._log("error", f"{msg} — {age:.0f}초째 결과 확인 대기, 그동안 {self.market} 손절·주문이 막힙니다 ({p['reason']})")

    def _finish(self, p: dict, order: dict, now: datetime | None) -> dict | None:
        if order["state"] in ("wait", "watch"):
            return None
        if (order.get("ord_type") == "price" and float(order.get("executed_volume") or 0) > 0
                and not order.get("trades") and not order.get("executed_funds")):
            return None  # 시장가 매수인데 체결 금액이 아직 없다 → order["price"](주문 총액)로 단가를 잘못 기록하지 않게 다음에 다시 조회
        with self.conn:  # pending 해제와 체결 기록을 한 트랜잭션으로: 실패하면 전부 롤백되어 다음 reconcile이 다시 기록한다
            self._set_pending(None, commit=False)
            return self._record(order, p["reason"], now or datetime.now(UTC), p.get("meta"))

    def _record(self, order: dict, reason: str, now: datetime, meta: dict | None = None) -> dict | None:
        """_finish의 트랜잭션 안에서 부른다. 모든 변경이 끝나기 전에 커밋하지 않는다 (_log도 커밋한다)."""
        volume = float(order.get("executed_volume") or 0)
        if volume <= 0:
            self._log("warning", f"주문 미체결 종료 (state={order['state']}): {reason}")
            return None
        funds = sum(float(t["funds"]) for t in order.get("trades", [])) or float(order.get("executed_funds") or 0)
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
        elif order["side"] == "bid":
            detail["stop_price"] = price * (1 - self.cfg.stop_loss_pct / 100) if self.cfg.stop_loss_pct else None
        if order["side"] == "bid":
            if pos:  # 부족분 추가 매수: 평단 합산. entered_at·부분 익절 기록은 그대로 (같은 포지션)
                qty = pos["quantity"] + volume
                avg = (pos["quantity"] * pos["avg_buy_price"] + volume * price) / qty
                stop = pos["stop_price"]
                if stop and "atr_dist" in detail and detail["atr_dist"] < avg:  # ATR 손절가도 새 평단 기준으로
                    # 이 체결가로 새로 진입했을 때 손절가보다 높이지 않는다 (ATR이 줄었을 때 즉시 손절 방지)
                    stop = min(max(avg - detail["atr_dist"], avg * (1 - MAX_STOP_PCT / 100)), detail["stop_price"])
                self.conn.execute("UPDATE positions SET quantity=?, avg_buy_price=?, stop_price=? WHERE market=?",
                                  (qty, avg, stop, self.market))
                sl = self.cfg.stop_loss_pct  # 기록도 실제 적용 손절가 (stop_price()와 같은 규칙)
                detail["stop_price"] = stop or (avg * (1 - sl / 100) if sl else None)
            else:  # 새 포지션: 부분 익절 다시 적용 (entered_at이 같아도)
                self.conn.execute("DELETE FROM settings WHERE key=?", (key(PARTIAL_TP_KEY, self.market),))
                # 선진입 여부는 주문 기록(meta)에서: 주문 직후 죽었다 살아나도 표시가 남고, 예전 표시가 일반 매수에 붙지 않는다
                self._mark((EARLY_KEY, detail.get("early_bar", "")), commit=False)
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

    def partial_take_profit(self, pos: sqlite3.Row, price: float, now: datetime, ind: dict | None) -> str | None:
        """보유 수량 × partial_tp_fraction 시장가 매도. 포지션(entered_at)당 한 번만 '시도'한다:
        주문 전에 DB에 표시해 두므로 거절·응답 유실·재시작이 있어도 같은 포지션에서 두 번 나가지 않는다.
        이미 시도했으면 None."""
        cfg, mark = self.cfg, (PARTIAL_TP_KEY, pos["entered_at"])
        with ORDER_LOCK:  # 표시 확인과 기록을 한 번에 (RLock — 아래 sell이 다시 잡아도 된다)
            if db.get_setting(self.conn, key(PARTIAL_TP_KEY, self.market)) == mark[1]:
                return None
            self._mark(mark)
        volume = pos["quantity"] * cfg.partial_tp_fraction
        left_at_stop = (pos["quantity"] - volume) * (self.stop_price(pos) or price)
        if volume * price < MIN_ORDER_KRW or left_at_stop < MIN_ORDER_KRW * 1.01:
            # 소진 처리: 포지션이 작아 가격이 한참 더 올라야 가능 — 매 틱 재검사·로그 대신 이 포지션에선 건너뛴다
            msg = (f"{self.market} {PARTIAL_TP_PREFIX} 건너뜀: 매도 {volume * price:,.0f}원 또는 남는 수량의 손절가 평가 "
                   f"{left_at_stop:,.0f}원이 최소 주문 {MIN_ORDER_KRW:,}원 미만 — 이 포지션에선 다시 시도 안 함")
            self._log("info", msg)
            return msg
        reason = (f"{PARTIAL_TP_PREFIX} +{cfg.partial_tp_pct:g}% 도달 {self.market} (매수가 {pos['avg_buy_price']:,.0f}원 → "
                  f"현재가 {price:,.0f}원) — 보유 수량 {cfg.partial_tp_fraction:.0%} 시장가 매도, 나머지는 기존 규칙 유지")
        meta = {"partial_tp": True, "partial_tp_pct": cfg.partial_tp_pct, "fraction": cfg.partial_tp_fraction,
                "avg_buy_price": pos["avg_buy_price"]} | {k: (ind or {}).get(k) for k in ("close", "ma5", "ma5_prev")}
        try:
            self.sell(price, now, reason, meta=meta, volume=volume)
        except OrderBlocked:  # 주문을 내기 전에 막힘(긴급 정지 등) → 시도 안 한 것으로 되돌린다
            db.set_setting(self.conn, key(PARTIAL_TP_KEY, self.market), "")
            raise
        except OrderFailed:  # 거절: 표시를 남겨 무한 재시도하지 않는다 (나머지는 기존 규칙으로 관리)
            self._log("warning", f"{self.market} {PARTIAL_TP_PREFIX} 주문 실패 — 이 포지션에선 다시 시도 안 함")
            raise
        return reason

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
        """봇 포지션 수량이 실제 코인 잔고(대기 포함)보다 많으면 잔고에 맞춘다 (직접 매도한 경우).
        미확인 주문이 있으면 하지 않는다: 봇이 판 것을 직접 매도로 보고 지우면 그 체결의 손익이 기록되지 않는다."""
        with ORDER_LOCK:  # 확인과 잔고 조회 사이에 다른 스레드의 주문이 끼지 않게
            pos = self.position()
            if not pos or self.pending():
                return
            held = sum(float(b["balance"]) + float(b["locked"]) for b in self.broker.get_balances()
                       if b["currency"] == self.coin)
            if held + 1e-12 < pos["quantity"]:
                with self.conn:  # 커밋이 실패하면 롤백: 쓰기 잠금을 쥔 채 손절로 넘어가면 긴급 정지 기록이 막힌다
                    if held <= 0:
                        self.conn.execute("DELETE FROM positions WHERE market=?", (self.market,))
                    else:
                        self.conn.execute("UPDATE positions SET quantity=? WHERE market=?", (held, self.market))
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
                    # 손절 후에도 진입 신호면 바로 재매수 (운영자 결정 2026-12-21): 매수 신호 기록을 지운다
                    self.sell(price, now, reason, mark=(BUY_BAR_KEY, ""),
                              meta={"stop_mode": self.cfg.stop_mode, "stop_price": stop})
                    done.append(reason)
                except OrderBlocked as e:  # 팔 수 없어도(최소 금액 등) 한도 판단은 계속
                    done.append(f"손절 보류: {e}")
            pos = self.position()

        if not self.halted(now) and (pnl := self.today_pnl(prices, now)) is not None:
            capital = self.day_base(prices, now)["capital"]
            lim = self.cfg.daily_loss_limit_pct
            if lim and capital > 0 and pnl <= -capital * lim / 100:
                db.set_setting(self.conn, HALT_KEY, kst_date(now))
                msg = (f"일일 손실 한도 -{lim:g}% 도달 (계좌 전체 오늘 {pnl:,.0f}원 / 운용 자금 {capital:,.0f}원) "
                       "— 오늘 전 종목 매매 중단, 보유분은 손절만 적용")
                self._log("warning", msg)
                done.append(msg)
        if self.halted(now) or self.pending() or not strategy_ok:
            return done

        if self.market in LEGACY_MARKETS:
            # 정리 전용: SOL은 이득 구간(매수가 위) 오면 바로 전량 매도. 그 외 기존 청산 신호도 유지, 신규/추가 매수 없음
            if pos and price > pos["avg_buy_price"]:
                avg = pos["avg_buy_price"]
                reason = f"{self.market} 정리 매도: 현재가 {price:,.0f}원 > 매수가 {avg:,.0f}원 — 전량 매도"
                self.sell(price, now, reason, mark=(SELL_BAR_KEY, bar_ts))
                done.append(reason)
            elif pos and exit_ and db.get_setting(self.conn, key(SELL_BAR_KEY, self.market)) != bar_ts:
                reason = f"{self.market} 종가 < {MA_PERIOD}일선 이탈 — 전량 매도 (정리 전용)"
                self.sell(price, now, reason, mark=(SELL_BAR_KEY, bar_ts))
                done.append(reason)
            return done

        if early := self.early_bar():
            # 일봉을 못 불러온 동안의 entry=False는 미확정이 아니다 → 불러올 때까지 판단 보류
            if early != bar_ts and (ind or {}).get("ma5_prev") is not None:
                if not entry:  # SELL_BAR 표시 없이: 거절·미체결이면 다 팔릴 때까지 다시 시도 (중복은 pending·잔고 상한이 막는다)
                    reason = f"{self.market} 급등 선진입 미확정 (전일 종가 매수 신호 없음) — 전량 매도"
                    self.sell(price, now, reason, meta={k: ind.get(k) for k in ("close", "ma5", "ma5_prev")})
                    return done + [reason]
                self._mark((EARLY_KEY, ""))
                self._log("info", f"{self.market} 급등 선진입 확정 — 일반 포지션으로 전환, 부족분은 기존 규칙대로 매수")
            else:
                exit_ = False  # 산 날의 이탈 신호는 살 때 이미 알던 것

        if pos and exit_ and db.get_setting(self.conn, key(SELL_BAR_KEY, self.market)) != bar_ts:
            reason = f"{self.market} 종가 < {MA_PERIOD}일선 이탈 — 전량 매도"
            meta = {k: (ind or {}).get(k) for k in ("close", "ma5", "ma5_prev")}
            self.sell(price, now, reason, mark=(SELL_BAR_KEY, bar_ts), meta=meta)
            done.append(reason)
        elif (pos and self.cfg.partial_tp and price * 100 >= pos["avg_buy_price"] * (100 + self.cfg.partial_tp_pct)
              and (msg := self.partial_take_profit(pos, price, now, ind))):
            done.append(msg)
        elif not pos and entry and db.get_setting(self.conn, key(BUY_BAR_KEY, self.market)) != bar_ts:
            skip, meta = self.buy_plan(ind)
            if skip:  # 이 봉 신호는 쓴 것으로 기록: 같은 필터 로그를 초마다 남기지 않게
                self._mark((BUY_BAR_KEY, bar_ts))
                self._log("info", skip)
                return done + [skip]
            reason = f"{self.market} 종가 > {MA_PERIOD}일선·{MA_PERIOD}일선 상승 — 시장가 매수"
            if (vw := meta["weight"] * (2 if meta.get("regime") == "down" else 1)) < 1:
                reason += f" (변동성 비중 {vw * 100:.0f}%)"
            reason += self._regime_note(meta)
            self.buy(now, reason, mark=(BUY_BAR_KEY, bar_ts), meta=meta, prices=prices)
            self._regime_warn(meta)
            done.append(reason)
        elif (pos and entry and db.get_setting(self.conn, key(TOPUP_BAR_KEY, self.market)) != bar_ts
              # 부분 익절한 포지션은 채우지 않는다: 판 몫을 다시 사게 된다
              and db.get_setting(self.conn, key(PARTIAL_TP_KEY, self.market)) != pos["entered_at"]):
            skip, meta = self.buy_plan(ind)
            if skip:
                self._mark((TOPUP_BAR_KEY, bar_ts))
                return done
            reason = f"{self.market} 매수 신호 유지·목표 금액 미달 — 부족분 시장가 추가 매수" + self._regime_note(meta)
            if self.buy(now, reason, mark=(TOPUP_BAR_KEY, bar_ts), meta=meta, prices=prices) or self.pending():
                self._regime_warn(meta)
                done.append(reason)
        elif (not pos and not entry and self.cfg.early_entry and early_signal(ind, price, prices.get(REGIME_MARKET))
              and db.get_setting(self.conn, key(EARLY_KEY, self.market)) != bar_ts):
            skip, meta = self.buy_plan(ind)
            if skip:
                self._mark((EARLY_KEY, bar_ts))
                self._log("info", skip)
                return done + [skip]
            meta |= {"weight": meta["weight"] * 0.5, "early_bar": bar_ts}
            meta |= {k: ind[k] for k in ("day_open", "hour_close", "btc_open")}
            reason = (f"{self.market} 급등 선진입: 1시간봉 종가·BTC 모두 당일 시가 +{EARLY_SURGE_PCT:g}% 이상, 5일선 위 "
                      "— 목표의 절반 시장가 매수") + self._regime_note(meta)
            self.buy(now, reason, mark=(EARLY_KEY, bar_ts), meta=meta, prices=prices)
            self._regime_warn(meta)
            done.append(reason)
        return done

    def _regime_note(self, meta: dict) -> str:
        if meta.get("regime") == "down":
            return f" (하락장 BTC<{REGIME_MA}일선: 목표 절반)"
        return " (하락장 판단 불가: 전액 목표)" if meta.get("regime") == "unknown" else ""

    def _regime_warn(self, meta: dict) -> None:
        """주문이 실제로 나간 뒤에만 기록 (매수 보류 재시도마다 쌓이지 않게)."""
        if meta.get("regime") == "unknown":
            self._log("warning", f"{self.market} 하락장 판단 불가 (BTC {REGIME_MA}일선 데이터 부족·조회 실패) — 전액 목표로 매수")

    def _log(self, level: str, msg: str) -> None:
        db.add_log(self.conn, level, f"[실거래] {msg}")
