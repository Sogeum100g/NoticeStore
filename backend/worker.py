"""수집·알림 백그라운드 워커.

작업 대기열은 PostgreSQL입니다. 사이트 수집은 ``sites.next_crawl_at``을,
알림 발송은 ``subscription_notification_events`` outbox를 주기적으로 조회합니다.
별도 브로커 없이 DB 행 점유(lease)로 중복 실행과 워커 장애 복구를 처리합니다.

실행: ``python worker.py``
"""

import asyncio
import datetime
import logging
import os
import signal
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Dict, Optional

from dotenv import load_dotenv

from dataController.scraper.pipeline.runner import run_full_scrape
from repositories.crawl_schedule_repo import (
    claim_due_crawl_sites,
    finish_crawl_claim,
    requeue_crawl_claims,
)
from repositories.notification_repo import (
    cancel_notification_event,
    claim_notification_event,
    delete_invalid_token,
    finish_notification_event,
    get_pending_event_ids,
    get_ready_deliveries,
    mark_delivery_failed,
    mark_delivery_sent,
)
from services.notify_service import (
    FCMDeliveryError,
    InvalidFCMTokenError,
    send_fcm_notification,
)

load_dotenv()

logger = logging.getLogger("noticestore.worker")

KST = datetime.timezone(datetime.timedelta(hours=9), name="KST")

# 정규 수집 일정: 매일 08:14 ~ 23:14, 매시 14분 (하루 16회, KST)
SCHEDULED_CRAWL_HOURS = range(8, 24)
SCHEDULED_CRAWL_MINUTE = 14
# 사이트마다 0~5분을 더해 같은 시각에 요청이 몰리지 않게 합니다.
CRAWL_JITTER_SECONDS = 300

# Playwright 작업이 자원을 독점하지 않도록 동시 수집 수를 제한합니다.
CRAWL_CONCURRENCY = 2
# 운영 사이트 등록 수집은 최대 46초(p90 25초)였습니다. 이를 넘겨 멈춘 작업은
# 실패로 기록하고 슬롯을 돌려받습니다.
CRAWL_TIMEOUT_SECONDS = 300
# 점유 기한은 타임아웃보다 길어야 정상 작업이 다른 워커에 다시 잡히지 않습니다.
CRAWL_LEASE_SECONDS = CRAWL_TIMEOUT_SECONDS + 60

CRAWL_POLL_SECONDS = 5
NOTIFICATION_POLL_SECONDS = 10
SHUTDOWN_GRACE_SECONDS = 20


def next_scheduled_crawl_at(now: datetime.datetime) -> datetime.datetime:
    """``now`` 이후 가장 가까운 정규 수집 시각을 반환합니다."""
    local = now.astimezone(KST)
    candidate = local.replace(minute=SCHEDULED_CRAWL_MINUTE, second=0, microsecond=0)
    if candidate <= local:
        candidate += datetime.timedelta(hours=1)
    while candidate.hour not in SCHEDULED_CRAWL_HOURS:
        candidate += datetime.timedelta(hours=1)
    return candidate


# --- 알림 ---

def process_notification_event(event_id: int) -> Dict[str, Any]:
    """구독 한 곳의 한 번의 수집 결과를 기기별로 중복 없이 발송합니다.

    재시도할 기기가 남으면 이벤트는 pending으로 돌아가고, 다음 폴링에서
    ``next_attempt_at``이 지난 기기만 다시 발송합니다.
    """
    event = claim_notification_event(event_id)
    if not event:
        return {"status": "skipped", "event_id": event_id}

    if not (
        event.get("notification_enabled")
        and event.get("is_notification_enabled")
    ):
        cancel_notification_event(event_id)
        return {"status": "cancelled", "event_id": event_id}

    alias = event.get("alias") or "구독 사이트"
    new_count = int(event.get("new_notice_count") or 0)
    body = f"'{alias}'에 새 소식 {new_count}건이 도착했습니다."

    for delivery in get_ready_deliveries(event_id):
        try:
            send_fcm_notification(
                fcm_token=delivery["fcm_token"],
                title="공지저장소 새 소식",
                body=body,
                data={
                    "screen": "subscriptions",
                    "site_id": event["site_id"],
                    "event_id": event_id,
                    "new_notice_count": new_count,
                },
            )
            mark_delivery_sent(delivery["delivery_id"])
        except InvalidFCMTokenError:
            delete_invalid_token(delivery["token_id"])
        except FCMDeliveryError as exc:
            delay = 60 * (2 ** int(delivery.get("attempt_count") or 0))
            mark_delivery_failed(delivery["delivery_id"], str(exc), delay)

    retryable = finish_notification_event(event_id)
    return {
        "status": "retrying" if retryable else "complete",
        "event_id": event_id,
    }


