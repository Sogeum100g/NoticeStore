import asyncio
import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path

from dataController.scraper.agent import orchestrator
from dataController.scraper.agent.contracts import ResultEvaluationV2
from dataController.scraper.extraction.rules.active_config import (
    ACTIVE_RULE_FORMAT,
    rule_schema_hash,
)
from dataController.scraper.extraction.rules.contracts import ExtractorRuleV1
from dataController.selector import candidate_selector

BACKEND = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND / "scripts" / "preregister_reviewed_sites.py"
DATA_FILE = BACKEND / "scripts" / "data" / "preregister_sites.jsonl"

_spec = importlib.util.spec_from_file_location("preregister_reviewed_sites", SCRIPT)
preregister = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(preregister)


def html_rule() -> ExtractorRuleV1:
    return ExtractorRuleV1.model_validate(
        {
            "version": 1,
            "source_type": "html",
            "record_selector": "table.board > tbody > tr",
            "fields": {
                "title": {"kind": "html", "selector": "td.title > a", "source": "text"},
            },
            "evidence_ids": ["legacy-deterministic-html"],
        }
    )


def entry(rule_hash: str, case_id: str = "UNI-001") -> dict:
    return {
        "case_id": case_id,
        "url": "https://example.ac.kr/notice",
        "rule_hash": rule_hash,
        "reviewed_at": "2026-11-20",
    }


class LoadEntriesTests(unittest.TestCase):
    def _write(self, rows) -> Path:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".jsonl", delete=False, encoding="utf-8"
        )
        with handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.addCleanup(Path(handle.name).unlink)
        return Path(handle.name)

    def test_rejects_entry_without_rule_hash(self):
        path = self._write([{**entry("a" * 64), "rule_hash": ""}])
        with self.assertRaises(ValueError):
            preregister.load_entries(path)

    def test_rejects_duplicate_case_id(self):
        path = self._write([entry("a" * 64), entry("b" * 64)])
        with self.assertRaises(ValueError):
            preregister.load_entries(path)

    def test_rejects_malformed_alt_rule_hashes(self):
        path = self._write([{**entry("a" * 64), "alt_rule_hashes": "b" * 64}])
        with self.assertRaises(ValueError):
            preregister.load_entries(path)

    def test_bundled_data_file_is_valid(self):
        entries = preregister.load_entries(DATA_FILE)
        self.assertGreater(len(entries), 0)
        for item in entries:
            self.assertRegex(item["rule_hash"], re.compile(r"^[0-9a-f]{64}$"))
            self.assertTrue(item["url"].startswith(("http://", "https://")))


class ApprovedByReviewTests(unittest.TestCase):
    def _config(self, reason: str) -> dict:
        return {
            "format": ACTIVE_RULE_FORMAT,
            "rule": html_rule().model_dump(mode="json"),
            "activation": {"status": "active", "evaluation": {"reason": reason}},
        }

    def test_manual_review_envelope_with_same_rule_is_approved(self):
        api = {"extractor_config": self._config(
            f"[{preregister.MANUAL_REVIEW_MARKER}] 검토 승인"
        )}
        self.assertTrue(
            preregister.approved_by_review(api, entry(rule_schema_hash(html_rule())))
        )

    def test_ai_approved_or_different_rule_is_not_counted(self):
        ai_api = {"extractor_config": self._config("AI Evaluator 승인")}
        self.assertFalse(
            preregister.approved_by_review(ai_api, entry(rule_schema_hash(html_rule())))
        )
        reviewed_api = {"extractor_config": self._config(
            f"[{preregister.MANUAL_REVIEW_MARKER}] 검토 승인"
        )}
        self.assertFalse(preregister.approved_by_review(reviewed_api, entry("0" * 64)))
        self.assertFalse(preregister.approved_by_review(None, entry("0" * 64)))

    def test_alternative_reviewed_rule_is_approved(self):
        api = {"extractor_config": self._config(
            f"[{preregister.MANUAL_REVIEW_MARKER}] 검토 승인"
        )}
        alt_entry = {**entry("0" * 64), "alt_rule_hashes": [rule_schema_hash(html_rule())]}
        self.assertTrue(preregister.approved_by_review(api, alt_entry))


class ExistingSiteActionTests(unittest.TestCase):
    def test_reviewed_site_is_always_kept(self):
        self.assertEqual(
            preregister.existing_site_action(approved=True, retry_unapproved=True),
            "keep",
        )

    def test_unapproved_site_is_kept_without_retry_flag(self):
        self.assertEqual(
            preregister.existing_site_action(approved=False, retry_unapproved=False),
            "keep",
        )

    def test_unapproved_site_is_retried_with_flag(self):
        self.assertEqual(
            preregister.existing_site_action(approved=False, retry_unapproved=True),
            "retry",
        )


class AICallGuardTests(unittest.TestCase):
    def setUp(self):
        originals = {
            (candidate_selector, "_call_llm_select_candidate"),
            (orchestrator, "select_source_view"),
            (orchestrator, "generate_extractor_rule"),
            (orchestrator, "evaluate_extraction_result"),
        }
        for module, name in originals:
            self.addCleanup(setattr, module, name, getattr(module, name))
        self.state = preregister.ReviewState()
        preregister.install_ai_call_guards(self.state)

    def _request(self):
        class Request:
            rule = html_rule()

        return Request()

    def test_matching_rule_passes_with_manual_review_marker(self):
        self.state.reset(entry(rule_schema_hash(html_rule())))
        response = asyncio.run(orchestrator.evaluate_extraction_result(self._request()))
        self.assertIsInstance(response.value, ResultEvaluationV2)
        self.assertEqual(response.value.decision, "pass")
        self.assertIn(preregister.MANUAL_REVIEW_MARKER, response.value.reason)
        self.assertEqual(response.usage["cost"], 0.0)
        self.assertEqual(response.usage["provider"], "manual_review")

    def test_different_rule_is_refused(self):
        self.state.reset(entry("0" * 64))
        with self.assertRaises(preregister.ReviewMismatchError):
            asyncio.run(orchestrator.evaluate_extraction_result(self._request()))
        self.assertIn("rule_hash_mismatch", self.state.events)
        self.assertEqual(
            self.state.mismatched_rules,
            [html_rule().model_dump(mode="json")],
        )

    def test_alternative_reviewed_rule_passes(self):
        self.state.reset({**entry("0" * 64), "alt_rule_hashes": [rule_schema_hash(html_rule())]})
        response = asyncio.run(orchestrator.evaluate_extraction_result(self._request()))
        self.assertEqual(response.value.decision, "pass")
        self.assertEqual(self.state.events, ["manual_review_passed"])

    def test_other_ai_call_points_never_call_a_provider(self):
        self.state.reset(entry("0" * 64))
        with self.assertRaises(preregister.AIDisabledError):
            asyncio.run(orchestrator.generate_extractor_rule(sample=None))
        with self.assertRaises(preregister.AIDisabledError):
            asyncio.run(orchestrator.select_source_view(None))
        with self.assertRaises(preregister.AIDisabledError):
            candidate_selector._call_llm_select_candidate([])
        self.assertEqual(
            self.state.events,
            ["rule_extractor_required", "view_selector_skipped", "api_selector_skipped"],
        )


if __name__ == "__main__":
    unittest.main()
