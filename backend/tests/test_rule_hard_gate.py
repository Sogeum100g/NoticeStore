import unittest

from dataController.scraper.extraction.rules.executor import (
    RuleExecutionEvidence,
    RuleExecutionResult,
    execute_extractor_rule,
)
from dataController.scraper.extraction.rules.contracts import ExtractorRuleV1
from dataController.scraper.extraction.rules.hard_gate import (
    build_result_evaluation_request,
    validate_rule_execution,
)


def html_rule() -> ExtractorRuleV1:
    return ExtractorRuleV1.model_validate(
        {
            "version": 1,
            "source_type": "html",
            "record_selector": "article.notice",
            "records_path": None,
            "fields": {
                "title": {
                    "kind": "html",
                    "selector": "h2",
                    "source": "text",
                    "attribute": None,
                    "transforms": ["normalize_space"],
                },
                "published_at": {
                    "kind": "html",
                    "selector": "time",
                    "source": "attribute",
                    "attribute": "datetime",
                    "transforms": ["date"],
                },
                "detail_url": {
                    "kind": "html",
                    "selector": "a",
                    "source": "attribute",
                    "attribute": "href",
                    "transforms": ["urljoin"],
                },
            },
            "evidence_ids": ["html-group-0"],
        }
    )


def evidence(index: int) -> RuleExecutionEvidence:
    return RuleExecutionEvidence(
        record_index=index,
        evidence_id=f"executed-record-{index}",
        source_type="html",
        record_tag="article",
        record_attributes={"class": "notice"},
        visible_text=f"공지 {index} 보기",
        field_values={
            "title": f"공지 {index}",
            "published_at": "2026-08-25",
            "detail_url": f"/notice/{index}",
        },
    )


