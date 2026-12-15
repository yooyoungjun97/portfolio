"""실거래 매매 규칙과 주문 안전장치. 네트워크는 broker(기본 upbit 모듈)로만 — 테스트는 가짜 broker를 넣는다.

확정 규칙 (뮤즈 설계, 운영자 지시):
- 종목 KRW-BTC, KRW-ETH. 종목마다 따로 판단한다: 일봉(KST 09:00 시작), 5일선이 20일선을 상향 돌파한 다음 봉부터
  시장가 매수 (보유 중이면 추가 매수 없음), 하향 돌파한 다음 봉에 전량 시장가 매도.
- 손절: 종목별 매수 체결 평균가 대비 -3%에 닿으면 즉시 그 종목 전량 시장가 매도 (실시간 시세).
- 일일 손실 한도는 계좌 전체 기준: 오늘(KST) 전 종목 실현 + 미실현 변화가 운용 자금의 -5%에 닿으면
  그날 모든 종목의 신규 매수·전략 매도 중단 (손절만 유지).
- 운용 자금: 기본 '전액' 모드 = 원화 잔고 + 봇 보유분(매수 원가). '고정' 모드 = trade_budget_krw.
  종목별 배분(allocation, 기본 50/50)만큼만 그 종목이 쓴다 — 한 종목이 사도 다른 종목 몫은 남는다.
  어떤 경우에도 매수 금액은 사용 가능 원화의 99.9%(수수료 여유)를 넘지 않는다.
- 최소 주문 5,000원 미만은 주문하지 않는다.

안전장치:
- 실거래 활성화(live_enabled)는 기본 꺼짐, 킬 스위치가 걸리면 모든 종목에서 어떤 주문도 나가지 않는다. 주문 직전 DB에서 다시 읽는다.
- 주문 직전 잔고 재조회 + 상한 재확인, /v1/orders/test 검증 후 실주문.
- 중복 주문 방지: (1) 신호가 난 봉을 기록해 같은 신호로 두 번 사지/팔지 않는다 (2) 결과를 모르는 주문(pending)이 있으면
  확인될 때까지 그 종목은 새 주문을, 다른 종목은 새 매수를 내지 않는다 (원화 잔고가 확정되지 않음)
  (3) 주문마다 새 identifier를 붙여 재시작 후 identifier로 결과를 찾는다. (1)(2)는 종목별 설정 키에 저장한다.
- 출금·주문 취소 API는 없다.
"""

import json
import sqlite3
import threading
import time as clock
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from math import floor
from zoneinfo import ZoneInfo

import httpx

from coin_backend import db, upbit
from coin_backend.backtest import MIN_ORDER_KRW, Candle, signals
from coin_backend.pnl import FEE_RATE, realized_pnl

KST = ZoneInfo("Asia/Seoul")
MARKETS = ("KRW-BTC", "KRW-ETH")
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
CONFIRM_PHRASE = "실거래 시작"
STOP_LOSS_PREFIX = "손절"
ORDER_WAIT = (0.3, 0.5, 1.0, 1.5, 2.0)  # 시장가 주문 체결 확인 재조회 간격(초)
UNKNOWN_ORDER_GRACE_SEC = 300  # 결과 모르는 주문이 조회에 404면, 이 시간이 지나야 '생성 안 됨'으로 본다
# 주문·결과 기록은 한 번에 하나만: 엔진 스레드와 긴급 정지 요청이 같은 주문을 두 번 기록하거나,
# 긴급 정지 중에 주문이 나가는 경합을 막는다 (서버 프로세스 하나 기준)
ORDER_LOCK = threading.RLock()


