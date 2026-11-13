BEGIN;

-- Celery·Redis 대신 sites 행 자체를 수집 대기열로 사용합니다.
-- next_crawl_at: 다음 수집 예정 시각. 등록·재요청 시 NOW()로 당겨집니다.
-- crawl_lease_until: 워커가 수집 중인 사이트를 점유한 기한. 워커가 죽으면 만료됩니다.
-- 기존 사이트는 배포 직후 한 번 수집된 뒤 정규 일정으로 돌아갑니다.
ALTER TABLE sites
    ADD COLUMN IF NOT EXISTS next_crawl_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ADD COLUMN IF NOT EXISTS crawl_lease_until TIMESTAMPTZ;

COMMIT;
