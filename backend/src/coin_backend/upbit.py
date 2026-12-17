"""업비트 REST 클라이언트. 조회 + 주문(생성·주문 테스트·단건 조회)만 — 출금·취소 API는 의도적으로 구현하지 않는다.

주문 함수는 live.py의 안전장치(실거래 활성화·킬 스위치·상한 재확인)를 거쳐서만 부른다."""

import hashlib
import os
import uuid
from urllib.parse import unquote, urlencode

import httpx
import jwt

BASE_URL = "https://api.upbit.com/v1"
_client = httpx.Client(base_url=BASE_URL, timeout=5.0)
_krw_markets: set[str] | None = None


def has_keys() -> bool:
    return bool(os.getenv("UPBIT_ACCESS_KEY") and os.getenv("UPBIT_SECRET_KEY"))


def _get(path: str, params: dict | None = None, headers: dict | None = None):
    r = _client.get(path, params=params, headers=headers)
    r.raise_for_status()
    return r.json()


def krw_markets() -> set[str]:
    """원화 마켓 목록 (예: {"KRW-BTC", ...}). 프로세스 동안 캐시."""
    global _krw_markets
    if _krw_markets is None:
        _krw_markets = {m["market"] for m in _get("/market/all") if m["market"].startswith("KRW-")}
    return _krw_markets


def tradable(market: str) -> bool:
    """신규 상장 확인 (캐시 없음): 마켓 목록에 있고 실제 체결이 있었으면 True. 상장 연기·거래 시작 전이면 False."""
    if market not in {m["market"] for m in _get("/market/all")}:
        return False
    if _krw_markets is not None:  # 대시보드 현재가 조회(get_prices)가 새 종목을 빼먹지 않게
        _krw_markets.add(market)
    try:
        t = _get("/ticker", {"markets": market})
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (400, 404):  # 목록엔 있지만 시세가 아직 없음 = 거래 전
            return False
        raise
    return bool(t) and float(t[0].get("acc_trade_volume_24h") or 0) > 0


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
    return _get("/accounts", headers=_auth())


def _post(path: str, body: dict):
    r = _client.post(path, json=body, headers=_auth(body))
    r.raise_for_status()
    return r.json()


def test_order(body: dict) -> dict:
    """주문 형식·주문 가능 여부만 검증 (POST /v1/orders/test). 주문은 생성되지 않는다."""
    return _post("/orders/test", body)


def create_order(body: dict) -> dict:
    """실주문 (POST /v1/orders). body 값은 문자열: 시장가 매수 {side: bid, ord_type: price, price},
    시장가 매도 {side: ask, ord_type: market, volume}."""
    return _post("/orders", body)


def get_order(uuid_: str | None = None, identifier: str | None = None) -> dict:
    """단건 주문 조회 (GET /v1/order). uuid 또는 identifier."""
    params = {"uuid": uuid_} if uuid_ else {"identifier": identifier}
    return _get("/order", params, _auth(params))


def error_message(e: Exception) -> str:
    """업비트 오류 응답 {"error": {"name", "message"}}에서 사람이 읽을 메시지."""
    if isinstance(e, httpx.HTTPStatusError):
        try:
            err = e.response.json()["error"]
            return f"{e.response.status_code} {err.get('name')}: {err.get('message')}"
        except (ValueError, KeyError, TypeError):
            return f"HTTP {e.response.status_code}"
    return str(e) or type(e).__name__
