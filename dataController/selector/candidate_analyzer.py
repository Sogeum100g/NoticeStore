import json
import re
from collections import defaultdict
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from bs4 import BeautifulSoup

from dataController.scraper.views.embedded_data import (
    extract_embedded_json_data,
    extract_javascript_hydration_data,
    extract_next_data,
)
from dataController.scraper.views.structure_sampler import sample_source_structure
from dataController.youtube_community import (
    extract_yt_initial_data,
    iter_youtube_community_posts,
)


TITLE_KEY_ALIASES = {
    "title", "subject", "article_title", "post_title", "job_title", "zz_title", "name",
    "rt_nm",
}
DATE_KEY_ALIASES = {
    "date", "regdate", "reg_date", "posted", "posted_at", "created", "created_at",
    "published", "published_at", "deadline", "enddate", "end_date", "zz_end_dt", "zz_str_dt",
    "rt_acpt_strt_dttm", "rt_acpt_end_dttm",
}
COUNT_KEY_ALIASES = {
    "count", "total", "total_count", "active_cnt", "record_count",
}
LIST_KEY_ALIASES = {
    "list", "items", "rows", "data", "result", "notices", "notice", "board",
    "posts", "post", "articles", "article", "jobs", "job",
}
AUTHOR_KEY_ALIASES = {"author", "writer", "user_name", "nickname"}
URL_KEY_ALIASES = {"url", "href", "link", "detail_url", "article_url", "post_url"}
CONTENT_KEY_ALIASES = {"content", "body", "description", "summary", "content_preview"}

NOTICE_TERMS = ("공지", "notice", "게시글", "board", "article", "채용", "recruit")
ENGLISH_MONTH_RE = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?)"
)
ENGLISH_DAY_RE = r"(?:0?[1-9]|[12]\d|3[01])"
DATE_TEXT_RE = re.compile(
    r"(?:20\d{2}[.\-/]\s?\d{1,2}[.\-/]\s?\d{1,2})"
    r"|(?:(?<!\d)\d{2}[.\-/]\s?\d{1,2}[.\-/]\s?\d{1,2}(?!\d))"
    r"|(?:\d{1,2}[./]\s?\d{1,2}\s?\([^)]+\))"
    r"|(?:\d+\s*(?:분|시간|일|주|개월|년)\s*전)"
    r"|(?:방금\s*전|오늘|어제)"
    r"|(?:\b[01]?\d|2[0-3]):[0-5]\d\b"
    rf"|(?:{ENGLISH_MONTH_RE}\.?\s*{ENGLISH_DAY_RE}(?:st|nd|rd|th)?"
    rf"(?!\d)(?:,?\s*\d{{4}})?)"
    rf"|(?:{ENGLISH_DAY_RE}(?:st|nd|rd|th)?\s+{ENGLISH_MONTH_RE}\.?"
    rf"(?:\s+\d{{4}})?)",
    re.IGNORECASE,
)
DEADLINE_TEXT_RE = re.compile(
    r"(?:\bD\s*-\s*\d+\b|상시\s*채용|채용\s*시\s*마감|오늘\s*마감)",
    re.IGNORECASE,
)
MACHINE_DATE_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}(?:[T\s].*)?$")
MONTH_YEAR_RE = re.compile(rf"^{ENGLISH_MONTH_RE}\.?\s+20\d{{2}}$", re.IGNORECASE)
JSONP_EXTRACT_RE = re.compile(r"^[A-Za-z_$][\w$.]*\((.*)\)\s*;?\s*$", re.DOTALL)
CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
NON_KEY_RE = re.compile(r"[^a-z0-9_]+")
GENERIC_LINK_TEXTS = {
    "home", "login", "로그인", "뉴스", "가이드", "랭킹", "커뮤니티", "미디어",
    "공지사항", "업데이트", "이벤트", "전체", "공지", "점검", "이전", "다음",
    "read more", "learn more", "view more", "자세히 보기", "더보기",
}
RECORD_CONTAINER_TAGS = {"li", "a", "article", "tr", "ul", "ol", "dl"}
RECORD_CLASS_HINTS = {
    "article", "board", "card", "entry", "item", "list", "news", "notice",
    "plan", "product", "post", "release", "result", "row",
}
TITLE_CLASS_HINTS = {"headline", "name", "subject", "tit", "title"}
RECORD_ID_ATTRIBUTE_RE = re.compile(
    r"^(?:data-[a-z0-9_-]*(?:id|key|no|number)|itemid)$",
    re.IGNORECASE,
)
EMBEDDED_DOCUMENT_MAX_DECODE_DEPTH = 2
EMBEDDED_DOCUMENT_MAX_VIEWS = 20
EMBEDDED_DOCUMENT_MAX_STRING_CHARS = 1_000_000
EMBEDDED_DOCUMENT_MAX_TOTAL_CHARS = 2_000_000
HTML_TAG_RE = re.compile(r"<\s*[a-zA-Z][^>]{0,500}>")


