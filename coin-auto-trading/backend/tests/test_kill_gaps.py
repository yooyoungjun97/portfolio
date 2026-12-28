"""긴급 정지 회귀 테스트: 휴대폰(Tailscale) 화면의 긴급 정지, 429 재전송 직전 정지 확인.
주소·이름은 모두 가짜. 주문은 가짜 HTTP 클라이언트로만 — 네트워크를 쓰지 않는다."""

import asyncio
import socket
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest

from coin_backend import db, live, main, upbit
from test_live import (  # noqa: F401  (api·tmp_db는 fixture)
    BAR, T0, FakeBroker, api, fake_response, tmp_db, trader, trades,
)

IP, NAME = "100.64.0.7", "my-mac.example-net.ts.net"
KILL = "/api/live/kill"


# ---- 1. 휴대폰 긴급 정지 ----

class FakeSocket:
    ip = IP

    def __init__(self, *a):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def connect(self, addr):
        if self.ip is None:
            raise OSError("Network is unreachable")

    def getsockname(self):
        return self.ip, 50000


@pytest.fixture
def tailnet(monkeypatch):
    """main이 보는 socket만 가짜로. lookups = 이름을 조회한 IP."""
    lookups = []

    class FakeModule:
        AF_INET, SOCK_DGRAM = socket.AF_INET, socket.SOCK_DGRAM
        socket = type("S", (FakeSocket,), {})

        @staticmethod
        def gethostbyaddr(ip):
            lookups.append(ip)
            return NAME, [], [ip]
    FakeModule.lookups = lookups
    monkeypatch.setattr(main, "socket", FakeModule, raising=False)
    return FakeModule


def kill(api, origin, **headers):
    return api.post(KILL, headers={"origin": origin, **headers})


@pytest.mark.parametrize("host,lookups", [(IP, 0), (NAME, 1), ("my-mac", 1)])
def test_phone_kill_from_own_tailnet_origin(api, tailnet, host, lookups):
    r = kill(api, f"http://{host}:5173")
    assert r.status_code == 200 and r.json()["killed"]
    assert len(tailnet.lookups) == lookups  # IP가 바로 맞으면 이름을 조회하지 않는다


@pytest.mark.parametrize("origin", [
    "http://100.64.0.8:5173", "http://other-mac:5173", "http://other-mac.example-net.ts.net:5173",
    "http://my-mac.other-net.ts.net:5173", "http://my-mac.example-net.ts.net.evil.example:5173",
    f"http://{IP}:8080", f"http://{NAME}:8080", f"http://{IP}", f"https://{IP}:5173", f"https://{NAME}:5173",
    "https://evil.example", "http://evil.example:5173", "null", "",
])
def test_kill_rejects_other_origins(api, tailnet, origin):
    assert kill(api, origin).status_code == 403
    assert not api.get("/api/live/status").json()["killed"]


@pytest.mark.parametrize("host", [IP, NAME, "my-mac"])
def test_phone_kill_still_needs_header_and_skips_lookup(api, tailnet, host):
    assert kill(api, f"http://{host}:5173", **{"x-coinbot": "0"}).status_code == 403
    assert tailnet.lookups == []


@pytest.mark.parametrize("host", [IP, NAME, "my-mac"])
@pytest.mark.parametrize("method,path,body", [
    ("POST", "/api/live/kill/release", {"confirm": "정지 해제"}), ("POST", "/api/live/enable", {"confirm": "실거래 시작"}),
    ("POST", "/api/live/disable", None), ("PUT", "/api/live/config", {"partial_tp": False}),
    ("POST", "/api/live/drawdown/reset", {"confirm": "고점 재설정"}), ("POST", "/api/backtest", {}), ("PUT", KILL, None),
])
def test_tailnet_origin_cannot_use_other_writes(api, tailnet, host, method, path, body):
    assert api.request(method, path, json=body, headers={"origin": f"http://{host}:5173"}).status_code == 403


