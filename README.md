# 코인자동매매

업비트 원화 마켓 자동매매 시스템 (개인용). 현재 **1단계(기반) + 2단계 일부(대시보드) + 3단계(백테스트) + 4단계(페이퍼 트레이딩)** — 매매는 가상 체결만 하며 **실주문 기능은 없다.**

- `backend/` Python 3.14 + FastAPI (uv)
- `frontend/` React + TypeScript + Vite

## 실행

```bash
# 1) 백엔드 — http://127.0.0.1:8000
cd backend
cp .env.example .env        # 키를 넣지 않으면 데모 모드
uv run uvicorn coin_backend.main:app --reload

# 2) 프론트엔드 — http://localhost:5173 (/api 는 백엔드로 프록시)
cd frontend
npm install
npm run dev
```

## 모드

| 조건 | 동작 |
|---|---|
| `.env`에 `UPBIT_ACCESS_KEY`·`UPBIT_SECRET_KEY` 없음 | **데모 모드**: 샘플 보유분 + 업비트 공개 시세(실패 시 샘플 시세). 화면에 "데모 모드" 배지 |
| 키 있음 | 실계좌 잔고 조회 (`/v1/accounts`). DB `backend/data/coin.db` 생성 |

- 업비트 키는 **자산조회 권한만** 부여한다. 출금 권한 금지.
- API에 인증이 없으므로 백엔드를 `--host 0.0.0.0`으로 띄우지 않는다 (기본 127.0.0.1만 허용).
- 총 손익 수익률은 `settings` 테이블에 `principal_krw`(투입 원금)를 넣어야 표시된다:
  `sqlite3 backend/data/coin.db "INSERT INTO settings(key,value,changed_at) VALUES('principal_krw','1000000',datetime('now'))"`

## API

- `GET /api/health` — 상태, 모드, `order_enabled: false`, `engine: "paper"`
- `GET /api/dashboard` — 총자산, 오늘 손익, 총 손익(금액·%), 보유 목록
- `GET /api/strategies` — 전략 목록과 파라미터 범위
- `POST /api/backtest` — 백테스트. 예:
  ```json
  {"strategy": "ma_cross", "market": "KRW-BTC", "unit": "day", "start": "2025-12-15", "end": "2026-12-14",
   "split_date": "2026-06-15", "params": {"short": 5, "long": 20}, "stop_loss_pct": 3, "slippage_pct": 0.05}
  ```
  `split_date`를 주면 학습 `[start, split)`·검증 `[split, end]` 구간을 따로 계산해 `train`·`test`로 돌려준다.

## 페이퍼 트레이딩 (`backend/src/coin_backend/paper.py`, `engine.py`)

실시간 시세로 가상 매매한다. 업비트에는 시세(공개 WebSocket·캔들)만 요청하고 주문은 보내지 않는다.

- 시세: `wss://api.upbit.com/websocket/v1` ticker. 60초간 시세가 없거나 끊기면 1초→최대 60초 백오프로 재연결. 틱은 1초에 한 번만 처리.
- 전략 판단: 설정한 봉(`day`=KST 09시 시작 일봉, `hour`)의 완성된 캔들로 백테스트와 같은 `signals()`를 돌린다. 기본 이동평균 교차(5/20, 일봉). 신호가 난 봉 동안 첫 틱에 체결.
- 가상 체결: 현재가 ± 슬리피지(기본 0.05%, 불리한 방향), 수수료 0.05%. 최소 주문 5,000원. 한 번에 한 종목만 보유.
- 리스크 규칙 (전략보다 먼저, 틱마다): 킬 스위치 → 오늘 중단 여부 → **손절**(매수 체결가 대비 -3%, 설정) → **일일 손실 한도**(KST 00시 총자산 대비 -5%, 설정: 닿으면 전량 매도 후 그날 매매 중단) → 전략. 손절한 봉에서는 다시 사지 않는다.
- **긴급 정지(킬 스위치)**: 엔진을 멈추고 보유분을 현재가로 전량 매도. 해제(`/kill/release`) 전에는 시작할 수 없다. 서버를 재시작해도 유지.
- 기록: 모든 가상 체결은 `trades`(`is_paper=1`)에 매매 이유와 함께, 보유는 `positions`, KST 날짜별 첫 틱(=자정 직후) 총자산은 `daily_snapshots`(`is_paper=1`), 엔진 이벤트는 `logs`.
- 재시작 복원: 계좌 원화는 계좌 시작 이후 체결 기록으로 계산하고, 포지션·설정·킬 스위치·실행 여부는 DB에 있다. 서버가 꺼질 때 엔진이 돌고 있었으면 서버 시작 시 자동 재개.
- 설정 변경은 엔진 정지 상태에서만. 보유 중에는 종목·봉·전략·원금을 바꿀 수 없다. `initial_krw`를 바꾸면 가상 계좌를 새로 연다 (이전 거래 기록은 남는다).