def _normalize_key(key: Any) -> str:
    text = CAMEL_BOUNDARY_RE.sub("_", str(key)).lower().replace("-", "_")
    return NON_KEY_RE.sub("", text)


def _key_category(key: Any) -> Optional[str]:
    categories = _key_categories(key)
    return next(iter(categories), None)


def _key_categories(key: Any) -> Set[str]:
    normalized = _normalize_key(key)
    categories: Set[str] = set()
    if normalized in TITLE_KEY_ALIASES:
        categories.add("title")
    if normalized in DATE_KEY_ALIASES:
        categories.add("date")
    if normalized in COUNT_KEY_ALIASES:
        categories.add("count")
    if normalized in LIST_KEY_ALIASES:
        categories.add("list")

    tokens = [token for token in normalized.split("_") if token]
    last_token = tokens[-1] if tokens else ""
    if last_token in {"title", "subject", "headline"}:
        categories.add("title")
    if last_token in {
        "date", "datetime", "timestamp", "at", "dt", "ymd",
    } and any(
        token in {
            "apply", "created", "deadline", "display", "end", "modified",
            "posted", "published", "reg", "start", "updated", "upt",
        }
        for token in tokens[:-1]
    ):
        categories.add("date")
    if last_token in {"list", "items", "rows", "results"}:
        categories.add("list")
    if last_token in {"count", "cnt"}:
        categories.add("count")
    return categories


def _record_strength(value: Dict[str, Any]) -> Tuple[bool, bool]:
    normalized_keys = {_normalize_key(key) for key in value}
    key_categories = {
        category
        for key in value
        for category in _key_categories(key)
    }
    has_title = "title" in key_categories
    has_supporting_field = bool(
        "date" in key_categories
        or normalized_keys
        & (
            AUTHOR_KEY_ALIASES
            | URL_KEY_ALIASES
            | CONTENT_KEY_ALIASES
        )
    )
    return has_title, has_supporting_field


def _walk_structured_data(value: Any) -> Tuple[Set[str], int, int, List[Dict[str, Any]], List[str]]:
    key_hits: Set[str] = set()
    max_record_count = 0
    max_title_date_pairs = 0
    sample_records: List[Dict[str, Any]] = []
    string_values: List[str] = []

    def walk(node: Any) -> None:
        nonlocal max_record_count, max_title_date_pairs, sample_records

        if isinstance(node, dict):
            normalized_keys = {_normalize_key(key) for key in node}
            for key in node:
                key_hits.update(_key_categories(key))

            if normalized_keys & TITLE_KEY_ALIASES:
                key_hits.add("title")
            if normalized_keys & DATE_KEY_ALIASES:
                key_hits.add("date")

            for child in node.values():
                walk(child)
            return

        if isinstance(node, list):
            dictionary_items = [item for item in node if isinstance(item, dict)]
            strong_records: List[Dict[str, Any]] = []
            title_date_pairs = 0
            for item in dictionary_items:
                has_title, has_supporting = _record_strength(item)
                if has_title and has_supporting:
                    strong_records.append(item)
                item_categories = {
                    category
                    for key in item
                    for category in _key_categories(key)
                }
                if {"title", "date"} <= item_categories:
                    title_date_pairs += 1

            if len(strong_records) > max_record_count:
                max_record_count = len(strong_records)
                sample_records = strong_records[:2]
            max_title_date_pairs = max(max_title_date_pairs, title_date_pairs)

            for child in node:
                walk(child)
            return

        if isinstance(node, str) and len(string_values) < 100:
            string_values.append(node)

    walk(value)
    return key_hits, max_record_count, max_title_date_pairs, sample_records, string_values


