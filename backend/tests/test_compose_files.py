import unittest
from pathlib import Path

import yaml

# compose 파일은 저장소 루트에 있다. backend/만 마운트된 컨테이너에서는 건너뛴다.
REPO_ROOT = Path(__file__).resolve().parents[2]
BASE = REPO_ROOT / "docker-compose.yml"
LOCAL_OVERRIDE = REPO_ROOT / "docker-compose.override.yml"
SERVER = REPO_ROOT / "docker-compose.server.yml"

PROXY_CONTAINER_NAME = "noticestore-api"


def _load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class ComposeFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for path in (BASE, LOCAL_OVERRIDE, SERVER):
            if not path.is_file():
                raise unittest.SkipTest(f"{path}를 찾을 수 없습니다.")
        cls.base = _load(BASE)
        cls.local = _load(LOCAL_OVERRIDE)
        cls.server = _load(SERVER)

    def test_reverse_proxy_moved_out_of_base(self):
        for name in ("nginx", "certbot"):
            with self.subTest(service=name):
                self.assertNotIn(name, self.base["services"])
        for name in ("certbot-etc", "certbot-www"):
            with self.subTest(volume=name):
                self.assertNotIn(name, self.base.get("volumes") or {})
        self.assertFalse((REPO_ROOT / "nginx" / "conf.d" / "default.conf").exists())

    def test_base_api_keeps_proxy_lookup_name_without_ports_or_edge(self):
        api = self.base["services"]["api"]
        self.assertEqual(api["container_name"], PROXY_CONTAINER_NAME)
        self.assertIn("--bind 0.0.0.0:8000", api["command"])
        self.assertNotIn("ports", api)
        self.assertNotIn("networks", api)
        self.assertNotIn("networks", self.base)

    def test_local_override_only_opens_api_on_loopback(self):
        self.assertEqual(set(self.local["services"]), {"api"})
        api = self.local["services"]["api"]
        self.assertEqual(set(api), {"ports"})
        self.assertEqual(api["ports"], ["127.0.0.1:8000:8000"])
        self.assertNotIn("networks", self.local)

    def test_server_file_joins_api_to_external_edge_and_keeps_default(self):
        self.assertEqual(set(self.server["services"]), {"api"})
        api = self.server["services"]["api"]
        self.assertEqual(set(api), {"networks"})
        self.assertEqual(api["networks"], ["default", "edge"])
        self.assertEqual(self.server["networks"], {"edge": {"external": True}})


if __name__ == "__main__":
    unittest.main()
