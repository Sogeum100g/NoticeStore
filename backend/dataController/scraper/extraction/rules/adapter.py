"""Convert successful legacy deterministic discoveries into Rule V1 candidates."""

from __future__ import annotations

import re
from typing import Any, Dict, Optional
from urllib.parse import quote, urlsplit

import soupsieve
from bs4 import BeautifulSoup, NavigableString, Tag

from dataController.scraper.extraction.deterministic.common import (
    NUMERIC_PATH_SEGMENT_RE,
    normalize_date,
    normalize_text,
)
from dataController.scraper.extraction.deterministic.html import (
    onclick_navigation_values,
)
from dataController.scraper.extraction.deterministic.models import ExtractionResult
from dataController.scraper.extraction.rules.contracts import ExtractorRuleV1
from dataController.scraper.extraction.rules.hard_gate import HardGatePolicy
from dataController.scraper.navigation.html import is_placeholder_navigation


_JSON_KEY_RE = re.compile(r"^[A-Za-z_가-힣][A-Za-z0-9_가-힣-]*$")
_JSON_KEY_PATH_RE = re.compile(
    r"^[A-Za-z_가-힣][A-Za-z0-9_가-힣-]*(?:\.[A-Za-z_가-힣][A-Za-z0-9_가-힣-]*)*$"
)
_SAFE_DATA_ATTRIBUTE_RE = re.compile(r"^data-[a-z0-9][a-z0-9_-]*$")


def _detail_url_template(result: ExtractionResult) -> Optional[str]:
    """Infer one stable URL template from deterministic notice results.

    Two matching records are required so a coincidental substring in one URL
    cannot become an active declarative rule.
    """
    templates = []
    for notice in result.notices[:20]:
        detail_url = str(notice.get("detail_url") or "").strip()
        external_id = str(notice.get("external_id") or "").strip()
        if not detail_url or not external_id:
            continue
        if urlsplit(detail_url).scheme.casefold() not in {"http", "https"}:
            continue

        template = None
        for token in dict.fromkeys((external_id, quote(external_id, safe=""))):
            if token and token in detail_url:
                template = detail_url.replace(token, "{external_id}", 1)
                break
        if template is not None:
            templates.append(template)

    if len(templates) < 2 or len(set(templates)) != 1:
        return None
    return templates[0]


def _json_candidate(result: ExtractionResult) -> Optional[ExtractorRuleV1]:
    config = result.extractor_config or {}
    records_path = config.get("records_path")
    mappings = config.get("fields") or {}
    title_key = mappings.get("title")
    if not records_path or not title_key or not _JSON_KEY_PATH_RE.fullmatch(title_key):
        return None

    fields: Dict[str, Dict[str, Any]] = {}
    for output_name in (
        "title",
        "author",
        "published_at",
        "detail_url",
        "external_id",
    ):
        source_key = mappings.get(output_name)
        if not source_key or not _JSON_KEY_PATH_RE.fullmatch(source_key):
            continue
        transforms = ["normalize_space"]
        if output_name == "published_at":
            transforms.append("date")
        elif output_name == "detail_url":
            transforms.append("urljoin")
        fields[output_name] = {
            "kind": "json",
            "path": f"$.{source_key}",
            "transforms": transforms,
        }

    if "detail_url" not in fields:
        external_id_key = mappings.get("external_id")
        detail_template = _detail_url_template(result)
        if (
            detail_template
            and external_id_key
            and _JSON_KEY_RE.fullmatch(external_id_key)
        ):
            fields["detail_url"] = {
                "kind": "json",
                "template": detail_template,
                "template_fields": {"external_id": f"$.{external_id_key}"},
                "transforms": [],
            }

    return ExtractorRuleV1.model_validate(
        {
            "version": 1,
            "source_type": "json",
            "records_path": records_path,
            "fields": fields,
            "evidence_ids": ["legacy-deterministic-json"],
        }
    )


def _normalized(value: Any) -> str:
    # Same normalization as the deterministic extractor (NFKC + whitespace),
    # otherwise a title containing "…" never matches its extracted "...".
    return normalize_text(value)


