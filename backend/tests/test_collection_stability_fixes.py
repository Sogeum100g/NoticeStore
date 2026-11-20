"""Regressions found by the 1,000-site no-AI stability run (2026-11-19).

See docs/사이트_수집_안정성_테스트_2026-11-19.md section 6.
"""

import unittest

from bs4 import BeautifulSoup

from dataController.scraper.extraction.deterministic import (
    extract_notices_deterministically,
)
from dataController.scraper.extraction.deterministic.html import (
    _meaningful_anchor,
    html_detail_url,
)
from dataController.scraper.extraction.deterministic.models import ExtractionResult
from dataController.scraper.extraction.rules.adapter import (
    _choose_selector,
    _date_rule,
    _text_value,
    build_rule_based_candidate,
)
from dataController.scraper.extraction.rules.contracts import ExtractorRuleV1
from dataController.scraper.extraction.rules.executor import (
    RuleExecutionEvidence,
    RuleExecutionResult,
    execute_extractor_rule,
)
from dataController.scraper.extraction.rules.hard_gate import (
    build_result_evaluation_request,
    validate_rule_execution,
)
from dataController.selector.candidate_collector import _is_trash_request


TRASH = ["ping", "opera", "collect", "static", "analytics", "_build/template"]


class HtmlDetailUrlFallbackTests(unittest.TestCase):
    def test_unresolved_fragment_href_does_not_raise(self):
        # Used to raise NameError: _safe_detail_url was dropped in 514547b.
        # A fragment href that the navigation resolver treats as a placeholder
        # but html_detail_url does not falls through to the plain-href path.
        anchor = BeautifulSoup('<a href="#view">공지</a>', "lxml").a
        url = html_detail_url("https://x.go.kr/bbs/list.do", anchor, None)
        self.assertEqual(url, "https://x.go.kr/bbs/list.do#view")

    def test_plain_href_rejects_non_http_scheme(self):
        anchor = BeautifulSoup('<a href="#view">공지</a>', "lxml").a
        self.assertIsNone(html_detail_url("ftp://x.go.kr/list", anchor, None))


class OverlongTitleTests(unittest.TestCase):
    def _execution(self, title):
        notices = [
            {"title": f"{title} {i}", "author": None, "published_at": "2026-11-19",
             "detail_url": f"https://x.go.kr/view?id={i}", "external_id": None}
            for i in range(4)
        ]
        evidence = [
            RuleExecutionEvidence(
                record_index=i, evidence_id=f"r{i}", source_type="html",
                record_tag="tr", record_attributes={}, visible_text=title[:1000],
                field_values={"title": title[:1000]},
            )
            for i in range(4)
        ]
        return RuleExecutionResult(
            status="success", source_record_count=4, notices=notices,
            evidence=evidence, rejected_evidence=[], rejected_record_count=0,
        )

    def _rule(self):
        return ExtractorRuleV1.model_validate({
            "version": 1, "source_type": "html", "record_selector": "tr",
            "fields": {"title": {"kind": "html", "selector": "td", "source": "text"}},
            "evidence_ids": ["e1"],
        })

    def test_title_longer_than_evaluator_contract_is_rejected(self):
        gate = validate_rule_execution(self._execution("가" * 1001), rule=self._rule())
        self.assertFalse(gate.passed)
        self.assertIn("OVERLONG_TITLES", gate.reason_codes)

    def test_normal_titles_still_pass(self):
        gate = validate_rule_execution(self._execution("정상 공지 제목"), rule=self._rule())
        self.assertTrue(gate.passed, gate.reason_codes)

    def test_evaluation_request_clips_instead_of_raising(self):
        execution = self._execution("정상 공지 제목")
        execution.notices[0]["author"] = "작" * 600
        gate = validate_rule_execution(execution, rule=self._rule())
        request = build_result_evaluation_request(
            target_url="https://x.go.kr/list", source_url="https://x.go.kr/list",
            rule=self._rule(), execution=execution, hard_gate=gate,
        )
        self.assertTrue(all(len(s.author or "") <= 500 for s in request.samples))


