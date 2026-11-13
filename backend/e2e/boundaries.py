"""E2E 실행에서 서버 밖으로 나가는 경계만 합성 구현으로 바꿉니다.

바꾸는 경계
- Google ID 토큰 공개키: 실행마다 만든 키를 로컬 certs URL로 제공합니다.
  서명·audience·issuer 검증은 google-auth 코드 그대로 실행됩니다.
- 공지 게시판 DNS: 예약 도메인(.test) 하나만 고정 공인 주소로 해석합니다.
  URL 형식·포트·공인 IP 검사는 그대로입니다.
- 원본 후보 탐색(Playwright 관찰 + LLM 선택): 픽스처 게시판 하나를 선택한
  결과로 대체하고, 원문은 로컬 픽스처 파일에서 읽어 응답 스냅샷으로 넘깁니다.
- 외부 네트워크: 픽스처 호스트로 실제 요청이 나가면 즉시 실패시킵니다.

그대로 두는 것: FastAPI 라우터와 JWT, URL 보안 검사, PostgreSQL, 워커의 수집
대기열 점유·해제, 결정론적 추출, 원자적 저장, 구독 등록 스냅샷.
"""

from __future__ import annotations

import logging
import os
import socket
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

FIXTURE_HOST = "notice-board.e2e.test"
# IANA 예시 도메인(example.com) 주소입니다. URL 보안 검사의 공인 IP 판정만
# 통과시키기 위한 값이며, 실제 연결은 _guard_fixture_network가 막습니다.
FIXTURE_ADDRESS = "93.184.215.14"
# 픽스처 사이트 경로 → 픽스처 파일 이름
FIXTURE_PAGES = {
    "/notices": "notice_board.html",
}

GOOGLE_CERTS_URL_ENV = "E2E_GOOGLE_CERTS_URL"
FIXTURE_DIR_ENV = "E2E_FIXTURE_DIR"


