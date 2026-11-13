import unittest
from unittest.mock import AsyncMock, Mock, patch

from dataController.selector.candidate_collector import (
    _curl_retry_result,
    _extract_page_title,
    _log_access_block_diagnostics,
    _select_diagnostic_headers,
)
from dataController.security.url_safety import ResponseLimitPolicy


class AccessBlockDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def test_selects_diagnostic_headers_without_credentials(self):
        selected = _select_diagnostic_headers(
            {
                "Server": "cloudflare",
                "CF-Ray": "abc-NRT",
                "Retry-After": "30",
                "Cookie": "secret=value",
                "Authorization": "Bearer secret",
            },
            names=frozenset({"server", "retry-after"}),
            prefixes=("cf-",),
        )

        self.assertEqual(
            selected,
            {
                "cf-ray": "abc-NRT",
                "retry-after": "30",
                "server": "cloudflare",
            },
        )

    def test_extracts_and_normalizes_page_title(self):
        self.assertEqual(
            _extract_page_title("<html><title> Access &amp;\nDenied </title></html>"),
            "Access & Denied",
        )

    async def test_unsafe_method_is_not_replayed(self):
        with patch("asyncio.create_subprocess_exec") as create_process:
            result = await _curl_retry_result(
                "https://example.com/login",
                method="POST",
                request_headers={},
            )

        self.assertIn("unsafe method", result)
        create_process.assert_not_called()

    async def test_logs_all_diagnostics_only_when_called_for_a_block(self):
        response = Mock(status=403)
        response.all_headers = AsyncMock(
            return_value={"server": "cloudflare", "cf-ray": "abc-NRT"}
        )
        request = Mock(
            method="GET",
            resource_type="document",
            url="https://example.com/notices",
        )
        request.all_headers = AsyncMock(
            return_value={
                "user-agent": "Test Browser",
                "accept": "text/html",
                "cookie": "must-not-be-logged",
            }
        )
        policy = ResponseLimitPolicy(
            max_transfer_bytes=1024,
            max_decoded_bytes=1024,
        )

        with (
            patch(
                "dataController.selector.candidate_collector."
                "_read_bounded_response_text",
                new=AsyncMock(
                    return_value=(
                        "<title>Blocked</title><body>Access denied</body>",
                        50,
                        50,
                    )
                ),
            ),
            patch(
                "dataController.selector.candidate_collector._curl_retry_result",
                new=AsyncMock(return_value="exit=0 status=200"),
            ),
            self.assertLogs(
                "dataController.selector.candidate_collector",
                level="WARNING",
            ) as captured,
        ):
            await _log_access_block_diagnostics(
                response=response,
                request=request,
                response_limits=policy,
            )

        logs = "\n".join(captured.output)
        self.assertIn('"server": "cloudflare"', logs)
        self.assertIn("Blocked", logs)
        self.assertIn("Access denied", logs)
        self.assertIn("Test Browser", logs)
        self.assertIn("status=200", logs)
        self.assertNotIn("must-not-be-logged", logs)


if __name__ == "__main__":
    unittest.main()
