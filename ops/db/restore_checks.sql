-- 격리 복원한 운영 덤프의 데이터를 점검합니다. verify_restore.sh가 실행합니다.
-- 한 줄에 "상태|점검|세부"를 출력하며, 상태가 FAIL인 줄이 하나라도 있으면 검사 실패입니다.
--
-- psql 변수
--   reference_time  백업 시각(timestamptz)
--   max_age_hours   마지막 수집이 백업 시각보다 이 시간 넘게 이전이면 실패

-- 모든 테이블의 정확한 행 수. 서비스에 꼭 있어야 하는 테이블이 비어 있으면 실패입니다.
-- (api: 승인된 수집 원본·추출 규칙. 다시 만들려면 LLM 비용이 듭니다.)
SELECT
    CASE
        WHEN t.table_name IN ('users', 'sites', 'api', 'notices', 'user_subscriptions')
             AND r.n = 0 THEN 'FAIL'
        WHEN t.table_name IN ('users', 'sites', 'api', 'notices', 'user_subscriptions') THEN 'OK'
        ELSE 'INFO'
    END,
    'rows:' || t.table_name,
    r.n::text
FROM information_schema.tables t
CROSS JOIN LATERAL (
    SELECT (xpath(
        '/row/n/text()',
        query_to_xml(format('SELECT count(*) AS n FROM public.%I', t.table_name), false, true, '')
    ))[1]::text::bigint AS n
) r
WHERE t.table_schema = 'public'
  AND t.table_type = 'BASE TABLE'
ORDER BY t.table_name;

-- 정규 수집은 매일 08~23시(KST)에 돌므로, 백업 시점 기준으로 최근 수집 기록이 있어야 합니다.
-- 오래됐다면 오래된 DB를 백업했거나 워커가 멈춰 있던 것입니다.
SELECT
    CASE
        WHEN last_run >= :'reference_time'::timestamptz - make_interval(hours => :max_age_hours)
            THEN 'OK'
        ELSE 'FAIL'
    END,
    'freshness:crawl_runs.started_at',
    COALESCE(to_char(last_run AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI') || ' KST', '기록 없음')
        || ' (백업 ' || to_char(:'reference_time'::timestamptz AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI')
        || ' KST, 허용 ' || :max_age_hours || '시간)'
FROM (SELECT max(started_at) AS last_run FROM crawl_runs) s;
