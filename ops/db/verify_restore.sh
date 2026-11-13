#!/usr/bin/env bash
# 백업 덤프를 운영과 분리된 일회용 PostgreSQL 컨테이너에 복원해, 실제로 쓸 수 있는지 확인합니다.
#
#   ./verify_restore.sh              Object Storage daily/의 최신 덤프를 내려받아 검사
#   ./verify_restore.sh FILE.dump    지정한 로컬 덤프를 검사
#
# 격리: 검사용 컨테이너는 --network none으로 띄우고 api·worker를 붙이지 않습니다.
# 복원한 DB에 워커가 붙으면 outbox의 미발송 알림이 실제 사용자 기기로 나가고
# 운영 사이트 수집이 시작되므로, 이 DB를 컨테이너 밖으로 노출하지 않습니다.
set -Eeuo pipefail
umask 077
SCRIPT_NAME=verify-restore
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

case ${1:-} in
  -h | --help)
    sed -n '2,9p' "$0"
    exit 0
    ;;
esac
(($# <= 1)) || die "사용법: $0 [덤프파일]"

require_positive_int BACKUP_MAX_AGE_HOURS
require_positive_int RESTORE_MAX_AGE_HOURS
require_cmd docker flock sha256sum comm sort
init_sql="$REPO_ROOT/backend/database/init.sql"
checks_sql="$SCRIPT_DIR/restore_checks.sql"
[[ -f $init_sql ]] || die "기준 스키마가 없습니다: $init_sql"

acquire_lock
started=$SECONDS
work=$(mktemp -d "$BACKUP_DIR/.restore-check.XXXXXX")
cname="noticestore-restore-check-$$"
cleanup() {
  docker rm -f -v "$cname" >/dev/null 2>&1 || true
  rm -rf -- "$work"
}
trap cleanup EXIT

# 1. 검사할 덤프 준비 -------------------------------------------------------
from_remote=0
if (($# == 1)); then
  dump=$1
  [[ -f $dump ]] || die "덤프 파일이 없습니다: $dump"
  if [[ -f $dump.sha256 ]]; then
    (cd "$(dirname -- "$dump")" && sha256sum -c --quiet -- "$(basename -- "$dump").sha256") ||
      die "체크섬 불일치: $dump"
  else
    log "체크섬 파일이 없어 무결성 확인을 건너뜁니다: $dump.sha256"
  fi
else
  [[ -n $BACKUP_REMOTE ]] || die "BACKUP_REMOTE가 비어 있습니다(backup.env 확인)"
  require_cmd rclone
  from_remote=1
  latest=$(rclone lsf --files-only --include 'noticestore_*.dump' "$BACKUP_REMOTE/daily" | LC_ALL=C sort | tail -n 1)
  [[ -n $latest ]] || die "$BACKUP_REMOTE/daily 에 덤프가 없습니다"
  log "내려받기: $BACKUP_REMOTE/daily/$latest"
  rclone copyto "$BACKUP_REMOTE/daily/$latest" "$work/$latest"
  rclone copyto "$BACKUP_REMOTE/daily/$latest.sha256" "$work/$latest.sha256"
  (cd "$work" && sha256sum -c --quiet -- "$latest.sha256") || die "체크섬 불일치: $latest"
  dump="$work/$latest"
fi

# 파일 이름의 시각을 백업 시각으로 봅니다. 데이터 신선도는 이 시각을 기준으로 판단합니다.
base=$(basename -- "$dump")
if [[ $base =~ ^noticestore_([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z ]]; then
  m=("${BASH_REMATCH[@]}")
  reference_time="${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}+00"
else
  reference_time=$(date -u '+%Y-%m-%d %H:%M:%S+00')
  log "파일 이름에서 백업 시각을 읽지 못해 현재 시각을 기준으로 신선도를 봅니다"
fi

# 원격의 '최신' 덤프가 오래됐다면 정기 백업이 멈춘 것입니다.
if ((from_remote)); then
  age_hours=$((($(date -u +%s) - $(date -u -d "$reference_time" +%s)) / 3600))
  ((age_hours <= BACKUP_MAX_AGE_HOURS)) ||
    die "가장 최근 백업이 ${age_hours}시간 전 것입니다(기준 ${BACKUP_MAX_AGE_HOURS}시간). 정기 백업이 멈췄는지 확인하세요"
fi

# 2. 격리된 일회용 PostgreSQL 기동 ------------------------------------------
pg_image=$RESTORE_PG_IMAGE
if [[ -z $pg_image ]]; then
  pg_image=$(docker inspect -f '{{.Config.Image}}' "$DB_CONTAINER" 2>/dev/null) ||
    die "운영 DB 컨테이너에서 이미지를 읽지 못했습니다. backup.env에 RESTORE_PG_IMAGE=postgres:15 처럼 지정하세요"
fi

log "검사용 컨테이너 기동: $cname ($pg_image, 네트워크 없음)"
docker run -d --name "$cname" --network none \
  --label noticestore.restore-check=true \
  -e POSTGRES_PASSWORD="restore-check-$RANDOM$RANDOM" \
  -e POSTGRES_DB=restore_check \
  "$pg_image" >/dev/null

# 공식 이미지는 초기화 중 소켓으로만 받는 임시 서버를 띄웠다가 재시작합니다.
# TCP(127.0.0.1)로 확인해야 초기화가 끝난 본 서버를 기다릴 수 있습니다.
ready=0
for _ in $(seq 1 90); do
  if docker exec "$cname" pg_isready -q -h 127.0.0.1 -U postgres -d restore_check; then
    ready=1
    break
  fi
  container_running "$cname" || {
    docker logs --tail 30 "$cname" >&2 || true
    die "검사용 컨테이너가 종료되었습니다"
  }
  sleep 2
done
((ready)) || die "검사용 PostgreSQL이 180초 안에 준비되지 않았습니다"

# 바인드 마운트 대신 복사합니다(SELinux가 켜진 Oracle Linux에서도 그대로 동작).
docker cp "$dump" "$cname:/tmp/db.dump" >/dev/null
docker cp "$init_sql" "$cname:/tmp/init.sql" >/dev/null

psql_in() {
  local db=$1
  shift
  docker exec -i "$cname" psql -X -q -U postgres -d "$db" -v ON_ERROR_STOP=1 "$@"
}

# 3. 복원 ------------------------------------------------------------------
log "복원 시작: $base ($(du -h -- "$dump" | cut -f1))"
restore_started=$SECONDS
docker exec "$cname" pg_restore -U postgres -d restore_check \
  --no-owner --no-privileges --exit-on-error /tmp/db.dump ||
  die "pg_restore 실패: $base"
log "복원 완료: $((SECONDS - restore_started))초"

# 4. 점검 ------------------------------------------------------------------
# 4-1. 저장소의 init.sql로 만든 기준 스키마와 비교합니다.
#      테이블이 빠졌으면 실패, 컬럼 차이는 경고로만 알립니다(운영 스키마 드리프트 확인용).
docker exec "$cname" createdb -U postgres schema_ref
psql_in schema_ref -f /tmp/init.sql >/dev/null || die "init.sql로 기준 스키마를 만들지 못했습니다"

tables_sql="SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
columns_sql="SELECT c.table_name || '.' || c.column_name
             FROM information_schema.columns c
             JOIN information_schema.tables t USING (table_schema, table_name)
             WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'"
ref_tables=$(psql_in schema_ref -At -c "$tables_sql" | LC_ALL=C sort)
got_tables=$(psql_in restore_check -At -c "$tables_sql" | LC_ALL=C sort)
ref_columns=$(psql_in schema_ref -At -c "$columns_sql" | LC_ALL=C sort)
got_columns=$(psql_in restore_check -At -c "$columns_sql" | LC_ALL=C sort)
[[ -n $ref_tables ]] || die "기준 스키마에 테이블이 없습니다"

results=""
add_result() { results+="$1|$2|$3"$'\n'; }

diff_lines() { LC_ALL=C comm "$1" <(printf '%s\n' "$2") <(printf '%s\n' "$3"); }
missing_tables=$(diff_lines -23 "$ref_tables" "$got_tables")
extra_tables=$(diff_lines -13 "$ref_tables" "$got_tables")
missing_columns=$(diff_lines -23 "$ref_columns" "$got_columns")
extra_columns=$(diff_lines -13 "$ref_columns" "$got_columns")

# 테이블 단위로 이미 보고한 차이는 컬럼마다 다시 적지 않습니다.
in_list() { [[ $'\n'$2$'\n' == *$'\n'$1$'\n'* ]]; }

add_result OK schema:tables "기준 $(wc -l <<<"$ref_tables")개, 복원 $(wc -l <<<"$got_tables")개"
while IFS= read -r t; do
  if [[ -n $t ]]; then add_result FAIL "schema:table:$t" "init.sql에는 있으나 백업에 없음"; fi
done <<<"$missing_tables"
while IFS= read -r t; do
  if [[ -n $t ]]; then add_result WARN "schema:table:$t" "백업에는 있으나 init.sql에 없음"; fi
done <<<"$extra_tables"
while IFS= read -r c; do
  if [[ -n $c ]] && ! in_list "${c%%.*}" "$missing_tables"; then
    add_result WARN "schema:column:$c" "init.sql에는 있으나 백업에 없음"
  fi
done <<<"$missing_columns"
while IFS= read -r c; do
  if [[ -n $c ]] && ! in_list "${c%%.*}" "$extra_tables"; then
    add_result WARN "schema:column:$c" "백업에는 있으나 init.sql에 없음"
  fi
done <<<"$extra_columns"

# 4-2. 데이터 점검(행 수, 마지막 수집 시각)
data_results=$(psql_in restore_check -At -F '|' \
  -v reference_time="$reference_time" \
  -v max_age_hours="$RESTORE_MAX_AGE_HOURS" \
  <"$checks_sql") || die "데이터 점검 쿼리 실패"
results+="$data_results"$'\n'

# 5. 결과 ------------------------------------------------------------------
fail_count=0
warn_count=0
while IFS='|' read -r status check detail; do
  if [[ -z $status ]]; then continue; fi
  printf '  %-4s  %-52s %s\n' "$status" "$check" "$detail"
  case $status in
    FAIL) fail_count=$((fail_count + 1)) ;;
    WARN) warn_count=$((warn_count + 1)) ;;
  esac
done <<<"$results"

((fail_count == 0)) || die "점검 실패 ${fail_count}건: $base"
printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$base" >"$BACKUP_DIR/last_restore_check_ok"
log "통과: $base (경고 ${warn_count}건, 총 $((SECONDS - started))초)"