@dataclass
class Config:
    budget_mode: str = "all"  # 'all' = 원화 잔고 + 봇 보유분 전체, 'fixed' = trade_budget_krw (전 종목 합계)
    trade_budget_krw: float = 50_000
    stop_loss_pct: float = 3.0
    daily_loss_limit_pct: float = 5.0
    allocation: dict = field(default_factory=lambda: {m: 100 / len(MARKETS) for m in MARKETS})  # 종목별 %, 합 ≤ 100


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
    봉 i의 신호 = 봉 i-2 → i-1 종가 사이에 5일선이 20일선을 상향(매수)·하향(매도) 돌파."""
    c = completed + [Candle(bar_ts, price, price, price, price)]
    entry, exit_, _ = signals("ma_cross", c, MA_PARAMS)
    return entry[-1] is not None, exit_[-1] is not None


def share(cfg: Config, market: str) -> float:
    return max(0.0, float(cfg.allocation.get(market, 0))) / 100


def buy_amount(cfg: Config, market: str, krw_available: float, capital: float) -> int:
    """이번 매수에 쓸 원화(정수) = min(운용 자금 × 종목 배분, 사용 가능 원화의 99.9%).
    capital = 전액 모드의 운용 자금(원화 잔고 + 봇 보유분 매수 원가). 고정 모드는 trade_budget_krw를 쓴다."""
    base = cfg.trade_budget_krw if cfg.budget_mode == "fixed" else capital
    return max(0, floor(min(krw_available * ALL_IN_RATIO, base * share(cfg, market))))


def fmt_volume(v: float) -> str:
    """수량을 소수 8자리로 내림 (잔고보다 많이 팔지 않게)."""
    return str(Decimal(str(v)).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN))


class Trader:
    """실거래 계좌에서 한 종목의 봇 몫. 상태는 DB(settings·positions·trades)에 있으므로 재시작해도 그대로다.
    positions의 종목 행 = 이 봇이 산 수량 (운영자이 직접 산 코인은 건드리지 않는다).
    킬 스위치·활성화·일일 손실 한도는 계좌 전체 공통이다."""

    def __init__(self, conn: sqlite3.Connection, broker=upbit, sleep=clock.sleep, market: str = MARKETS[0]):
        if market not in MARKETS:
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

    def pending(self, market: str | None = None) -> dict | None:
        raw = db.get_setting(self.conn, key(PENDING_KEY, market or self.market))
        return json.loads(raw) if raw else None

    def any_pending(self) -> bool:
        return any(self.pending(m) for m in MARKETS)

    def _set_pending(self, value: dict | None) -> None:
        db.set_setting(self.conn, key(PENDING_KEY, self.market), json.dumps(value) if value else "")

    def position(self, market: str | None = None) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM positions WHERE market=?", (market or self.market,)).fetchone()

    def positions(self) -> dict[str, sqlite3.Row]:
        return {m: p for m in MARKETS if (p := self.position(m))}

    def balances(self) -> tuple[float, float, float]:
        """(사용 가능 원화, 사용 가능 이 종목 코인, 주문 대기 포함 원화)."""
        krw = coin = krw_total = 0.0
        for b in self.broker.get_balances():
            if b["currency"] == "KRW":
                krw, krw_total = float(b["balance"]), float(b["balance"]) + float(b["locked"])
            elif b["currency"] == self.coin:
                coin = float(b["balance"])
        return krw, coin, krw_total

    def capital(self, krw_total: float) -> float:
        """전액 모드 운용 자금 = 원화(대기 포함) + 봇 보유분 매수 원가. 가격 변동과 무관해 종목 몫이 흔들리지 않는다."""
        return krw_total + sum(p["quantity"] * p["avg_buy_price"] for p in self.positions().values())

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

    def buy(self, now: datetime, reason: str, mark: tuple[str, str] | None = None) -> dict | None:
        with ORDER_LOCK:
            self._buy(now, reason, mark)
        return self._await_fill(now)  # 잠금 밖에서 기다린다: 다른 종목 손절·긴급 정지가 막히지 않게

    def _buy(self, now: datetime, reason: str, mark: tuple[str, str] | None) -> None:
        self._guard()
        if self.position():
            raise OrderBlocked(f"{self.market} 이미 보유 중 — 추가 매수 없음")
        if self.any_pending():  # 다른 종목 주문 결과를 모르면 원화 잔고·운용 자금이 확정되지 않는다
            raise OrderBlocked("다른 종목의 주문 결과 확인 대기 — 매수 보류")
        krw, _, krw_total = self.balances()  # 주문 직전 잔고 재확인
        capital = self.capital(krw_total)
        amount = buy_amount(self.cfg, self.market, krw, capital)
        if amount < MIN_ORDER_KRW:
            raise OrderBlocked(f"{self.market} 매수 가능 금액 {amount:,}원 < 최소 주문 {MIN_ORDER_KRW:,}원")
        # 상한 재확인 (buy_amount가 지켜도 한 번 더: 이 줄이 마지막 방어선)
        budget = self.cfg.trade_budget_krw if self.cfg.budget_mode == "fixed" else capital
        if amount > krw * ALL_IN_RATIO or amount > budget * share(self.cfg, self.market):
            raise OrderBlocked(f"{self.market} 매수 금액 {amount:,}원이 상한을 넘음")
        body = {"market": self.market, "side": "bid", "ord_type": "price", "price": str(amount)}
        self._send(body, reason, now, mark)

    def sell(self, price: float, now: datetime, reason: str, mark: tuple[str, str] | None = None) -> dict | None:
        with ORDER_LOCK:
            self._sell(price, now, reason, mark)
        return self._await_fill(now)

    def _sell(self, price: float, now: datetime, reason: str, mark: tuple[str, str] | None) -> None:
        self._guard()
        pos = self.position()
        if not pos:
            raise OrderBlocked(f"{self.market} 보유 포지션 없음")
        _, coin, _ = self.balances()
        volume = fmt_volume(min(pos["quantity"], coin))  # 봇이 산 수량까지만, 실제 잔고를 넘지 않게
        if float(volume) * price < MIN_ORDER_KRW:
            self.sync_position()  # 직접 팔아 잔고가 없으면 유령 포지션을 정리
            raise OrderBlocked(f"매도 금액 {float(volume) * price:,.0f}원 < 최소 주문 {MIN_ORDER_KRW:,}원 — 매도 불가")
        body = {"market": self.market, "side": "ask", "ord_type": "market", "volume": volume}
        self._send(body, reason, now, mark)

    def _send(self, body: dict, reason: str, now: datetime, mark: tuple[str, str] | None) -> None:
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
                   "sent_at": datetime.now(UTC).isoformat(), "post": "unknown", "uuid": None}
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
        return self._record(order, p["reason"], now or datetime.now(UTC))

    def _record(self, order: dict, reason: str, now: datetime) -> dict | None:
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
        if order["side"] == "bid":
            if pos:  # 정상 흐름에선 없음. 있으면 평단 합산
                qty = pos["quantity"] + volume
                avg = (pos["quantity"] * pos["avg_buy_price"] + funds) / qty
                self.conn.execute("UPDATE positions SET quantity=?, avg_buy_price=? WHERE market=?", (qty, avg, self.market))
            else:
                self.conn.execute("INSERT INTO positions(market, quantity, avg_buy_price, entered_at) VALUES (?,?,?,?)",
                                  (self.market, volume, price, ts))
        else:
            if pos:
                realized = realized_pnl(volume, price, pos["avg_buy_price"])
                left = pos["quantity"] - volume
                if left * price < 1:  # 1원 미만 잔량은 포지션 종료로 본다
                    self.conn.execute("DELETE FROM positions WHERE market=?", (self.market,))
                else:
                    self.conn.execute("UPDATE positions SET quantity=? WHERE market=?", (left, self.market))
        self.conn.execute("INSERT INTO trades(executed_at, market, side, price, quantity, fee, realized_pnl, reason, "
                          "is_paper) VALUES (?,?,?,?,?,?,?,?,0)",
                          (ts, self.market, "buy" if order["side"] == "bid" else "sell", price, volume, fee, realized, reason))
        self.conn.commit()
        self._log("info", f"체결 기록: {order['side']} {volume} @ {price:,.0f}원, 수수료 {fee:,.0f}원 ({reason})")
        return {"side": order["side"], "price": price, "volume": volume, "fee": fee, "reason": reason}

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
                stop_ok: bool = True, strategy_ok: bool = True, prices: dict[str, float] | None = None) -> list[str]:
        """이 종목 시세 한 번 처리. 순서: 킬·비활성 → 미확인 주문 → 손절 → 일일 손실 한도(계좌 전체) → 전략.
        prices = 다른 종목 최근 시세 (계좌 전체 손실 계산용). 일어난 일 목록."""
        prices = (prices or {}) | {self.market: price}
        if self.killed() or not self.enabled():
            return []
        if self.pending():
            self.reconcile(now)
            if self.pending():
                return ["이전 주문 결과 확인 대기"]
        done: list[str] = []
        pos = self.position()
        sl = self.cfg.stop_loss_pct
        if pos and sl and price <= pos["avg_buy_price"] * (1 - sl / 100):
            reason = f"{STOP_LOSS_PREFIX} -{sl:g}% 도달 {self.market} (매수가 {pos['avg_buy_price']:,.0f}원 → 현재가 {price:,.0f}원)"
            if stop_ok:
                try:
                    self.sell(price, now, reason)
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

        if pos and exit_ and db.get_setting(self.conn, key(SELL_BAR_KEY, self.market)) != bar_ts:
            reason = f"{self.market} 이동평균 하향 돌파 (5일선 < 20일선) — 전량 매도"
            self.sell(price, now, reason, mark=(SELL_BAR_KEY, bar_ts))
            done.append(reason)
        elif not pos and entry and db.get_setting(self.conn, key(BUY_BAR_KEY, self.market)) != bar_ts:
            reason = f"{self.market} 이동평균 상향 돌파 (5일선 > 20일선) — 시장가 매수"
            self.buy(now, reason, mark=(BUY_BAR_KEY, bar_ts))
            done.append(reason)
        return done

    def _log(self, level: str, msg: str) -> None:
        db.add_log(self.conn, level, f"[실거래] {msg}")
