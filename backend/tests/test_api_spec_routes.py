"""서버가 실제로 여는 API 경로와 API 명세서 표를 대조합니다.

명세서: backend/API_SPEC.md 의 "엔드포인트" 표.
라우터를 추가·삭제·변경하면 같은 PR에서 이 표도 고쳐야 테스트가 통과합니다.
"""

import importlib
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi.routing import APIRoute

SPEC_PATH = Path(__file__).resolve().parents[1] / "API_SPEC.md"
SPEC_SECTION = "## 엔드포인트"
# | 기능 | Method | `Path` | ... 형식의 표 행
SPEC_ROW = re.compile(
    r"^\|\s*[^|]+\|\s*(GET|POST|PUT|PATCH|DELETE)\s*\|\s*`([^`]+)`\s*\|"
)


def _spec_rows():
    text = SPEC_PATH.read_text(encoding="utf-8")
    start = text.index(SPEC_SECTION)
    end = text.find("\n## ", start + len(SPEC_SECTION))
    section = text[start:end if end != -1 else None]
    return [
        (match.group(1), match.group(2))
        for line in section.splitlines()
        if (match := SPEC_ROW.match(line.strip()))
    ]


def _server_routes():
    env = {k: v for k, v in os.environ.items() if k != "ENABLE_API_DOCS"}
    sys.modules.pop("main", None)
    try:
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("dotenv.load_dotenv", return_value=False):
            app = importlib.import_module("main").app
    finally:
        sys.modules.pop("main", None)
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods - {"HEAD", "OPTIONS"}
    }


class ApiSpecRoutesTest(unittest.TestCase):
    def test_spec_table_has_no_duplicate_rows(self):
        rows = _spec_rows()
        duplicates = sorted({row for row in rows if rows.count(row) > 1})
        self.assertEqual(duplicates, [], "명세서 표에 같은 경로가 두 번 있습니다.")

    def test_server_routes_match_spec_table(self):
        spec = set(_spec_rows())
        server = _server_routes()
        self.assertTrue(spec, f"{SPEC_PATH.name}에서 엔드포인트 표를 찾지 못했습니다.")

        def fmt(routes):
            return "\n".join(f"  {method} {path}" for method, path in sorted(routes))

        missing_in_spec = server - spec
        missing_in_server = spec - server
        self.assertFalse(
            bool(missing_in_spec or missing_in_server),
            "\n".join(
                part
                for part in (
                    missing_in_spec
                    and f"서버에는 있지만 명세서에 없는 경로:\n{fmt(missing_in_spec)}",
                    missing_in_server
                    and f"명세서에는 있지만 서버에 없는 경로:\n{fmt(missing_in_server)}",
                    f"명세서: {SPEC_PATH}",
                )
                if part
            ),
        )


if __name__ == "__main__":
    unittest.main()
