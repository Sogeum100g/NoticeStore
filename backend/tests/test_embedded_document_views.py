import json
import unittest

from dataController.scraper.pipeline.runner import (
    _prepare_embedded_document_response,
)


class EmbeddedDocumentResponseTests(unittest.TestCase):
    def test_promotes_repeated_html_records_from_json_envelope(self):
        response = json.dumps(
            {
                "result": {
                    "fragment": """
                    <main class="search-results">
                      <div class="opaque-42">
                        <a href="/post/1">첫 번째 서비스 공지 안내</a>
                      </div>
                      <div class="opaque-42">
                        <a href="/post/2">두 번째 서비스 공지 안내</a>
                      </div>
                    </main>
                    """
                }
            },
            ensure_ascii=False,
        )
        api = {}

        body, content_type = _prepare_embedded_document_response(
            response,
            "application/json; charset=utf-8",
            api,
        )

        self.assertIn("<main", body)
        self.assertTrue(content_type.startswith("text/html"))
        self.assertEqual(api["_embedded_document_view"]["path"], "$.result.fragment")
        self.assertEqual(api["validation_analysis"]["semantic_record_count"], 2)

    def test_keeps_native_json_records_on_the_existing_path(self):
        response = json.dumps(
            {
                "items": [
                    {"title": "첫 공지", "date": "2026-10-01", "url": "/1"},
                    {"title": "둘째 공지", "date": "2026-10-02", "url": "/2"},
                ],
                "fragment": """
                <div class="cards">
                  <div class="card"><a href="/other/1">다른 카드 하나</a></div>
                  <div class="card"><a href="/other/2">다른 카드 둘</a></div>
                </div>
                """,
            },
            ensure_ascii=False,
        )
        api = {}

        body, content_type = _prepare_embedded_document_response(
            response,
            "application/json",
            api,
        )

        self.assertEqual(body, response)
        self.assertEqual(content_type, "application/json")
        self.assertNotIn("_embedded_document_view", api)


if __name__ == "__main__":
    unittest.main()