def _hard_gate_expects_field(present: int, total: int) -> bool:
    """Whether hard gate rejects a rule that omits a field the baseline has."""
    policy = HardGatePolicy()
    return (
        present >= policy.min_baseline_field_count
        and total > 0
        and present / total >= policy.min_baseline_field_coverage
    )


def _local_selectors(tag: Tag) -> list[str]:
    candidates = []
    tag_name = tag.name or "*"
    if tag.get("id"):
        candidates.append(f"{tag_name}#{soupsieve.escape(str(tag['id']))}")
    classes = [str(value) for value in tag.get("class", []) if value]
    class_suffix = "".join(f".{soupsieve.escape(value)}" for value in classes[:3])
    if classes:
        candidates.append(tag_name + class_suffix)
    same_name_siblings = [
        sibling
        for sibling in tag.parent.find_all(tag_name, recursive=False)
    ]
    if len(same_name_siblings) > 1:
        position = same_name_siblings.index(tag) + 1
        # A shared class alone (e.g. several sibling <span class="list">
        # label/value pairs) is often not unique within the record, and a
        # bare nth-of-type alone can match an unrelated tag elsewhere in the
        # record whose own parent happens to share that position. Combining
        # both narrows to elements that are simultaneously "this class" and
        # "this position among same-name siblings", which is unique far more
        # often than either alone.
        if classes:
            candidates.append(f"{tag_name}{class_suffix}:nth-of-type({position})")
        candidates.append(f"{tag_name}:nth-of-type({position})")
    candidates.append(tag_name)
    return candidates


def _first_reaching(record: Tag, candidates: list[str], tag: Tag) -> Optional[str]:
    for candidate in candidates:
        try:
            if record.select_one(candidate) is tag:
                return candidate
        except Exception:
            continue
    return None


def _unverified_fallback(candidates: list[str]) -> str:
    return candidates[-2] if len(candidates) > 1 else candidates[-1]


def _local_selector(tag: Tag, record: Tag) -> str:
    """Selector from the tag alone; may pick another element in ``record``."""
    if tag is record:
        return ":scope"
    candidates = _local_selectors(tag)
    return _first_reaching(record, candidates, tag) or _unverified_fallback(
        candidates
    )


def _selector_for_tag(tag: Tag, record: Tag) -> str:
    if tag is record:
        return ":scope"
    candidates = _local_selectors(tag)
    found = _first_reaching(record, candidates, tag)
    if found:
        return found
    # No local selector reaches this tag first (e.g. a card whose thumbnail
    # <a> precedes the title <a> inside <h4 class="title">, or a date <span>
    # after a view-count <span>). Qualify with the parent chain instead of
    # returning a selector that picks a different element.
    parent = tag.parent
    if parent is not None and parent is not record:
        parent_selector = _selector_for_tag(parent, record)
        found = _first_reaching(
            record,
            [f"{parent_selector} > {candidate}" for candidate in candidates],
            tag,
        )
        if found:
            return found
    return _unverified_fallback(candidates)


def _agreement(records: list, selector: str, read, expected: set) -> int:
    """Records whose ``selector`` value is one of the deterministic values."""
    hits = 0
    for record in records:
        try:
            tag = record.select_one(selector)
        except Exception:
            return 0
        if tag is not None and read(tag) in expected:
            hits += 1
    return hits


def _choose_selector(tag: Tag, record: Tag, records: list, read, expected: set) -> str:
    # The parent-qualified selector is exact for the sample record but can be
    # too positional for the others (gradle.org: 30/67 vs 67/67). Keep the
    # local selector when it agrees with more deterministic values overall.
    precise = _selector_for_tag(tag, record)
    local = _local_selector(tag, record)
    if precise == local or not expected:
        return precise
    sample = records[:50]
    if _agreement(sample, local, read, expected) > _agreement(
        sample, precise, read, expected
    ):
        return local
    return precise


def _text_value(tag: Tag) -> str:
    return _normalized(tag.get_text(" ", strip=True))


def _expected(notices: list, field: str) -> set:
    values = {_normalized(notice.get(field)) for notice in notices}
    values.discard("")
    return values


