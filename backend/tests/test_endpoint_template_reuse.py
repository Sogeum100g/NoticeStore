import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from dataController.scraper.extraction.deterministic import ExtractionResult
from dataController.scraper.extraction.single_page import (
    SINGLE_PAGE_LIST_PRECEDENCE_VERSION,
    extract_single_page_update,
)
from dataController.scraper.pipeline.runner import _extract_with_agent_pipeline
from dataController.selector.detect_api_auto import (
    _reuse_compatible_extractor_template,
    find_api,
)


class EndpointTemplateReuseTests(unittest.TestCase):
    def test_new_single_page_config_records_list_precedence_audit(self):
        result = extract_single_page_update(
            """
            <main>
              <p>회원가입 후 신청 내용을 확인하여 주시기 바랍니다.</p>
              <p>접수 일정 변경 사항은 이 페이지에서 안내합니다.</p>
              <p>마감 전에 제출 내용을 다시 확인해 주세요.</p>
            </main>
            """,
            base_url="https://public.example/status",
        )

        self.assertEqual(result.status, "success")
        self.assertEqual(
            result.extractor_config["list_precedence_version"],
            SINGLE_PAGE_LIST_PRECEDENCE_VERSION,
        )

    def test_reuses_config_for_same_endpoint_method_and_payload_shape(self):
        candidate = {
            "api_url": "https://public.example/list.data",
            "method_type": "POST",
            "payload": {"page": "2", "filter": "career"},
            "headers": {"X-Request-Token": "new-site-only"},
            "content_type": "text/html",
            "body_shape": "html",
            "validation_analysis": {"has_repeated_records": True},
        }
        template_config = {
            "version": 6,
            "source_type": "html",
            "record_css": "article.job",
        }
        templates = [
            {
                "site_id": 12,
                "payload": {"page": "1", "filter": "all"},
                "extractor_config": template_config,
                "schema_hash": "schema-1",
                "extractor_confidence": 0.9,
            }
        ]

        with patch(
            "dataController.selector.detect_api_auto.notice_repo."
            "select_extractor_templates_for_endpoint",
            return_value=templates,
        ) as select_templates:
            reused = _reuse_compatible_extractor_template(
                candidate,
                site_id=103,
            )

        self.assertTrue(reused)
        self.assertEqual(candidate["extractor_config"], template_config)
        self.assertIsNot(candidate["extractor_config"], template_config)
        self.assertEqual(candidate["headers"]["X-Request-Token"], "new-site-only")
        self.assertTrue(candidate["_reused_extractor_template"])
        self.assertEqual(candidate["_extractor_template_site_id"], 12)
        select_templates.assert_called_once_with(
            "https://public.example/list.data",
            "POST",
            exclude_site_id=103,
        )

    def test_rejects_template_when_payload_shape_differs(self):
        candidate = {
            "api_url": "https://public.example/list.data",
            "method_type": "POST",
            "payload": {"page": "1", "filter": "career"},
            "content_type": "text/html",
            "validation_analysis": {"has_repeated_records": True},
        }
        templates = [
            {
                "site_id": 12,
                "payload": {"page": "1"},
                "extractor_config": {"version": 6, "source_type": "html"},
            }
        ]

        with patch(
            "dataController.selector.detect_api_auto.notice_repo."
            "select_extractor_templates_for_endpoint",
            return_value=templates,
        ):
            reused = _reuse_compatible_extractor_template(candidate, site_id=103)

        self.assertFalse(reused)
        self.assertNotIn("extractor_config", candidate)


class ReusedTemplatePipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_legacy_template_skips_new_site_ai_activation(self):
        deterministic = ExtractionResult(
            "success",
            [{"title": "공고 1"}],
            {"version": 6, "source_type": "html"},
            "schema-1",
            0.9,
            None,
        )
        api = {
            "site_id": 103,
            "_pending_persistence": True,
            "_reused_extractor_template": True,
            "_extractor_template_site_id": 12,
            "extractor_config": {"version": 6, "source_type": "html"},
        }

        with (
            patch.dict(
                "os.environ",
                {
                    "EXTRACTION_AGENT_ENABLED": "true",
                    "EXTRACTION_AGENT_ROLLOUT_MODE": "new_sites",
                },
            ),
            patch(
                "dataController.scraper.pipeline.runner."
                "extract_notices_deterministically",
                return_value=deterministic,
            ),
            patch(
                "dataController.scraper.pipeline.runner.activate_candidate_rule",
                new=AsyncMock(),
            ) as activate,
        ):
            result = await _extract_with_agent_pipeline(
                "<html></html>",
                content_type="text/html",
                target_url="https://public.example/jobs",
                source_url="https://public.example/list.data",
                api=api,
            )

        self.assertEqual(result.status, "success")
        activate.assert_not_awaited()
        self.assertEqual(api["_rule_activation"]["status"], "reused")


class SinglePageFallbackGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_single_page_cache_is_rediscovered_once(self):
        cached = {
            "site_id": 103,
            "api_id": 82,
            "api_url": "https://public.example/jobs",
            "method_type": "GET",
            "payload": {},
            "extractor_config": {
                "version": 1,
                "source_type": "single_page",
            },
        }
        repeated = {
            "api_index": 1,
            "api_url": "https://public.example/list.data",
            "method_type": "POST",
            "payload": {"page": "1"},
            "content_type": "text/html",
            "body_shape": "html",
            "has_repeated_records": True,
            "semantic_record_count": 3,
            "data_key_hits": ["title", "list"],
            "validation_analysis": {"has_repeated_records": True},
            "features": {"has_repeated_records": True},
        }

        with (
            patch(
                "dataController.selector.detect_api_auto.validate_public_url",
                return_value=SimpleNamespace(url="https://public.example/jobs"),
            ),
            patch(
                "dataController.selector.detect_api_auto.notice_repo."
                "select_api_by_site_id",
                return_value=cached,
            ),
            patch(
                "dataController.selector.detect_api_auto.collect_candidates",
                new=AsyncMock(return_value=[repeated]),
            ) as collect,
            patch(
                "dataController.selector.detect_api_auto.rank_candidates",
                return_value=[repeated],
            ),
            patch(
                "dataController.selector.detect_api_auto.build_candidate_pool",
                side_effect=lambda candidates, *_args, **_kwargs: list(candidates),
            ),
            patch(
                "dataController.selector.detect_api_auto.validate_candidate",
                new=AsyncMock(return_value=("passed", "fixture passed")),
            ),
            patch(
                "dataController.selector.detect_api_auto.prioritize_candidates",
                new=AsyncMock(side_effect=lambda candidates, **_kwargs: list(candidates)),
            ),
            patch(
                "dataController.selector.detect_api_auto.notice_repo."
                "select_extractor_templates_for_endpoint",
                return_value=[],
            ),
            patch(
                "dataController.selector.detect_api_auto.notice_repo."
                "update_site_crawl_state",
            ),
        ):
            result = await find_api(
                "https://public.example/jobs",
                site_id=103,
            )

        collect.assert_awaited_once()
        self.assertEqual(result["api_url"], repeated["api_url"])

    async def test_validated_list_removes_single_page_from_extraction_queue(self):
        repeated = {
            "api_index": 1,
            "api_url": "https://public.example/list.data",
            "method_type": "POST",
            "payload": {"page": "1"},
            "content_type": "text/html",
            "body_shape": "html",
            "has_repeated_records": True,
            "semantic_record_count": 3,
            "data_key_hits": ["title", "list"],
            "validation_analysis": {"has_repeated_records": True},
            "features": {"has_repeated_records": True},
        }
        single_page = {
            "api_index": 2,
            "api_url": "https://public.example/jobs",
            "method_type": "GET",
            "payload": {},
            "content_type": "text/html",
            "body_shape": "html",
            "is_single_page_update": True,
            "validation_analysis": {"has_repeated_records": False},
            "features": {"is_single_page_update": True, "is_exact_target": True},
        }

        with (
            patch(
                "dataController.selector.detect_api_auto.validate_public_url",
                return_value=SimpleNamespace(url="https://public.example/jobs"),
            ),
            patch(
                "dataController.selector.detect_api_auto.notice_repo."
                "select_api_by_site_id",
                return_value=None,
            ),
            patch(
                "dataController.selector.detect_api_auto.notice_repo.select_api",
                return_value=None,
            ),
            patch(
                "dataController.selector.detect_api_auto.collect_candidates",
                new=AsyncMock(return_value=[repeated, single_page]),
            ),
            patch(
                "dataController.selector.detect_api_auto.rank_candidates",
                return_value=[repeated, single_page],
            ),
            patch(
                "dataController.selector.detect_api_auto.build_candidate_pool",
                side_effect=lambda candidates, *_args, **_kwargs: list(candidates),
            ),
            patch(
                "dataController.selector.detect_api_auto.validate_candidate",
                new=AsyncMock(return_value=("passed", "fixture passed")),
            ),
            patch(
                "dataController.selector.detect_api_auto.prioritize_candidates",
                new=AsyncMock(side_effect=lambda candidates, **_kwargs: list(candidates)),
            ) as prioritize,
            patch(
                "dataController.selector.detect_api_auto.notice_repo."
                "select_extractor_templates_for_endpoint",
                return_value=[],
            ),
            patch(
                "dataController.selector.detect_api_auto.notice_repo."
                "update_site_crawl_state",
            ),
        ):
            result = await find_api(
                "https://public.example/jobs",
                site_id=103,
            )

        prioritized_input = prioritize.await_args.args[0]
        self.assertEqual(prioritized_input, [repeated])
        self.assertEqual(result["api_url"], repeated["api_url"])
        self.assertEqual(result["_fallback_candidates"], [])


if __name__ == "__main__":
    unittest.main()
