#!/usr/bin/env bash
# Tailwind CSS 재빌드 — 템플릿에 새 유틸리티 클래스를 추가한 뒤 반드시 실행할 것.
#
# 왜 필요한가: 예전에는 templates에서 https://cdn.tailwindcss.com (Play CDN)을 썼는데,
# 이건 브라우저가 매 요청마다 CSS를 실시간 컴파일하는 개발 전용 방식이라 공개 서비스에
# 부적합했다(느리고 외부 CDN 의존). 그래서 필요한 클래스만 뽑아 미리 컴파일한 정적
# CSS(static/tailwind.min.css)를 자체 호스팅하도록 바꿨다.
#
# 그 대가로 생긴 함정: 컴파일 시점의 템플릿에 있던 클래스만 CSS에 들어간다. 이후
# 템플릿에 새 클래스(예: text-purple-400)를 추가해도 CSS에는 없으므로 **에러 없이
# 조용히 스타일만 안 먹는다**. 그래서 템플릿 수정 후에는 이 스크립트를 실행해야 한다.
#
# 이 스크립트는 Node/npm을 요구하지 않는다 — Tailwind 공식 standalone 실행파일을
# 내려받아 쓰고 끝나면 지운다(서버에 툴체인을 남기지 않기 위함).
set -euo pipefail

VER="v3.4.17"
# 앱(webapp/) 설치 위치 — 파이썬 쪽 paths.app_dir()과 같은 환경변수·기본값.
APP="${FINLENS_APP_DIR:-/opt/webui/app}"
BIN="$(mktemp -d)/tailwindcss"

echo "[1/4] Tailwind CLI(standalone) 내려받는 중 ${VER}..."
curl -sL -o "$BIN" \
  "https://github.com/tailwindlabs/tailwindcss/releases/download/${VER}/tailwindcss-linux-x64"
chmod +x "$BIN"

CFG="$(mktemp)"
cat > "$CFG" <<EOF
module.exports = {
  content: ['${APP}/templates/**/*.html'],
  theme: { extend: {} },
  plugins: [],
};
EOF

SRC="$(mktemp --suffix=.css)"
printf '@tailwind base;\n@tailwind components;\n@tailwind utilities;\n' > "$SRC"

echo "[2/4] 템플릿 스캔 후 컴파일 중..."
OUT="$(mktemp --suffix=.css)"
"$BIN" -c "$CFG" -i "$SRC" -o "$OUT" --minify

echo "[3/4] 배포 중..."
sudo cp "$OUT" "$APP/static/tailwind.min.css"
sudo chown ubuntu:ubuntu "$APP/static/tailwind.min.css"

echo "[4/4] 정리 중..."
rm -f "$CFG" "$SRC" "$OUT"
rm -rf "$(dirname "$BIN")"

echo "완료: $(stat -c%s "$APP/static/tailwind.min.css") bytes"
# Phase 6 캐시버스팅: main.py가 기동 시점에 이 파일의 mtime으로 ?v=... 버전
# 문자열을 계산해 템플릿에 박아 넣는다. Caddy가 /static/*에 1년(immutable)
# 캐시를 걸어두었으므로, 방금 이 스크립트가 새로 배포한 CSS가 실제로 브라우저에
# 반영되려면 새 ?v= 값이 나가야 하는데, 그건 uvicorn 프로세스가 재시작되어
# main.py를 다시 실행해야만 재계산된다 — 이 스크립트만 실행하고 끝내면 파일은
# 새 것이어도 서버는 여전히 옛 ?v= 값을 내보내 브라우저가 immutable 캐시를
# 이유로 옛 CSS를 계속 쓴다.
echo "*** 반드시 다음을 실행하세요: sudo systemctl restart webui.service ***"
echo "*** (재시작해야 새 CSS의 캐시버스팅 버전(?v=...)이 템플릿에 반영됩니다) ***"
echo "이후 브라우저 강력새로고침(Ctrl+Shift+R)으로 확인하세요."
