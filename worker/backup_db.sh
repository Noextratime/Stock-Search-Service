#!/bin/bash
# webui DB 일일 백업 스크립트 (Phase 0 하드닝)
#
# 왜 필요한가: 그동안 webui Postgres DB에 백업이 전혀 없었다. 재무분석/RAG 데이터가
# 쌓이는 서비스인데, 디스크 손상이나 실수로 인한 DELETE/DROP이 발생하면 복구 수단이
# 없는 상태였다 (실사고: 과거 다른 프로젝트에서 백업 없이 운영하다 데이터 유실 후
# 복구 불가능했던 사례 반복 방지). pg_dump는 peer 인증을 쓰는 postgres 슈퍼유저로
# 실행한다 — ubuntu OS 계정이 DB 소유자이긴 하지만, 슈퍼유저로 덤프하면 향후 다른
# 소유자/스키마가 추가되어도 권한 문제로 백업이 조용히 실패하는 일을 막을 수 있다.
#
# 보관 정책: 14일치만 유지 (그 이상은 디스크 낭비 + 이 정도 기간이면 장애 발견 후
# 복구하기에 충분하다고 판단).

set -euo pipefail

DB_NAME="webui"
# manage.py preflight가 "최근 백업이 있는가"를 같은 위치에서 확인한다 — 그쪽도
# FINLENS_BACKUP_DIR을 보고 같은 기본값을 쓰므로, 바꿀 때는 두 프로세스가 같은
# 값을 받도록 환경변수 하나만 설정하면 된다(한쪽만 바꾸면 preflight가 오판한다).
BACKUP_DIR="${FINLENS_BACKUP_DIR:-${HOME}/backups}"
DATE_STR="$(date +%Y%m%d)"
OUT_FILE="${BACKUP_DIR}/webui_${DATE_STR}.sql.gz"
RETENTION_DAYS=14

mkdir -p "${BACKUP_DIR}"

# pg_dump를 postgres 슈퍼유저(peer 인증)로 실행 → gzip 압축까지 파이프로 바로 처리.
# 중간에 실패해도 부분 파일이 "성공"으로 남지 않도록 임시 파일에 쓰고 마지막에 mv.
TMP_FILE="${OUT_FILE}.tmp"
sudo -u postgres pg_dump "${DB_NAME}" | gzip > "${TMP_FILE}"
mv "${TMP_FILE}" "${OUT_FILE}"

# 14일 지난 백업 삭제 (디스크 무한 증가 방지)
find "${BACKUP_DIR}" -name 'webui_*.sql.gz' -type f -mtime +"${RETENTION_DAYS}" -delete

echo "backup complete: ${OUT_FILE} ($(du -h "${OUT_FILE}" | cut -f1))"
