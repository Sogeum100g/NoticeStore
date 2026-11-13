import asyncio
import datetime
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import AsyncMock, patch

import yaml

import worker
from services.site_error_service import get_public_site_error_code
from worker import KST, Worker, crawl_site, next_scheduled_crawl_at


def _kst(year, month, day, hour, minute=0):
    return datetime.datetime(year, month, day, hour, minute, tzinfo=KST)


def _site(site_id=42, url="https://public.example/notices"):
    return {
        "site_id": site_id,
        "url": url,
        "claimed_at": datetime.datetime(2026, 11, 13, tzinfo=datetime.timezone.utc),
    }


class ScheduledCrawlTimeTests(unittest.TestCase):
    def test_runs_hourly_at_minute_14_from_8_to_23_kst(self):
        cases = {
            _kst(2026, 11, 13, 7, 0): _kst(2026, 11, 13, 8, 14),
            _kst(2026, 11, 13, 8, 13): _kst(2026, 11, 13, 8, 14),
            _kst(2026, 11, 13, 8, 14): _kst(2026, 11, 13, 9, 14),
            _kst(2026, 11, 13, 10, 40): _kst(2026, 11, 13, 11, 14),
            _kst(2026, 11, 13, 23, 14): _kst(2026, 11, 14, 8, 14),
            _kst(2026, 11, 13, 23, 50): _kst(2026, 11, 14, 8, 14),
            _kst(2026, 11, 14, 2, 0): _kst(2026, 11, 14, 8, 14),
        }
        for now, expected in cases.items():
            with self.subTest(now=now):
                self.assertEqual(next_scheduled_crawl_at(now), expected)

    def test_utc_input_is_interpreted_in_kst(self):
        # 2026-11-13 14:20 UTC == 23:20 KST
        now = datetime.datetime(2026, 11, 13, 14, 20, tzinfo=datetime.timezone.utc)
        self.assertEqual(next_scheduled_crawl_at(now), _kst(2026, 11, 14, 8, 14))

    def test_schedule_runs_sixteen_times_a_day(self):
        self.assertEqual(len(worker.SCHEDULED_CRAWL_HOURS), 16)


class CrawlSiteTests(unittest.TestCase):
    def test_success_releases_claim_without_error(self):
        with (
            patch(
                "worker.run_full_scrape",
                new=AsyncMock(return_value={"status": "success", "site_id": 42}),
            ) as run_scrape,
            patch("worker.finish_crawl_claim") as finish,
        ):
            result = crawl_site(_site(url="https://short.example/redirect"))

        # 단축 URL이 전개되어도 접수 시 확정한 site_id로 기록되어야 합니다.
        run_scrape.assert_awaited_once_with(
            "https://short.example/redirect",
            site_id=42,
        )
        self.assertEqual(result["site_id"], 42)
        finish.assert_called_once()
        self.assertIsNone(finish.call_args.kwargs["error_code"])

    def test_timeout_is_recorded_as_crawl_failure(self):
        async def hang(*args, **kwargs):
            await asyncio.sleep(10)

        with (
            patch("worker.CRAWL_TIMEOUT_SECONDS", 0.01),
            patch("worker.run_full_scrape", new=hang),
            patch("worker.finish_crawl_claim") as finish,
            self.assertLogs("noticestore.worker", level="ERROR"),
        ):
            result = crawl_site(_site())

        self.assertIsNone(result)
        self.assertEqual(finish.call_args.args, (42,))
        self.assertEqual(finish.call_args.kwargs["error_code"], "CRAWL_TIMEOUT")

    def test_unexpected_error_is_recorded_and_does_not_escape(self):
        with (
            patch(
                "worker.run_full_scrape",
                new=AsyncMock(side_effect=RuntimeError("boom")),
            ),
            patch("worker.finish_crawl_claim") as finish,
            self.assertLogs("noticestore.worker", level="ERROR"),
        ):
            crawl_site(_site())

        self.assertEqual(finish.call_args.kwargs["error_code"], "CRAWL_WORKER_ERROR")
        self.assertIn("boom", finish.call_args.kwargs["error_message"])

    def test_worker_failure_codes_map_to_known_public_codes(self):
        self.assertEqual(get_public_site_error_code("CRAWL_TIMEOUT"), "SITE_UNREACHABLE")
        self.assertEqual(
            get_public_site_error_code("CRAWL_WORKER_ERROR"),
            "SITE_REGISTRATION_FAILED",
        )