def dispatch_pending_notifications() -> int:
    event_ids = get_pending_event_ids()
    for event_id in event_ids:
        try:
            process_notification_event(event_id)
        except Exception:
            # 이벤트는 processing 점유가 만료되면 다시 조회됩니다.
            logger.exception("알림 이벤트 처리 실패 (event_id=%s)", event_id)
    return len(event_ids)


# --- 수집 ---

async def _scrape_with_timeout(site_id: int, url: str) -> Dict[str, Any]:
    return await asyncio.wait_for(
        run_full_scrape(url, site_id=site_id),
        timeout=CRAWL_TIMEOUT_SECONDS,
    )


def crawl_site(site: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """점유한 사이트 하나를 수집하고, 결과와 관계없이 점유를 해제합니다."""
    site_id = site["site_id"]
    url = site["url"]
    error_code = None
    error_message = None
    result = None
    try:
        # 접수 시 확정한 site_id를 끝까지 전달해야 단축 URL/리다이렉트가
        # 전개되어도 앱이 폴링 중인 동일 사이트에 성공/실패가 기록됩니다.
        result = asyncio.run(_scrape_with_timeout(site_id, url))
    except asyncio.TimeoutError:
        error_code = "CRAWL_TIMEOUT"
        error_message = f"수집이 {CRAWL_TIMEOUT_SECONDS}초 안에 끝나지 않았습니다."
        logger.error("⏱️ [수집 시간 초과] site_id=%s, url=%s", site_id, url)
    except Exception as exc:
        error_code = "CRAWL_WORKER_ERROR"
        error_message = f"{type(exc).__name__}: {exc}"[:2000]
        logger.exception("❌ [수집 실패] site_id=%s, url=%s", site_id, url)
    finally:
        finish_crawl_claim(
            site_id,
            claimed_at=site["claimed_at"],
            error_code=error_code,
            error_message=error_message,
        )
    return result


class Worker:
    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.crawl_pool = ThreadPoolExecutor(
            max_workers=CRAWL_CONCURRENCY,
            thread_name_prefix="crawl",
        )
        self.in_flight: Dict[Future, int] = {}

    def run_crawl_cycle(self) -> None:
        self.in_flight = {
            future: site_id
            for future, site_id in self.in_flight.items()
            if not future.done()
        }
        free_slots = CRAWL_CONCURRENCY - len(self.in_flight)
        sites = claim_due_crawl_sites(
            free_slots,
            lease_seconds=CRAWL_LEASE_SECONDS,
            next_crawl_at=next_scheduled_crawl_at(
                datetime.datetime.now(datetime.timezone.utc)
            ),
            jitter_seconds=CRAWL_JITTER_SECONDS,
        )
        for site in sites:
            logger.info("🕷️ 수집 시작 site_id=%s", site["site_id"])
            future = self.crawl_pool.submit(crawl_site, site)
            self.in_flight[future] = site["site_id"]

    def _loop(self, name: str, interval: float, cycle) -> None:
        while not self.stop_event.is_set():
            try:
                cycle()
            except Exception:
                logger.exception("%s 루프 오류", name)
            self.stop_event.wait(interval)

    def run(self) -> None:
        notifier = threading.Thread(
            target=self._loop,
            args=("알림", NOTIFICATION_POLL_SECONDS, dispatch_pending_notifications),
            name="notification",
        )
        notifier.start()
        logger.info("워커 시작 (동시 수집 %d개)", CRAWL_CONCURRENCY)
        self._loop("수집", CRAWL_POLL_SECONDS, self.run_crawl_cycle)
        notifier.join()
        if not self.shutdown():
            # 되돌려 놓은 수집 스레드는 강제로 끊을 수 없으므로 프로세스를 바로 끝냅니다.
            logging.shutdown()
            os._exit(0)

    def shutdown(self) -> bool:
        """새 작업을 받지 않고, 유예 시간 안에 끝나지 않은 수집은 되돌려 놓습니다.

        모든 수집이 정상적으로 끝났으면 True를 반환합니다.
        """
        deadline = datetime.datetime.now() + datetime.timedelta(
            seconds=SHUTDOWN_GRACE_SECONDS
        )
        for future in list(self.in_flight):
            remaining = (deadline - datetime.datetime.now()).total_seconds()
            if remaining <= 0:
                break
            try:
                future.result(timeout=remaining)
            except Exception:
                pass
        unfinished = [
            site_id
            for future, site_id in self.in_flight.items()
            if not future.done()
        ]
        if unfinished:
            logger.warning("종료 전 끝내지 못한 수집을 되돌립니다: %s", unfinished)
            requeue_crawl_claims(unfinished)
        self.crawl_pool.shutdown(wait=False, cancel_futures=True)
        logger.info("워커 종료")
        return not unfinished


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s",
    )
    worker = Worker()

    def request_stop(signum, _frame) -> None:
        logger.info("종료 신호 수신 (%s)", signal.Signals(signum).name)
        worker.stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    worker.run()


if __name__ == "__main__":
    main()
