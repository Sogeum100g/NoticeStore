import importlib
import os
import sys
import unittest
from unittest import mock

from fastapi.testclient import TestClient

DOC_PATHS = ("/docs", "/redoc", "/openapi.json")


def _load_app(value):
    """ENABLE_API_DOCS 값을 지정한 상태로 main 모듈을 새로 import 합니다.

    load_dotenv()가 로컬 .env 값으로 덮어쓰지 않도록 막습니다.
    """
    env = {k: v for k, v in os.environ.items() if k != "ENABLE_API_DOCS"}
    if value is not None:
        env["ENABLE_API_DOCS"] = value
    sys.modules.pop("main", None)
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch("dotenv.load_dotenv", return_value=False):
        return importlib.import_module("main").app


class ApiDocsExposureTest(unittest.TestCase):
    def tearDown(self):
        sys.modules.pop("main", None)

    def test_api_docs_hidden_by_default(self):
        for value in (None, "", "false", "0", "no"):
            client = TestClient(_load_app(value))
            for path in DOC_PATHS:
                with self.subTest(value=value, path=path):
                    self.assertEqual(client.get(path).status_code, 404)

    def test_api_docs_exposed_when_enabled(self):
        for value in ("true", "TRUE", "1", "yes", "on"):
            client = TestClient(_load_app(value))
            for path in DOC_PATHS:
                with self.subTest(value=value, path=path):
                    self.assertEqual(client.get(path).status_code, 200)

    def test_api_routes_still_served_when_docs_hidden(self):
        client = TestClient(_load_app(None))
        response = client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertNotIn("NoticeStore", response.text)

    def test_validation_error_hides_field_details_when_docs_hidden(self):
        client = TestClient(_load_app(None))
        response = client.post("/v1/auth/login", json={"secret_probe": "x"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {"detail": "INVALID_REQUEST"})
        self.assertNotIn("access_token", response.text)
        self.assertNotIn("secret_probe", response.text)

    def test_validation_error_keeps_details_when_docs_enabled(self):
        client = TestClient(_load_app("true"))
        response = client.post("/v1/auth/login", json={})
        self.assertEqual(response.status_code, 422)
        self.assertIsInstance(response.json()["detail"], list)


class InternalErrorDetailTest(unittest.TestCase):
    """500 응답에 DB 예외 메시지 등 내부 정보가 담기지 않는지 확인합니다."""

    LEAK = 'relation "users" does not exist at character 15'

    def setUp(self):
        from fastapi import FastAPI

        from dependencies import get_current_user_id
        from routers import subscription_router, user_router

        app = FastAPI()
        app.include_router(user_router.router)
        app.include_router(subscription_router.router)
        app.dependency_overrides[get_current_user_id] = lambda: 1
        self.client = TestClient(app, raise_server_exceptions=False)

    def _assert_no_leak(self, response):
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("users", response.text)
        self.assertNotIn("character", response.text)

    def test_user_router_hides_exception_text(self):
        boom = mock.Mock(side_effect=RuntimeError(self.LEAK))
        cases = [
            ("routers.user_router.update_user_nickname", "patch", "/user/nickname", {"nickname": "abc"}),
            ("routers.user_router.update_user_notification_settings", "patch", "/user/notification",
             {"is_notification_enabled": True}),
            ("routers.user_router.delete_user_account", "delete", "/user/me", None),
            ("routers.user_router.get_user_info_by_id", "get", "/user/profile", None),
        ]
        for target, method, path, body in cases:
            with self.subTest(path=path), mock.patch(target, boom), \
                    self.assertLogs("routers.user_router", level="ERROR"):
                kwargs = {"json": body} if body is not None else {}
                self._assert_no_leak(getattr(self.client, method)(path, **kwargs))

    def test_profile_not_found_stays_404(self):
        with mock.patch("routers.user_router.get_user_info_by_id", return_value=None):
            self.assertEqual(self.client.get("/user/profile").status_code, 404)

    def test_subscription_delete_hides_exception_text(self):
        boom = mock.Mock(side_effect=RuntimeError(self.LEAK))
        with mock.patch("routers.subscription_router.delete_user_subscription", boom), \
                self.assertLogs("routers.subscription_router", level="ERROR"):
            self._assert_no_leak(self.client.delete("/subscriptions/1"))


if __name__ == "__main__":
    unittest.main()