class _VisibleHTMLAnalyzer(HTMLParser):
    SKIP_TAGS = {"script", "style", "svg", "noscript", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.visible_parts: List[str] = []
        self.anchor_parts: List[str] = []
        self.anchor_texts: List[str] = []
        self.heading_parts: List[str] = []
        self.heading_texts: List[str] = []
        self.machine_dates: List[str] = []
        self.record_stack: List[Dict[str, Any]] = []
        self.record_candidates: List[Dict[str, Any]] = []
        self.in_anchor = False
        self.anchor_has_href = False
        self.heading_depth = 0

    @staticmethod
    def _is_record_container(tag: str, attrs: List[Tuple[str, Optional[str]]]) -> bool:
        if tag in RECORD_CONTAINER_TAGS:
            return True
        if tag not in {"div", "section"}:
            return False

        class_value = next(
            (value for key, value in attrs if key.lower() == "class" and value),
            "",
        )
        class_tokens = {
            token
            for token in re.split(r"[^a-z0-9]+", (class_value or "").lower())
            if token
        }
        return bool(class_tokens & RECORD_CLASS_HINTS)

    def _finalize_record(self, record: Dict[str, Any]) -> bool:
        text = " ".join(record["visible_parts"])
        heading_titles = [
            title
            for title in record["heading_texts"]
            if _is_meaningful_title(title) and not DATE_TEXT_RE.search(title)
        ]
        anchor_titles = [
            title for title in record["anchor_texts"] if _is_meaningful_title(title)
        ]
        attribute_titles = [
            title
            for title in record["attribute_titles"]
            if _is_meaningful_title(title) and not DATE_TEXT_RE.search(title)
        ]
        titles = heading_titles or attribute_titles or anchor_titles
        date_count = max(
            len(DATE_TEXT_RE.findall(text)),
            len(record["machine_dates"]),
            len(DEADLINE_TEXT_RE.findall(text)),
        )
        if not titles or record.get("nested_candidate_count", 0) >= 2:
            return False
        # 날짜 헤더 하나 아래에 여러 article을 묶는 타임라인형 목록도 있다.
        # 날짜가 없는 경우에는 독립 콘텐츠 단위임을 입증할 다른 구조 신호를
        # 요구하고, 날짜가 있는 경우에는 기존의 제목+날짜 증거를 유지한다.
        if date_count < 1:
            # 날짜가 없는 상품·카탈로그·상태 목록도 정상적인 수집 대상이다.
            # 단순 메뉴 링크를 목록으로 오인하지 않도록 상세 링크와 함께
            # 의미 있는 컨테이너/레코드 ID라는 독립된 구조 증거를 요구한다.
            has_detail_link = bool(record["detail_hrefs"])
            has_structural_identity = bool(
                record["identity_values"]
                or record["has_record_class"]
                or record["tag"] in {"article", "tr"}
            )
            if (
                not has_detail_link
                or not has_structural_identity
                or record.get("nested_candidate_count", 0) >= 1
            ):
                return False

        self.record_candidates.append(
            {
                "title": titles[0],
                "date_count": date_count,
                "has_date": date_count >= 1,
                "container_tag": record["tag"],
                "signature": record["signature"],
            }
        )
        return True

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        lowered = tag.lower()
        if lowered in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if self._is_record_container(lowered, attrs):
            class_tokens = {
                token
                for key, value in attrs
                if key.lower() == "class" and value
                for token in re.split(r"[^a-z0-9]+", value.lower())
                if token
            }
            self.record_stack.append(
                {
                    "tag": lowered,
                    "signature": (
                        lowered,
                        tuple(
                            sorted(
                                token
                                for key, value in attrs
                                if key.lower() == "class" and value
                                for token in re.split(
                                    r"[^a-z0-9_-]+",
                                    value.lower(),
                                )
                                if token
                            )
                        ),
                    ),
                    "visible_parts": [],
                    "anchor_texts": [],
                    "heading_texts": [],
                    "attribute_titles": [],
                    "machine_dates": [],
                    "detail_hrefs": [],
                    "identity_values": [],
                    "has_record_class": bool(class_tokens & RECORD_CLASS_HINTS),
                    "nested_candidate_count": 0,
                }
            )
        if lowered in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            if self.heading_depth == 0:
                self.heading_parts = []
            self.heading_depth += 1
        if lowered == "time":
            datetime_value = next(
                (
                    value
                    for key, value in attrs
                    if key.lower() == "datetime" and value
                ),
                None,
            )
            if datetime_value and MACHINE_DATE_RE.match(datetime_value):
                self.machine_dates.append(datetime_value)
                for record in self.record_stack:
                    record["machine_dates"].append(datetime_value)
        class_value = next(
            (
                value
                for key, value in attrs
                if key.lower() == "class" and value
            ),
            "",
        )
        class_tokens = {
            token
            for token in re.split(r"[^a-z0-9]+", (class_value or "").lower())
            if token
        }
        title_value = next(
            (
                value
                for key, value in attrs
                if key.lower() == "title" and value
            ),
            None,
        )
        if title_value and class_tokens & TITLE_CLASS_HINTS:
            compact_title = " ".join(title_value.split())
            for record in self.record_stack:
                record["attribute_titles"].append(compact_title)

        href_value = next(
            (
                value.strip()
                for key, value in attrs
                if key.lower() == "href" and value and value.strip()
            ),
            None,
        )
        if href_value and not href_value.casefold().startswith(
            ("#", "javascript:", "mailto:", "tel:")
        ):
            for record in self.record_stack:
                record["detail_hrefs"].append(href_value)

        identity_values = [
            value.strip()
            for key, value in attrs
            if value
            and RECORD_ID_ATTRIBUTE_RE.fullmatch(key)
            and value.strip()
        ]
        if identity_values:
            for record in self.record_stack:
                record["identity_values"].extend(identity_values)

        date_attribute = next(
            (
                value
                for key, value in attrs
                if value
                and (
                    key.lower() in {"data-date", "data-datetime"}
                    or (
                        key.lower() == "title"
                        and "date" in (class_value or "").lower()
                    )
                )
                and MACHINE_DATE_RE.match(value)
            ),
            None,
        )
        if date_attribute:
            self.machine_dates.append(date_attribute)
            for record in self.record_stack:
                record["machine_dates"].append(date_attribute)
        if lowered == "a":
            self.in_anchor = True
            self.anchor_parts = []
            self.anchor_has_href = any(key.lower() == "href" and bool(value) for key, value in attrs)

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in self.SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if lowered == "a" and self.in_anchor:
            text = " ".join(" ".join(self.anchor_parts).split())
            if self.anchor_has_href and text:
                self.anchor_texts.append(text)
                for record in self.record_stack:
                    record["anchor_texts"].append(text)
            self.in_anchor = False
            self.anchor_has_href = False
            self.anchor_parts = []
        if lowered in {"h1", "h2", "h3", "h4", "h5", "h6"} and self.heading_depth:
            self.heading_depth -= 1
            if self.heading_depth == 0:
                text = " ".join(" ".join(self.heading_parts).split())
                if text:
                    self.heading_texts.append(text)
                    for record in self.record_stack:
                        record["heading_texts"].append(text)
                self.heading_parts = []

        for index in range(len(self.record_stack) - 1, -1, -1):
            record = self.record_stack[index]
            if record["tag"] == lowered:
                self.record_stack.pop(index)
                if self._finalize_record(record):
                    for ancestor in self.record_stack:
                        ancestor["nested_candidate_count"] += 1
                break

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        compact = " ".join(data.split())
        if not compact:
            return
        self.visible_parts.append(compact)
        for record in self.record_stack:
            record["visible_parts"].append(compact)
        if self.in_anchor:
            self.anchor_parts.append(compact)
        if self.heading_depth:
            self.heading_parts.append(compact)


def _is_meaningful_title(text: str) -> bool:
    compact = " ".join(text.split())
    lowered = compact.lower()
    if lowered in GENERIC_LINK_TEXTS:
        return False
    if MONTH_YEAR_RE.fullmatch(compact):
        return False
    if len(compact) < 6 or len(compact) > 220:
        return False
    if compact.isdigit():
        return False
    return True


def _parse_structured_body(body_text: str, body_shape: str) -> Optional[Any]:
    compact = (body_text or "").strip()
    if not compact:
        return None

    if body_shape == "jsonp_wrapper":
        match = JSONP_EXTRACT_RE.match(compact)
        if not match:
            return None
        compact = match.group(1).strip()

    if body_shape not in {"json_object", "json_array", "jsonp_wrapper"}:
        return None

    try:
        return json.loads(compact)
    except (TypeError, ValueError):
        return None


def _semantic_sample(records: Iterable[Dict[str, Any]], fallback: str, limit: int = 400) -> str:
    records = list(records)
    if records:
        try:
            return json.dumps(records, ensure_ascii=False, separators=(",", ":"))[:limit]
        except (TypeError, ValueError):
            pass
    return " ".join((fallback or "").split())[:limit]


def _is_detail_href(value: Any) -> bool:
    href = str(value or "").strip().casefold()
    return bool(href) and not href.startswith(
        ("#", "javascript:", "mailto:", "tel:")
    )


def _analyze_structural_html_fallback(body_text: str) -> Optional[Dict[str, Any]]:
    """Recognize repeated linked records missed by the legacy HTML heuristics.

    This intentionally reuses the structure sampler's already-conservative
    sibling grouping and only accepts groups whose selector replays exactly.
    It is a fallback: callers invoke it only after the existing HTML rules did
    not find repeated records.
    """
    try:
        sample = sample_source_structure(
            body_text,
            source_type="html",
        )
    except Exception:
        return None

    best: Optional[Tuple[int, Dict[str, Any]]] = None
    lowered_body = (body_text or "").lower()
    for group in sample.payload.get("record_groups") or []:
        if group.get("region_role") in {"navigation", "event"}:
            continue
        selector_validation = group.get("selector_validation") or {}
        if selector_validation.get("status") != "passed":
            continue
        try:
            detected_count = int(group.get("detected_record_count") or 0)
        except (TypeError, ValueError):
            continue
        if detected_count < 2:
            continue

        titles: List[str] = []
        hrefs: List[str] = []
        records_with_dates = 0
        for record in group.get("records") or []:
            fragment = str(record.get("html") or "")
            if not fragment:
                continue
            try:
                soup = BeautifulSoup(fragment, "lxml")
            except Exception:
                continue
            try:
                record_titles: List[str] = []
                record_hrefs: List[str] = []
                for anchor in soup.find_all("a", href=True):
                    href = str(anchor.get("href") or "").strip()
                    title = " ".join(anchor.get_text(" ", strip=True).split())
                    if _is_detail_href(href) and _is_meaningful_title(title):
                        record_titles.append(title)
                        record_hrefs.append(href)
                if record_titles and record_hrefs:
                    titles.append(max(record_titles, key=len))
                    hrefs.append(record_hrefs[record_titles.index(titles[-1])])
                text = " ".join(soup.get_text(" ", strip=True).split())
                if DATE_TEXT_RE.search(text) or DEADLINE_TEXT_RE.search(text):
                    records_with_dates += 1
            finally:
                soup.decompose()

        unique_titles = list(dict.fromkeys(titles))
        unique_hrefs = list(dict.fromkeys(hrefs))
        # Require two independently navigable records. This keeps repeated
        # filter tabs, labels, and menu clusters from becoming content lists.
        if len(unique_titles) < 2 or len(unique_hrefs) < 2:
            continue

        has_dates = records_with_dates >= 2
        has_notice_terms = any(term in lowered_body for term in NOTICE_TERMS)
        analysis = {
            "data_key_hits": ["date", "list", "title"] if has_dates else ["list", "title"],
            "semantic_record_count": detected_count,
            "title_date_pair_count": records_with_dates,
            "has_repeated_records": True,
            "has_notice_terms": has_notice_terms,
            "semantic_sample": " | ".join(unique_titles[:4])[:400],
            "analysis_kind": "html_structural",
        }
        score = detected_count * 10 + (10 if has_dates else 0) + (
            5 if has_notice_terms else 0
        )
        if best is None or score > best[0]:
            best = (score, analysis)
    return best[1] if best is not None else None


def _embedded_path_key(path: Tuple[str, ...]) -> str:
    return "$" + "".join(path)


def discover_embedded_document_views(value: Any) -> List[Dict[str, Any]]:
    """Return bounded HTML/JSON documents serialized inside structured data."""
    html_groups: Dict[Tuple[str, ...], List[str]] = defaultdict(list)
    json_groups: Dict[Tuple[str, ...], List[Any]] = defaultdict(list)
    total_chars = 0

    def walk(
        node: Any,
        path: Tuple[str, ...],
        *,
        container_depth: int,
        decode_depth: int,
    ) -> None:
        nonlocal total_chars
        if container_depth > 20 or total_chars >= EMBEDDED_DOCUMENT_MAX_TOTAL_CHARS:
            return
        if isinstance(node, dict):
            for key, child in node.items():
                token = str(key)
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", token):
                    child_path = (*path, f".{token}")
                else:
                    child_path = (*path, f"[{json.dumps(token, ensure_ascii=False)}]")
                walk(
                    child,
                    child_path,
                    container_depth=container_depth + 1,
                    decode_depth=decode_depth,
                )
            return
        if isinstance(node, list):
            for child in node:
                walk(
                    child,
                    (*path, "[*]"),
                    container_depth=container_depth + 1,
                    decode_depth=decode_depth,
                )
            return
        if not isinstance(node, str):
            return

        compact = node.strip()
        if not (80 <= len(compact) <= EMBEDDED_DOCUMENT_MAX_STRING_CHARS):
            return
        remaining = EMBEDDED_DOCUMENT_MAX_TOTAL_CHARS - total_chars
        if len(compact) > remaining:
            return

        if compact.startswith("<") and len(HTML_TAG_RE.findall(compact[:20_000])) >= 2:
            html_groups[path].append(compact)
            total_chars += len(compact)
            return

        if (
            decode_depth < EMBEDDED_DOCUMENT_MAX_DECODE_DEPTH
            and compact[:1] in {"{", "["}
        ):
            try:
                decoded = json.loads(compact)
            except (TypeError, ValueError):
                return
            if not isinstance(decoded, (dict, list)):
                return
            json_groups[path].append(decoded)
            total_chars += len(compact)
            walk(
                decoded,
                (*path, "::$json"),
                container_depth=container_depth + 1,
                decode_depth=decode_depth + 1,
            )

    walk(value, (), container_depth=0, decode_depth=0)
    views: List[Dict[str, Any]] = []
    seen_payloads: Set[Tuple[str, str]] = set()
    for path, fragments in html_groups.items():
        content = "\n".join(fragments)
        dedupe_key = ("html", content)
        if dedupe_key in seen_payloads:
            continue
        seen_payloads.add(dedupe_key)
        views.append(
            {
                "kind": "html",
                "path": _embedded_path_key(path),
                "content": content,
                "fragment_count": len(fragments),
            }
        )
    for path, payloads in json_groups.items():
        payload = payloads[0] if len(payloads) == 1 else payloads
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        dedupe_key = ("json", content)
        if dedupe_key in seen_payloads:
            continue
        seen_payloads.add(dedupe_key)
        views.append(
            {
                "kind": "json",
                "path": _embedded_path_key(path),
                "content": content,
                "fragment_count": len(payloads),
            }
        )
    return views[:EMBEDDED_DOCUMENT_MAX_VIEWS]


def find_best_embedded_document_view(
    value: Any,
    *,
    embedded_depth: int = 0,
) -> Optional[Dict[str, Any]]:
    """Find a semantic child document without weakening the root rules."""
    if embedded_depth >= EMBEDDED_DOCUMENT_MAX_DECODE_DEPTH:
        return None
    best: Optional[Tuple[int, Dict[str, Any]]] = None
    for view in discover_embedded_document_views(value):
        kind = view["kind"]
        analysis = analyze_candidate_body(
            view["content"],
            body_shape="html" if kind == "html" else "json_object",
            content_type="text/html" if kind == "html" else "application/json",
            _embedded_depth=embedded_depth + 1,
        )
        has_semantic_list = (
            analysis["has_repeated_records"]
            and "title" in analysis["data_key_hits"]
            and (
                "date" in analysis["data_key_hits"]
                or "list" in analysis["data_key_hits"]
                or analysis["has_notice_terms"]
            )
        )
        if not has_semantic_list:
            continue
        enriched = {
            **view,
            "analysis": {
                **analysis,
                "analysis_kind": f"embedded_{kind}",
                "embedded_analysis_kind": analysis["analysis_kind"],
                "embedded_path": view["path"],
            },
        }
        score = int(analysis["semantic_record_count"]) * 10
        score += 5 if "date" in analysis["data_key_hits"] else 0
        score += 3 if analysis["has_notice_terms"] else 0
        if best is None or score > best[0]:
            best = (score, enriched)
    return best[1] if best is not None else None


def _analyze_youtube_community_html(body_text: str) -> Optional[Dict[str, Any]]:
    initial_data = extract_yt_initial_data(body_text)
    if initial_data is None:
        return None

    posts = []
    for post in iter_youtube_community_posts(initial_data):
        content_runs = post.get("contentText", {}).get("runs", [])
        title = "".join(
            str(run.get("text") or "")
            for run in content_runs
            if isinstance(run, dict)
        ).strip()
        if not title:
            continue
        posts.append(
            {
                "title": title,
                "date": post.get("publishedTimeText") or {},
                "url": (
                    f"https://www.youtube.com/post/{post.get('postId')}"
                    if post.get("postId")
                    else ""
                ),
            }
        )

    record_count = len(posts)
    if record_count < 1:
        return None
    return {
        "data_key_hits": ["date", "list", "title"],
        "semantic_record_count": record_count,
        "title_date_pair_count": sum(bool(post["date"]) for post in posts),
        "has_repeated_records": record_count >= 2,
        "has_notice_terms": True,
        "semantic_sample": _semantic_sample(posts, body_text),
        "analysis_kind": "youtube_yt_initial_data",
    }


def _analyze_embedded_data_html(body_text: str) -> Optional[Dict[str, Any]]:
    """Fall back to conservative hydration JSON for CSR pages.

    Some Next.js pages render only a loading shell server-side and fetch the
    actual list client-side, but still embed the initial payload in
    ``__NEXT_DATA__`` (e.g. dev-event.vercel.app). The visible-DOM analyzer
    above finds no repeated records on these pages even though the data is
    already present in the response, so retry against that embedded JSON
    using the same structured-data walk used for JSON candidates.
    """
    try:
        soup = BeautifulSoup(body_text or "", "lxml")
    except Exception:
        return None
    try:
        next_data = extract_next_data(soup)
        application_json = (
            extract_embedded_json_data(soup) if not next_data else None
        )
        javascript_json = (
            extract_javascript_hydration_data(soup)
            if not next_data and not application_json
            else None
        )
        embedded_data = next_data or application_json or javascript_json
    finally:
        soup.decompose()
    if not embedded_data:
        return None

    key_hits, record_count, title_date_pairs, records, string_values = _walk_structured_data(
        embedded_data
    )
    if record_count < 2:
        return None
    combined_strings = " ".join(string_values).lower()
    return {
        "data_key_hits": sorted(key_hits),
        "semantic_record_count": record_count,
        "title_date_pair_count": title_date_pairs,
        "has_repeated_records": True,
        "has_notice_terms": any(term in combined_strings for term in NOTICE_TERMS),
        "semantic_sample": _semantic_sample(records, body_text),
        "analysis_kind": (
            "next_data"
            if next_data
            else "embedded_json"
            if application_json
            else "javascript_hydration"
        ),
    }


def analyze_candidate_body(
    body_text: str,
    *,
    body_shape: str = "",
    content_type: str = "",
    _embedded_depth: int = 0,
) -> Dict[str, Any]:
    """응답의 실제 구조를 분석하여 목록 데이터 증거를 반환한다."""
    structured = _parse_structured_body(body_text, body_shape)
    if structured is not None:
        key_hits, record_count, title_date_pairs, records, string_values = _walk_structured_data(structured)
        combined_strings = " ".join(string_values).lower()
        has_notice_terms = any(term in combined_strings for term in NOTICE_TERMS)
        native_analysis = {
            "data_key_hits": sorted(key_hits),
            "semantic_record_count": record_count,
            "title_date_pair_count": title_date_pairs,
            "has_repeated_records": record_count >= 2,
            "has_notice_terms": has_notice_terms,
            "semantic_sample": _semantic_sample(records, body_text),
            "analysis_kind": "structured",
        }
        if native_analysis["has_repeated_records"]:
            return native_analysis
        embedded_view = find_best_embedded_document_view(
            structured,
            embedded_depth=_embedded_depth,
        )
        if embedded_view is not None:
            return embedded_view["analysis"]
        return native_analysis

    is_html = body_shape == "html" or "html" in (content_type or "").lower()
    if is_html:
        youtube_analysis = _analyze_youtube_community_html(body_text)
        if youtube_analysis is not None:
            return youtube_analysis

        parser = _VisibleHTMLAnalyzer()
        try:
            parser.feed(body_text or "")
            parser.close()
        except Exception:
            pass

        visible_text = " ".join(parser.visible_parts)
        meaningful_titles = [
            text
            for text in (parser.heading_texts + parser.anchor_texts)
            if _is_meaningful_title(text)
        ]
        dated_records = [
            record
            for record in parser.record_candidates
            if record.get("title") and record.get("date_count", 0) >= 1
        ]
        dated_groups: Dict[Tuple[str, Tuple[str, ...]], List[str]] = {}
        for record in dated_records:
            titles = dated_groups.setdefault(record["signature"], [])
            titles.append(record["title"])
        dated_titles = max(
            dated_groups.values(),
            key=len,
            default=[],
        )
        undated_groups: Dict[Tuple[str, Tuple[str, ...]], List[str]] = {}
        for record in parser.record_candidates:
            if not record.get("title") or record.get("has_date"):
                continue
            titles = undated_groups.setdefault(record["signature"], [])
            titles.append(record["title"])
        undated_titles = max(
            undated_groups.values(),
            key=len,
            default=[],
        )
        date_count = max(
            len(DATE_TEXT_RE.findall(visible_text)),
            len(parser.machine_dates),
            len(DEADLINE_TEXT_RE.findall(visible_text)),
        )
        grouped_article_titles = list(
            dict.fromkeys(
                record["title"]
                for record in parser.record_candidates
                if record.get("title") and record.get("container_tag") == "article"
            )
        )
        # 우선순위는 레코드 내부에서 제목+날짜가 함께 확인된 증거다.
        # 그것이 부족한 경우에만, 전역 날짜 증거와 반복 article 구조를 함께
        # 요구하여 날짜 그룹형 타임라인을 목록으로 인정한다.
        selected_records_have_dates = False
        if len(dated_titles) >= 2 and len(dated_titles) >= len(undated_titles):
            localized_titles = dated_titles
            selected_records_have_dates = True
        elif parser.machine_dates and len(grouped_article_titles) >= 2:
            localized_titles = grouped_article_titles
            selected_records_have_dates = True
        elif len(undated_titles) >= 2:
            localized_titles = undated_titles
        else:
            localized_titles = dated_titles
            selected_records_have_dates = bool(dated_titles)
        record_count = len(localized_titles)
        repeated = record_count >= 2
        key_hits: Set[str] = set()
        if meaningful_titles:
            key_hits.add("title")
        if selected_records_have_dates:
            key_hits.add("date")
        if repeated:
            key_hits.add("list")

        # A Next.js page can render only the first visible page of a list
        # while __NEXT_DATA__ embeds the full underlying dataset (e.g. a
        # complete announcement archive vs. ~12 rendered cards). Prefer
        # whichever source has the larger genuinely-repeated count so the
        # reference used for later over-extraction checks reflects the
        # real data volume, not just what got server-rendered.
        next_data_analysis = _analyze_embedded_data_html(body_text)
        if next_data_analysis is not None and (
            not repeated
            or next_data_analysis["semantic_record_count"] > record_count
        ):
            return next_data_analysis

        if not repeated:
            structural_analysis = _analyze_structural_html_fallback(body_text)
            if structural_analysis is not None:
                return structural_analysis

        sample_text = " | ".join((localized_titles or meaningful_titles)[:4])
        return {
            "data_key_hits": sorted(key_hits),
            "semantic_record_count": record_count,
            "title_date_pair_count": record_count if selected_records_have_dates else 0,
            "has_repeated_records": repeated,
            "has_notice_terms": any(term in visible_text.lower() for term in NOTICE_TERMS),
            "semantic_sample": (sample_text or visible_text)[:400],
            "analysis_kind": "html",
        }

    return {
        "data_key_hits": [],
        "semantic_record_count": 0,
        "title_date_pair_count": 0,
        "has_repeated_records": False,
        "has_notice_terms": False,
        "semantic_sample": " ".join((body_text or "").split())[:400],
        "analysis_kind": "other",
    }
