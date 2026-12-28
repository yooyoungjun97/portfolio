#!/bin/bash
# 맥북에서 시계 앱 파일(.prg)을 만드는 스크립트.
# 먼저 가민 SDK Manager로 SDK와 Forerunner 265 기기 파일을 받아 두어야 한다.
set -euo pipefail

DEVICE="${1:-fr265}"
HERE="$(cd "$(dirname "$0")" && pwd)"
CIQ="${CIQ_HOME:-$HOME/Library/Application Support/Garmin/ConnectIQ}"
KEY_DIR="$HOME/.garmin-dev"
KEY="$KEY_DIR/developer_key.der"
OUT="$HERE/bin/QuietCharge-$DEVICE.prg"

fail() { echo "멈춤: $1" >&2; exit 1; }

java -version >/dev/null 2>&1 || fail "자바를 찾지 못했어요. 자바 17 이상을 설치한 뒤 다시 실행해 주세요."

[ -f "$CIQ/current-sdk.cfg" ] || fail "가민 SDK가 없어요. SDK Manager에서 최신 SDK를 받아 주세요."
SDK="$(tr -d '\r\n' < "$CIQ/current-sdk.cfg")"
SDK="${SDK%/}"
[ -f "$SDK/bin/monkeyc" ] || fail "SDK 폴더에 monkeyc가 없어요: $SDK"
[ -d "$CIQ/Devices/$DEVICE" ] || fail "기기 파일이 없어요. SDK Manager의 Devices 탭에서 Forerunner 265를 받아 주세요."

# 앱에 서명하는 개인 키. 이 맥에만 두고 폴더 밖으로 내보내지 않는다.
if [ ! -s "$KEY" ]; then
    mkdir -p "$KEY_DIR"
    chmod 700 "$KEY_DIR"
    (
        umask 077
        openssl genrsa -out "$KEY_DIR/key.pem" 4096 2>/dev/null
        openssl pkcs8 -topk8 -inform PEM -outform DER -in "$KEY_DIR/key.pem" -out "$KEY" -nocrypt
        rm -f "$KEY_DIR/key.pem"
    )
    echo "서명 키를 새로 만들었어요: $KEY"
fi

mkdir -p "$HERE/bin"
rm -f "$OUT"
cd "$HERE"
bash "$SDK/bin/monkeyc" -f monkey.jungle -d "$DEVICE" -o "$OUT" -y "$KEY" -l 0 -w \
    || fail "앱을 만들다가 오류가 났어요. 위 글을 그대로 복사해서 보내 주세요."
[ -s "$OUT" ] || fail "앱 파일이 만들어지지 않았어요. 위 글을 그대로 복사해서 보내 주세요."

echo "완성: $OUT"
if command -v open >/dev/null 2>&1; then open -R "$OUT" || true; fi
