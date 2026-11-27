#!/usr/bin/env bash
# 배포 전 점검 — 고정된 requirements.txt만으로 깨끗한 환경에서 서버가 기동하고
# /health가 200을 주는지 확인한다. 의존성 버전 드리프트로 인한 기동 실패를 배포 전에 잡는다.
# (2026-11-28 사고: sentry-sdk>=2.0.0가 3.0.1을 끌어와 include_local_variables 제거로
#  부팅 TypeError → 프로덕션 중단. 이 스크립트는 그 종류의 사고를 선제 차단한다.)
#
# 사용법:
#   bash scripts/preflight_deploy.sh            # 클린 venv 기동 + /health 검사
#   bash scripts/preflight_deploy.sh --docker   # 추가로 docker build + 컨테이너 기동 검사
#
# 종료코드 0 = 통과(배포 가능), 1 = 실패(배포 금지). 리포지토리 루트에서 실행할 것(.env 필요).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PORT="${PREFLIGHT_PORT:-8099}"
DO_DOCKER=0
[ "${1:-}" = "--docker" ] && DO_DOCKER=1
PASS=1

echo "== [1/3] 클린 venv 생성 + 고정 의존성 설치 =="
VENV="$(mktemp -d)/venv"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
if ! "$VENV/bin/pip" install -q -r requirements.txt; then
  echo "FAIL: 고정 requirements.txt 설치 실패(버전 충돌/부재 가능)"; exit 1
fi
echo "   설치 완료. 핀 고정 버전:"
"$VENV/bin/pip" freeze | grep -iE "^(fastapi|uvicorn|pydantic|pydantic-settings|supabase|openai|httpx|sentry-sdk|app-store-server-library)==" | sed 's/^/     /'

echo "== [2/3] Dockerfile과 동일 명령으로 기동 + /health 200 검사 =="
LOG="$(mktemp)"
"$VENV/bin/uvicorn" app.main:app --host 127.0.0.1 --port "$PORT" --workers 1 >"$LOG" 2>&1 &
UVPID=$!
trap 'kill $UVPID 2>/dev/null || true' EXIT
CODE=""
for _ in $(seq 1 30); do
  if ! kill -0 $UVPID 2>/dev/null; then break; fi   # 프로세스가 죽으면(기동 실패) 조기 탈출
  CODE="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" 2>/dev/null || true)"
  [ "$CODE" = "200" ] && break
  sleep 1
done
if [ "$CODE" = "200" ]; then
  echo "   PASS: /health = 200 ($("$VENV/bin/python" - <<PY
import json,urllib.request
print(urllib.request.urlopen("http://127.0.0.1:$PORT/health").read().decode())
PY
))"
else
  echo "   FAIL: /health != 200 (code='$CODE'). 기동 로그(에러만):"
  grep -iE "error|traceback|exception|unknown option|importerror|modulenotfound" "$LOG" | head -20 | sed 's/^/     /' || true
  PASS=0
fi
kill $UVPID 2>/dev/null || true
wait $UVPID 2>/dev/null || true
trap - EXIT

if [ "$DO_DOCKER" = "1" ]; then
  echo "== [3/3] docker build + 컨테이너 기동 검사 =="
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "   SKIP: docker 미설치/미기동"
  else
    IMG="freshrun-preflight:local"
    if docker build -q -t "$IMG" . >/dev/null; then
      CID="$(docker run -d -e PORT=8000 -p "$PORT":8000 --env-file .env "$IMG")"
      DCODE=""
      for _ in $(seq 1 30); do
        DCODE="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" 2>/dev/null || true)"
        [ "$DCODE" = "200" ] && break; sleep 1
      done
      if [ "$DCODE" = "200" ]; then echo "   PASS: 컨테이너 /health = 200"
      else echo "   FAIL: 컨테이너 /health != 200 (code='$DCODE')"; docker logs "$CID" 2>&1 | grep -iE "error|traceback|exception" | head -10 | sed 's/^/     /'; PASS=0; fi
      docker rm -f "$CID" >/dev/null 2>&1 || true
    else
      echo "   FAIL: docker build 실패"; PASS=0
    fi
  fi
else
  echo "== [3/3] docker 검사 생략(--docker 로 활성화) =="
fi

rm -rf "$(dirname "$VENV")" "$LOG" 2>/dev/null || true
if [ "$PASS" = "1" ]; then echo "== PREFLIGHT PASS — 배포 가능 =="; exit 0
else echo "== PREFLIGHT FAIL — 배포 금지 =="; exit 1; fi
