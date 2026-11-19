import asyncio
import html
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from playwright.async_api import async_playwright

from dataController.security.url_safety import (
    ResponseLimitPolicy,
    ResponseTooLargeError,
    UnsafeUrlError,
    load_response_limit_policy,
    validate_public_url,
)
from dataController.security.site_access import site_access_block_reason

try:
    from .candidate_analyzer import analyze_candidate_body
except ImportError:  # pragma: no cover
    from dataController.selector.candidate_analyzer import analyze_candidate_body

logger = logging.getLogger(__name__)

CURRENT_DIR = Path(__file__).resolve().parent
SCRAPE_DIR = CURRENT_DIR.parent
TAG_PATH = SCRAPE_DIR / "tag.json"

# Lazy-loaded SPA routes can wait for their CSS chunk before initializing the
# component. Blocking stylesheets can therefore suppress the data API calls we
# are trying to observe. CSS is still skipped as a candidate below.
ABORT_RESOURCE_TYPES = {"image", "media", "font"}
SKIP_RESOURCE_TYPES = {"image", "stylesheet", "media", "font", "websocket"}
TRASH_EXTENSIONS = (
    ".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".ico", ".woff", ".woff2", ".map", ".mp4", ".mp3", ".webm"
)
LEGACY_DATA_ENDPOINT_HINTS = (".fo", ".do", ".data", ".action", ".ajax")
TEXTUAL_CONTENT_TYPE_HINTS = (
    "text/html",
    "application/json",
    "text/json",
    "application/xml",
    "text/xml",
    "text/plain",
    "application/javascript",
    "text/javascript",
    "application/x-javascript",
    "text/x-javascript",
    "application/graphql-response+json",
    "javasciprt",
)
DROP_REQUEST_HEADERS = {
    "cookie", "content-length", "content-encoding", "host", "connection",
    "accept-encoding", "cache-control"
}
DIAGNOSTIC_RESPONSE_HEADERS = frozenset(
    {
        "server",
        "via",
        "x-ac",
        "retry-after",
        "server-timing",
        "x-azure-ref",
        "x-cdn",
        "x-cache",
        "x-cache-hits",
        "x-iinfo",
    }
)
DIAGNOSTIC_WAF_HEADER_PREFIXES = (
    "cf-",
    "x-akamai-",
    "akamai-",
    "x-sucuri-",
    "x-firewall-",
    "x-waf-",
    "x-ddos-",
)
DIAGNOSTIC_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "accept-language",
        "content-type",
        "origin",
        "referer",
        "user-agent",
        "x-requested-with",
    }
)
DIAGNOSTIC_REQUEST_HEADER_PREFIXES = ("sec-ch-ua", "sec-fetch-")
DIAGNOSTIC_BODY_PREVIEW_CHARS = 1200
DIAGNOSTIC_HEADER_VALUE_CHARS = 500
MIN_TEXTUAL_BODY_BYTES = 80
MAX_CANDIDATES = 20
# Playwright's default Chromium UA advertises itself as "HeadlessChrome",
# which some sites' bot-mitigation WAFs reject outright (e.g. nodong.org
# returns 403 for it) even though their robots.txt permits crawling. A
# regular desktop Chrome UA matches what scrape_auto._build_validation_headers
# already sends for the actual re-crawl request.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
)
KEYWORD_HINTS = (
    "공지", "notice", "조회수", "첨부파일", "게시", "board", "title", "subject", "list"
)
DATA_KEY_HINTS = (
    "title", "subject", "content", "writer", "regdate", "date", "posted", "list",
    "items", "rows", "total_count", "count", "notice", "board", "zz_title", "zz_end_dt",
    "zz_jo_num", "article", "post", "job", "recruit", "apply", "deadline"
)
JSONP_CALLBACK_HEAD_RE = re.compile(r"^[A-Za-z_$][\w$.]*\s*\(")
JSONP_EXTRACT_RE = re.compile(r"^[A-Za-z_$][\w$.]*\((.*)\)\s*;?\s*$", re.DOTALL)