class TrashKeywordTests(unittest.TestCase):
    def check(self, url, target, resource_type="xhr"):
        return _is_trash_request(url, resource_type=resource_type,
                                 target_hostname=target, keywords=TRASH)

    def test_target_hostname_never_matches(self):
        self.assertFalse(self.check("https://www.gocamping.or.kr/zboard/list.do", "www.gocamping.or.kr", "document"))
        self.assertFalse(self.check("https://www.nationalopera.org/api/notice", "www.nationalopera.org"))

    def test_target_document_is_always_kept(self):
        self.assertFalse(self.check("https://www.koreanfolk.co.kr/static/notice", "www.koreanfolk.co.kr", "document"))

    def test_same_site_paths_match_whole_tokens_only(self):
        self.assertFalse(self.check("https://nieuws.kuleuven.be/en/collections/policy-news", "nieuws.kuleuven.be"))
        self.assertFalse(self.check("https://www.koreanfolk.co.kr/operation/notice", "www.koreanfolk.co.kr"))
        self.assertTrue(self.check("https://www.example.com/collect?v=2", "www.example.com"))
        self.assertTrue(self.check("https://www.example.com/_build/template/x.json", "www.example.com"))

    def test_third_party_noise_still_dropped(self):
        self.assertTrue(self.check("https://www.google-analytics.com/g/collect?v=2", "www.gocamping.or.kr"))
        self.assertTrue(self.check("https://cdn.example.net/static/app.json", "www.gocamping.or.kr"))


CARD_LIST = """
<html><body><ul id="bbs">
{items}
</ul></body></html>
"""
CARD_ITEM = """
<li>
 <div class="webzineImg"><a href="read.php?bn=10&num={n}"><img src="/i/{n}.gif" alt=""></a></div>
 <div class="webzineCont">
  <h4 class="title"><a href="read.php?bn=10&num={n}">요리 레시피 공지 {n}번</a></h4>
  <p>본문 요약 {n}</p>
  <div class="wauth"><span class="user_function"><a rel="1">82cook</a></span> |
   <span class="numbers">2026.08.{d:02d}</span></div>
 </div>
</li>
"""


class AdapterTitleSelectorTests(unittest.TestCase):
    def test_card_with_leading_thumbnail_link_keeps_titles(self):
        html = CARD_LIST.format(items="".join(CARD_ITEM.format(n=100 + i, d=i + 1) for i in range(6)))
        base = "https://www.82cook.com/entiz/enti.php?bn=10"
        det = extract_notices_deterministically(html, content_type="text/html", base_url=base, extractor_config=None)
        self.assertEqual(det.status, "success")
        rule = build_rule_based_candidate(html, det)
        self.assertIsNotNone(rule)
        execution = execute_extractor_rule(html, rule=rule, base_url=base)
        self.assertEqual(len(execution.notices), 6, rule.model_dump(exclude_none=True))
        self.assertTrue(all(n["title"].startswith("요리 레시피 공지") for n in execution.notices))

    def test_parent_qualified_selector_only_wins_when_it_generalizes(self):
        # Only the first record has a leading thumbnail link; a selector
        # qualified for that record must not replace the one that matches
        # every other record (gradle.org regression in the second run).
        html = (
            '<ul><li><a href="/t">img</a><div class="pin"><a href="/n/0">공지 0</a></div></li>'
            + "".join(f'<li><a href="/n/{i}">공지 {i}</a></li>' for i in range(1, 6))
            + "</ul>"
        )
        soup = BeautifulSoup(html, "lxml")
        records = soup.select("li")
        title_tag = records[0].select_one("div.pin > a")
        titles = {f"공지 {i}" for i in range(6)}
        self.assertEqual(
            _choose_selector(title_tag, records[0], records, _text_value, titles), "a"
        )

    def test_date_span_after_badge_span_is_parent_qualified(self):
        # PUB-007/PUB-031 style rows: a "new" badge <span> precedes the date
        # <span>, so a bare "span" selector reads the badge in every row.
        rows = "".join(
            f'<tr><td class="t"><a href="/n/{i}">공지 {i}</a><span>new</span></td>'
            f'<td class="date"><span>2026-11-{i + 1:02d}</span></td></tr>'
            for i in range(5)
        )
        soup = BeautifulSoup(f"<table>{rows}</table>", "lxml")
        records = soup.select("tr")
        dates = {f"2026-11-{i + 1:02d}" for i in range(5)}
        rule = _date_rule(records[0], "2026-11-01", records, dates)
        self.assertEqual(rule["selector"], "td.date > span")


ATTACHMENT_ROW = (
    '<tr><td class="num">{n}</td>'
    '<td class="subject"><a href="view.do?pst_sn={n}">{title}</a></td>'
    '<td><a href="process.file.do?TP=zip&pst_sn={n}"><span class="skip">'
    '첨부파일 다운로드({title})</span></a></td>'
    '<td class="text-nowrap">2026-11-{d:02d}</td></tr>'
)