class RuleHardGateTests(unittest.TestCase):
    def test_html_execution_evidence_removes_svg_and_keeps_field_structure(self):
        raw_html = """
        <main>
          <article class="notice card" onclick="track()">
            <svg viewBox="0 0 10 10"><path d="%s"></path></svg>
            <script>track-secret()</script>
            <h2>첫 번째 공지</h2>
            <time datetime="2026-08-25">2026.08.25</time>
            <a href="/notice/1">자세히 보기</a>
          </article>
        </main>
        """ % ("M0 0 " * 1000)

        execution = execute_extractor_rule(
            raw_html,
            rule=html_rule(),
            base_url="https://example.com/notices",
        )

        self.assertEqual(execution.status, "success")
        self.assertEqual(len(execution.evidence), 1)
        source = execution.evidence[0]
        self.assertEqual(source.record_tag, "article")
        self.assertEqual(source.record_attributes, {"class": "notice card"})
        self.assertEqual(source.visible_text, "첫 번째 공지 2026.08.25 자세히 보기")
        self.assertNotIn("M0 0", source.visible_text)
        self.assertEqual(source.field_values["title"], "첫 번째 공지")
        self.assertEqual(source.field_values["published_at"], "2026-08-25")
        self.assertEqual(source.field_values["detail_url"], "/notice/1")

    def test_valid_execution_builds_result_evaluation_request(self):
        execution = RuleExecutionResult(
            status="success",
            source_record_count=3,
            notices=[
                {
                    "title": f"공지 {index}",
                    "author": None,
                    "published_at": "2026-08-25",
                    "detail_url": f"https://example.com/notice/{index}",
                    "external_id": str(index),
                }
                for index in range(3)
            ],
            evidence=[evidence(index) for index in range(3)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(
            execution,
            rule=html_rule(),
            semantic_record_count=3,
        )
        request = build_result_evaluation_request(
            target_url="https://example.com/notices",
            source_url="https://example.com/notices",
            rule=html_rule(),
            execution=execution,
            hard_gate=gate,
        )

        self.assertTrue(gate.passed)
        self.assertEqual(gate.metrics.coverage_ratio, 1.0)
        self.assertEqual(len(request.samples), 3)
        self.assertEqual(request.version, 2)
        self.assertEqual(
            request.samples[0].source.evidence_id,
            "executed-record-0",
        )
        self.assertEqual(request.samples[0].source.field_values.title, "공지 0")

    def test_evaluator_v2_uses_six_diverse_structured_samples(self):
        notices = [
            {
                "title": "매우 긴 제목 " + ("가" * 80) if index == 7 else f"공지 {index}",
                "author": None,
                "published_at": "2026-08-25",
                "detail_url": f"https://example.com/notice/{index}",
                "external_id": str(index),
            }
            for index in range(20)
        ]
        execution = RuleExecutionResult(
            status="success",
            source_record_count=20,
            notices=notices,
            evidence=[evidence(index) for index in range(20)],
            rejected_evidence=[],
            rejected_record_count=0,
        )
        gate = validate_rule_execution(
            execution,
            rule=html_rule(),
            semantic_record_count=20,
        )

        request = build_result_evaluation_request(
            target_url="https://example.com/notices",
            source_url="https://example.com/notices",
            rule=html_rule(),
            execution=execution,
            hard_gate=gate,
        )

        self.assertEqual(len(request.samples), 6)
        indices = [sample.source.record_index for sample in request.samples]
        self.assertIn(0, indices)
        self.assertIn(19, indices)
        self.assertIn(10, indices)
        self.assertIn(7, indices)
        payload = request.model_dump(mode="json", exclude_none=True)
        self.assertNotIn("source_excerpt", str(payload))
        self.assertIn("field_values", payload["samples"][0]["source"])

    def test_large_coverage_drop_is_sent_to_semantic_evaluator(self):
        execution = RuleExecutionResult(
            status="success",
            source_record_count=10,
            notices=[
                {
                    "title": "한 건만 잘못 추출",
                    "author": None,
                    "published_at": "2026-08-25",
                    "detail_url": "https://example.com/notice/1",
                    "external_id": "1",
                }
            ],
            evidence=[evidence(0)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(
            execution,
            rule=html_rule(),
            semantic_record_count=10,
        )

        self.assertTrue(gate.passed)
        self.assertNotIn("COVERAGE_MISMATCH", gate.reason_codes)
        self.assertIn(
            "COVERAGE_MISMATCH",
            gate.semantic_diagnostic_codes,
        )
        request = build_result_evaluation_request(
            target_url="https://example.com/notices",
            source_url="https://example.com/notices",
            rule=html_rule(),
            execution=execution,
            hard_gate=gate,
        )
        self.assertEqual(
            request.semantic_diagnostic_codes,
            ["COVERAGE_MISMATCH"],
        )

    def test_scoped_deterministic_baseline_overrides_page_wide_count(self):
        baseline_notices = [
            {
                "title": f"공지 {index}",
                "author": None,
                "published_at": "2026-09-09",
                "detail_url": f"https://example.com/notice/{index}",
                "external_id": str(index),
            }
            for index in range(10)
        ]
        execution = RuleExecutionResult(
            status="success",
            source_record_count=10,
            notices=[dict(notice) for notice in baseline_notices],
            evidence=[evidence(index) for index in range(10)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(
            execution,
            rule=html_rule(),
            # A page-wide analyzer also counted an unrelated event banner.
            semantic_record_count=25,
            baseline_notices=baseline_notices,
        )

        self.assertTrue(gate.passed)
        self.assertEqual(gate.metrics.coverage_ratio, 1.0)
        self.assertEqual(gate.metrics.semantic_record_count, 25)
        self.assertEqual(gate.metrics.baseline_record_count, 10)
        self.assertEqual(gate.metrics.reference_record_count, 10)
        self.assertIn(
            "COVERAGE_MISMATCH",
            gate.semantic_diagnostic_codes,
        )

    def test_large_over_extraction_is_sent_to_semantic_evaluator(self):
        execution = RuleExecutionResult(
            status="success",
            source_record_count=7,
            notices=[
                {
                    "title": f"공지 {index}",
                    "author": None,
                    "published_at": "2026-08-25",
                    "detail_url": f"https://example.com/notice/{index}",
                    "external_id": str(index),
                }
                for index in range(7)
            ],
            evidence=[evidence(index) for index in range(7)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(
            execution,
            rule=html_rule(),
            semantic_record_count=5,
        )

        self.assertTrue(gate.passed)
        self.assertNotIn("OVER_EXTRACTION", gate.reason_codes)
        self.assertIn("OVER_EXTRACTION", gate.semantic_diagnostic_codes)

    def test_configured_invalid_urls_and_dates_fail(self):
        execution = RuleExecutionResult(
            status="success",
            source_record_count=2,
            notices=[
                {
                    "title": "첫 번째 공지",
                    "author": None,
                    "published_at": None,
                    "detail_url": None,
                    "external_id": "1",
                },
                {
                    "title": "두 번째 공지",
                    "author": None,
                    "published_at": None,
                    "detail_url": "javascript:open(2)",
                    "external_id": "2",
                },
            ],
            evidence=[evidence(0), evidence(1)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(execution, rule=html_rule())

        self.assertFalse(gate.passed)
        self.assertIn("INVALID_DETAIL_URLS", gate.reason_codes)
        self.assertIn("INVALID_DATES", gate.reason_codes)

    def test_candidate_cannot_drop_baseline_detail_urls(self):
        baseline_notices = [
            {
                "title": f"공지 {index}",
                "author": None,
                "published_at": "2026-08-30",
                "detail_url": f"https://example.com/notice/{index}",
                "external_id": str(index),
            }
            for index in range(4)
        ]
        execution = RuleExecutionResult(
            status="success",
            source_record_count=4,
            notices=[
                {
                    "title": f"공지 {index}",
                    "author": None,
                    "published_at": None,
                    "detail_url": None,
                    "external_id": str(index),
                }
                for index in range(4)
            ],
            evidence=[evidence(index) for index in range(4)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(
            execution,
            rule=ExtractorRuleV1.model_validate(
                {
                    "version": 1,
                    "source_type": "html",
                    "record_selector": "article.notice",
                    "fields": {
                        "title": {
                            "kind": "html",
                            "selector": "h2",
                            "source": "text",
                        },
                        "external_id": {
                            "kind": "html",
                            "selector": ":scope",
                            "source": "attribute",
                            "attribute": "data-id",
                        },
                    },
                    "evidence_ids": ["html-group-0"],
                }
            ),
            baseline_notices=baseline_notices,
        )

        self.assertFalse(gate.passed)
        self.assertIn(
            "FIELD_COVERAGE_REGRESSION_DETAIL_URL",
            gate.reason_codes,
        )

    def test_author_coverage_regression_is_semantic_diagnostic(self):
        baseline_notices = [
            {
                "title": f"공지 {index}",
                "author": "행정팀",
                "published_at": "2026-08-30",
                "detail_url": f"https://example.com/notice/{index}",
                "external_id": str(index),
            }
            for index in range(4)
        ]
        execution = RuleExecutionResult(
            status="success",
            source_record_count=4,
            notices=[
                {**notice, "author": None}
                for notice in baseline_notices
            ],
            evidence=[evidence(index) for index in range(4)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(
            execution,
            rule=html_rule(),
            semantic_record_count=4,
            baseline_notices=baseline_notices,
        )

        self.assertTrue(gate.passed)
        self.assertNotIn(
            "FIELD_COVERAGE_REGRESSION_AUTHOR",
            gate.reason_codes,
        )
        self.assertIn(
            "FIELD_COVERAGE_REGRESSION_AUTHOR",
            gate.semantic_diagnostic_codes,
        )

    def test_detail_url_identity_can_replace_redundant_external_id(self):
        baseline_notices = [
            {
                "title": f"공지 {index}",
                "author": None,
                "published_at": "2026-08-30",
                "detail_url": f"https://example.com/notice/{index}",
                "external_id": str(index),
            }
            for index in range(4)
        ]
        execution = RuleExecutionResult(
            status="success",
            source_record_count=4,
            notices=[
                {**notice, "external_id": None}
                for notice in baseline_notices
            ],
            evidence=[evidence(index) for index in range(4)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(
            execution,
            rule=html_rule(),
            semantic_record_count=4,
            baseline_notices=baseline_notices,
        )

        self.assertTrue(gate.passed)
        self.assertNotIn(
            "FIELD_COVERAGE_REGRESSION_EXTERNAL_ID",
            gate.reason_codes,
        )

    def test_duplicate_identity_fails(self):
        duplicate_notice = {
            "title": "중복 공지",
            "author": None,
            "published_at": "2026-08-25",
            "detail_url": "https://example.com/notice/1",
            "external_id": "1",
        }
        execution = RuleExecutionResult(
            status="success",
            source_record_count=3,
            notices=[dict(duplicate_notice) for _ in range(3)],
            evidence=[evidence(index) for index in range(3)],
            rejected_evidence=[],
            rejected_record_count=0,
        )

        gate = validate_rule_execution(execution, rule=html_rule())

        self.assertFalse(gate.passed)
        self.assertEqual(gate.metrics.duplicate_record_count, 2)
        self.assertIn("DUPLICATE_RECORDS", gate.reason_codes)


TITLE_QUALITY_CODES = {
    "REPEATED_TITLES",
    "NUMERIC_TITLES",
    "IDENTIFIER_TITLES",
    "UI_LABEL_TITLES",
}


def titled_execution(titles) -> RuleExecutionResult:
    return RuleExecutionResult(
        status="success",
        source_record_count=len(titles),
        notices=[
            {
                "title": title,
                "author": None,
                "published_at": "2026-08-25",
                "detail_url": f"https://example.com/notice/{index}",
                "external_id": str(index),
            }
            for index, title in enumerate(titles)
        ],
        evidence=[evidence(index) for index in range(len(titles))],
        rejected_evidence=[],
        rejected_record_count=0,
    )


class TitleQualityGateTests(unittest.TestCase):
    """Titles from real sites that passed every count and coverage check."""

    def assert_rejected_with(self, titles, reason_code):
        gate = validate_rule_execution(titled_execution(titles), rule=html_rule())
        self.assertFalse(gate.passed)
        self.assertIn(reason_code, gate.reason_codes)

    def assert_passes(self, titles):
        gate = validate_rule_execution(titled_execution(titles), rule=html_rule())
        self.assertTrue(gate.passed, gate.reason_codes)

    def test_category_column_on_every_row_is_rejected(self):
        self.assert_rejected_with(["일반공지"] * 11, "REPEATED_TITLES")

    def test_cms_block_names_are_rejected(self):
        titles = ["이미지", "텍스트", "텍스트", "2단 텍스트", "여백", "2단 텍스트"] * 2
        self.assert_rejected_with(titles, "REPEATED_TITLES")

    def test_reposted_notices_still_pass(self):
        # A real list where one notice was posted three times (6/10 distinct).
        self.assert_passes(
            [
                "개인정보처리방침 개정",
                "갤러리 전시 신청",
                "개인정보처리방침 개정",
                "정보보호 인증",
                "개인정보처리방침 개정",
                "직원모집 공고",
                "직원모집 공고",
                "학술대회 안내",
                "후보 공모 안내",
                "홈페이지 점검 안내",
            ]
        )

    def test_few_records_skip_the_diversity_check(self):
        self.assert_passes(["정기 점검 안내", "정기 점검 안내", "업데이트 안내"])

    def test_post_numbers_are_rejected(self):
        self.assert_rejected_with(
            [str(number) for number in range(33, 23, -1)],
            "NUMERIC_TITLES",
        )
        self.assert_rejected_with(["1,852,887", "1,852,886", "#3"], "NUMERIC_TITLES")

    def test_date_titles_are_not_post_numbers(self):
        self.assert_passes(["2026.11.19", "2026.11.18", "2026.11.17"])

    def test_cookie_table_is_rejected(self):
        self.assert_rejected_with(
            [
                "__cf_bm",
                "cf_v",
                "LSKey-c$CookieConsentPolicy",
                "TEST_AMCV_COOKIE_WRITE",
                "g_state",
                "OptanonConsent",
                "PHPSESSID",
            ],
            "IDENTIFIER_TITLES",
        )

    def test_version_tags_and_underscored_korean_titles_pass(self):
        self.assert_passes(["curl-8_5_0", "curl-8_4_0", "v2.3.1", "gradle-8.5"])
        self.assert_passes(["2026년도_딥테크_창업기업_모집공고", "창업지원 안내"])

    def test_buttons_and_field_labels_are_rejected(self):
        self.assert_rejected_with(["미리보기", "미리보기"], "UI_LABEL_TITLES")
        self.assert_rejected_with(["등록일:"] * 3, "UI_LABEL_TITLES")
        self.assert_rejected_with(["Edit", "edit", "Gaza Strip"], "UI_LABEL_TITLES")

    def test_a_single_odd_title_does_not_reject_the_list(self):
        self.assert_passes(
            ["1", "점검 안내", "업데이트 안내", "이벤트 당첨자 발표"]
        )
        self.assert_passes(["download", "릴리스 노트 3.2", "릴리스 노트 3.1"])

    def test_normal_titles_raise_no_title_quality_code(self):
        gate = validate_rule_execution(
            titled_execution([f"공지 {index}" for index in range(10)]),
            rule=html_rule(),
        )
        self.assertFalse(TITLE_QUALITY_CODES & set(gate.reason_codes))


if __name__ == "__main__":
    unittest.main()