API (교차 출처 POST/PUT은 403):

- `GET /api/engine/status` — 실행·연결·킬·중단 상태, 현재가, 가상 계좌(총자산·원화·오늘/총 손익·포지션)
- `POST /api/engine/start` · `/stop` · `/kill` · `/kill/release`
- `GET /api/engine/config`, `PUT /api/engine/config` — 예: `{"strategy": "ma_cross", "params": {"short": 5, "long": 20}, "unit": "day", "stop_loss_pct": 3, "daily_loss_limit_pct": 5, "position_pct": 100, "initial_krw": 1000000}`
- `GET /api/engine/snapshots` — 날짜별 00시 총자산
- `GET /api/trades?limit=100&offset=0` — 거래 내역 (기본 페이퍼만, 최신순)

## 백테스트 (`backend/src/coin_backend/backtest.py`, `candles.py`)

- 캔들: 업비트 공개 API에서 받아 `candles` 테이블에 캐시. `unit`은 `day`(UTC 00시=KST 09시 시작) 또는 `hour`. 진행 중인 캔들은 쓰지 않는다.
- 전략: 변동성 돌파(`k`), 이동평균 교차(`short`, `long`), RSI 역추세(`period`, `oversold`, `overbought`). 공통: 손절 %, 슬리피지 %, 투입 비율 %.
- 체결: 지표 신호는 전 봉 종가로 판단해 다음 봉 시가 체결(미래 데이터 미사용). 변동성 돌파는 목표가 체결 후 다음 봉 시가 매도. 수수료 매수·매도 각 0.05%, 슬리피지는 불리한 방향.
- 손절: 매수 체결가 대비 손절%에 닿으면 그 가격(갭 하락이면 시가)에 매도. 봉 안 순서를 모르는 경우는 시가가 고가·저가 중 가까운 쪽을 먼저 지난다고 가정.
- 지표: 총 수익률, 단순 보유 수익률(비교용), MDD(봉 종가 기준), 승률, 거래 수, 수수료 합계, 자산 곡선.

## 테스트

```bash
cd backend && uv run pytest -q
cd frontend && npm run build && npm run lint
```

## 손익 정의 (제안서 4장, `backend/src/coin_backend/pnl.py`)

- 총 자산 = 원화(주문 대기 포함) + Σ(수량 × 현재가)
- 미실현 = Σ 수량 × (현재가 − 평단) − 예상 매도 수수료(0.05%)
- 실현 = 매도 금액 − 매수 원가 − 매수·매도 수수료
- 오늘 손익 = 오늘 실현 + (현재 미실현 − 00시 미실현)
- 총 손익 = 누적 실현 + 현재 미실현

## 알려진 한계

- 실계좌 00시 스냅샷은 자정 스케줄러가 없어 **그날 첫 조회 시점** 값으로 저장된다. 페이퍼 계좌는 엔진이 켜져 있으면 자정 직후 첫 틱에 저장된다 (엔진이 꺼져 있었으면 그날 처음 켠 시각).
- 페이퍼: 전략 설정 화면이 없어 설정은 API(`PUT /api/engine/config`)로 바꾼다. 익절 규칙은 아직 없다. 신호는 봉 단위라 봉 중간에 엔진을 켜면 그 봉 시가가 아닌 현재가에 체결된다. 변동성 돌파는 1초 간격 시세로 목표가를 판단해, 틱 사이 순간 돌파는 놓칠 수 있다 (백테스트는 목표가 체결).
- 페이퍼 총 손익(실현 + 미실현)은 미실현에서 예상 매도 수수료만 빼므로, 보유 중에는 '총자산 − 원금'과 약 0.05~0.1% 차이가 난다 (제안서 4장 정의 그대로).
- 실현 손익은 이 시스템의 `trades` 기록(실거래분)만 집계한다. 업비트에서 직접 한 매매는 반영되지 않는다.
- 원화 마켓에 없는 코인(에어드랍 등)은 평가에서 제외된다.
- 입출금 구간 분할 수익률은 아직 없다.
- 백테스트에는 일일 손실 한도·익절이 없다 (일일 손실 한도는 페이퍼 엔진에만 있다). 거래 없는 캔들이 있는 구간은 조회할 때마다 다시 받는다.