class AttachmentTitleTests(unittest.TestCase):
    def test_attachment_link_is_not_the_title(self):
        # snart.or.kr (CULT-027): the hidden "첨부파일 다운로드(<title>)" text
        # made the attachment link longer than the real title link.
        rows = "".join(
            ATTACHMENT_ROW.format(n=10 + i, title=f"정기대관 공고 {i}", d=i + 1)
            for i in range(6)
        )
        html = f"<html><body><table><tbody>{rows}</tbody></table></body></html>"
        base = "https://www.example.or.kr/main/pst/list.do"
        det = extract_notices_deterministically(
            html, content_type="text/html", base_url=base, extractor_config=None
        )
        self.assertEqual(det.status, "success")
        self.assertEqual(
            [n["title"] for n in det.notices], [f"정기대관 공고 {i}" for i in range(6)]
        )
        self.assertTrue(all("view.do" in n["detail_url"] for n in det.notices))

    def test_row_with_only_a_file_link_still_uses_it(self):
        anchor_html = '<li><a class="btn-file" href="/FileDown.do?id=1">2026 사업 공고문.hwpx</a></li>'
        record = BeautifulSoup(anchor_html, "lxml").li
        self.assertIs(_meaningful_anchor(record), record.a)


DATED_ROW = (
    '<tr><td class="subject"><a href="view.do?no={n}">공지 {n}번 안내</a></td>'
    '<td class="date">{date}</td></tr>'
)


class FirstUndatedNoticeTests(unittest.TestCase):
    def test_date_rule_is_learned_from_a_later_dated_notice(self):
        # skku/ssu/jbnu: the newest row had no parseable date, so the rule
        # omitted published_at and failed FIELD_COVERAGE_REGRESSION_PUBLISHED_AT.
        dates = ["14:20"] + [f"2026-11-{i:02d}" for i in range(1, 7)]
        rows = "".join(DATED_ROW.format(n=100 + i, date=d) for i, d in enumerate(dates))
        html = f'<html><body><table class="board"><tbody>{rows}</tbody></table></body></html>'
        base = "https://www.example.ac.kr/notice"
        notices = [
            {
                "title": f"공지 {100 + i}번 안내",
                "detail_url": f"{base}/view.do?no={100 + i}",
                "published_at": None if i == 0 else d,
            }
            for i, d in enumerate(dates)
        ]
        det = ExtractionResult(
            "success", notices,
            {"version": 1, "source_type": "html", "record_css": "table.board > tbody > tr"},
            None, 1.0, None,
        )
        rule = build_rule_based_candidate(html, det)
        self.assertIsNotNone(rule)
        self.assertIsNotNone(rule.fields.published_at, rule.model_dump(exclude_none=True))
        execution = execute_extractor_rule(html, rule=rule, base_url=base)
        self.assertEqual(
            [n.get("published_at") for n in execution.notices][1:], dates[1:]
        )

    def test_sparsely_dated_list_keeps_omitting_the_date(self):
        # DEPT-001: only 1 of 5 rows carries a date. The gate does not require
        # published_at there, and a rule learned from that row fails the rest.
        rows = "".join(
            DATED_ROW.format(n=200 + i, date="2026-11-03" if i == 2 else "")
            for i in range(5)
        )
        html = f'<html><body><table class="board"><tbody>{rows}</tbody></table></body></html>'
        notices = [
            {"title": f"공지 {200 + i}번 안내", "published_at": "2026-11-03" if i == 2 else None}
            for i in range(5)
        ]
        det = ExtractionResult(
            "success", notices,
            {"version": 1, "source_type": "html", "record_css": "table.board > tbody > tr"},
            None, 1.0, None,
        )
        rule = build_rule_based_candidate(html, det)
        self.assertIsNotNone(rule)
        self.assertIsNone(rule.fields.published_at)


class TitleNormalizationTests(unittest.TestCase):
    def test_title_with_ellipsis_still_converts(self):
        # zdnet (NEWS-005): the extractor NFKC-normalizes "…" to "...", which
        # the adapter's whitespace-only comparison could not find again.
        items = "".join(
            f'<div class="newsPost"><a href="/view/?no={i}"><h3>기사 {i}…속보</h3></a>'
            f'<p class="byline"><span>2026.11.{i + 1:02d}</span></p></div>'
            for i in range(5)
        )
        html = f'<html><body><div class="news_box">{items}</div></body></html>'
        notices = [{"title": f"기사 {i}...속보", "published_at": f"2026-11-{i + 1:02d}",
                    "detail_url": f"https://x.co.kr/view/?no={i}"} for i in range(5)]
        det = ExtractionResult(
            "success", notices,
            {"version": 1, "source_type": "html", "record_css": "div.news_box > div.newsPost"},
            None, 1.0, None,
        )
        self.assertIsNotNone(build_rule_based_candidate(html, det))


if __name__ == "__main__":
    unittest.main()