def _is_fixture_url(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() == FIXTURE_HOST


def _guard_fixture_network() -> None:
    """픽스처 호스트로 나가는 실제 HTTP 요청을 차단합니다."""
    import httpx
    import requests
    from requests.adapters import HTTPAdapter

    original_send = HTTPAdapter.send

    def guarded_send(self, request, *args, **kwargs):
        if _is_fixture_url(request.url):
            raise requests.ConnectionError(
                f"E2E 픽스처 호스트로 실제 요청을 보내려 했습니다: {request.url}"
            )
        return original_send(self, request, *args, **kwargs)

    HTTPAdapter.send = guarded_send

    original_sync = httpx.HTTPTransport.handle_request
    original_async = httpx.AsyncHTTPTransport.handle_async_request

    def guarded_sync(self, request):
        if _is_fixture_url(str(request.url)):
            raise httpx.ConnectError(
                f"E2E 픽스처 호스트로 실제 요청을 보내려 했습니다: {request.url}"
            )
        return original_sync(self, request)

    async def guarded_async(self, request):
        if _is_fixture_url(str(request.url)):
            raise httpx.ConnectError(
                f"E2E 픽스처 호스트로 실제 요청을 보내려 했습니다: {request.url}"
            )
        return await original_async(self, request)

    httpx.HTTPTransport.handle_request = guarded_sync
    httpx.AsyncHTTPTransport.handle_async_request = guarded_async


def _install_fixture_dns() -> None:
    from dataController.security import url_safety

    original = url_safety._resolved_addresses

    def resolved_addresses(hostname, port, *, resolver=socket.getaddrinfo):
        if hostname.rstrip(".").lower() == FIXTURE_HOST:
            return (FIXTURE_ADDRESS,)
        return original(hostname, port, resolver=resolver)

    url_safety._resolved_addresses = resolved_addresses


def _install_google_certs() -> None:
    from google.oauth2 import id_token

    certs_url = os.environ.get(GOOGLE_CERTS_URL_ENV, "").strip()
    if not certs_url:
        raise RuntimeError(f"{GOOGLE_CERTS_URL_ENV}가 없습니다.")
    # verify_oauth2_token은 호출 시점에 이 모듈 전역을 읽습니다. google-auth가
    # 구조를 바꾸면 조용히 실제 Google로 나가지 않도록 여기서 멈춥니다.
    if not isinstance(getattr(id_token, "_GOOGLE_OAUTH2_CERTS_URL", None), str):
        raise RuntimeError(
            "google.oauth2.id_token._GOOGLE_OAUTH2_CERTS_URL을 찾지 못했습니다. "
            "google-auth 버전에 맞게 E2E 경계를 갱신해야 합니다."
        )
    id_token._GOOGLE_OAUTH2_CERTS_URL = certs_url


def _fixture_body(url: str) -> str:
    fixture_dir = Path(os.environ[FIXTURE_DIR_ENV])
    path = urlsplit(url).path or "/"
    file_name = FIXTURE_PAGES.get(path)
    if not file_name:
        raise RuntimeError(f"E2E 픽스처에 없는 경로입니다: {url}")
    return (fixture_dir / file_name).read_text(encoding="utf-8")


def _install_fixture_discovery() -> None:
    """워커의 원본 후보 탐색을 픽스처 게시판 선택 결과로 대체합니다."""
    from dataController.scraper.pipeline import runner
    from dataController.security.url_safety import validate_public_url
    from repositories import notice_repo

    def expand_url(url: str) -> str:
        if not _is_fixture_url(url):
            raise RuntimeError(f"E2E 워커는 픽스처 게시판만 수집합니다: {url}")
        return url

    async def find_api(
        target_url: str,
        *,
        site_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        validated = validate_public_url(target_url)
        if validated.hostname != FIXTURE_HOST:
            raise RuntimeError(f"E2E 워커는 픽스처 게시판만 수집합니다: {target_url}")
        if site_id is None:
            site_id = notice_repo.select_site_id(validated.url)
        if not site_id:
            raise RuntimeError(f"픽스처 사이트 ID를 찾지 못했습니다: {target_url}")

        body = _fixture_body(validated.url)
        cached = notice_repo.select_api_by_site_id(site_id)
        if cached:
            api = dict(cached)
            api["site_id"] = site_id
            api["_pending_persistence"] = False
            notice_repo.update_site_crawl_state(
                site_id,
                crawl_status="active",
                validation_status="valid",
                validation_error=None,
            )
        else:
            api = {
                "site_id": site_id,
                "api_url": validated.url,
                "method_type": "GET",
                "headers": {},
                "payload": None,
                "api_index": 0,
                # 후보가 하나뿐인 규칙 기반 선택과 같은 값을 기록합니다
                # (crawl_runs 체크 제약을 그대로 통과해야 합니다).
                "selection_mode": "rule_based",
                "selection_decision": "accept_rule",
                "selection_reason": "E2E 픽스처 게시판",
                "_candidate_count": 1,
                "_llm_used": False,
                "_pending_persistence": True,
            }
            notice_repo.update_site_crawl_state(
                site_id,
                crawl_status="pending",
                validation_status="valid",
                validation_error=None,
            )
        api["_validated_response_snapshot"] = {
            "status_code": 200,
            "body_text": body,
            "content_type": "text/html; charset=utf-8",
            "response_url": validated.url,
            "decoded_bytes": len(body.encode("utf-8")),
        }
        logger.info("🧪 [E2E] 픽스처 원본 선택 site_id=%s url=%s", site_id, validated.url)
        return api

    runner.expand_url = expand_url
    runner.find_api = find_api


def install_api_boundaries() -> None:
    _guard_fixture_network()
    _install_fixture_dns()
    _install_google_certs()


def install_worker_boundaries() -> None:
    _guard_fixture_network()
    _install_fixture_dns()
    _install_fixture_discovery()
