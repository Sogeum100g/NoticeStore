"""Conservative extraction for one mutable notice at a stable page URL."""

from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

from dataController.scraper.extraction.deterministic.models import ExtractionResult


SINGLE_PAGE_EXTRACTOR_VERSION = 1
SINGLE_PAGE_LIST_PRECEDENCE_VERSION = 1
MIN_CONTENT_CHARS = 80
MAX_CONTENT_CHARS = 5_000
MAX_CONTENT_LINES = 80
MAX_LINKS = 20
MAX_TITLE_CHARS = 180
DEFAULT_SIMILARITY_THRESHOLD = 0.98

_ACTION_TERMS = (
    "안내", "확인", "바랍니다", "신청", "설문", "제출", "마감", "변경",
    "일정", "모집", "지원", "등록", "환급", "apply", "application",
    "deadline", "notice", "register", "registration", "survey", "update",
)
_DROP_QUERY_PREFIXES = ("utm_",)
_DROP_QUERY_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
_CRITICAL_PATTERNS = {
    "url": re.compile(r"https?://[^\s]+", re.IGNORECASE),
    "date": re.compile(
        r"(?:20\d{2}\s*년(?:도)?(?:\s*\d{1,2}\s*월(?:\s*\d{1,2}\s*일)?)?)"
        r"|(?:20\d{2}[./-]\d{1,2}(?:[./-]\d{1,2})?)"
        r"|(?:\d{1,2}\s*월\s*\d{1,2}\s*일)"
        r"|(?:\bD\s*-\s*\d+\b)",
        re.IGNORECASE,
    ),
    "amount": re.compile(
        r"(?<!\w)\d[\d,]*(?:\.\d+)?\s*(?:원|만원|억원|%|퍼센트)",
        re.IGNORECASE,
    ),
    "status": re.compile(
        r"(?:신청\s*(?:가능|불가|마감|종료|연장|취소))"
        r"|(?:접수\s*(?:가능|불가|마감|종료|연장|취소))"
        r"|(?:모집\s*(?:중|마감|종료|연장|취소))"
        r"|(?:마감|종료|연장|취소|중단)",
        re.IGNORECASE,
    ),
}


@dataclass(frozen=True)
class SinglePageSnapshot:
    title: str
    normalized_content: str
    content_hash: str
    region_selector: str
    text_chars: int
    line_count: int
    link_count: int


@dataclass(frozen=True)
class SinglePageChangeDecision:
    similarity: float
    critical_tokens_changed: bool
    should_notify: bool
    reason: str


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").split()).strip()


def _stable_link(base_url: str, href: str) -> str:
    absolute = urljoin(base_url, href or "")
    try:
        parsed = urlsplit(absolute)
        query = urlencode(
            [
                (key, value)
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                if key.casefold() not in _DROP_QUERY_KEYS
                and not key.casefold().startswith(_DROP_QUERY_PREFIXES)
            ],
            doseq=True,
        )
        return urlunsplit(
            (
                parsed.scheme.casefold(), parsed.netloc.casefold(), parsed.path,
                query, "",
            )
        )
    except ValueError:
        return absolute.split("#", 1)[0]


def _content_region(soup: BeautifulSoup) -> tuple[Optional[Tag], str]:
    main = soup.find("main")
    if isinstance(main, Tag):
        return main, "main"
    role_main = soup.select_one("[role='main']")
    if isinstance(role_main, Tag):
        return role_main, "[role='main']"
    article = soup.find("article")
    if isinstance(article, Tag):
        return article, "article"
    return None, ""


def _meaningful_lines(region: Tag) -> list[str]:
    for element in region.select(
        "script, style, svg, noscript, template, nav, header, footer, "
        "[hidden], [aria-hidden='true']"
    ):
        element.decompose()

    lines: list[str] = []
    for raw_line in region.get_text("\n", strip=True).splitlines():
        line = _normalize_text(raw_line.replace("\u200b", ""))
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    return lines


def _select_title(lines: list[str]) -> str:
    candidates = [
        line
        for line in lines
        if 8 <= len(line) <= MAX_TITLE_CHARS
        and not re.fullmatch(r"https?://\S+", line, re.IGNORECASE)
    ]
    if not candidates:
        return ""
    action_candidate = next(
        (
            line for line in candidates
            if any(term in line.casefold() for term in _ACTION_TERMS)
        ),
        None,
    )
    return (action_candidate or candidates[0])[:MAX_TITLE_CHARS]


def _critical_tokens(content: str) -> dict[str, Counter[str]]:
    return {
        category: Counter(
            _normalize_text(match.group(0)).casefold()
            for match in pattern.finditer(content or "")
        )
        for category, pattern in _CRITICAL_PATTERNS.items()
    }


