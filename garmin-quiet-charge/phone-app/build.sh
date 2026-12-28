#!/bin/bash
# 우분투에서 APK를 만드는 스크립트 (안드로이드 스튜디오 없이).
# 필요: 자바 17+, apt의 aapt dalvik-exchange zipalign apksigner,
#       메이븐 중앙 저장소의 android-all(컴파일용), ciq-companion-app-sdk 2.4.0, proguard-base, asm, asm-tree.
# 사용: FW=android-all.jar AAR=ciq-companion-app-sdk-2.4.0.aar PG=proguard-lib-folder ASM=asm-folder KEY=key.p12 PASS_FILE=pass.txt bash build.sh
set -euo pipefail
cd "$(dirname "$0")"
OUT="${OUT:-build}"; rm -rf "$OUT"; mkdir -p "$OUT"/{aar,classes,gen}
JMODS="$(dirname "$(dirname "$(readlink -f "$(command -v javac)")")")/jmods"
unzip -qo "$AAR" classes.jar -d "$OUT/aar"

# 가민 라이브러리는 자바 17 형식이라 dx가 읽을 수 있는 자바 7 형식으로 바꾼다.
# 가민 라이브러리가 쓰는 코틀린 기본 라이브러리도 필요한 부분만 함께 넣는다.
python3 -I tools/lower_version.py "$OUT/aar/classes.jar" "$OUT/garmin11.jar"
java -cp "$PG/*" proguard.ProGuard -injars "$OUT/garmin11.jar" \
  -injars "$(ls "$PG"/kotlin-stdlib-*.jar)(!META-INF/**)" -outjars "$OUT/garmin7.jar" \
  -libraryjars "$JMODS/java.base.jmod(!**.jar;!module-info.class)" -libraryjars "$FW" -target 7 \
  -keep 'class com.garmin.** { *; }' -dontoptimize -dontobfuscate -dontnote \
  -dontwarn 'org.jetbrains.annotations.**,kotlin.**' \
  -keepattributes '*Annotation*,Signature,InnerClasses,EnclosingMethod,Exceptions' > "$OUT/proguard.log" 2>&1 \
  || { tail -30 "$OUT/proguard.log"; exit 1; }

java -Dstdout.encoding=UTF-8 -cp "$ASM/*" tools/Desugar.java "$OUT/garmin7.jar" "$OUT/garmin8.jar"

aapt package -f -m -J "$OUT/gen" -M AndroidManifest.xml -S res -I "$FW"
javac --release 8 -Xlint:-options -Xmaxwarns 1 -encoding UTF-8 -cp "$OUT/aar/classes.jar:$FW" -d "$OUT/classes" $(find src "$OUT/gen" -name '*.java') 2> "$OUT/javac.log" || { cat "$OUT/javac.log"; exit 1; }
grep -v 'bad path\|class file\|warning: Cannot find annotation\|reason:' "$OUT/javac.log" || true
dalvik-exchange --dex --min-sdk-version=28 --output="$OUT/classes.dex" "$OUT/classes" "$OUT/garmin8.jar"
aapt package -f -M AndroidManifest.xml -S res -I "$FW" -F "$OUT/raw.apk"
(cd "$OUT" && zip -q raw.apk classes.dex)
zipalign -f 4 "$OUT/raw.apk" "$OUT/aligned.apk"
apksigner sign --ks "$KEY" --ks-type PKCS12 --ks-pass "file:$PASS_FILE" --v1-signing-enabled false --v2-signing-enabled true --v3-signing-enabled true --out "$OUT/quiet-charge-phone.apk" "$OUT/aligned.apk"
apksigner verify --verbose "$OUT/quiet-charge-phone.apk" | head -5
ls -la "$OUT/quiet-charge-phone.apk"
