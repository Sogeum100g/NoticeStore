#!/usr/bin/env bash
# 운영 PostgreSQL을 pg_dump(custom 형식)로 덤프하고 인스턴스 밖 Object Storage에 올립니다.
#
#   ./backup.sh                          정기 백업: daily/ (일요일(UTC)은 weekly/에도), 오래된 것 정리
#   ./backup.sh --label pre-migration    수동 백업: manual/ (자동 정리하지 않음)
#   ./backup.sh --skip-upload            업로드 없이 로컬(BACKUP_DIR)에만 저장
#
# 설정은 같은 디렉터리의 backup.env에서 읽습니다(backup.env.example 참고).
set -Eeuo pipefail
umask 077
SCRIPT_NAME=backup
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

label=""
skip_upload=0
while (($#)); do
  case $1 in
    --label)
      (($# >= 2)) || die "--label 뒤에 이름이 필요합니다"
      label=$2
      shift 2
      ;;
    --skip-upload)
      skip_upload=1
      shift
      ;;
    -h | --help)
      sed -n '2,8p' "$0"
      exit 0
      ;;
    *) die "알 수 없는 옵션: $1" ;;
  esac
done

if [[ -n $label && ! $label =~ ^[A-Za-z0-9][A-Za-z0-9-]*$ ]]; then
  die "라벨은 영문·숫자·하이픈만 쓸 수 있습니다: '$label'"
fi
require_positive_int LOCAL_KEEP
require_positive_int REMOTE_DAILY_KEEP_DAYS
require_positive_int REMOTE_WEEKLY_KEEP_DAYS
require_cmd docker flock sha256sum find
if ((!skip_upload)); then
  # 같은 인스턴스 디스크에만 있는 백업은 인스턴스를 잃으면 함께 사라집니다.
  [[ -n $BACKUP_REMOTE ]] || die "BACKUP_REMOTE가 비어 있습니다(backup.env 확인). 로컬에만 남기려면 --skip-upload"
  require_cmd rclone
fi
container_running "$DB_CONTAINER" || die "$DB_CONTAINER 컨테이너가 실행 중이 아닙니다"

acquire_lock

# 보관 기간이 지난 정기 백업을 지웁니다. weekly/는 첫 일요일 전까지 없을 수 있으므로
# rclone의 "디렉터리 없음"(종료 코드 3)은 지울 것이 없는 것으로 봅니다.
prune_remote() {
  local prefix=$1 keep_days=$2 status=0 output
  output=$(rclone delete --min-age "${keep_days}d" --include 'noticestore_*' \
    --retries 1 "$BACKUP_REMOTE/$prefix" 2>&1) || status=$?
  case $status in
    0 | 3) ;;
    *)
      printf '%s\n' "$output" >&2
      die "원격 정리 실패: $BACKUP_REMOTE/$prefix (rclone 종료 코드 $status)"
      ;;
  esac
}

ts=$(date -u +%Y%m%dT%H%M%SZ)
name="noticestore_${ts}${label:+_$label}.dump"
final="$BACKUP_DIR/$name"
partial="$BACKUP_DIR/.$name.partial"
trap 'rm -f -- "$partial"' EXIT

# 컨테이너 안의 pg_dump를 써서 서버와 같은 버전으로 덤프합니다.
# 접속 정보는 컨테이너 환경 변수(POSTGRES_USER/POSTGRES_DB)를 그대로 씁니다.
log "덤프 시작: $DB_CONTAINER → $final"
# shellcheck disable=SC2016
docker exec "$DB_CONTAINER" sh -c \
  'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --compress=6' \
  >"$partial"
[[ -s $partial ]] || die "덤프 파일이 비어 있습니다"
docker exec -i "$DB_CONTAINER" pg_restore --list <"$partial" >/dev/null ||
  die "덤프 목차를 읽을 수 없습니다(파일 손상)"
mv -- "$partial" "$final"
(cd "$BACKUP_DIR" && sha256sum -- "$name" >"$name.sha256")
log "덤프 완료: $(du -h -- "$final" | cut -f1)"

if ((skip_upload)); then
  log "업로드 생략(--skip-upload): $final"
else
  if [[ -n $label ]]; then
    prefixes=(manual)
  else
    prefixes=(daily)
    if [[ $(date -u +%u) == 7 ]]; then
      prefixes+=(weekly)
    fi
  fi
  for prefix in "${prefixes[@]}"; do
    rclone copy --no-traverse -- "$final" "$BACKUP_REMOTE/$prefix/"
    rclone copy --no-traverse -- "$final.sha256" "$BACKUP_REMOTE/$prefix/"
    log "업로드 완료: $BACKUP_REMOTE/$prefix/$name"
  done

  # 방금 올린 백업이 있으므로 오래된 정기 백업만 지웁니다. manual/은 건드리지 않습니다.
  if [[ -z $label ]]; then
    prune_remote daily "$REMOTE_DAILY_KEEP_DAYS"
    prune_remote weekly "$REMOTE_WEEKLY_KEEP_DAYS"
  fi
fi

# 로컬에는 빠른 복구용으로 최근 정기 백업 LOCAL_KEEP개만 남깁니다.
if [[ -z $label ]]; then
  mapfile -t old_dumps < <(
    find "$BACKUP_DIR" -maxdepth 1 -type f -name "$DUMP_GLOB_REGULAR" -printf '%f\n' |
      LC_ALL=C sort -r | tail -n +"$((LOCAL_KEEP + 1))"
  )
  for old in "${old_dumps[@]}"; do
    rm -f -- "$BACKUP_DIR/$old" "$BACKUP_DIR/$old.sha256"
    log "로컬 정리: $old"
  done
  if ((!skip_upload)); then
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" >"$BACKUP_DIR/last_backup_ok"
  fi
fi

log "완료: $name"