def _load_tag_data() -> Dict[str, Any]:
    if TAG_PATH.exists():
        with open(TAG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _sanitize_headers(headers: Dict[str, str]) -> Dict[str, str]:
    cleaned: Dict[str, str] = {}
    for key, value in headers.items():
        lower = key.lower()
        if lower in DROP_REQUEST_HEADERS:
            continue
        if lower.startswith("sec-ch-") or lower.startswith("sec-fetch-"):
            continue
        cleaned[key] = value
    return cleaned


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


def _select_diagnostic_headers(
    headers: Dict[str, str],
    *,
    names: frozenset[str],
    prefixes: Tuple[str, ...] = (),
) -> Dict[str, str]:
    """Keep useful fingerprinting headers without logging credentials/cookies."""
    selected: Dict[str, str] = {}
    for key, value in headers.items():
        normalized_key = str(key).casefold()
        if normalized_key not in names and not normalized_key.startswith(prefixes):
            continue
        selected[normalized_key] = _normalize_whitespace(str(value))[
            :DIAGNOSTIC_HEADER_VALUE_CHARS
        ]
    return dict(sorted(selected.items()))


def _extract_page_title(body_text: str) -> str:
    match = re.search(
        r"<title\b[^>]*>(.*?)</title>",
        body_text or "",
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return ""
    return _normalize_whitespace(html.unescape(match.group(1)))[:300]


async def _all_headers(message) -> Dict[str, str]:
    try:
        return dict(await message.all_headers())
    except Exception:
        try:
            return dict(message.headers)
        except Exception:
            return {}


async def _curl_retry_result(
    url: str,
    *,
    method: str,
    request_headers: Dict[str, str],
) -> str:
    """Retry a blocked navigation from this worker without replaying unsafe methods."""
    if method not in {"GET", "HEAD"}:
        return f"skipped: unsafe method replay disabled ({method})"

    command = [
        "curl",
        "--silent",
        "--show-error",
        "--output",
        "/dev/null",
        "--connect-timeout",
        "2",
        "--max-time",
        "4",
        "--max-redirs",
        "0",
    ]
    if method == "HEAD":
        command.append("--head")
    for header_name in ("user-agent", "accept", "accept-language", "referer"):
        header_value = request_headers.get(header_name)
        if header_value:
            command.extend(("--header", f"{header_name}: {header_value}"))
    command.extend(
        (
            "--write-out",
            (
                "status=%{http_code} remote_ip=%{remote_ip} "
                "time_total=%{time_total} redirect_url=%{redirect_url}"
            ),
            url,
        )
    )

    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
    except FileNotFoundError:
        return "failed: curl executable not found"
    except asyncio.TimeoutError:
        if process is not None:
            process.kill()
            await process.communicate()
        return "failed: curl retry timed out"
    except Exception as exc:
        return f"failed: {type(exc).__name__}: {exc}"

    result = stdout.decode("utf-8", errors="replace").strip()
    error = _normalize_whitespace(stderr.decode("utf-8", errors="replace"))[:500]
    return f"exit={process.returncode} {result} stderr={error or '-'}"


async def _log_access_block_diagnostics(
    *,
    response,
    request,
    response_limits: ResponseLimitPolicy,
    body_text: Optional[str] = None,
) -> None:
    """Best-effort diagnostics. Failures here must never change crawl behavior."""
    try:
        response_headers = await _all_headers(response)
        request_headers = await _all_headers(request)
        selected_response_headers = _select_diagnostic_headers(
            response_headers,
            names=DIAGNOSTIC_RESPONSE_HEADERS,
            prefixes=DIAGNOSTIC_WAF_HEADER_PREFIXES,
        )
        selected_request_headers = _select_diagnostic_headers(
            request_headers,
            names=DIAGNOSTIC_REQUEST_HEADERS,
            prefixes=DIAGNOSTIC_REQUEST_HEADER_PREFIXES,
        )

        body_error = ""
        if body_text is None:
            try:
                body_text, _, _ = await _read_bounded_response_text(
                    response,
                    request,
                    response_limits,
                )
            except Exception as exc:
                body_text = ""
                body_error = f"{type(exc).__name__}: {exc}"

        body_preview = _normalize_whitespace(body_text or "")[
            :DIAGNOSTIC_BODY_PREVIEW_CHARS
        ]
        page_title = _extract_page_title(body_text or "")
        method = str(getattr(request, "method", "GET")).upper()

        logger.warning(
            "🚨 접근 장애 진단 응답 | status=%s url=%s headers=%s",
            getattr(response, "status", None),
            getattr(request, "url", ""),
            json.dumps(selected_response_headers, ensure_ascii=False),
        )
        logger.warning(
            "🚨 접근 장애 진단 문서 | title=%r body_preview=%r body_error=%r",
            page_title,
            body_preview,
            body_error,
        )
        logger.warning(
            "🚨 접근 장애 진단 요청 | method=%s resource_type=%s headers=%s",
            method,
            getattr(request, "resource_type", ""),
            json.dumps(selected_request_headers, ensure_ascii=False),
        )
        curl_result = await _curl_retry_result(
            str(getattr(request, "url", "")),
            method=method,
            request_headers=selected_request_headers,
        )
        logger.warning("🚨 접근 장애 진단 curl 재시도 | %s", curl_result)
    except Exception:
        logger.warning("접근 장애 진단 로그 수집 실패", exc_info=True)


def _response_charset(content_type: str) -> str:
    match = re.search(r"charset\s*=\s*['\"]?([^;'\"\s]+)", content_type or "", re.I)
    return match.group(1).strip() if match else "utf-8"


def _decode_response_body(body: bytes, content_type: str) -> str:
    charset = _response_charset(content_type)
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


async def _read_bounded_response_text(
    response,
    request,
    policy: ResponseLimitPolicy,
) -> Tuple[str, int, int]:
    """Read a Playwright body while applying the shared transfer/decoded policy."""
    content_type = response.headers.get("content-type", "")
    content_encoding = response.headers.get("content-encoding", "") or "identity"
    declared_length = response.headers.get("content-length")
    declared_bytes: Optional[int] = None
    if declared_length:
        try:
            declared_bytes = int(declared_length)
        except ValueError:
            declared_bytes = None
    if (
        declared_bytes is not None
        and declared_bytes > policy.max_transfer_bytes
    ):
        raise ResponseTooLargeError(
            limit_kind="transfer_declared",
            observed_bytes=declared_bytes,
            limit_bytes=policy.max_transfer_bytes,
            content_type=content_type,
            content_encoding=content_encoding,
        )

    body = await response.body()
    decoded_bytes = len(body)
    if decoded_bytes > policy.max_decoded_bytes:
        raise ResponseTooLargeError(
            limit_kind="decoded_buffered",
            observed_bytes=decoded_bytes,
            limit_bytes=policy.max_decoded_bytes,
            content_type=content_type,
            content_encoding=content_encoding,
        )

    transfer_bytes = declared_bytes or 0
    try:
        sizes = await request.sizes()
        measured_transfer = int(sizes.get("responseBodySize") or 0)
        if measured_transfer > 0:
            transfer_bytes = measured_transfer
    except Exception:
        pass
    if transfer_bytes > policy.max_transfer_bytes:
        raise ResponseTooLargeError(
            limit_kind="transfer_measured",
            observed_bytes=transfer_bytes,
            limit_bytes=policy.max_transfer_bytes,
            content_type=content_type,
            content_encoding=content_encoding,
        )

    return _decode_response_body(body, content_type), transfer_bytes, decoded_bytes


def _parse_body_payload(raw_payload: Optional[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    if not raw_payload:
        return None, "query_only"

    try:
        parsed_json = json.loads(raw_payload)
        if isinstance(parsed_json, dict):
            return parsed_json, "json"
    except json.JSONDecodeError:
        pass

    try:
        body_params = parse_qs(raw_payload, keep_blank_values=True)
        if body_params:
            return {k: v[0] if len(v) == 1 else v for k, v in body_params.items()}, "form"
    except Exception:
        pass

    return {"_raw": raw_payload[:1000]}, "raw"


def _build_dedupe_key(method: str, url: str, query_params: Dict[str, Any], body_payload: Optional[Dict[str, Any]]) -> str:
    return json.dumps(
        {
            "method": method,
            "url": url,
            "query": query_params,
            "body": body_payload or {},
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


_URL_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _is_same_site(hostname: str, target_hostname: str) -> bool:
    site = target_hostname.removeprefix("www.")
    return bool(site) and (hostname == site or hostname.endswith("." + site))


def _is_trash_request(
    url: str,
    *,
    resource_type: str,
    target_hostname: str,
    keywords: List[str],
) -> bool:
    """Drop ad/telemetry noise without dropping the target site itself.

    Third-party URLs keep the original substring match. The target site's own
    hostname is never matched (``gocamping`` contains ``ping``,
    ``nationalopera`` contains ``opera``), its page document is always kept,
    and its paths match keywords only as whole tokens (``/collect`` matches,
    ``/collections`` does not).
    """
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").casefold()
    if not _is_same_site(hostname, target_hostname):
        return any(keyword in url for keyword in keywords)
    if resource_type == "document":
        return False
    path_and_query = f"{parsed.path}?{parsed.query}".casefold()
    tokens = set(_URL_TOKEN_RE.findall(path_and_query))
    for keyword in keywords:
        lowered = keyword.casefold()
        if _URL_TOKEN_RE.fullmatch(lowered):
            if lowered in tokens:
                return True
        elif lowered in path_and_query:
            return True
    return False


def _looks_textual(content_type: str, resource_type: str, url: str) -> bool:
    if resource_type not in {"document", "fetch", "xhr", "script"}:
        return False
    lowered_url = url.lower()
    if any(lowered_url.endswith(ext) for ext in LEGACY_DATA_ENDPOINT_HINTS):
        return True
    if "callback=" in lowered_url:
        return True
    if not content_type:
        return True
    return any(hint in content_type for hint in TEXTUAL_CONTENT_TYPE_HINTS)


def _extract_jsonp_payload(text: str) -> Optional[Any]:
    if not text:
        return None

    compact = text.strip()
    match = JSONP_EXTRACT_RE.match(compact)
    if not match:
        return None

    inner = match.group(1).strip()
    try:
        return json.loads(inner)
    except Exception:
        return None


def _detect_body_shape(body_text: str) -> str:
    if not body_text:
        return "empty"

    head = body_text[:120].strip()
    if head.startswith("{"):
        return "json_object"
    if head.startswith("["):
        return "json_array"
    if head.startswith("<"):
        return "html"
    if JSONP_CALLBACK_HEAD_RE.match(head):
        return "jsonp_wrapper"
    if "var " in head or "window." in head:
        return "javascript_bridge"
    return "textual_other"


def _find_data_key_hits(body_text: str, limit: int = 10) -> List[str]:
    lowered = (body_text or "").lower()
    hits: List[str] = []
    for key in DATA_KEY_HINTS:
        if key in lowered:
            hits.append(key)
        if len(hits) >= limit:
            break
    return hits


def _extract_informative_sample(
    body_text: str,
    *,
    limit: int = 400,
    parsed_jsonp: Optional[Any] = None,
) -> str:
    if parsed_jsonp is not None:
        try:
            payload_for_sample: Any = parsed_jsonp
            if isinstance(parsed_jsonp, list):
                payload_for_sample = parsed_jsonp[:2]
            compact_json = json.dumps(payload_for_sample, ensure_ascii=False, separators=(",", ":"))
            return compact_json[:limit]
        except Exception:
            pass

    if not body_text:
        return ""

    compact = _normalize_whitespace(body_text)
    if not compact:
        return ""

    lower_compact = compact.lower()
    best_idx: Optional[int] = None
    for keyword in KEYWORD_HINTS + DATA_KEY_HINTS:
        idx = lower_compact.find(keyword.lower())
        if idx != -1:
            best_idx = idx
            break

    if best_idx is None:
        return compact[:limit]

    start = max(0, best_idx - 120)
    return compact[start:start + limit]


def _classify_source_kind(
    *,
    method: str,
    resource_type: str,
    content_type: str,
    url: str,
    has_body_payload: bool,
    body_shape: str,
    has_callback_param: bool,
    data_key_hits: List[str],
) -> str:
    lowered_url = url.lower()
    if "graphql" in lowered_url:
        return "graphql"
    if has_callback_param or body_shape == "jsonp_wrapper":
        return "jsonp_javascript"
    if resource_type == "script" and data_key_hits:
        return "script_data"
    # 브라우저가 navigation 응답의 Content-Type을 누락하거나 다르게
    # 보고하더라도 실제 본문이 HTML이면 document 후보로 분류한다.
    if resource_type == "document" and (
        "text/html" in content_type or body_shape == "html"
    ):
        return "document_html"
    if body_shape == "javascript_bridge" and data_key_hits:
        return "bridge_javascript"
    if method == "POST" and has_body_payload:
        if "json" in content_type:
            return "post_json"
        return "form_post"
    if resource_type in {"xhr", "fetch"} and "json" in content_type:
        return "xhr_json"
    if resource_type in {"xhr", "fetch"} and "html" in content_type:
        return "xhr_html"
    if resource_type in {"xhr", "fetch"}:
        return "xhr_other"
    if resource_type == "script":
        return "script_other"
    return f"{resource_type}_other"


def _should_keep_candidate(
    *,
    url: str,
    body_text: str,
    body_shape: str,
    has_callback_param: bool,
    data_key_hits: List[str],
) -> bool:
    if not body_text:
        return True

    lowered_url = url.lower()
    if body_shape in {"json_object", "json_array", "html", "jsonp_wrapper"}:
        return True
    if has_callback_param:
        return True
    if any(lowered_url.endswith(ext) for ext in LEGACY_DATA_ENDPOINT_HINTS) and data_key_hits:
        return True
    if data_key_hits:
        return True
    return False


async def collect_candidates(
    target_url: str,
    *,
    goto_timeout_ms: int = 15000,
    min_observe_sec: float = 2.0,
    max_observe_sec: float = 6.0,
    quiet_window_sec: float = 1.5,
    enough_candidates: int = 4,
) -> List[Dict[str, Any]]:
    """
    Playwright-first shallow discovery collector.
    - 브라우저는 유지하되 전체 렌더 완료를 기다리지 않습니다.
    - document / fetch / xhr / POST / JSONP / script-data 후보를 폭넓게 수집합니다.
    - 시각적 리소스는 route abort로 실제 네트워크 비용도 줄입니다.
    """
    try:
        validated_target = await asyncio.to_thread(validate_public_url, target_url)
        target_url = validated_target.url
    except UnsafeUrlError as exc:
        logger.warning("후보 수집 전 URL 보안 검증 실패: %s", exc)
        return []

    tag_data = _load_tag_data()
    global_trash_keywords = tag_data.get("GLOBAL_TRASH_KEYWORDS", [])
    response_limits = load_response_limit_policy()
    target_hostname = (urlparse(target_url).hostname or "").casefold()

    candidates: List[Dict[str, Any]] = []
    seen_keys = set()
    seen_access_block_urls = set()
    api_index = 1
    last_candidate_at = time.monotonic()

    async with async_playwright() as p:
        browser = None
        try:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(user_agent=BROWSER_USER_AGENT)
        except Exception:
            logger.error("❌ 브라우저 초기화 실패", exc_info=True)
            if browser:
                await browser.close()
            return []

        async def route_handler(route):
            resource_type = route.request.resource_type
            if resource_type in ABORT_RESOURCE_TYPES:
                await route.abort()
                return
            try:
                await asyncio.to_thread(validate_public_url, route.request.url)
            except UnsafeUrlError:
                logger.warning("안전하지 않은 브라우저 요청 차단: %s", route.request.url)
                await route.abort()
                return
            await route.continue_()

        await page.route("**/*", route_handler)

        async def capture_response(response):
            nonlocal api_index, last_candidate_at

            if len(candidates) >= MAX_CANDIDATES:
                return

            request = response.request
            method = request.method.upper()
            resource_type = request.resource_type

            try:
                await asyncio.to_thread(validate_public_url, request.url)
            except UnsafeUrlError:
                logger.warning("안전하지 않은 API 후보 제외: %s", request.url)
                return

            if method == "OPTIONS":
                return
            if resource_type in SKIP_RESOURCE_TYPES:
                return

            parsed_req_url = urlparse(request.url)
            req_path = parsed_req_url.path.lower()
            if req_path.endswith(TRASH_EXTENSIONS):
                return
            if _is_trash_request(
                request.url,
                resource_type=resource_type,
                target_hostname=target_hostname,
                keywords=global_trash_keywords,
            ):
                return

            access_block_reason = site_access_block_reason(
                status_code=response.status,
                url=request.url,
            )
            request_hostname = (parsed_req_url.hostname or "").casefold()
            is_known_challenge_url = bool(
                site_access_block_reason(url=request.url)
            )
            is_relevant_blocked_document = (
                resource_type == "document"
                and (
                    request_hostname == target_hostname
                    or is_known_challenge_url
                )
            )
            if access_block_reason and is_relevant_blocked_document:
                dedupe_key = ("access_blocked", method, request.url)
                if request.url not in seen_access_block_urls:
                    seen_access_block_urls.add(request.url)
                    seen_keys.add(dedupe_key)
                    candidates.append(
                        {
                            "api_index": api_index,
                            "method_type": method,
                            "type": resource_type,
                            "source_kind": "access_challenge",
                            "api_url": request.url,
                            "status": response.status,
                            "access_blocked": True,
                            "access_block_reason": access_block_reason,
                        }
                    )
                    api_index += 1
                    last_candidate_at = time.monotonic()
                    logger.warning(
                        "🚫 사이트 접근 차단 응답 감지 | status=%s url=%s",
                        response.status,
                        request.url,
                    )
                    await _log_access_block_diagnostics(
                        response=response,
                        request=request,
                        response_limits=response_limits,
                    )
                return

            content_type = response.headers.get("content-type", "").lower()
            if not _looks_textual(content_type, resource_type, request.url):
                return
            if response.status < 200 or response.status >= 400:
                if resource_type == "document" and _is_same_site(
                    request_hostname,
                    target_hostname,
                ):
                    # Without this the run ends as "no candidates" with no
                    # trace of why the page itself was unusable.
                    logger.warning(
                        "⚠️ 대상 페이지 문서가 HTTP %s로 응답해 후보에서 제외합니다: %s",
                        response.status,
                        request.url,
                    )
                return

            query_params_raw = parse_qs(parsed_req_url.query, keep_blank_values=True)
            query_params = {k: v[0] if len(v) == 1 else v for k, v in query_params_raw.items()}
            has_callback_param = "callback" in {k.lower() for k in query_params.keys()}

            raw_payload = None
            try:
                raw_payload = request.post_data
            except Exception:
                raw_payload = None

            body_payload, payload_format = _parse_body_payload(raw_payload)
            dedupe_key = _build_dedupe_key(method, request.url, query_params, body_payload)
            if dedupe_key in seen_keys:
                return

            try:
                body_text, transfer_bytes, decoded_bytes = (
                    await _read_bounded_response_text(
                        response,
                        request,
                        response_limits,
                    )
                )
            except ResponseTooLargeError as exc:
                logger.warning(
                    "후보 응답 크기 제한 초과로 제외 | url=%s | %s",
                    request.url,
                    exc,
                )
                return
            except Exception:
                logger.warning(
                    "후보 응답 본문 읽기 실패 | url=%s",
                    request.url,
                    exc_info=True,
                )
                # Chromium can evict a navigation body before
                # Network.getResponseBody is called (most often during an
                # immediate redirect).  The URL is still valuable: the
                # replay validator uses an independent bounded HTTP request
                # and can often reproduce the document successfully.  Do not
                # silently turn that transient DevTools race into "no notice
                # source" by dropping the main document altogether.
                if resource_type == "document":
                    seen_keys.add(dedupe_key)
                    candidates.append(
                        {
                            "api_index": api_index,
                            "method_type": method,
                            "type": resource_type,
                            "source_kind": "document_html",
                            "api_url": request.url,
                            "headers": _sanitize_headers(
                                dict(request.headers)
                            ),
                            "payload": dict(query_params),
                            "query_params": query_params,
                            "body_payload": body_payload,
                            "payload_format": payload_format,
                            "status": response.status,
                            "content_type": content_type,
                            "length": 0,
                            "sample": "",
                            "body_shape": "html",
                            "has_callback_param": has_callback_param,
                            "data_key_hits": [],
                            "semantic_record_count": 0,
                            "title_date_pair_count": 0,
                            "has_repeated_records": False,
                            "has_notice_terms": False,
                            "analysis_kind": "capture_incomplete",
                            "capture_incomplete": True,
                        }
                    )
                    api_index += 1
                    last_candidate_at = time.monotonic()
                    logger.info(
                        "📦 문서 본문 재현 후보 보존 -> [%s] %s",
                        method,
                        request.url,
                    )
                return
            if decoded_bytes < MIN_TEXTUAL_BODY_BYTES:
                return

            body_shape = _detect_body_shape(body_text)
            parsed_jsonp = _extract_jsonp_payload(body_text) if body_shape == "jsonp_wrapper" else None
            body_analysis = analyze_candidate_body(
                body_text,
                body_shape=body_shape,
                content_type=content_type,
            )
            access_block_reason = site_access_block_reason(
                status_code=response.status,
                url=request.url,
                body_text=body_text,
            )
            if (
                access_block_reason
                and not body_analysis["has_repeated_records"]
            ):
                if request.url in seen_access_block_urls:
                    return
                seen_access_block_urls.add(request.url)
                seen_keys.add(dedupe_key)
                candidates.append(
                    {
                        "api_index": api_index,
                        "method_type": method,
                        "type": resource_type,
                        "source_kind": "access_challenge",
                        "api_url": request.url,
                        "status": response.status,
                        "content_type": content_type,
                        "transfer_bytes": transfer_bytes,
                        "decoded_bytes": decoded_bytes,
                        "access_blocked": True,
                        "access_block_reason": access_block_reason,
                    }
                )
                api_index += 1
                last_candidate_at = time.monotonic()
                logger.warning(
                    "🚫 사이트 보안 인증 문서 감지 | url=%s",
                    request.url,
                )
                await _log_access_block_diagnostics(
                    response=response,
                    request=request,
                    response_limits=response_limits,
                    body_text=body_text,
                )
                return
            data_key_hits = body_analysis["data_key_hits"]

            if not _should_keep_candidate(
                url=request.url,
                body_text=body_text,
                body_shape=body_shape,
                has_callback_param=has_callback_param,
                data_key_hits=data_key_hits,
            ):
                return

            source_kind = _classify_source_kind(
                method=method,
                resource_type=resource_type,
                content_type=content_type,
                url=request.url,
                has_body_payload=body_payload is not None,
                body_shape=body_shape,
                has_callback_param=has_callback_param,
                data_key_hits=data_key_hits,
            )

            merged_payload: Dict[str, Any] = dict(query_params)
            if body_payload and isinstance(body_payload, dict):
                merged_payload.update(body_payload)

            candidate = {
                "api_index": api_index,
                "method_type": method,
                "type": resource_type,
                "source_kind": source_kind,
                "api_url": request.url,
                "headers": _sanitize_headers(dict(request.headers)),
                "payload": merged_payload,
                "query_params": query_params,
                "body_payload": body_payload,
                "payload_format": payload_format,
                "status": response.status,
                "content_type": content_type,
                "content_encoding": response.headers.get(
                    "content-encoding",
                    "identity",
                ),
                "transfer_bytes": transfer_bytes,
                "decoded_bytes": decoded_bytes,
                "length": decoded_bytes,
                "sample": body_analysis["semantic_sample"] or _extract_informative_sample(
                    body_text,
                    limit=400,
                    parsed_jsonp=parsed_jsonp,
                ),
                "body_shape": body_shape,
                "has_callback_param": has_callback_param,
                "data_key_hits": data_key_hits,
                "semantic_record_count": body_analysis["semantic_record_count"],
                "title_date_pair_count": body_analysis["title_date_pair_count"],
                "has_repeated_records": body_analysis["has_repeated_records"],
                "has_notice_terms": body_analysis["has_notice_terms"],
                "analysis_kind": body_analysis["analysis_kind"],
            }

            seen_keys.add(dedupe_key)
            candidates.append(candidate)
            api_index += 1
            last_candidate_at = time.monotonic()
            logger.info("✅ 후보 수집 -> [%s] %s", method, request.url)

        page.on("response", capture_response)

        navigation_ok = False
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=goto_timeout_ms)
            await asyncio.to_thread(validate_public_url, page.url)
            navigation_ok = True
            logger.info("✅ [페이지 진입 성공] domcontentloaded 완료")
        except UnsafeUrlError:
            logger.warning("Playwright 최종 URL 보안 검증 실패: %s", page.url)
            await browser.close()
            return []
        except Exception:
            logger.warning("⚠️ [페이지 진입 경고] domcontentloaded timeout 또는 실패, 부분 응답 기준으로 계속 관측합니다.", exc_info=True)

        observe_started_at = time.monotonic()
        while True:
            elapsed = time.monotonic() - observe_started_at
            idle_for = time.monotonic() - last_candidate_at
            if elapsed >= max_observe_sec:
                break
            if elapsed >= min_observe_sec and len(candidates) >= enough_candidates and idle_for >= quiet_window_sec:
                logger.info("🛑 후보 충분 + 네트워크 정체 구간 감지로 조기 종료합니다.")
                break
            await asyncio.sleep(0.25)

        if navigation_ok:
            try:
                await page.wait_for_load_state("networkidle", timeout=1500)
            except Exception:
                pass

        await browser.close()
        logger.info("📦 후보 수집 종료 | target=%s | candidates=%d", target_url, len(candidates))
        return candidates
