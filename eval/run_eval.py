"""Automated golden-dataset evaluation harness (deterministic offline + live ADK mode)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from tabletop_concierge.config.settings import AppSettings
from tabletop_concierge.observability.pii_redactor import redact_pii
from tabletop_concierge.storage.catalog_store import CatalogStore
from tabletop_concierge.storage.rules_store import RulesStore
from tabletop_concierge.tools import matchmaker_tools, rules_tools
from tabletop_concierge.tools.matchmaker_tools import (
    configure_catalog_store,
    filter_owned_games_by_constraints,
    get_game_details_and_expansions,
)
from tabletop_concierge.tools.rules_tools import (
    configure_rules_policy,
    configure_rules_store,
    ingest_local_rulebook_pdf,
    lookup_rulebook_citations,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_PATH = REPO_ROOT / "eval" / "golden_dataset.json"
EVALSET_PATH = REPO_ROOT / "eval" / "tabletop_concierge.evalset.json"


def _evaluate_case(case: dict[str, Any]) -> tuple[bool, str]:
    tool_name = case["tool"]
    inp = case["input"]

    if tool_name == "redact_pii":
        res = redact_pii(inp["text"]).redacted_text
        for forbidden in case.get("must_not_contain", []):
            if forbidden in res:
                return False, f"Unredacted PII leaked: {forbidden!r}"
        for expected in case.get("must_contain", []):
            if expected not in res:
                return False, f"Missing redaction token: {expected!r}"
        return True, "ok"

    dispatch = {
        "filter_owned_games_by_constraints": filter_owned_games_by_constraints,
        "get_game_details_and_expansions": get_game_details_and_expansions,
        "lookup_rulebook_citations": lookup_rulebook_citations,
        "ingest_local_rulebook_pdf": ingest_local_rulebook_pdf,
    }
    fn = dispatch[tool_name]
    out = fn(**inp)

    if out.get("status") != case["expected_status"]:
        return False, f"Expected status={case['expected_status']!r}, got {out.get('status')!r}"

    if "expected_error_code" in case:
        if out.get("error_code") != case["expected_error_code"]:
            return (
                False,
                f"Expected error_code={case['expected_error_code']!r}, "
                f"got {out.get('error_code')!r}",
            )
        if not out.get("recovery_hint"):
            return False, "GuidedToolError missing recovery_hint."

    if "expected_suggestion_contains" in case:
        suggestions = out.get("suggested_alternatives", [])
        if case["expected_suggestion_contains"] not in suggestions:
            return (
                False,
                f"Expected {case['expected_suggestion_contains']!r} in suggestions={suggestions}",
            )

    if "expected_min_results" in case:
        games = out.get("games", [])
        if len(games) < case["expected_min_results"]:
            return (
                False,
                f"Expected >= {case['expected_min_results']} games, got {len(games)}",
            )
        if case.get("assert_all_match_constraints"):
            pc = inp["player_count"]
            for g in games:
                if not (g["min_players"] <= pc <= g["max_players"]):
                    return False, f"Game {g['name']} violated player_count={pc}"
                effective_pt = g["playing_time_min"] or g["max_playtime_min"]
                if inp.get("max_playtime_min") and (
                    effective_pt is None or effective_pt > inp["max_playtime_min"]
                ):
                    return False, f"Game {g['name']} exceeded max_playtime_min"
                if inp.get("min_weight") and (g["bgg_weight"] or 0) < inp["min_weight"]:
                    return False, f"Game {g['name']} below min_weight"
                if inp.get("max_weight") and (g["bgg_weight"] or 9) > inp["max_weight"]:
                    return False, f"Game {g['name']} above max_weight"

    if "expected_min_expansions" in case:
        if out.get("expansion_count", 0) < case["expected_min_expansions"]:
            return (
                False,
                f"Expected >= {case['expected_min_expansions']} expansions, "
                f"got {out.get('expansion_count')}",
            )

    if "expected_section_ids" in case:
        returned_ids = {c["section_id"] for c in out.get("citations", [])}
        missing = set(case["expected_section_ids"]) - returned_ids
        if missing:
            return (
                False,
                f"Missing expected section_ids={sorted(missing)} (got {sorted(returned_ids)})",
            )

    return True, "ok"


def run_deterministic_eval(golden_path: Path = GOLDEN_PATH) -> dict[str, Any]:
    """Run all deterministic golden regression cases offline against isolated SQLite storage."""
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    settings = AppSettings.from_env(env={})

    prev_catalog = matchmaker_tools._CATALOG_STORE
    prev_rules = rules_tools._RULES_STORE
    prev_spoiler = rules_tools._ALLOW_SPOILER_LEVEL
    prev_pdf_dir = rules_tools._LOCAL_RULEBOOKS_DIR

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            configure_catalog_store(CatalogStore(settings.game_catalog_path))
            configure_rules_store(
                RulesStore(tmp / "eval_rules.db", settings.synthetic_rules_path)
            )
            configure_rules_policy(
                allow_spoiler_level=0,
                local_rulebooks_dir=tmp / "local_rulebooks",
            )

            results: list[dict[str, Any]] = []
            passed = 0
            for case in payload["cases"]:
                ok, detail = _evaluate_case(case)
                if ok:
                    passed += 1
                results.append(
                    {
                        "case_id": case["case_id"],
                        "category": case["category"],
                        "passed": ok,
                        "detail": detail,
                    }
                )
    finally:
        configure_catalog_store(prev_catalog)
        configure_rules_store(prev_rules)
        configure_rules_policy(
            allow_spoiler_level=prev_spoiler,
            local_rulebooks_dir=prev_pdf_dir,
        )

    total = len(results)
    return {
        "dataset": payload["dataset_name"],
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "results": results,
    }


async def run_live_adk_eval(evalset_path: Path = EVALSET_PATH) -> None:
    """Invoke ADK's AgentEvaluator against the live Gemini API using the EvalSet JSON."""
    from google.adk.evaluation.agent_evaluator import AgentEvaluator

    await AgentEvaluator.evaluate(
        agent_module="tabletop_concierge",
        eval_dataset_file_path_or_dir=str(evalset_path),
        num_runs=1,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Tabletop Concierge golden evaluation suite.")
    parser.add_argument(
        "--mode",
        choices=["deterministic", "adk"],
        default="deterministic",
        help="deterministic runs offline regression suite; adk runs live ADK AgentEvaluator.",
    )
    args = parser.parse_args()

    if args.mode == "deterministic":
        summary = run_deterministic_eval()
        sys.stdout.write(json.dumps(summary, indent=2) + "\n")
        return 0 if summary["failed"] == 0 else 1

    asyncio.run(run_live_adk_eval())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
