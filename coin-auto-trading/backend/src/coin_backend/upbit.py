"""업비트 REST 클라이언트. 조회 + 주문(생성·주문 테스트·단건 조회)만 — 출금·취소 API는 의도적으로 구현하지 않는다.

주문 함수는 live.py의 안전장치(실거래 활성화·킬 스위치·상한 재확인)를 거쳐서만 부른다."""

import hashlib
import os
import time
import uuid
from urllib.parse import unquote, urlencode

import httpx
import jwt

BASE_URL = "https://api.upbit.com/v1"
_client = httpx.Client(base_url=BASE_URL, timeout=5.0)
_krw_markets: set[str] | None = None
THROTTLED = (418, 429)  # 429 = 요청 수 제한 초과, 418 = 제한을 계속 넘겨 일시 차단
THROTTLE_WAIT_MAX = 2.0  # 429 재시도 전 최대 대기(초). 길면 호출한 틱 루프 전체가 멈춘다


def has_keys() -> bool:
    return bool(os.getenv("UPBIT_ACCESS_KEY") and os.getenv("UPBIT_SECRET_KEY"))


def throttle_wait(r: httpx.Response) -> float | None:
    """요청 수 제한 응답(429/418)이면 기다릴 초 (Retry-After, 없으면 1초). 아니면 None."""
    if r.status_code not in THROTTLED:
        return None
    try:
        return max(float(r.headers.get("Retry-After", 1)), 0.0)
    except ValueError:
        return 1.0


def _send(call, before_resend=None):
    """429면 Retry-After만큼(최대 THROTTLE_WAIT_MAX) 쉬고 한 번만 다시 보낸다. 418(차단)은 바로 올린다.
    before_resend: 쉬고 난 뒤 재전송 바로 앞에서 부른다. 예외를 내면 보내지 않는다.
    call은 시도마다 인증 헤더를 새로 만든다 (nonce 재사용 불가). 429 주문은 생성되지 않으므로 같은 identifier로 재전송해도 안전."""
    r = call()
    if r.status_code == 429:
        time.sleep(min(throttle_wait(r), THROTTLE_WAIT_MAX))
        if before_resend:
            before_resend()
        r = call()
    r.raise_for_status()
    return r.json()


def _get(path: str, params: dict | None = None, auth: bool = False):
    return _send(lambda: _client.get(path, params=params, headers=_auth(params) if auth else None))


def krw_markets() -> set[str]:
    """원화 마켓 목록 (예: {"KRW-BTC", ...}). 프로세스 동안 캐시."""
    global _krw_markets
    if _krw_markets is None:
        _krw_markets = {m["market"] for m in _get("/market/all") if m["market"].startswith("KRW-")}
    return _krw_markets


def get_prices(markets: list[str]) -> dict[str, float]:
    """현재가. 원화 마켓에 없는 종목은 결과에서 빠진다."""
    valid = [m for m in markets if m in krw_markets()]
    if not valid:
        return {}
    return {t["market"]: float(t["trade_price"]) for t in _get("/ticker", {"markets": ",".join(valid)})}


def get_candles(market: str, unit: str = "days", count: int = 30, to: str | None = None) -> list[dict]:
    """캔들 조회 (최신순, 최대 200개). unit: "days" | "weeks" | "months" | 분봉 숫자("1","3","5","15","30","60","240").
    to: 이 시각 이전 캔들만 (UTC ISO8601, 예 "2026-01-01T00:00:00Z")."""
    path = f"/candles/{unit}" if unit in ("days", "weeks", "months") else f"/candles/minutes/{unit}"
    params = {"market": market, "count": count} | ({"to": to} if to else {})
    return _get(path, params)


def _auth(params: dict | None = None) -> dict:
    """JWT 인증 헤더. 파라미터가 있으면 query_hash = SHA512(인코딩하지 않은 key=value&...) (업비트 문서)."""
    if not has_keys():
        raise RuntimeError("UPBIT_ACCESS_KEY / UPBIT_SECRET_KEY 가 설정되지 않았습니다")
    payload = {"access_key": os.environ["UPBIT_ACCESS_KEY"], "nonce": str(uuid.uuid4())}
    if params:
        query = unquote(urlencode(params, doseq=True))
        payload |= {"query_hash": hashlib.sha512(query.encode()).hexdigest(), "query_hash_alg": "SHA512"}
    return {"Authorization": f"Bearer {jwt.encode(payload, os.environ['UPBIT_SECRET_KEY'], algorithm='HS512')}"}


def get_balances() -> list[dict]:
    """잔고 조회. .env에 키가 있을 때만 호출 가능."""
    return _get("/accounts", auth=True)


def _post(path: str, body: dict, before_resend=None):
    return _send(lambda: _client.post(path, json=body, headers=_auth(body)), before_resend)


def test_order(body: dict) -> dict:
    """주문 형식·주문 가능 여부만 검증 (POST /v1/orders/test). 주문은 생성되지 않는다."""
    return _post("/orders/test", body)


def create_order(body: dict, before_resend=None) -> dict:
    """실주문 (POST /v1/orders). body 값은 문자열: 시장가 매수 {side: bid, ord_type: price, price},
    시장가 매도 {side: ask, ord_type: market, volume}. before_resend는 _send 참고 (429 재전송 직전 정지 확인)."""
    return _post("/orders", body, before_resend)


def get_order(uuid_: str | None = None, identifier: str | None = None) -> dict:
    """단건 주문 조회 (GET /v1/order). uuid 또는 identifier."""
    params = {"uuid": uuid_} if uuid_ else {"identifier": identifier}
    return _get("/order", params, auth=True)


def get_open_orders() -> list[dict]:
    """체결 대기(wait) 주문 목록 (GET /v1/orders/open, 기본 최대 100건). 조회 전용."""
    return _get("/orders/open", auth=True)


def error_message(e: Exception) -> str:
    """업비트 오류 응답 {"error": {"name", "message"}}에서 사람이 읽을 메시지."""
    if isinstance(e, httpx.HTTPStatusError):
        try:
            err = e.response.json()["error"]
            return f"{e.response.status_code} {err.get('name')}: {err.get('message')}"
        except (ValueError, KeyError, TypeError):
            return f"HTTP {e.response.status_code}"
    return str(e) or type(e).__name__
