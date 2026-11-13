# 운영 DB 백업과 격리 복원 검사

운영 PostgreSQL(`noticestore-db`)을 매일 덤프해 **인스턴스 밖** OCI Object Storage에 올리고, 매주 최신 백업을 운영과 분리된 일회용 컨테이너에 복원해 실제로 쓸 수 있는지 확인합니다.

지금 데이터는 OCI 인스턴스 한 대의 `postgres_data` 볼륨에만 있습니다. 인스턴스나 부트 볼륨을 잃거나 `docker compose down -v`를 실수로 실행하면 사용자 계정·구독·즐겨찾기·문의와, LLM 비용을 들여 승인한 추출 규칙(`api`)이 함께 사라집니다. 원본 사이트에서 내려간 지난 공지는 다시 수집할 수도 없습니다.

| 파일 | 역할 |
| --- | --- |
| `backup.sh` | `pg_dump`(custom 형식) → 목차 확인 → sha256 → Object Storage 업로드 → 오래된 백업 정리 |
| `verify_restore.sh` | 최신 백업을 내려받아 `--network none` 컨테이너에 복원하고 점검 |
| `restore_checks.sql` | 복원한 DB의 행 수와 마지막 수집 시각 점검 |
| `lib.sh` | 두 스크립트가 함께 쓰는 설정·로그·잠금 |
| `backup.env.example` | 설정 예시. `backup.env`로 복사해 씁니다(커밋하지 않음). |

## 백업 위치와 보관

```text
<버킷>/daily/    noticestore_20261114T193000Z.dump (+ .sha256)   14일 보관
<버킷>/weekly/   일요일(UTC) 백업 사본                            56일 보관
<버킷>/manual/   --label 백업(마이그레이션 전 등)                 자동 삭제 안 함
```

인스턴스의 `/var/backups/noticestore`에도 빠른 복구용으로 최근 정기 백업 3개를 남깁니다. 덤프에는 이메일과 FCM 토큰이 들어 있어서 파일 권한은 `600`으로 만들고, 버킷은 Private으로 둡니다.

## 격리 복원 검사가 확인하는 것

검사용 컨테이너는 운영 DB와 같은 이미지(`postgres:15`)를 쓰고, 네트워크 없이(`--network none`) 띄우며 포트를 열지 않습니다. api와 worker도 붙이지 않습니다. **복원한 DB에 워커가 붙으면 outbox에 남은 알림이 실제 사용자 기기로 발송되고 운영 사이트 수집이 시작되기 때문입니다.** 검사가 끝나면 컨테이너와 볼륨을 지웁니다.

| 점검 | 실패 조건 |
| --- | --- |
| 백업 신선도 | `daily/`의 최신 백업이 30시간보다 오래됨 → 정기 백업이 멈춤 |
| 무결성 | sha256 불일치 |
| 복원 | `pg_restore --exit-on-error` 실패 |
| 스키마 | 저장소 `backend/database/init.sql`의 테이블이 백업에 없음. 컬럼 차이는 `WARN`으로만 표시 |
| 데이터 | `users`, `sites`, `api`, `notices`, `user_subscriptions` 중 빈 테이블이 있음 |
| 수집 기록 | 백업 시점의 마지막 `crawl_runs.started_at`이 36시간보다 오래됨 |

`WARN`은 실패로 치지 않습니다. 운영 스키마와 `init.sql`이 어긋난 곳을 알려 주므로, 처음 실행할 때 나오면 마이그레이션 누락이나 `init.sql` 갱신 누락을 확인하세요.

## 서버 준비 (OCI, 한 번만)

### 1. 버킷

콘솔 → Storage → Buckets → Create Bucket

- 이름: `noticestore-db-backups`, Default Storage Tier: Standard, Visibility: **Private**
- 버킷 상세 화면의 **Namespace** 값을 적어 둡니다.

Always Free Object Storage는 모든 버킷을 합쳐 20GB입니다. 보관 개수(daily 14 + weekly 8 + manual) × 덤프 크기가 이 안에 들어오는지 첫 백업 크기를 보고 확인하세요.

### 2. 인스턴스 권한 (키 파일 없이 Instance Principal)

API 키를 서버에 두지 않고, 인스턴스 자체에 이 버킷 권한만 줍니다.

인스턴스 OCID, 리전, 컴파트먼트 OCID는 서버에서 확인할 수 있습니다.

```bash
curl -s -H "Authorization: Bearer Oracle" http://169.254.169.254/opc/v2/instance/ \
  | grep -E '"(id|canonicalRegionName|compartmentId)"'
```

1. ID & 보안 → 도메인 → 컴파트먼트 필터를 **루트 컴파트먼트**로 바꾼 뒤 **Default** 도메인 → 동적 그룹 → 생성
   - 이름: `noticestore-backup`
   - 규칙: `ALL {instance.id = '<인스턴스 OCID>'}`
   - `Default` 도메인은 루트 컴파트먼트에만 있으므로, 다른 컴파트먼트가 선택돼 있으면 목록이 비어 보입니다. 새 도메인을 만들지 않습니다.
2. ID & 보안 → 정책 → 컴파트먼트를 **루트**로 바꾼 뒤 정책 생성(수동 편집기):

```text
Allow dynamic-group 'Default'/'noticestore-backup' to read buckets in tenancy where target.bucket.name = 'noticestore-db-backups'
Allow dynamic-group 'Default'/'noticestore-backup' to manage objects in tenancy where target.bucket.name = 'noticestore-db-backups'
```