@pytest.mark.parametrize("ip", [None, "192.168.0.5"])
def test_tailscale_off_is_plain_403(api, tailnet, ip):
    tailnet.socket.ip = ip
    for host in (IP, NAME, "my-mac", "192.168.0.5"):
        assert kill(api, f"http://{host}:5173").status_code == 403
    assert tailnet.lookups == []
    assert kill(api, "http://localhost:5173").status_code == 200


@pytest.mark.parametrize("answer", [socket.herror("없음"), "my-mac.example.com", "ts.net"])
def test_name_lookup_failure_or_foreign_name_allows_ip_only(api, tailnet, monkeypatch, answer):
    def lookup(ip):
        if isinstance(answer, Exception):
            raise answer
        return answer, [], [ip]
    monkeypatch.setattr(tailnet, "gethostbyaddr", staticmethod(lookup))
    for host in (NAME, "my-mac", "my-mac.example.com", "ts.net", "ts"):
        assert kill(api, f"http://{host}:5173").status_code == 403
    assert kill(api, f"http://{IP}:5173").status_code == 200


def test_hung_name_lookup_blocks_neither_event_loop_nor_ip_kill(tailnet, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(tailnet, "gethostbyaddr", staticmethod(lambda ip: release.wait(5) and (NAME, [], [ip])))
    monkeypatch.setattr(main, "NAME_LOOKUP_SEC", 0.2, raising=False)

    async def go():
        named = asyncio.create_task(main._is_own_tailnet_origin(f"http://{NAME}:5173"))
        await asyncio.sleep(0.01)
        t = time.monotonic()
        assert await main._is_own_tailnet_origin(f"http://{IP}:5173")
        assert time.monotonic() - t < 0.1 and not named.done()
        assert await named is False
    try:
        asyncio.run(go())
    finally:
        release.set()


# ---- 2. 429 재전송 직전 정지 확인 ----

class Upbit(FakeBroker):
    """create_order만 진짜 upbit 모듈을 거친다: 첫 전송은 429, 재전송은 체결."""

    def __init__(self, monkeypatch, during_wait=lambda: None, **kw):
        super().__init__(**kw)
        self.posts, self.throttle = [], True
        monkeypatch.setattr(upbit, "_auth", lambda params=None: {})
        monkeypatch.setattr(upbit._client, "post", self.post)
        monkeypatch.setattr(upbit.time, "sleep", lambda s: during_wait())

    def post(self, path, json, headers):
        self.posts.append(json)
        if self.throttle:
            self.throttle = False
            return fake_response(429, {"Retry-After": "1"})
        return httpx.Response(200, json=super().create_order(json), request=httpx.Request("POST", "https://x"))

    def create_order(self, body, **kw):
        return upbit.create_order(body, **kw)


def press(key, value):
    """다른 연결(대시보드 요청)에서 누른다."""
    with closing(db.connect()) as c:
        db.set_setting(c, key, value)


STOPS = {"kill": (live.KILL_KEY, "1"), "disable": (live.ENABLED_KEY, "0")}
# 이름: (매수가, 현재가, 매수 신호). 포지션이 없는 매수는 매수가 None
CASES = {"buy": (None, 100e6, True), "stop_loss": (100e6, 90e6, False), "partial_tp": (100e6, 111e6, False)}


def setup(c, b, case):
    avg, price, entry = CASES[case]
    db.set_setting(c, live.ENABLED_KEY, "1")
    b.price = price
    if avg:
        b.btc = 0.005
        c.execute("INSERT INTO positions(market,quantity,avg_buy_price,entered_at) VALUES('KRW-BTC',0.005,?,?)",
                  (avg, T0.isoformat()))
        c.commit()
    return lambda: trader(c, b).on_tick(price, T0, entry, False, BAR)


def tick(run):
    try:
        return run()
    except live.OrderBlocked as e:
        return [str(e)]


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("case", CASES)
def test_stop_pressed_during_429_wait_blocks_resend(tmp_db, monkeypatch, case, stop):
    b = Upbit(monkeypatch, lambda: press(*STOPS[stop]))
    with closing(db.connect()) as c:
        run = setup(c, b, case)
        before = [tuple(r) for r in c.execute("SELECT * FROM positions")]
        assert "재전송 직전" in tick(run)[0]
        assert len(b.posts) == 1 and b.orders == []
        t = trader(c, b)
        assert t.pending() is None and trades(c) == []
        assert [tuple(r) for r in c.execute("SELECT * FROM positions")] == before
        for k in (live.BUY_BAR_KEY, live.SELL_BAR_KEY, live.PARTIAL_TP_KEY):
            assert not db.get_setting(c, live.key(k, "KRW-BTC"))
        # 해제하고 다시 켜면 같은 신호로 정상 주문
        press(live.KILL_KEY, "0")
        press(live.ENABLED_KEY, "1")
        tick(run)
        assert len(b.orders) == 1 and len(trades(c)) == 1


@pytest.mark.parametrize("case", CASES)
def test_429_resend_unchanged_when_not_stopped(tmp_db, monkeypatch, case):
    b = Upbit(monkeypatch)
    with closing(db.connect()) as c:
        tick(setup(c, b, case))
        assert len(b.posts) == 2 and b.posts[0] == b.posts[1]  # 같은 identifier로 한 번만 재전송
        assert len(b.orders) == 1 and len(trades(c)) == 1 and trader(c, b).pending() is None


@pytest.mark.parametrize("clear_fails", [False, True])
def test_failed_stop_check_does_not_send_or_leave_pending(tmp_db, monkeypatch, clear_fails):
    broken = []
    b = Upbit(monkeypatch, lambda: broken.append(1))
    lookup = b.get_order
    b.get_order = lambda **k: lookup(**k) if b.orders else pytest.fail("보내지 않은 주문은 조회하지 않는다")
    get, put = db.get_setting, db.set_setting

    def locked(real, fails):
        def f(*a, **k):
            if broken and fails:
                raise sqlite3.OperationalError("database is locked")
            return real(*a, **k)
        return f
    with closing(db.connect()) as c:
        run = setup(c, b, "stop_loss")
        t = trader(c, b)
        monkeypatch.setattr(db, "get_setting", locked(get, True))
        monkeypatch.setattr(db, "set_setting", locked(put, clear_fails))
        with pytest.raises(live.OrderBlocked, match="확인 실패"):
            t.sell(b.price, T0, "손절")
        assert len(b.posts) == 1 and b.orders == []
        broken.clear()  # DB 복구
        assert (t.pending() is not None) == clear_fails
        assert run()[0].startswith(live.STOP_LOSS_PREFIX)  # 다음 틱에 바로 다시 손절
        assert len(b.orders) == 1 and t.pending() is None and len(trades(c)) == 1


def test_upbit_send_checks_right_before_resend_only(monkeypatch):
    events, responses = [], []
    monkeypatch.setattr(upbit, "_auth", lambda params=None: {})
    monkeypatch.setattr(upbit.time, "sleep", lambda s: events.append("sleep"))
    monkeypatch.setattr(upbit._client, "post", lambda *a, **k: events.append("post") or responses.pop(0))

    def order(*rs, check=lambda: events.append("check")):
        events.clear()
        responses[:] = rs
        try:
            upbit.create_order({}, before_resend=check)
        except (httpx.HTTPStatusError, live.OrderBlocked):
            events.append("error")
        return events[:]

    def stop():
        raise live.OrderBlocked("정지")
    assert order(fake_response(200)) == ["post"]
    assert order(fake_response(429), fake_response(200)) == ["post", "sleep", "check", "post"]
    assert order(fake_response(429), fake_response(429)) == ["post", "sleep", "check", "post", "error"]
    assert order(fake_response(418)) == ["post", "error"]
    assert order(fake_response(429), check=stop) == ["post", "sleep", "error"]
    events.clear()
    responses[:] = [fake_response(429), fake_response(200)]
    upbit.test_order({})  # 주문 테스트 재시도는 그대로
    assert events == ["post", "sleep", "post"]
