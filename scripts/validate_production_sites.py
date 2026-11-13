#!/usr/bin/env python3
"""Validate production site URLs as isolated, first-time registrations.

The source database is read-only.  Every case runs in a dedicated validation
database that must contain no sites before the run; all site-owned rows are
deleted before and after each case so cached APIs and extractor rules cannot be
reused by a later case.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


def _connection(database: str) -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ["DB_HOST"],
        dbname=database,
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        port=os.environ.get("DB_PORT", "5432"),
    )


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"JSON으로 직렬화할 수 없는 값입니다: {type(value).__name__}")


def load_source_sites(database: str) -> list[dict[str, Any]]:
    with _connection(database) as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT site_id AS source_site_id, site_url, submitted_url,
                   crawl_status AS source_crawl_status,
                   validation_status AS source_validation_status
            FROM sites
            ORDER BY site_id
            """
        )
        return [dict(row) for row in cur.fetchall()]


def clear_validation_sites(database: str) -> None:
    with _connection(database) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sites")


def validation_snapshot(database: str) -> dict[str, Any]:
    with _connection(database) as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT crawl_run_id, site_id, status, selection_mode,
                   processing_mode, candidate_count, extracted_notice_count,
                   selection_decision, selected_candidate_index, llm_used,
                   llm_input_tokens, llm_output_tokens, llm_cost,
                   agent_stage_telemetry, rule_activation_status,
                   evaluator_decision, evaluator_confidence, error_code,
                   error_message, started_at, finished_at
            FROM crawl_runs
            ORDER BY crawl_run_id
            """
        )
        runs = [dict(row) for row in cur.fetchall()]
        cur.execute("SELECT COUNT(*) AS count FROM notices")
        stored_notices = int(cur.fetchone()["count"])
        cur.execute("SELECT COUNT(*) AS count FROM api")
        stored_apis = int(cur.fetchone()["count"])
    return {"crawl_runs": runs, "stored_notice_count": stored_notices, "stored_api_count": stored_apis}


async def run_case(case: dict[str, Any], database: str) -> dict[str, Any]:
    from dataController.scraper.navigation.fetch_policy import expand_url
    from dataController.scraper.pipeline.runner import run_full_scrape
    from dataController.security.url_safety import validate_public_url
    from repositories.notice_repo import insert_site, record_site_submission

    clear_validation_sites(database)
    started = time.monotonic()
    result: dict[str, Any] = {**case, "validation_database": database}
    try:
        submitted_url = str(case.get("submitted_url") or case["site_url"])
        expanded_url = await asyncio.to_thread(expand_url, submitted_url)
        validated = await asyncio.to_thread(validate_public_url, expanded_url)
        canonical_url = validated.url
        site_id = await asyncio.to_thread(
            insert_site,
            canonical_url,
            datetime.now(timezone.utc),
            submitted_url=submitted_url,
            crawl_status="pending",
            validation_status="valid",
        )
        if not site_id:
            raise RuntimeError("격리 DB에 신규 사이트를 생성하지 못했습니다.")
        await asyncio.to_thread(
            record_site_submission,
            site_id,
            submitted_url=submitted_url,
            validation_status="valid",
        )
        response = await run_full_scrape(canonical_url, site_id=site_id)
        snapshot = validation_snapshot(database)
        runs = snapshot["crawl_runs"]
        input_tokens = sum(int(row.get("llm_input_tokens") or 0) for row in runs)
        output_tokens = sum(int(row.get("llm_output_tokens") or 0) for row in runs)
        cost_krw = sum(float(row.get("llm_cost") or 0) for row in runs)
        notices = response.get("notices") if isinstance(response, dict) else []
        status = str(response.get("status") or "unknown") if isinstance(response, dict) else "invalid_response"
        result.update(
            {
                "canonical_url": canonical_url,
                "test_site_id": site_id,
                "status": status,
                "passed": status in {"success", "unchanged"} and bool(notices),
                "response_notice_count": len(notices) if isinstance(notices, list) else 0,
                "response_error": response.get("error_msg") if isinstance(response, dict) else None,
                **snapshot,
                "llm_input_tokens": input_tokens,
                "llm_output_tokens": output_tokens,
                "llm_cost_krw": cost_krw,
            }
        )
    except Exception as exc:
        result.update(
            {
                "status": "exception",
                "passed": False,
                "response_notice_count": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        try:
            result.update(validation_snapshot(database))
        except Exception as snapshot_exc:
            result["snapshot_error"] = f"{type(snapshot_exc).__name__}: {snapshot_exc}"
    finally:
        result["duration_seconds"] = round(time.monotonic() - started, 3)
        clear_validation_sites(database)
    return result


async def main_async(args: argparse.Namespace) -> int:
    if args.source_db == args.validation_db:
        raise SystemExit("source DB와 validation DB는 반드시 달라야 합니다.")
    sites = load_source_sites(args.source_db)
    requested_site_ids = set(args.site_id or [])
    selected = [
        site
        for index, site in enumerate(sites)
        if (
            site["source_site_id"] in requested_site_ids
            if requested_site_ids
            else index % args.shard_count == args.shard_index
        )
    ]
    if requested_site_ids:
        found_site_ids = {site["source_site_id"] for site in selected}
        missing_site_ids = sorted(requested_site_ids - found_site_ids)
        if missing_site_ids:
            raise SystemExit(
                f"source DB에 없는 site-id입니다: {missing_site_ids}"
            )

    # A validation database may contain shared schema rows, but never site data.
    clear_validation_sites(args.validation_db)
    os.environ["DB_NAME"] = args.validation_db

    results: list[dict[str, Any]] = []
    for position, case in enumerate(selected, start=1):
        print(f"[{position}/{len(selected)}] source_site_id={case['source_site_id']} {case['site_url']}", flush=True)
        result = await run_case(case, args.validation_db)
        results.append(result)
        print(
            f"  status={result['status']} notices={result.get('response_notice_count', 0)} "
            f"tokens={result.get('llm_input_tokens', 0)}/{result.get('llm_output_tokens', 0)} "
            f"cost_krw={result.get('llm_cost_krw', 0):.6f} duration={result['duration_seconds']:.1f}s",
            flush=True,
        )
    provider = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    model = (
        os.getenv("GEMINI_MODEL")
        if provider in {"gemini", "google"}
        else os.getenv("OPENAI_MODEL")
    )
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_database": args.source_db,
        "validation_database": args.validation_db,
        "isolation": "site tables cleared before and after every case",
        "provider": provider,
        "model": model,
        "shard_index": args.shard_index,
        "shard_count": args.shard_count,
        "source_site_count": len(sites),
        "result_count": len(results),
        "results": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=_json_value) + "\n", encoding="utf-8")
    return 0 if all(item["passed"] for item in results) else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-db", required=True)
    parser.add_argument("--validation-db", required=True)
    parser.add_argument("--shard-index", type=int, required=True)
    parser.add_argument("--shard-count", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--site-id",
        action="append",
        type=int,
        help="특정 운영 site_id만 재검증(반복 지정 가능)",
    )
    args = parser.parse_args()
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        parser.error("shard index는 0 이상 shard count 미만이어야 합니다.")
    return args


def main() -> int:
    os.chdir(PROJECT_ROOT)
    return asyncio.run(main_async(parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