class WorkerLoopTests(unittest.TestCase):
    def test_claims_only_free_crawl_slots(self):
        instance = Worker()
        busy = Future()
        instance.in_flight = {busy: 1}
        release = threading.Event()

        with (
            patch(
                "worker.claim_due_crawl_sites",
                return_value=[_site(site_id=7)],
            ) as claim,
            patch("worker.crawl_site", side_effect=lambda site: release.wait(1)),
        ):
            instance.run_crawl_cycle()
            release.set()

        self.assertEqual(claim.call_args.args, (worker.CRAWL_CONCURRENCY - 1,))
        self.assertGreater(
            claim.call_args.kwargs["lease_seconds"],
            worker.CRAWL_TIMEOUT_SECONDS,
        )
        self.assertEqual(sorted(instance.in_flight.values()), [1, 7])
        instance.crawl_pool.shutdown(wait=True)

    def test_finished_crawls_free_their_slot(self):
        instance = Worker()
        done = Future()
        done.set_result(None)
        instance.in_flight = {done: 1}

        with patch("worker.claim_due_crawl_sites", return_value=[]) as claim:
            instance.run_crawl_cycle()

        self.assertEqual(claim.call_args.args, (worker.CRAWL_CONCURRENCY,))
        self.assertEqual(instance.in_flight, {})

    def test_shutdown_requeues_unfinished_crawls(self):
        instance = Worker()
        done = Future()
        done.set_result(None)
        stuck = Future()
        instance.in_flight = {done: 1, stuck: 2}

        with (
            patch("worker.SHUTDOWN_GRACE_SECONDS", 0.01),
            patch("worker.requeue_crawl_claims") as requeue,
            self.assertLogs("noticestore.worker", level="WARNING"),
        ):
            finished = instance.shutdown()

        self.assertFalse(finished)
        requeue.assert_called_once_with([2])

    def test_one_failing_notification_does_not_block_the_rest(self):
        with (
            patch("worker.get_pending_event_ids", return_value=[1, 2]),
            patch(
                "worker.process_notification_event",
                side_effect=[RuntimeError("fcm down"), {"status": "complete"}],
            ) as process,
            self.assertLogs("noticestore.worker", level="ERROR"),
        ):
            count = worker.dispatch_pending_notifications()

        self.assertEqual(count, 2)
        self.assertEqual(process.call_count, 2)


class ComposeWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # docker-compose.yml은 저장소 루트에 있다. backend/만 마운트된 컨테이너에서는 건너뛴다.
        compose_path = Path(__file__).resolve().parents[2] / "docker-compose.yml"
        if not compose_path.is_file():
            raise unittest.SkipTest(f"{compose_path}를 찾을 수 없습니다.")
        cls.services = yaml.safe_load(compose_path.read_text(encoding="utf-8"))[
            "services"
        ]

    def test_single_worker_runs_from_postgres(self):
        self.assertEqual(self.services["worker"]["command"], "python worker.py")
        self.assertEqual(self.services["worker"]["depends_on"], ["db"])

    def test_broker_and_celery_services_were_removed(self):
        for name in ("redis", "crawler_worker", "notification_worker", "celery_beat"):
            with self.subTest(service=name):
                self.assertNotIn(name, self.services)
        self.assertNotIn("redis", self.services["api"]["depends_on"])


if __name__ == "__main__":
    unittest.main()