def _text_tag(record: Tag, expected: str) -> Optional[Tag]:
    normalized_expected = _normalized(expected)
    if not normalized_expected:
        return None
    matches = []
    for tag in record.find_all(True):
        full_text = _normalized(tag.get_text(" ", strip=True))
        direct_text = _normalized(
            " ".join(
                str(child)
                for child in tag.children
                if isinstance(child, NavigableString)
            )
        )
        if full_text == normalized_expected or direct_text == normalized_expected:
            matches.append(tag)
    if not matches:
        return None
    priority = {"a": 0, "h1": 1, "h2": 1, "h3": 1, "h4": 1, "td": 2}
    return min(matches, key=lambda tag: (priority.get(tag.name, 5), len(str(tag))))


def _title_exclude_selectors(title_tag: Tag, expected: str) -> list[str]:
    full_text = _normalized(title_tag.get_text(" ", strip=True))
    direct_text = _normalized(
        " ".join(
            str(child)
            for child in title_tag.children
            if isinstance(child, NavigableString)
        )
    )
    if full_text == _normalized(expected) or direct_text != _normalized(expected):
        return []
    return [
        _selector_for_tag(child, title_tag)
        for child in title_tag.find_all(True, recursive=False)
        if _normalized(child.get_text(" ", strip=True))
    ][:5]


def _date_rule(
    record: Tag,
    expected: str,
    records: Optional[list] = None,
    dates: Optional[set] = None,
) -> Optional[Dict[str, Any]]:
    if not expected:
        return None
    records = records or [record]
    dates = dates or {expected}
    for tag in [record, *record.find_all(True)]:
        for attribute in ("datetime", "title", "data-date", "data-datetime"):
            value = tag.get(attribute)
            if value and normalize_date(value) == expected:
                return {
                    "kind": "html",
                    "selector": _choose_selector(
                        tag,
                        record,
                        records,
                        lambda item, name=attribute: normalize_date(
                            item.get(name) or ""
                        ),
                        dates,
                    ),
                    "source": "attribute",
                    "attribute": attribute,
                    "transforms": ["strip", "date"],
                }
    text_matches = [
        tag
        for tag in record.find_all(True)
        if normalize_date(tag.get_text(" ", strip=True)) == expected
    ]
    if text_matches:
        # A wrapper tag's full text can coincidentally still parse to the
        # right date (e.g. an <a> that also contains the title and view
        # count). Prefer the smallest matching tag so the rule targets the
        # actual date element instead of the whole record.
        tag = min(text_matches, key=lambda item: len(str(item)))
        return {
            "kind": "html",
            "selector": _choose_selector(
                tag,
                record,
                records,
                lambda item: normalize_date(item.get_text(" ", strip=True)),
                dates,
            ),
            "source": "text",
            "transforms": ["normalize_space", "date"],
        }
    return None