버킷 이름 조건이 있으므로 권한은 이 버킷 하나로 제한되고, 버킷을 만들거나 지우는 권한은 주지 않습니다. 정책 반영에는 1~2분 걸릴 수 있습니다. OCI는 권한이 없을 때도 404로 응답하므로, rclone이 `directory not found`를 내면 먼저 동적 그룹과 정책을 확인합니다.

### 3. rclone

OCI Object Storage 백엔드는 rclone 1.62부터 있습니다. 배포판 패키지(예: Ubuntu 22.04의 1.53)는 오래됐으므로 공식 설치 스크립트를 씁니다.

```bash
sudo -v ; curl https://rclone.org/install.sh | sudo bash
rclone version
```

cron은 root로 돌리므로 root의 설정 파일 `/root/.config/rclone/rclone.conf`에 리모트를 추가합니다. `sudo` 없이 `~/.config/rclone/`에 만들면 `/home/ubuntu` 아래에 생겨서 `sudo rclone`이 읽지 못합니다.

```ini
[oci-backup]
type = oracleobjectstorage
provider = instance_principal_auth
namespace = <Namespace>
compartment = <버킷 컴파트먼트의 OCID: ocid1.compartment.oc1..로 시작, 이름 아님>
region = <리전, 예: ap-chuncheon-1>
no_check_bucket = true
```

`no_check_bucket = true`가 없으면 rclone이 업로드 전에 버킷을 새로 만들려고 시도합니다. 인스턴스에는 버킷 생성 권한이 없으므로(주지 않는 것이 맞음) 업로드가 실패합니다.

```bash
sudo rclone lsf oci-backup:noticestore-db-backups   # 오류 없이 끝나면(빈 출력) 권한 정상
```

### 4. 설정과 첫 실행

```bash
cd <저장소 경로>/ops/db
cp backup.env.example backup.env      # BACKUP_REMOTE=oci-backup:noticestore-db-backups 확인
sudo ./backup.sh                      # 첫 백업
sudo ./verify_restore.sh              # 방금 올린 백업으로 격리 복원 검사
```

인스턴스 메모리가 1GB(E2.1.Micro)라면 복원 검사 중에 PostgreSQL이 하나 더 뜨므로, 수집이 없는 새벽에 돌립니다. 디스크도 덤프 크기 + 복원한 DB 크기만큼 여유가 필요합니다.

### 5. cron

`sudo crontab -e`. 서버 시간대가 UTC라고 가정합니다(KST = UTC+9). 정규 수집은 08~23시(KST)입니다.

```cron
# 매일 04:30 KST 백업
30 19 * * * <저장소 경로>/ops/db/backup.sh >> /var/log/noticestore-backup.log 2>&1
# 매주 월요일 05:30 KST 격리 복원 검사
30 20 * * 0 <저장소 경로>/ops/db/verify_restore.sh >> /var/log/noticestore-backup.log 2>&1
```

실패하면 종료 코드가 0이 아니고, 로그와 syslog(`journalctl -t noticestore-backup`)에 남습니다. 마지막 성공 시각은 `/var/backups/noticestore/last_backup_ok`, `last_restore_check_ok`에 기록됩니다. 아직 실패 알림(메일·메신저)은 없으므로, 그 전까지는 이 두 파일의 시각을 가끔 확인하세요.

## 마이그레이션 전 수동 백업

`backend/migrations/`를 운영 DB에 적용하기 전에 실행합니다. `manual/`에 올라가고 자동으로 지워지지 않습니다.

```bash
sudo ./backup.sh --label pre-<마이그레이션 이름>
```

## 실제 복구

1. 복구할 덤프를 고릅니다. 인스턴스에 남아 있으면 `/var/backups/noticestore`, 없으면 Object Storage에서 받습니다.

```bash
sudo rclone lsf oci-backup:noticestore-db-backups/daily
sudo rclone copy oci-backup:noticestore-db-backups/daily/<파일> /tmp/restore/
cd /tmp/restore && sha256sum -c <파일>.sha256
```

2. 먼저 같은 파일로 격리 검사를 통과하는지 확인합니다: `sudo ./verify_restore.sh /tmp/restore/<파일>`
3. API와 워커를 멈추고 DB만 띄운 상태에서, DB를 비우고 복원합니다. 새 인스턴스에서는 `init.sql`이 빈 스키마를 미리 만들어 두므로, 이 단계가 없으면 복원이 충돌합니다.

```bash
docker compose stop api worker
docker compose up -d db
docker cp /tmp/restore/<파일> noticestore-db:/tmp/db.dump
docker exec noticestore-db sh -c '
  dropdb -U "$POSTGRES_USER" --maintenance-db=postgres "$POSTGRES_DB" &&
  createdb -U "$POSTGRES_USER" --maintenance-db=postgres "$POSTGRES_DB" &&
  pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error /tmp/db.dump &&
  rm /tmp/db.dump'
docker compose up -d
```

워커를 다시 켜면 백업 시점에 미발송이던 outbox 알림이 발송됩니다. 백업 이후 실제로 이미 발송된 알림이 있었다면 중복으로 갈 수 있습니다.

## 남은 위험

- 백업과 인스턴스가 같은 OCI 계정에 있습니다. 계정이 정지되거나 회수되면 백업도 함께 접근할 수 없습니다. 필요하면 `weekly/`를 다른 곳(개인 PC, 다른 클라우드)으로 주기적으로 복사하세요: `rclone copy oci-backup:noticestore-db-backups/weekly <다른 리모트>`.
- 하루 한 번 백업이므로 최대 하루치 변경을 잃을 수 있습니다(RPO 24시간).
