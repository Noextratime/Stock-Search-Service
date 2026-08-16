#!/usr/bin/env bash
# webui 헬스체크 + 알림 (Phase 6 — 공개 운영 준비)
#
# 왜 필요한가: 지금까지 webui.service/finance-worker.service/caddy/postgresql 중
# 하나가 새벽에 죽어도 알아챌 방법이 전혀 없었다 — 다음날 누가 우연히 사이트를
# 열어볼 때까지 장애가 방치된다. 이 스크립트는 10분마다(cron) 4가지를 점검하고,
# 문제가 있으면 기존 브리핑 파이프라인이 이미 쓰고 있는 알림 경로
# (AWS SES, ${SES_SCRIPT})를 그대로 재사용해 이메일을 보낸다.
# 새 알림 채널을 발명하지 않는 이유: 이미 검증된 발신 경로(SES 발신자 인증,
# AWS 자격증명 로드 방식)가 있는데 또 다른 방식(예: 별도 SMTP, 별도 봇 토큰)을
# 만들면 그 자체가 새로운 장애 지점이자 유지보수 부담이 된다.
#
# 알림 폭탄 방지(anti-spam): 장애가 30분(3회) 계속되면 SES 메일이 3통 오는 게
# 아니라 "OK -> FAIL" 전이 시 딱 1통, "FAIL -> OK" 복구 시 딱 1통만 보낸다.
# 상태는 .health_state 파일에 저장한 이전 실행 결과와 비교해서 판단한다 —
# 상태 파일이 없으면(최초 실행) UNKNOWN으로 취급해 OK든 FAIL이든 첫 실행은
# 전이로 간주하지 않고(=OK 최초 실행은 조용히 넘어가고, FAIL 최초 실행만 알림)
# 아래 로직에서 실제로 처리한다.
#
# set -e를 쓰지 않는 이유: 점검 항목 하나(예: curl 실패)에서 스크립트가 죽어버리면
# 나머지 점검(systemd, 디스크, DB)을 아예 못 돌게 된다 — 헬스체크 스크립트 자체가
# 이유 없이 조용히 중단되는 것이야말로 "장애를 못 알아채는" 원래 문제를 반복하는
# 것이므로, 모든 점검을 항상 끝까지 실행하고 실패 목록을 모아 마지막에 판단한다.
set -uo pipefail

# 테스트 훅: 실제 서비스는 절대 건드리지 않고 URL 점검 하나만 가짜로 죽은
# 엔드포인트로 돌려서 FAIL 경로를 검증할 수 있게 한다(실사고 방지 원칙 —
# "healthz를 테스트한다고 webui.service를 내리면 안 된다"). 평소에는 이 값이
# 없으므로 실제 공개 URL을 그대로 점검한다.
HEALTHZ_URL="${HEALTHCHECK_URL_OVERRIDE:-http://localhost:8000/healthz}"

# 경로는 전부 환경변수로 오버라이드 가능하며, 기본값은 파이썬 쪽 paths.py와
# 정확히 같다(FINLENS_DATA_DIR=paths.data_dir(), FINLENS_MAIL_TOOLS_DIR=
# paths.mail_tools_dir(), ...). 두 언어에서 같은 위치를 가리켜야 하므로
# 기본값을 바꿀 때는 반드시 양쪽을 함께 고칠 것.
WORK_DIR="${FINLENS_DATA_DIR:-${HOME}/webui_finance}"
STATE_FILE="${HEALTHCHECK_STATE_FILE:-${WORK_DIR}/.health_state}"
LOG_FILE="${WORK_DIR}/healthcheck.log"
MAIL_TOOLS_DIR="${FINLENS_MAIL_TOOLS_DIR:-${HOME}/pipelines}"
SES_SCRIPT="${FINLENS_SES_SCRIPT:-${MAIL_TOOLS_DIR}/ses_send.py}"
MAIL_ENV="${FINLENS_MAIL_ENV_FILE:-${MAIL_TOOLS_DIR}/.env}"
AWS_ENV="${FINLENS_AWS_ENV_FILE:-${FINLENS_AGENT_DIR:-${HOME}/.hermes}/.env}"
PYTHON_BIN="${FINLENS_PYTHON_BIN:-/usr/bin/python3}"

ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }
kst_now() { date -u -d '+9 hours' +"%Y-%m-%d %H:%M KST"; }

FAILURES=()

# (a) 공개 헬스체크 엔드포인트가 200을 반환하는가. -fsS: 4xx/5xx도 실패로 잡되
# 에러 본문은 화면에 흘리지 않음. --max-time으로 caddy/uvicorn이 응답 없이
# 걸려있는 상태(hang)도 무한 대기 없이 실패 처리되게 한다.
code="$(curl -fsS -o /dev/null -w '%{http_code}' --max-time 10 "$HEALTHZ_URL" 2>/dev/null)"
curl_rc=$?
if [ "$curl_rc" -ne 0 ] || [ "$code" != "200" ]; then
  FAILURES+=("healthz HTTP 실패: url=${HEALTHZ_URL} code=${code:-N/A} curl_rc=${curl_rc}")
fi

# (b) systemd 서비스 4개 상태. is-active --quiet는 종료코드만 쓰므로 서비스명이
# 잘못 등록돼 있어도(예: 오타) 자연스럽게 실패로 잡힌다.
for svc in webui.service finance-worker.service caddy postgresql; do
  if ! systemctl is-active --quiet "$svc"; then
    state="$(systemctl is-active "$svc" 2>&1)"
    FAILURES+=("systemd 서비스 비정상: ${svc} (상태=${state})")
  fi
