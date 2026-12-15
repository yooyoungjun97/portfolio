# 코인자동매매

업비트 원화 마켓 자동매매 시스템 (개인용). 현재 **1단계(기반) + 2단계 일부(대시보드)** — 조회 전용이며 **주문 기능은 없다.**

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

- `GET /api/health` — 상태, 모드, `order_enabled: false`
- `GET /api/dashboard` — 총자산, 오늘 손익, 총 손익(금액·%), 보유 목록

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

- 00시 스냅샷은 자정 스케줄러가 없어 **그날 첫 조회 시점** 값으로 저장된다 (4단계 매매 엔진에서 교체).
- 실현 손익은 이 시스템의 `trades` 기록(실거래분)만 집계한다. 업비트에서 직접 한 매매는 반영되지 않는다.
- 원화 마켓에 없는 코인(에어드랍 등)은 평가에서 제외된다.
- 입출금 구간 분할 수익률은 아직 없다.
