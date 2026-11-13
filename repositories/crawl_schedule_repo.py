"""sites 행을 수집 대기열로 사용하는 저장소 함수.

워커는 수집 예정 시각이 지난 사이트를 ``FOR UPDATE SKIP LOCKED``로 점유하므로
워커 프로세스가 여러 개여도 같은 사이트를 동시에 수집하지 않습니다.
"""

import datetime
from typing import Any, Dict, List, Optional

from psycopg.rows import dict_row

from repositories.db_manager import get_db_connection


def request_site_crawl(site_id: int) -> None:
    """사이트를 즉시 수집 대상으로 만듭니다.

    수집 중인 사이트라면 점유가 풀린 직후 다시 수집됩니다. 같은 사이트에 대한
    요청이 겹쳐도 수집은 한 번만 일어납니다.
    """
    conn = get_db_connection()
    if not conn:
        raise RuntimeError("수집 요청을 저장할 DB 연결이 없습니다.")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sites SET next_crawl_at = NOW() WHERE site_id = %s;",
                (site_id,),
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def claim_due_crawl_sites(
    limit: int,
    *,
    lease_seconds: int,
    next_crawl_at: datetime.datetime,
    jitter_seconds: int,
) -> List[Dict[str, Any]]:
    """수집할 차례인 구독 사이트를 점유하고 다음 정규 수집 시각을 미리 예약합니다.

    다음 일정을 점유 시점에 기록하므로 수집 도중 들어온 ``request_site_crawl``은
    덮어써지지 않습니다. 워커가 비정상 종료되면 점유가 만료되고, 사이트는 미리
    예약된 다음 정규 수집에서 다시 처리됩니다.
    """
    if limit <= 0:
        return []
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                WITH due AS (
                    SELECT s.site_id
                    FROM sites s
                    WHERE s.next_crawl_at <= NOW()
                      AND (
                          s.crawl_lease_until IS NULL
                          OR s.crawl_lease_until < NOW()
                      )
                      AND EXISTS (
                          SELECT 1
                          FROM user_subscriptions us
                          WHERE us.site_id = s.site_id
                      )
                    ORDER BY s.next_crawl_at, s.site_id
                    LIMIT %s
                    FOR UPDATE OF s SKIP LOCKED
                )
                UPDATE sites s
                SET crawl_lease_until = NOW() + %s * INTERVAL '1 second',
                    next_crawl_at = %s + random() * %s * INTERVAL '1 second'
                FROM due
                WHERE s.site_id = due.site_id
                RETURNING s.site_id, s.site_url AS url, NOW() AS claimed_at;
                """,
                (limit, lease_seconds, next_crawl_at, jitter_seconds),
            )
            rows = [dict(row) for row in cur.fetchall()]
            conn.commit()
            return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish_crawl_claim(
    site_id: int,
    *,
    claimed_at: datetime.datetime,
    error_code: Optional[str] = None,
    error_message: Optional[str] = None,
) -> None:
    """점유를 해제하고, 워커 단계에서 실패했다면 그 지점을 기록합니다.

    파이프라인이 중단되어 닫히지 못한 실행 기록은 실패로 마감합니다. 아직 등록이
    끝나지 않은 사이트만 실패 상태로 바꾸며, 다른 구독자가 쓰는 활성 사이트는
    다음 정규 수집에 맡깁니다.
    """
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            if error_code:
                cur.execute(
                    """
                    UPDATE crawl_runs
                    SET status = 'failed',
                        error_code = %s,
                        error_message = %s,
                        finished_at = NOW()
                    WHERE site_id = %s
                      AND status = 'running'
                      AND started_at >= %s;
                    """,
                    (error_code, error_message, site_id, claimed_at),
                )
                cur.execute(
                    """
                    UPDATE sites
                    SET crawl_status = 'failed',
                        validation_error_code = %s,
                        validation_error = %s,
                        last_validated_at = NOW()
                    WHERE site_id = %s
                      AND crawl_status = 'pending';
                    """,
                    (error_code, error_message, site_id),
                )
            cur.execute(
                "UPDATE sites SET crawl_lease_until = NULL WHERE site_id = %s;",
                (site_id,),
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def requeue_crawl_claims(site_ids: List[int]) -> None:
    """종료 시 끝내지 못한 수집을 재시작 직후 다시 처리하도록 돌려놓습니다."""
    if not site_ids:
        return
    conn = get_db_connection()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE sites
                SET crawl_lease_until = NULL,
                    next_crawl_at = NOW()
                WHERE site_id = ANY(%s);
                """,
                (list(site_ids),),
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