def _html_candidate(raw_data: Any, result: ExtractionResult) -> Optional[ExtractorRuleV1]:
    if not isinstance(raw_data, str) or not result.notices:
        return None
    config = result.extractor_config or {}
    record_selector = config.get("record_css")
    if not record_selector:
        return None

    soup = BeautifulSoup(raw_data, "lxml")
    try:
        records = soup.select(record_selector)
        if not records:
            return None
        first_notice = result.notices[0]
        first_record = None
        title_tag = None
        for record in records[:50]:
            matched = _text_tag(record, first_notice.get("title") or "")
            if matched is not None:
                first_record, title_tag = record, matched
                break
        if first_record is None or title_tag is None:
            return None

        title_selector = _choose_selector(
            title_tag,
            first_record,
            records,
            _text_value,
            _expected(result.notices, "title"),
        )
        fields: Dict[str, Dict[str, Any]] = {
            "title": {
                "kind": "html",
                "selector": title_selector,
                "source": "text",
                "exclude_selectors": _title_exclude_selectors(
                    title_tag,
                    first_notice.get("title") or "",
                ),
                "transforms": ["normalize_space"],
            }
        }

        detail_url = first_notice.get("detail_url")
        if detail_url:
            anchor = (
                title_tag
                if title_tag.name in {"a", "button"}
                else title_tag.find(["a", "button"])
            )
            if anchor is None:
                anchor = title_tag.find_parent(["a", "button"])
            if anchor is not None:
                anchor_selector = (
                    title_selector
                    if anchor is title_tag
                    else _selector_for_tag(anchor, first_record)
                )
                if is_placeholder_navigation(anchor):
                    fields["detail_url"] = {
                        "kind": "html",
                        "selector": anchor_selector,
                        "source": "navigation",
                        "transforms": [],
                    }
                elif anchor.get("href"):
                    fields["detail_url"] = {
                        "kind": "html",
                        "selector": anchor_selector,
                        "source": "attribute",
                        "attribute": "href",
                        "transforms": ["strip", "urljoin"],
                    }

        author = first_notice.get("author")
        author_tag = _text_tag(first_record, author or "")
        if author_tag is not None and author_tag is not title_tag:
            fields["author"] = {
                "kind": "html",
                "selector": _choose_selector(
                    author_tag,
                    first_record,
                    records,
                    _text_value,
                    _expected(result.notices, "author"),
                ),
                "source": "text",
                "transforms": ["normalize_space"],
            }

        dates = _expected(result.notices, "published_at")
        date_field = _date_rule(
            first_record,
            first_notice.get("published_at") or "",
            records,
            dates,
        )
        dated_count = sum(bool(notice.get("published_at")) for notice in result.notices)
        if date_field is None and _hard_gate_expects_field(
            dated_count, len(result.notices)
        ):
            # The newest post is often undated (a time-only or "new" row), so
            # learn the date rule from the first dated notice instead of
            # dropping the field and failing the coverage gate. When only a
            # few rows are dated the gate does not require the field, and a
            # rule learned from one of them would mark the rest invalid.
            for notice in result.notices[1:20]:
                if not notice.get("published_at"):
                    continue
                dated_record = next(
                    (
                        record
                        for record in records[:50]
                        if _text_tag(record, notice.get("title") or "") is not None
                    ),
                    None,
                )
                if dated_record is None:
                    continue
                date_field = _date_rule(
                    dated_record,
                    notice["published_at"],
                    records,
                    dates,
                )
                if date_field:
                    break
        if date_field:
            fields["published_at"] = date_field

        external_id = first_notice.get("external_id")
        if external_id:
            for tag in [first_record, *first_record.find_all(True)]:
                matched_attribute = next(
                    (
                        name
                        for name, value in tag.attrs.items()
                        if _SAFE_DATA_ATTRIBUTE_RE.fullmatch(str(name))
                        and _normalized(value) == _normalized(external_id)
                    ),
                    None,
                )
                if matched_attribute:
                    fields["external_id"] = {
                        "kind": "html",
                        "selector": _selector_for_tag(tag, first_record),
                        "source": "attribute",
                        "attribute": matched_attribute,
                        "transforms": ["strip"],
                    }
                    break
            if "external_id" not in fields:
                for tag in [first_record, *first_record.find_all(True)]:
                    values = onclick_navigation_values(tag)
                    if values and _normalized(values[-1]) == _normalized(external_id):
                        fields["external_id"] = {
                            "kind": "html",
                            "selector": _selector_for_tag(tag, first_record),
                            "source": "onclick_literal",
                            "transforms": ["strip"],
                        }
                        break
            if "external_id" not in fields:
                for tag in first_record.find_all("a", href=True):
                    matches = NUMERIC_PATH_SEGMENT_RE.findall(
                        urlsplit(str(tag["href"])).path
                    )
                    if matches and _normalized(matches[-1]) == _normalized(external_id):
                        fields["external_id"] = {
                            "kind": "html",
                            "selector": _selector_for_tag(tag, first_record),
                            "source": "attribute",
                            "attribute": "href",
                            "transforms": ["path_id"],
                        }
                        break

        return ExtractorRuleV1.model_validate(
            {
                "version": 1,
                "source_type": "html",
                "record_selector": record_selector,
                "fields": fields,
                "evidence_ids": ["legacy-deterministic-html"],
            }
        )
    finally:
        soup.decompose()


def build_rule_based_candidate(
    raw_data: Any,
    result: ExtractionResult,
) -> Optional[ExtractorRuleV1]:
    """Return a strict Rule V1 candidate, or ``None`` when conversion is unsafe."""
    if result.status != "success" or not result.extractor_config:
        return None
    source_type = result.extractor_config.get("source_type")
    try:
        if source_type == "json":
            return _json_candidate(result)
        if source_type == "html":
            return _html_candidate(raw_data, result)
    except (TypeError, ValueError):
        return None
    return None
