"""Config-wiring parity, Secret Manager fallback, ADK App wiring, and golden eval tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.adk.evaluation.eval_config import EvalConfig
from google.adk.evaluation.eval_set import EvalSet

from eval.run_eval import run_deterministic_eval
from tabletop_concierge.agent import build_application, create_persistent_runner
from tabletop_concierge.config.secrets import resolve_gemini_api_key
from tabletop_concierge.config.settings import AppSettings
from tabletop_concierge.tools.rules_tools import lookup_rulebook_citations

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_every_env_example_key_is_read_by_app_settings() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    keys = [
        line.split("=", 1)[0].strip()
        for line in env_example.splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    ]
    assert len(keys) >= 18

    settings_source = (
        REPO_ROOT / "tabletop_concierge" / "config" / "settings.py"
    ).read_text(encoding="utf-8")
    missing = [k for k in keys if f'"{k}"' not in settings_source]
    assert missing == [], f"Documented .env.example keys not read in settings.py: {missing}"


def test_settings_rejects_invalid_compaction_and_missing_gcp_project() -> None:
    with pytest.raises(ValueError, match="COMPACTION_OVERLAP_SIZE"):
        AppSettings.from_env(
            env={"COMPACTION_INTERVAL": "2", "COMPACTION_OVERLAP_SIZE": "2"}
        )

    with pytest.raises(ValueError, match="ENABLE_CLOUD_TRACE=true"):
        AppSettings.from_env(env={"ENABLE_CLOUD_TRACE": "true"})

    with pytest.raises(ValueError, match="ENABLE_CLOUD_DLP=true"):
        AppSettings.from_env(env={"ENABLE_CLOUD_DLP": "true"})


def test_secret_manager_resolution_conflict_guard_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    class FakeSecretClient:
        def access_secret_version(self, *, request: dict[str, str]) -> object:
            assert request["name"].endswith("/versions/latest")
            return SimpleNamespace(payload=SimpleNamespace(data=b"synthetic-test-key-123"))

    sm_settings = AppSettings.from_env(
        env={
            "GOOGLE_GENAI_USE_VERTEXAI": "false",
            "GEMINI_API_KEY_SECRET_NAME": "projects/demo/secrets/gemini/versions/latest",
        }
    )
    resolved = resolve_gemini_api_key(sm_settings, secret_client=FakeSecretClient())
    assert resolved == "synthetic-test-key-123"

    # Conflicting ambient GOOGLE_API_KEY must fail closed instead of silently overriding.
    monkeypatch.setenv("GOOGLE_API_KEY", "different-ambient-key")
    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY"):
        resolve_gemini_api_key(sm_settings, secret_client=FakeSecretClient())

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    empty_settings = AppSettings.from_env(env={"GOOGLE_GENAI_USE_VERTEXAI": "false"})
    with pytest.raises(RuntimeError, match="No Gemini authentication configured"):
        resolve_gemini_api_key(empty_settings)


def test_adk_app_wires_plugin_order_routing_compaction_hitl_and_runner(tmp_path: Path) -> None:
    settings = AppSettings.from_env(
        env={
            "FAST_MODEL_NAME": "gemini-helium",
            "REASONING_MODEL_NAME": "gemini-4-neon",
            "SESSION_DB_URL": f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}",
            "CAMPAIGN_DB_PATH": str(tmp_path / "campaign.db"),
            "RULES_DB_PATH": str(tmp_path / "rules.db"),
            "ALLOW_SPOILER_LEVEL": "0",
        }
    )
    adk_app, _, _ = build_application(settings)
    assert adk_app.events_compaction_config is not None
    assert adk_app.events_compaction_config.compaction_interval == 4
    assert adk_app.resumability_config is not None
    assert adk_app.resumability_config.is_resumable is True
    # Observability plugin MUST precede guardrail plugin so blocked tool calls still trace.
    assert [p.name for p in adk_app.plugins] == [
        "agentops_observability_plugin",
        "tabletop_policy_guardrail_plugin",
    ]

    sub_by_name = {a.name: a for a in adk_app.root_agent.sub_agents}
    assert set(sub_by_name.keys()) == {
        "matchmaker_agent",
        "rules_pipeline_agent",
        "campaign_scribe_agent",
    }
    rules_stages = sub_by_name["rules_pipeline_agent"].sub_agents
    assert rules_stages[0].model.model == "gemini-helium"
    assert rules_stages[1].model.model == "gemini-4-neon"

    runner, _, _ = create_persistent_runner(settings)
    assert runner.app_name == "tabletop_concierge"
    assert runner.session_service is not None
    assert runner.memory_service is not None


def test_adk_evalset_and_test_config_validate_against_adk_schemas() -> None:
    evalset = EvalSet.model_validate_json(
        (REPO_ROOT / "eval" / "tabletop_concierge.evalset.json").read_text(encoding="utf-8")
    )
    assert len(evalset.eval_cases) == 3

    cfg_raw = json.loads((REPO_ROOT / "eval" / "test_config.json").read_text(encoding="utf-8"))
    eval_cfg = EvalConfig.model_validate(cfg_raw)
    assert "tool_trajectory_avg_score" in eval_cfg.criteria


def test_offline_golden_eval_suite_passes_and_restores_stores(isolated_stores: dict) -> None:
    summary = run_deterministic_eval()
    assert summary["total"] == 13
    assert summary["failed"] == 0, f"Golden eval failures: {summary['results']}"
    assert summary["pass_rate"] == 1.0

    # Verify run_deterministic_eval restored global stores (no deleted TemporaryDirectory leak).
    after = lookup_rulebook_citations(
        game_name="Clockwork Guilds of Veridia",
        question="Gear Resolution Phase",
    )
    assert after["status"] == "ok"
