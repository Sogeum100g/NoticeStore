"""앱 API 코드 → 실제 FastAPI(TLS) → 실제 PostgreSQL·워커를 잇는 E2E 실행기.

backend/에서 실행합니다.

    # PATH의 initdb로 임시 PostgreSQL 클러스터를 만들어 실행
    python -m e2e.run_app_server_e2e

    # 이미 떠 있는 PostgreSQL에 일회용 DB를 만들어 실행 (CI)
    python -m e2e.run_app_server_e2e --admin-database-url postgresql://postgres:pw@127.0.0.1:5432/postgres

    # 서버만 띄워 두고 IDE에서 Flutter 테스트를 직접 실행
    python -m e2e.run_app_server_e2e --serve

실행 순서
1. 빈 DB를 만들고 database/init.sql을 적용합니다.
2. 실행마다 Google ID 토큰 서명 키와 API TLS 인증서를 만듭니다.
3. 외부 경계만 바꾼 API(e2e.boot api)와 워커(e2e.boot worker)를 띄웁니다.
4. clients/e2e/server_journey_test.dart 를 flutter test로 실행합니다.
5. 여정이 끝난 뒤 DB 상태를 직접 확인하고, DB와 프로세스를 정리합니다.

저장소 루트 .env는 읽지 않습니다(PYTHON_DOTENV_DISABLED). 운영 DB, AI 키,
Firebase 자격증명, Discord 웹훅은 E2E 프로세스에 전달되지 않습니다.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import glob
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional

import jwt
import psycopg
from bs4 import BeautifulSoup
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from e2e.boundaries import FIXTURE_HOST

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
CLIENTS_DIR = REPO_DIR / "clients"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
INIT_SQL = BACKEND_DIR / "database" / "init.sql"
DART_TEST = "e2e/server_journey_test.dart"
FIXTURE_SITE_URL = f"https://{FIXTURE_HOST}/notices"
GOOGLE_CLIENT_ID = "noticestore-e2e.apps.googleusercontent.com"

# 부모 환경에서 물려받지 않을 변수 이름 (운영 키·토큰 차단)
_SENSITIVE_ENV = re.compile(
    r"(API_KEY|SECRET|TOKEN|PASSWORD|WEBHOOK|CREDENTIAL|^PG|^DB_)",
    re.IGNORECASE,
)


def log(message: str) -> None:
    print(f"[e2e] {message}", flush=True)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --- PostgreSQL -------------------------------------------------------------


def _find_pg_binary(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    patterns = [
        rf"C:\Program Files\PostgreSQL\*\bin\{name}.exe",
        f"/usr/lib/postgresql/*/bin/{name}",
        f"/opt/homebrew/opt/postgresql@*/bin/{name}",
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[-1]
    return None


class TempCluster:
    """initdb로 만든 일회용 PostgreSQL 클러스터 (trust 인증, 127.0.0.1 전용)."""

    def __init__(self, workdir: Path) -> None:
        self.data_dir = workdir / "pgdata"
        self.log_file = workdir / "postgres.log"
        self.pg_ctl = _find_pg_binary("pg_ctl")
        self.initdb = _find_pg_binary("initdb")
        if not (self.pg_ctl and self.initdb):
            raise SystemExit(
                "initdb/pg_ctl을 찾지 못했습니다. PostgreSQL을 설치하거나 "
                "--admin-database-url(E2E_ADMIN_DATABASE_URL)로 기존 서버를 지정하세요."
            )

    def start(self) -> str:
        port = free_port()
        subprocess.run(
            [self.initdb, "-D", str(self.data_dir), "-U", "postgres", "-A", "trust",
             "-E", "UTF8", "--no-locale"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [self.pg_ctl, "-D", str(self.data_dir), "-l", str(self.log_file),
             "-o", f"-p {port} -c listen_addresses=127.0.0.1", "-w", "start"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        log(f"임시 PostgreSQL 클러스터 시작 (127.0.0.1:{port})")
        return f"postgresql://postgres@127.0.0.1:{port}/postgres"

    def stop(self) -> None:
        subprocess.run(
            [self.pg_ctl, "-D", str(self.data_dir), "-m", "fast", "-w", "stop"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def create_database(admin_url: str) -> str:
    db_name = f"noticestore_e2e_{secrets.token_hex(4)}"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} ENCODING 'UTF8' TEMPLATE template0").format(
                sql.Identifier(db_name)
            )
        )
    db_url = make_conninfo(admin_url, dbname=db_name)
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(INIT_SQL.read_text(encoding="utf-8"))
    log(f"일회용 DB {db_name} 생성, init.sql 적용")
    return db_url


def drop_database(admin_url: str, db_url: str) -> None:
    db_name = conninfo_to_dict(db_url)["dbname"]
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                sql.Identifier(db_name)
            )
        )
    log(f"일회용 DB {db_name} 삭제")


# --- 키와 인증서 -------------------------------------------------------------


def _self_signed_cert(
    key: rsa.RSAPrivateKey,
    common_name: str,
    *,
    ip_sans: tuple[str, ...] = (),
    dns_sans: tuple[str, ...] = (),
) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = dt.datetime.now(dt.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    )
    sans = [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ip_sans]
    sans += [x509.DNSName(name) for name in dns_sans]
    if sans:
        builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
    return builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


def _private_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


class FakeGoogle:
    """실행마다 만든 키로 Google ID 토큰을 서명하고 공개 인증서를 제공합니다."""

    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = secrets.token_hex(8)
        cert_pem = _self_signed_cert(self.key, "e2e-google-id-token").decode("ascii")
        body = json.dumps({self.kid: cert_pem}).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path != "/oauth2/v1/certs":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.certs_url = (
            f"http://127.0.0.1:{self.server.server_address[1]}/oauth2/v1/certs"
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def issue_id_token(self, *, sub: str, email: str) -> str:
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": GOOGLE_CLIENT_ID,
            "azp": GOOGLE_CLIENT_ID,
            "sub": sub,
            "email": email,
            "email_verified": True,
            "iat": now - 30,
            "exp": now + 3600,
        }
        return jwt.encode(
            claims,
            _private_pem(self.key),
            algorithm="RS256",
            headers={"kid": self.kid},
        )

    def close(self) -> None:
        self.server.shutdown()


# --- 서버 프로세스 -----------------------------------------------------------


def server_env(db_url: str, *, google: FakeGoogle, workdir: Path) -> Dict[str, str]:
    db = conninfo_to_dict(db_url)
    env = {k: v for k, v in os.environ.items() if not _SENSITIVE_ENV.search(k)}
    env.update(
        {
            "PYTHON_DOTENV_DISABLED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "DB_HOST": str(db.get("host") or "127.0.0.1"),
            "DB_PORT": str(db.get("port") or "5432"),
            "DB_NAME": str(db["dbname"]),
            "DB_USER": str(db.get("user") or "postgres"),
            "DB_PASSWORD": str(db.get("password") or ""),
            "SECRET_KEY": secrets.token_urlsafe(32),
            "ALGORITHM": "HS256",
            "ACCESS_TOKEN_EXPIRE_DAYS": "1",
            "GOOGLE_WEB_CLIENT_ID": GOOGLE_CLIENT_ID,
            "ENABLE_API_DOCS": "false",
            "EXTRACTION_AGENT_ENABLED": "false",
            "FIREBASE_CREDENTIALS_PATH": str(workdir / "no-firebase-credentials.json"),
            "E2E_GOOGLE_CERTS_URL": google.certs_url,
            "E2E_FIXTURE_DIR": str(FIXTURE_DIR),
        }
    )
    if sys.platform != "win32":
        env["TZ"] = "Asia/Seoul"
    return env


class ServerProcess:
    def __init__(self, name: str, args: List[str], env: Dict[str, str], workdir: Path):
        self.name = name
        self.log_path = workdir / f"{name}.log"
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "e2e.boot", *args],
            cwd=BACKEND_DIR,
            env=env,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    def log_text(self) -> str:
        self._log.flush()
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def ensure_running(self) -> None:
        if self.proc.poll() is not None:
            raise RuntimeError(
                f"{self.name} 프로세스가 종료되었습니다 (exit={self.proc.returncode})\n"
                + self.tail()
            )

    def tail(self, lines: int = 60) -> str:
        text = self.log_text().splitlines()[-lines:]
        return f"----- {self.name}.log (마지막 {len(text)}줄) -----\n" + "\n".join(text)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self._log.close()


def wait_for_api(api: ServerProcess, base_url: str, cert_path: Path) -> None:
    context = ssl.create_default_context(cafile=str(cert_path))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        api.ensure_running()
        try:
            with urllib.request.urlopen(f"{base_url}/", context=context, timeout=2) as res:
                if json.loads(res.read()) == {"status": "ok"}:
                    log(f"API 준비 완료 ({base_url})")
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("API가 60초 안에 응답하지 않았습니다.\n" + api.tail())


def wait_for_worker(worker: ServerProcess) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        worker.ensure_running()
        if "워커 시작" in worker.log_text():
            log("워커 준비 완료")
            return
        time.sleep(0.5)
    raise RuntimeError("워커가 60초 안에 시작되지 않았습니다.\n" + worker.tail())


# --- 여정 이후 DB 확인 -------------------------------------------------------


def verify_database(db_url: str, users: List[Dict[str, str]]) -> None:
    """앱이 성공이라고 본 결과가 실제 DB에도 남았는지 확인합니다."""
    primary, secondary = users
    with psycopg.connect(db_url) as conn:
        def scalar(query: str, *params):
            return conn.execute(query, params).fetchone()[0]

        failures = []
        if scalar("SELECT count(*) FROM users WHERE social_id = %s", primary["sub"]):
            failures.append("회원 탈퇴한 첫 번째 사용자가 users에 남아 있습니다.")
        if scalar("SELECT count(*) FROM users WHERE social_id = %s", secondary["sub"]) != 1:
            failures.append("두 번째 사용자가 users에 없습니다.")
        orphan_subscriptions = scalar(
            "SELECT count(*) FROM user_subscriptions s "
            "LEFT JOIN users u ON u.user_id = s.user_id WHERE u.user_id IS NULL"
        )
        if orphan_subscriptions:
            failures.append(f"탈퇴 사용자의 구독 {orphan_subscriptions}건이 남아 있습니다.")
        orphan_folders = scalar(
            "SELECT count(*) FROM favorite_folders f "
            "LEFT JOIN users u ON u.user_id = f.user_id WHERE u.user_id IS NULL"
        )
        if orphan_folders:
            failures.append(f"탈퇴 사용자의 즐겨찾기 폴더 {orphan_folders}건이 남아 있습니다.")
        succeeded_runs = scalar(
            "SELECT count(*) FROM crawl_runs r JOIN sites s ON s.site_id = r.site_id "
            "WHERE s.site_url = %s AND r.status = 'success'",
            FIXTURE_SITE_URL,
        )
        if succeeded_runs < 1:
            failures.append("픽스처 사이트의 성공한 crawl_runs 기록이 없습니다.")
        llm_runs = scalar("SELECT count(*) FROM crawl_runs WHERE llm_used")
        if llm_runs:
            failures.append(f"LLM을 사용한 수집 기록 {llm_runs}건이 있습니다.")
    if failures:
        raise RuntimeError("여정 이후 DB 확인 실패:\n- " + "\n- ".join(failures))
    log("여정 이후 DB 확인 통과")


# --- 실행 -------------------------------------------------------------------


def fixture_titles() -> List[str]:
    html = (FIXTURE_DIR / "notice_board.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    return [a.get_text(strip=True) for a in soup.select("table.board tbody a")]


def run_flutter(flutter: str, config_path: Path) -> int:
    command = [
        flutter, "test", DART_TEST,
        f"--dart-define=E2E_CONFIG={config_path}",
        "--reporter", "expanded",
    ]
    log("flutter " + " ".join(command[1:]))
    return subprocess.call(command, cwd=CLIENTS_DIR)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--admin-database-url",
        default=os.getenv("E2E_ADMIN_DATABASE_URL"),
        help="CREATE/DROP DATABASE 권한이 있는 PostgreSQL 접속 URL. "
        "없으면 initdb로 임시 클러스터를 만듭니다.",
    )
    parser.add_argument("--flutter", default=shutil.which("flutter"), help="flutter 실행 파일")
    parser.add_argument(
        "--serve",
        action="store_true",
        help="서버만 띄우고 Ctrl+C까지 유지합니다 (Flutter 테스트를 직접 실행할 때).",
    )
    parser.add_argument("--keep-workdir", action="store_true", help="로그·인증서 디렉터리를 남깁니다.")
    args = parser.parse_args()

    if not args.serve and not args.flutter:
        raise SystemExit("flutter를 찾지 못했습니다. --flutter로 경로를 지정하세요.")

    workdir = Path(tempfile.mkdtemp(prefix="noticestore-e2e-"))
    processes: List[ServerProcess] = []
    failed = True
    with contextlib.ExitStack() as cleanup:
        if not args.keep_workdir:
            cleanup.callback(shutil.rmtree, workdir, ignore_errors=True)
        else:
            cleanup.callback(log, f"작업 디렉터리 유지: {workdir}")

        admin_url = args.admin_database_url
        if not admin_url:
            cluster = TempCluster(workdir)
            admin_url = cluster.start()
            cleanup.callback(cluster.stop)
        db_url = create_database(admin_url)
        cleanup.callback(drop_database, admin_url, db_url)

        google = FakeGoogle()
        cleanup.callback(google.close)

        tls_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        tls_cert_path = workdir / "api-cert.pem"
        tls_key_path = workdir / "api-key.pem"
        tls_cert_path.write_bytes(
            _self_signed_cert(tls_key, "127.0.0.1", ip_sans=("127.0.0.1",), dns_sans=("localhost",))
        )
        tls_key_path.write_bytes(_private_pem(tls_key))

        env = server_env(db_url, google=google, workdir=workdir)
        api_port = free_port()

        def stop_processes() -> None:
            for process in reversed(processes):
                process.stop()
            if failed:
                for process in processes:
                    print(process.tail(), flush=True)

        cleanup.callback(stop_processes)

        api = ServerProcess(
            "api",
            ["api", "--port", str(api_port), "--ssl-certfile", str(tls_cert_path),
             "--ssl-keyfile", str(tls_key_path)],
            env,
            workdir,
        )
        processes.append(api)
        worker = ServerProcess("worker", ["worker"], env, workdir)
        processes.append(worker)
        wait_for_api(api, f"https://127.0.0.1:{api_port}", tls_cert_path)
        wait_for_worker(worker)

        run_id = secrets.token_hex(4)
        users = [
            {"sub": f"e2e-{run_id}-primary", "email": f"primary-{run_id}@e2e.test"},
            {"sub": f"e2e-{run_id}-secondary", "email": f"secondary-{run_id}@e2e.test"},
        ]
        for user in users:
            user["id_token"] = google.issue_id_token(sub=user["sub"], email=user["email"])

        config_path = workdir / "e2e-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "api_host": f"127.0.0.1:{api_port}",
                    "tls_cert_path": str(tls_cert_path),
                    "google_client_id": GOOGLE_CLIENT_ID,
                    "users": users,
                    "fixture_site_url": FIXTURE_SITE_URL,
                    "fixture_notice_titles": fixture_titles(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        if args.serve:
            log(f"서버 유지 중. 다른 터미널의 clients/에서 실행하세요:\n"
                f"  flutter test {DART_TEST} --dart-define=E2E_CONFIG={config_path}")
            with contextlib.suppress(KeyboardInterrupt):
                while True:
                    api.ensure_running()
                    worker.ensure_running()
                    time.sleep(1)
            failed = False
            return 0

        exit_code = run_flutter(args.flutter, config_path)
        api.ensure_running()
        worker.ensure_running()
        if exit_code != 0:
            log(f"Flutter E2E 실패 (exit={exit_code})")
            return exit_code
        verify_database(db_url, users)
        failed = False
        log("E2E 통과")
        return 0


if __name__ == "__main__":
    sys.exit(main())