def compare_single_page_content(
    previous_content: str,
    current_content: str,
    *,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> SinglePageChangeDecision:
    previous = str(previous_content or "")
    current = str(current_content or "")
    if previous == current:
        return SinglePageChangeDecision(
            similarity=1.0,
            critical_tokens_changed=False,
            should_notify=False,
            reason="정규화된 본문이 동일합니다.",
        )
    if not previous or not current:
        return SinglePageChangeDecision(
            similarity=0.0,
            critical_tokens_changed=True,
            should_notify=True,
            reason="비교할 이전 본문이 없거나 현재 본문이 비어 있습니다.",
        )

    similarity = difflib.SequenceMatcher(
        None,
        previous,
        current,
        autojunk=False,
    ).ratio()
    critical_changed = _critical_tokens(previous) != _critical_tokens(current)
    should_notify = critical_changed or similarity < similarity_threshold
    if critical_changed:
        reason = "날짜·금액·URL·신청 상태 등 중요 토큰이 변경되었습니다."
    elif should_notify:
        reason = (
            f"본문 유사도가 {similarity:.4f}로 "
            f"기준 {similarity_threshold:.4f} 미만입니다."
        )
    else:
        reason = (
            f"중요 토큰 변경 없이 본문 유사도가 {similarity:.4f}로 "
            f"기준 {similarity_threshold:.4f} 이상입니다."
        )
    return SinglePageChangeDecision(
        similarity=similarity,
        critical_tokens_changed=critical_changed,
        should_notify=should_notify,
        reason=reason,
    )


def analyze_single_page_update(
    html: str,
    *,
    base_url: str,
) -> Optional[SinglePageSnapshot]:
    """Return a stable main-content snapshot for a singleton update page.

    A semantic content region and action language are both required so that an
    ordinary homepage without cards does not become a notification source.
    """

    try:
        soup = BeautifulSoup(html or "", "lxml")
    except Exception:
        return None
    try:
        region, selector = _content_region(soup)
        if region is None:
            return None
        lines = _meaningful_lines(region)
        visible_text = "\n".join(lines)
        text_chars = len(visible_text)
        if not (
            MIN_CONTENT_CHARS <= text_chars <= MAX_CONTENT_CHARS
            and 2 <= len(lines) <= MAX_CONTENT_LINES
        ):
            return None
        lowered = visible_text.casefold()
        if not any(term in lowered for term in _ACTION_TERMS):
            return None

        links = []
        for anchor in region.select("a[href]"):
            href = _normalize_text(str(anchor.get("href") or ""))
            if not href or href.casefold().startswith(
                ("#", "javascript:", "mailto:", "tel:")
            ):
                continue
            stable = _stable_link(base_url, href)
            if stable and stable not in links:
                links.append(stable)
        if len(links) > MAX_LINKS:
            return None

        title = _select_title(lines)
        if not title:
            return None
        normalized_content = visible_text
        if links:
            normalized_content += "\nlinks:\n" + "\n".join(sorted(links))
        content_hash = hashlib.sha256(
            normalized_content.encode("utf-8")
        ).hexdigest()
        return SinglePageSnapshot(
            title=title,
            normalized_content=normalized_content,
            content_hash=content_hash,
            region_selector=selector,
            text_chars=text_chars,
            line_count=len(lines),
            link_count=len(links),
        )
    finally:
        soup.decompose()


def extract_single_page_update(
    html: str,
    *,
    base_url: str,
) -> ExtractionResult:
    snapshot = analyze_single_page_update(html, base_url=base_url)
    if snapshot is None:
        return ExtractionResult(
            "failed", [], None, None, 0.0, None,
            "단일 변경 페이지의 안정적인 본문 영역을 찾지 못했습니다.",
        )

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    hostname = (urlsplit(base_url).hostname or "").casefold()
    notice = {
        "title": snapshot.title,
        "author": hostname,
        "detail_url": base_url,
        "external_id": f"single-page:{snapshot.content_hash}",
        "published_at": None,
        "url": base_url,
        "created_at": now,
        "scraped_at": now,
        "content_type": "single_page_update",
        "record_hash": snapshot.content_hash,
    }
    config = {
        "version": SINGLE_PAGE_EXTRACTOR_VERSION,
        "list_precedence_version": SINGLE_PAGE_LIST_PRECEDENCE_VERSION,
        "source_type": "single_page",
        "mode": "content_change",
        "region_selector": snapshot.region_selector,
        "identity": "normalized_content_hash",
        "similarity_threshold": DEFAULT_SIMILARITY_THRESHOLD,
        "baseline_content": snapshot.normalized_content,
        "baseline_content_hash": snapshot.content_hash,
    }
    schema_hash = hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return ExtractionResult(
        "success", [notice], config, schema_hash, 0.88,
        {
            "source_type": "single_page_update",
            "content_hash": snapshot.content_hash,
            "text_chars": snapshot.text_chars,
            "line_count": snapshot.line_count,
            "link_count": snapshot.link_count,
        },
    )


__all__ = [
    "SINGLE_PAGE_EXTRACTOR_VERSION",
    "SINGLE_PAGE_LIST_PRECEDENCE_VERSION",
    "DEFAULT_SIMILARITY_THRESHOLD",
    "SinglePageChangeDecision",
    "SinglePageSnapshot",
    "analyze_single_page_update",
    "compare_single_page_content",
    "extract_single_page_update",
]