done

# (c) 디스크 사용률 — df -P로 개행/폭 이슈 없는 안정적 출력, 두 번째 행의 5번째
# 필드(Use%)에서 '%' 제거. 90% 문턱은 과제 명세 그대로.
disk_line="$(df -P / | awk 'NR==2 {print $5}')"
disk_pct="${disk_line%\%}"
if [ -n "${disk_pct:-}" ] && [ "$disk_pct" -ge 90 ] 2>/dev/null; then
  FAILURES+=("디스크 사용률 ${disk_pct}% >= 90% (/)")
fi

# (d) Postgres가 webui DB에 대해 연결을 받고 있는가. pg_isready는 인증 없이도
# 서버가 그 DB에 대해 응답 가능한지 확인해준다(peer 인증 성공 여부까지 보려는
# 게 아니라 "서버/DB가 살아서 연결을 받는가"가 목적이므로 이 정도로 충분).
if ! pg_isready -d webui -q; then
  FAILURES+=("Postgres가 webui DB 연결을 받지 않음 (pg_isready 실패)")
fi

# ---- 상태 판정 ----
prev_state="UNKNOWN"
[ -f "$STATE_FILE" ] && prev_state="$(cat "$STATE_FILE" 2>/dev/null || echo UNKNOWN)"

if [ "${#FAILURES[@]}" -eq 0 ]; then
  new_state="OK"
else
  new_state="FAIL"
fi

mkdir -p "$WORK_DIR"
{
  echo "[$(ts)] state=${new_state} prev=${prev_state} failures=${#FAILURES[@]}"
  for f in "${FAILURES[@]+"${FAILURES[@]}"}"; do
    echo "[$(ts)]   - ${f}"
  done
} >> "$LOG_FILE"

# 알림 발송 — 기존 브리핑 스크립트와 동일한 방식으로 AWS 자격증명($AWS_ENV)과
# SES 발신/수신 설정($MAIL_ENV)을 로드해 ses_send.py를 그대로 호출한다.
# 시크릿 값 자체는 이 스크립트 어디에도 하드코딩하지 않는다 — 항상 같은 두
# 파일에서 그때그때 읽고, 그 파일의 "위치"조차 환경변수로 바꿀 수 있다.
send_alert() {
  local subject="$1"
  local body="$2"
  local sent_ok=0

  if [ -f "$AWS_ENV" ] && [ -f "$MAIL_ENV" ] && [ -f "$SES_SCRIPT" ]; then
    (
      set -a
      eval "$(grep -E '^AWS_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|DEFAULT_REGION)=' "$AWS_ENV")"
      . "$MAIL_ENV"
      set +a
      printf '%s\n' "$body" | "$PYTHON_BIN" "$SES_SCRIPT" --subject "$subject"
    ) >> "$LOG_FILE" 2>&1
    if [ $? -eq 0 ]; then
      sent_ok=1
    fi
  fi

  if [ "$sent_ok" -ne 1 ]; then
    # SES 발송이 안 되거나(자격증명/스크립트 누락) 실패한 경우, 알림이 허공으로
    # 사라지는 것보다는 로그에 명확히 남기고 스크립트를 비정상 종료시키는 편이
    # 낫다 — "조용히 실패"가 이 헬스체크 자체를 무용지물로 만드는 최악의 실패
    # 모드이기 때문.
    echo "[$(ts)] [ALERT-FALLBACK] SES 발송 실패 또는 설정 누락 — 아래 내용을 로그로만 남김" >> "$LOG_FILE"
    echo "[$(ts)] [ALERT-FALLBACK] subject=${subject}" >> "$LOG_FILE"
    printf '%s\n' "$body" | sed "s/^/[$(ts)] [ALERT-FALLBACK]   /" >> "$LOG_FILE"
    return 1
  fi
  return 0
}

alert_rc=0
if [ "$new_state" = "FAIL" ] && [ "$prev_state" != "FAIL" ]; then
  # OK(또는 최초 실행) -> FAIL 전이 시에만 알림. 같은 장애가 계속되는 동안
  # (FAIL -> FAIL) 10분마다 또 메일이 오면 결국 무시하게 되는 "알림 피로"만
  # 유발하므로 여기서 막는다.
  body="$(printf '%s\n' "${FAILURES[@]}")"
  send_alert "[webui ALERT] 서비스 이상 감지 - $(kst_now)" "$body" || alert_rc=1
elif [ "$new_state" = "OK" ] && [ "$prev_state" = "FAIL" ]; then
  # 복구도 반드시 알려야 한다 — 안 그러면 "여전히 장애인가, 이미 고쳤나"를
  # 확인할 방법이 로그 서버 접속밖에 없다.
  send_alert "[webui RECOVERY] 서비스 정상 복구 - $(kst_now)" "정상 상태로 복구되었습니다." || alert_rc=1
fi

echo "$new_state" > "$STATE_FILE"

echo "healthcheck: state=${new_state} failures=${#FAILURES[@]}"
for f in "${FAILURES[@]+"${FAILURES[@]}"}"; do
  echo "  - ${f}"
done

if [ "$new_state" = "FAIL" ]; then
  exit 1
fi
exit 0
