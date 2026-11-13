# shellcheck shell=bash
# backup.sh와 verify_restore.sh가 함께 쓰는 설정·로깅 함수입니다.
# 각 스크립트가 SCRIPT_NAME을 정한 뒤 source합니다.

# 아래 변수 일부는 이 파일을 source하는 스크립트에서만 씁니다.
# shellcheck disable=SC2034

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/../.." && pwd)

# 설정 파일의 값은 rclone 같은 하위 명령도 읽을 수 있게 export합니다(예: RCLONE_CONFIG).
BACKUP_ENV_FILE=${BACKUP_ENV_FILE:-$SCRIPT_DIR/backup.env}
if [[ -f $BACKUP_ENV_FILE ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$BACKUP_ENV_FILE"
  set +a
fi

DB_CONTAINER=${DB_CONTAINER:-noticestore-db}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/noticestore}
BACKUP_REMOTE=${BACKUP_REMOTE:-}
LOCAL_KEEP=${LOCAL_KEEP:-3}
REMOTE_DAILY_KEEP_DAYS=${REMOTE_DAILY_KEEP_DAYS:-14}
REMOTE_WEEKLY_KEEP_DAYS=${REMOTE_WEEKLY_KEEP_DAYS:-56}
BACKUP_MAX_AGE_HOURS=${BACKUP_MAX_AGE_HOURS:-30}
RESTORE_MAX_AGE_HOURS=${RESTORE_MAX_AGE_HOURS:-36}
RESTORE_PG_IMAGE=${RESTORE_PG_IMAGE:-}

# 정기 백업 파일 이름. 시각(UTC)이 이름에 들어 있어 이름순 정렬이 곧 시간순입니다.
# 수동 백업은 noticestore_<시각>_<라벨>.dump 이며 자동 정리 대상이 아닙니다.
DUMP_GLOB_REGULAR='noticestore_????????T??????Z.dump'

log() {
  printf '%s [%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$SCRIPT_NAME" "$*"
}

alert() {
  if command -v logger >/dev/null 2>&1; then
    logger -t noticestore-backup -p user.err "$SCRIPT_NAME: $*" || true
  fi
}

die() {
  log "실패: $*" >&2
  alert "$*"
  exit 1
}

on_unexpected_error() {
  local status=$? line=$1
  log "실패: ${BASH_SOURCE[1]##*/}:$line 에서 종료 코드 $status" >&2
  alert "line $line exit $status"
  exit "$status"
}
trap 'on_unexpected_error $LINENO' ERR

require_cmd() {
  local cmd
  for cmd in "$@"; do
    command -v "$cmd" >/dev/null 2>&1 || die "$cmd 명령이 필요합니다"
  done
}

require_positive_int() {
  local name=$1 value=${!1}
  if [[ ! $value =~ ^[0-9]+$ ]] || ((value < 1)); then
    die "$name은 1 이상의 정수여야 합니다: '$value'"
  fi
}

# 백업과 복원 검사가 같은 디렉터리를 쓰므로 동시에 하나만 실행합니다.
acquire_lock() {
  mkdir -p "$BACKUP_DIR"
  exec 9>"$BACKUP_DIR/.lock"
  flock -n 9 || die "다른 백업·복원 검사가 실행 중입니다 ($BACKUP_DIR/.lock)"
}

container_running() {
  [[ $(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null) == true ]]
}
