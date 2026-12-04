#!/usr/bin/env python3
"""검토를 마친 사이트를 AI API 호출 없이 미리 등록한다.

사람들이 등록할 만한 사이트를 사용자 구독 없이 먼저 활성화해 두면, 나중에
누군가 같은 주소를 구독할 때 저장된 규칙으로 바로 수집하고 AI를 부르지 않는다.

데이터 파일(JSON Lines)의 각 줄은 사이트 하나이고, 검토자가 승인한 추출 규칙의
schema hash(``rule_hash``)를 담는다. 사이트마다 운영 등록과 같은
``run_full_scrape()``를 실행하되 AI 호출 지점만 바꾼다.

- API 후보 선택, Source View 선택, Rule Extractor: 호출하지 않는다. 규칙 기반
  경로로 끝나지 않는 사이트는 등록하지 않는다.
- Result Evaluator: 이번 실행에서 만들어진 규칙이 데이터 파일의 ``rule_hash``나
  ``alt_rule_hashes`` 중 하나와 같을 때만 통과시킨다. 판정 사유에는
  ``MANUAL_REVIEW_MARKER``와 검토 정보를 남겨 AI가 승인한 규칙과 구분한다.

``alt_rule_hashes``는 운영 DB 상태에 따라 규칙이 달라지는 사이트를 위한 값이다.
예를 들어 디시인사이드 갤러리는 운영 DB에 이미 승인된 다른 갤러리 규칙이 있으면
그 규칙을 템플릿으로 먼저 쓴다(``runner.py``의 ``select_dcinside_rule_templates``).
이 경우 로컬에서 만든 규칙과 해시가 다르므로, 템플릿 규칙도 같은 표본으로 검토한
뒤 여기에 넣는다.

안전장치:
- 시작할 때 AI API 키를 프로세스 환경에서 지운다. 놓친 호출이 있어도 과금 없이
  실패한다.
- 사용자 구독은 만들지 않는다. 구독이 없으므로 정기 수집 대상도 아니다.
- 이미 DB에 있는 사이트는 건드리지 않는다.
- 이 스크립트가 만든 사이트가 승인 규칙 없이 끝나면(실패, 규칙 불일치, AI 규칙 필요)
  구독이 없는 경우에만 지운다.

확인만(기본, DB에 쓰지 않음):
    docker compose exec worker python scripts/preregister_reviewed_sites.py \
        scripts/data/preregister_sites.jsonl

실행:
    docker compose exec worker python scripts/preregister_reviewed_sites.py \
        scripts/data/preregister_sites.jsonl --apply --out /app/preregister_result.jsonl

일부만 실행:
    ... --apply --ids UNI-001,JOB-003
    ... --apply --limit 20

``--out`` 파일에 이미 기록된 case_id는 다시 실행하지 않으므로 중단 후 같은
명령으로 이어서 실행할 수 있다.

중단된 실행이 남긴 사이트 정리(``--retry-unapproved``):
    ... --apply --retry-unapproved --out /app/preregister_final.jsonl

이미 DB에 있지만 검토한 규칙으로 승인되지 않았고 구독자도 없는 사이트를 지우고
다시 등록한다. 강제 종료나 동시 실행으로 등록 도중 멈춘 사이트가 여기에 해당한다.
검토 승인으로 등록된 사이트와 구독자가 있는 사이트는 건드리지 않는다. 다른
등록 작업이 돌고 있는 동안에는 실행하지 않는다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]

MANUAL_REVIEW_MARKER = "manual_review:claude_code_agent"
MANUAL_REVIEW_CONFIDENCE = 0.9
DEFAULT_TIMEOUT_SECONDS = 300
AI_KEY_ENV_NAMES = (
    "OPENAI_API_KEY",
    "OPENAI_API_KEY_API_SELECTOR",
    "OPEN_AI_API_KEY_SELECT_API",
    "GEMINI_API_KEY",
    "GEMINI_API_KEY_SELECT_API",
)
REQUIRED_KEYS = ("case_id", "url", "rule_hash", "reviewed_at")

logger = logging.getLogger("noticestore.preregister")


class AIDisabledError(RuntimeError):
    """An AI call point was reached; this script never calls AI APIs."""


class ReviewMismatchError(RuntimeError):
    """The rule built now differs from the rule the reviewer approved."""


def prepare_environment() -> None:
    """Load DB settings once, then make AI keys unavailable to this process.

    Several modules call ``load_dotenv()`` at import time, which would put the
    removed keys back. Replace it with a no-op before importing them.
    """
    import dotenv

    dotenv.load_dotenv(PROJECT_ROOT / ".env")
    for name in AI_KEY_ENV_NAMES:
        os.environ.pop(name, None)
    dotenv.load_dotenv = lambda *args, **kwargs: False
    # Only this process: approved rules are stored as active envelopes, which
    # the production pipeline reuses whatever this flag is set to.
    os.environ["EXTRACTION_AGENT_ENABLED"] = "true"
    os.environ["EXTRACTION_AGENT_ROLLOUT_MODE"] = "new_sites"
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))


def load_entries(path: Path) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    seen = set()
    with path.open(encoding="utf-8") as file:
        for line_number, line in enumerate(file, start=1):
            if not line.strip():
                continue
            entry = json.loads(line)
            missing = [key for key in REQUIRED_KEYS if not entry.get(key)]
            if missing:
                raise ValueError(f"{path}:{line_number} 필수 값 없음: {missing}")
            alternatives = entry.get("alt_rule_hashes", [])
            if not isinstance(alternatives, list) or not all(
                isinstance(value, str) and len(value) == 64 for value in alternatives
            ):
                raise ValueError(
                    f"{path}:{line_number} alt_rule_hashes는 64자 해시 목록이어야 합니다."
                )
            if entry["case_id"] in seen:
                raise ValueError(f"{path}:{line_number} case_id 중복: {entry['case_id']}")
            seen.add(entry["case_id"])
            entries.append(entry)
    return entries


def accepted_rule_hashes(entry: Dict[str, Any]) -> set:
    """Rule hashes a reviewer approved for this site."""
    return {entry["rule_hash"], *entry.get("alt_rule_hashes", [])}


def finished_case_ids(out_path: Optional[Path]) -> set:
    if out_path is None or not out_path.exists():
        return set()
    done = set()
    with out_path.open(encoding="utf-8") as file:
        for line in file:
            if line.strip():
                done.add(json.loads(line)["case_id"])
    return done


class ReviewState:
    """What the patched AI call points saw while one site was running."""

    def __init__(self) -> None:
        self.entry: Optional[Dict[str, Any]] = None
        self.events: List[str] = []
        self.rule_hashes: List[str] = []
        # Rules that did not match the review, kept so a rejection on another
        # machine can be compared field by field with the reviewed rule.
        self.mismatched_rules: List[Dict[str, Any]] = []

    def reset(self, entry: Dict[str, Any]) -> None:
        self.entry = entry
        self.events = []
        self.rule_hashes = []
        self.mismatched_rules = []


def install_ai_call_guards(state: ReviewState) -> None:
    from dataController.scraper.agent import orchestrator
    from dataController.scraper.agent.client import StructuredAgentResponse
    from dataController.scraper.agent.contracts import ResultEvaluationV2
    from dataController.scraper.extraction.rules.active_config import rule_schema_hash
    from dataController.selector import candidate_selector

    def no_api_selector(*args, **kwargs):
        state.events.append("api_selector_skipped")
        raise AIDisabledError("API 후보 선택 AI를 호출하지 않습니다.")

    async def no_view_selector(*args, **kwargs):
        state.events.append("view_selector_skipped")
        raise AIDisabledError("Source View 선택 AI를 호출하지 않습니다.")

    async def no_rule_extractor(*args, **kwargs):
        state.events.append("rule_extractor_required")
        raise AIDisabledError(
            "Rule Extractor가 필요한 사이트는 사전 등록 대상이 아닙니다."
        )

    async def reviewed_evaluation(request):
        entry = state.entry or {}
        actual = rule_schema_hash(request.rule)
        state.rule_hashes.append(actual)
        if not entry or actual not in accepted_rule_hashes(entry):
            state.events.append("rule_hash_mismatch")
            state.mismatched_rules.append(request.rule.model_dump(mode="json"))
            raise ReviewMismatchError(
                "검토한 규칙과 이번 실행의 규칙이 다릅니다: "
                f"expected={entry.get('rule_hash')} actual={actual}"
            )
        state.events.append("manual_review_passed")
        value = ResultEvaluationV2(
            version=2,
            decision="pass",
            confidence=MANUAL_REVIEW_CONFIDENCE,
            reason_codes=[],
            affected_fields=[],
            reason=(
                f"[{MANUAL_REVIEW_MARKER}] {entry['reviewed_at']} "
                f"{entry['case_id']} 추출 표본 수동 검토로 승인. "
                "AI Evaluator는 호출하지 않았다."
            ),
        )
        return StructuredAgentResponse(
            stage="result_evaluator",
            value=value,
            usage={
                "provider": "manual_review",
                "model": "claude-code-agent",
                "input_tokens": 0,
                "output_tokens": 0,
                "thought_tokens": 0,
                "cost": 0.0,
                "cost_status": "not_billed",
                "review_case_id": entry["case_id"],
            },
        )

    candidate_selector._call_llm_select_candidate = no_api_selector
    orchestrator.select_source_view = no_view_selector
    orchestrator.generate_extractor_rule = no_rule_extractor
    orchestrator.evaluate_extraction_result = reviewed_evaluation


def delete_site_if_unsubscribed(site_id: int) -> bool:
    from repositories.db_manager import get_db_connection

    conn = get_db_connection()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM sites s
                WHERE s.site_id = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM user_subscriptions us
                      WHERE us.site_id = s.site_id
                  )
                RETURNING s.site_id;
                """,
                (site_id,),
            )
            deleted = cur.fetchone() is not None
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def site_state(site_id: int) -> Dict[str, Any]:
    from repositories.db_manager import get_db_connection

    conn = get_db_connection()
    if not conn:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.crawl_status, s.validation_error_code,
                       (SELECT COUNT(*) FROM notices n
                        WHERE n.site_id = s.site_id AND n.is_active)
                FROM sites s WHERE s.site_id = %s;
                """,
                (site_id,),
            )
            row = cur.fetchone()
        if not row:
            return {}
        return {
            "crawl_status": row[0],
            "validation_error_code": row[1],
            "active_notice_count": row[2],
        }
    finally:
        conn.close()


def approved_by_review(api: Optional[Dict[str, Any]], entry: Dict[str, Any]) -> bool:
    from dataController.scraper.extraction.rules.active_config import (
        is_active_rule_config,
        load_active_rule,
        rule_schema_hash,
    )

    config = (api or {}).get("extractor_config")
    if not is_active_rule_config(config):
        return False
    rule = load_active_rule(config)
    evaluation = (config.get("activation") or {}).get("evaluation") or {}
    return bool(
        rule is not None
        and rule_schema_hash(rule) in accepted_rule_hashes(entry)
        and MANUAL_REVIEW_MARKER in str(evaluation.get("reason") or "")
    )


def existing_site_action(*, approved: bool, retry_unapproved: bool) -> str:
    """What to do with a site row that already exists for a reviewed entry.

    ``keep``: leave it alone. ``retry``: delete it if nobody subscribes, then
    register it again.
    """
    if approved or not retry_unapproved:
        return "keep"
    return "retry"


async def register_one(
    entry: Dict[str, Any],
    *,
    state: ReviewState,
    timeout_seconds: int,
    retry_unapproved: bool = False,
) -> Dict[str, Any]:
    from dataController.scraper.pipeline.runner import run_full_scrape
    from dataController.security.url_safety import UnsafeUrlError, validate_public_url
    from repositories.notice_repo import (
        insert_site,
        select_api_by_site_id,
        select_site_id,
    )

    started = time.monotonic()
    result: Dict[str, Any] = {
        "case_id": entry["case_id"],
        "url": entry["url"],
        "canonical_url": None,
        "site_id": None,
        "status": None,
        "detail": None,
        "events": [],
        "notice_count": 0,
    }

    def finish(status: str, detail: Optional[str] = None) -> Dict[str, Any]:
        result["status"] = status
        result["detail"] = detail
        result["events"] = list(state.events)
        result["seconds"] = round(time.monotonic() - started, 1)
        return result

    try:
        canonical_url = validate_public_url(entry["url"]).url
    except UnsafeUrlError as exc:
        return finish("invalid_url", str(exc))
    result["canonical_url"] = canonical_url

    existing_site_id = select_site_id(canonical_url)
    if existing_site_id:
        result["site_id"] = existing_site_id
        approved = approved_by_review(select_api_by_site_id(existing_site_id), entry)
        action = existing_site_action(
            approved=approved,
            retry_unapproved=retry_unapproved,
        )
        if action == "keep":
            return finish(
                "already_registered",
                "검토 승인 규칙으로 이미 등록됨" if approved
                else "검토 승인 없이 이미 있음 (--retry-unapproved로 다시 등록 가능)",
            )
        if not delete_site_if_unsubscribed(existing_site_id):
            return finish("already_registered", "구독자가 있어 건드리지 않습니다.")
        result["replaced_site_id"] = existing_site_id
        result["site_id"] = None

    site_id = insert_site(
        canonical_url,
        datetime.now(timezone.utc),
        submitted_url=entry["url"],
        crawl_status="pending",
        validation_status="valid",
    )
    if not site_id:
        return finish("db_error", "사이트 행을 만들지 못했습니다.")
    result["site_id"] = site_id

    state.reset(entry)
    error: Optional[str] = None
    try:
        await asyncio.wait_for(
            run_full_scrape(canonical_url, site_id=site_id),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        error = f"{timeout_seconds}초 안에 끝나지 않았습니다."
    except Exception as exc:  # the pipeline normally returns errors instead
        error = f"{type(exc).__name__}: {exc}"[:500]

    api = select_api_by_site_id(site_id)
    if error is None and approved_by_review(api, entry):
        state_after = site_state(site_id)
        result["notice_count"] = state_after.get("active_notice_count") or 0
        return finish("registered", state_after.get("crawl_status"))

    state_after = site_state(site_id)
    reason = error or (
        "rule_hash_mismatch" if "rule_hash_mismatch" in state.events
        else "rule_extractor_required" if "rule_extractor_required" in state.events
        else state_after.get("validation_error_code")
        or state_after.get("crawl_status")
        or "not_approved"
    )
    result["rule_hashes_seen"] = list(state.rule_hashes)
    if state.mismatched_rules:
        result["mismatched_rules"] = list(state.mismatched_rules)
    deleted = delete_site_if_unsubscribed(site_id)
    return finish("not_registered", f"{reason} (site_deleted={deleted})")


def check_entries(entries: List[Dict[str, Any]]) -> int:
    from dataController.security.url_safety import UnsafeUrlError, validate_public_url
    from repositories.notice_repo import select_site_id

    existing = invalid = 0
    for entry in entries:
        try:
            canonical_url = validate_public_url(entry["url"]).url
        except UnsafeUrlError as exc:
            invalid += 1
            print(f"invalid_url  {entry['case_id']}  {exc}")
            continue
        site_id = select_site_id(canonical_url)
        if site_id:
            existing += 1
            print(f"already_registered  {entry['case_id']}  site_id={site_id}  {canonical_url}")
    print(
        f"총 {len(entries)}개: 새로 등록 대상 {len(entries) - existing - invalid}, "
        f"이미 등록됨 {existing}, 주소 오류 {invalid}. --apply 없이 실행해 DB에 쓰지 않았습니다."
    )
    return 0


async def apply_entries(
    entries: List[Dict[str, Any]],
    *,
    out_path: Optional[Path],
    timeout_seconds: int,
    retry_unapproved: bool = False,
) -> int:
    state = ReviewState()
    install_ai_call_guards(state)
    done = finished_case_ids(out_path)
    todo = [entry for entry in entries if entry["case_id"] not in done]
    print(f"실행 {len(todo)}개 (이미 기록됨 {len(done)}개 건너뜀)", flush=True)
    counts: Dict[str, int] = {}
    for index, entry in enumerate(todo, start=1):
        result = await register_one(
            entry,
            state=state,
            timeout_seconds=timeout_seconds,
            retry_unapproved=retry_unapproved,
        )
        counts[result["status"]] = counts.get(result["status"], 0) + 1
        print(
            f"[{index}/{len(todo)}] {result['case_id']} {result['status']} "
            f"notices={result['notice_count']} {result['seconds']}s "
            f"{result['detail'] or ''}",
            flush=True,
        )
        if out_path is not None:
            with out_path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(result, ensure_ascii=False) + "\n")
    print("결과: " + ", ".join(f"{key} {value}" for key, value in sorted(counts.items())))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("data_file", type=Path)
    parser.add_argument("--apply", action="store_true", help="실제로 등록한다.")
    parser.add_argument("--out", type=Path, help="사이트별 결과를 JSON Lines로 덧붙인다.")
    parser.add_argument("--ids", default="", help="쉼표로 구분한 case_id만 실행한다.")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--verbose", action="store_true", help="파이프라인 로그를 출력한다.")
    parser.add_argument(
        "--retry-unapproved",
        action="store_true",
        help="검토 승인 없이 남아 있고 구독자가 없는 기존 사이트를 지우고 다시 등록한다.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    prepare_environment()
    entries = load_entries(args.data_file)
    if args.ids:
        wanted = {case_id.strip() for case_id in args.ids.split(",") if case_id.strip()}
        entries = [entry for entry in entries if entry["case_id"] in wanted]
    if args.limit:
        entries = entries[: args.limit]

    if not args.apply:
        return check_entries(entries)
    return asyncio.run(
        apply_entries(
            entries,
            out_path=args.out,
            timeout_seconds=args.timeout,
            retry_unapproved=args.retry_unapproved,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
