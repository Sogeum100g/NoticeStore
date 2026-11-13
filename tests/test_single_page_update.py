import unittest
from unittest.mock import AsyncMock, patch

from dataController.scraper.extraction.single_page import (
    analyze_single_page_update,
    compare_single_page_content,
    extract_single_page_update,
)
from dataController.scraper.pipeline.runner import run_full_scrape


BASE_URL = "https://public.example/status"


def page(content: str, *, chrome: str = "서비스 홈") -> str:
    return f"""
    <html>
      <body>
        <header>{chrome}</header>
        <main>
          {content}
          <a href="/apply?utm_source=banner&id=7">설문 응답하기</a>
        </main>
        <footer>기관 푸터</footer>
      </body>
    </html>
    """


CONTENT = """
<p>회원가입 정보가 초기화되었으니 새로 가입 후 확인 바랍니다.</p>
<p>교외 인턴십을 수행한 학생은 아래 설문에 응답하여 주십시오.</p>
<p>마일리지 환급 일정은 공지를 통해 다시 안내할 예정입니다.</p>
"""


class SinglePageUpdateTests(unittest.TestCase):
    def test_main_content_snapshot_ignores_outer_chrome(self):
        first = analyze_single_page_update(
            page(CONTENT, chrome="서비스 홈"),
            base_url=BASE_URL,
        )
        second = analyze_single_page_update(
            page(CONTENT, chrome="서비스 홈 - 방문자 999"),
            base_url=BASE_URL,
        )

        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(first.content_hash, second.content_hash)
        self.assertNotIn("utm_source", first.normalized_content)

    def test_main_content_change_creates_new_version_identity(self):
        first = extract_single_page_update(
            page(CONTENT),
            base_url=BASE_URL,
        )
        second = extract_single_page_update(
            page(CONTENT.replace("다시 안내", "10월 1일 안내")),
            base_url=BASE_URL,
        )

        self.assertEqual(first.status, "success")
        self.assertEqual(second.status, "success")
        self.assertNotEqual(
            first.notices[0]["external_id"],
            second.notices[0]["external_id"],
        )
        self.assertEqual(first.notices[0]["detail_url"], BASE_URL)
        self.assertEqual(
            first.notices[0]["content_type"],
            "single_page_update",
        )
        self.assertEqual(
            first.extractor_config["source_type"],
            "single_page",
        )

    def test_rejects_page_without_semantic_region_or_action_language(self):
        self.assertIsNone(
            analyze_single_page_update(
                "<html><body><div>" + ("일반 소개 " * 30) + "</div></body></html>",
                base_url=BASE_URL,
            )
        )
        self.assertIsNone(
            analyze_single_page_update(
                "<main><p>" + ("일반적인 기관 소개 문장 " * 20) + "</p></main>",
                base_url=BASE_URL,
            )
        )

    def test_minor_typo_is_suppressed_at_98_percent_similarity(self):
        previous = "회원가입 후 마일리지 확인 바랍니다. " * 20
        current = previous.replace("바랍니다.", "바랍니다!", 1)

        decision = compare_single_page_content(previous, current)

        self.assertGreaterEqual(decision.similarity, 0.98)
        self.assertFalse(decision.critical_tokens_changed)
        self.assertFalse(decision.should_notify)

    def test_critical_token_change_overrides_high_similarity(self):
        common = "회원가입 후 마일리지 확인 바랍니다. " * 20
        cases = (
            (f"{common}마지막 환급은 2026년도입니다.",
             f"{common}마지막 환급은 2027년도입니다."),
            (f"{common}신청 가능 https://forms.example/apply?id=7",
             f"{common}신청 불가 https://forms.example/apply?id=7"),
            (f"{common}설문 https://forms.example/apply?id=7",
             f"{common}설문 https://forms.example/apply?id=8"),
        )
        for previous, current in cases:
            with self.subTest(current=current[-50:]):
                decision = compare_single_page_content(previous, current)
                self.assertGreaterEqual(decision.similarity, 0.98)
                self.assertTrue(decision.critical_tokens_changed)
                self.assertTrue(decision.should_notify)


class SinglePagePipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_pipeline_persists_one_versioned_notice(self):
        html = page(CONTENT)
        api = {
            "site_id": 7,
            "api_index": 1,
            "api_url": BASE_URL,
            "method_type": "GET",
            "headers": {},
            "payload": {},
            "selection_mode": "rule_based",
            "selection_decision": "accept_rule",
            "is_single_page_update": True,
            "_pending_persistence": True,
            "_validated_response_snapshot": {
                "body_text": html,
                "content_type": "text/html; charset=UTF-8",
                "response_url": BASE_URL,
                "status_code": 200,
                "decoded_bytes": len(html.encode("utf-8")),
            },
        }
        persisted = {
            "api_id": 11,
            "new_notice_count": 1,
            "notification_event_ids": [31],
        }

        with (
            patch(
                "dataController.scraper.pipeline.runner.expand_url",
                return_value=BASE_URL,
            ),
            patch(
                "dataController.scraper.pipeline.runner.find_api",
                new=AsyncMock(return_value=api),
            ),
            patch(
                "dataController.scraper.pipeline.runner.notice_repo."
                "select_processing_state",
                return_value={},
            ),
            patch(
                "dataController.scraper.pipeline.runner.notice_repo.create_crawl_run",
                return_value=23,
            ),
            patch(
                "dataController.scraper.pipeline.completion.notice_repo."
                "persist_verified_extraction",
                return_value=persisted,
            ) as persist_extraction,
            patch(
                "dataController.scraper.pipeline.completion.notice_repo."
                "finish_crawl_run",
            ),
            patch(
                "dataController.scraper.pipeline.completion.notice_repo."
                "activate_site_after_successful_sync",
            ),
        ):
            result = await run_full_scrape(BASE_URL, site_id=7)

        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["notices"]), 1)
        self.assertTrue(
            result["notices"][0]["external_id"].startswith("single-page:")
        )
        persisted_notice = persist_extraction.call_args.kwargs["notices"][0]
        self.assertEqual(persisted_notice["content_type"], "single_page_update")
        self.assertEqual(
            persist_extraction.call_args.kwargs["source_hash"],
            persisted_notice["record_hash"],
        )

    async def test_pipeline_advances_baseline_without_notice_for_minor_edit(self):
        previous = extract_single_page_update(
            page(CONTENT),
            base_url=BASE_URL,
        )
        edited_html = page(CONTENT.replace("예정입니다.", "예정입니다!"))
        api = {
            "site_id": 7,
            "api_index": 1,
            "api_url": BASE_URL,
            "method_type": "GET",
            "headers": {},
            "payload": {},
            "selection_mode": "cached",
            "selection_decision": "cached_reuse",
            "is_single_page_update": True,
            "extractor_config": previous.extractor_config,
            "_pending_persistence": False,
            "_validated_response_snapshot": {
                "body_text": edited_html,
                "content_type": "text/html; charset=UTF-8",
                "response_url": BASE_URL,
                "status_code": 200,
                "decoded_bytes": len(edited_html.encode("utf-8")),
            },
        }

        with (
            patch(
                "dataController.scraper.pipeline.runner.expand_url",
                return_value=BASE_URL,
            ),
            patch(
                "dataController.scraper.pipeline.runner.find_api",
                new=AsyncMock(return_value=api),
            ),
            patch(
                "dataController.scraper.pipeline.runner.notice_repo."
                "select_processing_state",
                return_value={"last_processed_hash": "previous"},
            ),
            patch(
                "dataController.scraper.pipeline.runner.notice_repo.create_crawl_run",
                return_value=24,
            ),
            patch(
                "dataController.scraper.pipeline.runner.notice_repo."
                "update_single_page_baseline",
                return_value=True,
            ) as update_baseline,
            patch(
                "dataController.scraper.pipeline.runner.notice_repo.finish_crawl_run",
            ) as finish_run,
            patch(
                "dataController.scraper.pipeline.runner.notice_repo."
                "activate_site_after_successful_sync",
            ),
            patch(
                "dataController.scraper.pipeline.runner.get_recent_info",
                return_value={"status": "success", "site_id": 7, "notices": []},
            ),
            patch(
                "dataController.scraper.pipeline.completion.notice_repo."
                "persist_verified_extraction",
            ) as persist_extraction,
        ):
            result = await run_full_scrape(BASE_URL, site_id=7)

        self.assertEqual(result["status"], "unchanged")
        update_baseline.assert_called_once()
        persist_extraction.assert_not_called()
        finish_run.assert_called_once_with(
            24,
            status="unchanged",
            observed_hash=update_baseline.call_args.kwargs["source_hash"],
            processed_hash=update_baseline.call_args.kwargs["source_hash"],
            extracted_notice_count=0,
        )


if __name__ == "__main__":
    unittest.main()
