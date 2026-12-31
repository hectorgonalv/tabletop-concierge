# Tabletop Concierge (`tabletop-concierge`)

A multi-agent **Board Game Night Host, Rules Adjudicator, and Campaign Scribe** built with the **Google Agent Development Kit (ADK)**, structured around production **AgentOps** patterns: strict tool schemas, guided LLM error recovery, persistent sessions with history compaction, async preference memory, strategic Flash/Pro model routing, legacy spoiler guardrails, Human-in-the-Loop (HITL) checkpoints, PII redaction, OpenTelemetry tracing, automated golden evaluations, and Terraform IaC.

> **Synthetic & Public-Safe Notice:** All rulebooks in `data/synthetic_rulebooks.json` are 100% original fictional rulebooks (*Chronicles of Aethelgard: Legacy*, *Clockwork Guilds of Veridia*, and *Starlane Syndicate*). `data/game_catalog.csv` contains only public board game metadata with zero personal identifiers, private notes, or credentials. Copyrighted PDFs are never committed to Git; local PDFs placed in `data/local_rulebooks/` are gitignored.

---

## Architecture

```mermaid
flowchart LR
    U["Host / User"] --> P["ADK Plugins<br/>PII Scrubber · Spoiler Guardrail<br/>JSON Intent/Outcome · OTel Spans"]
    P --> C["Coordinator<br/>tabletop_concierge_coordinator (Flash)"]

    C --> M["1. MatchmakerAgent<br/>(Flash)"]
    M --> CAT[("Sanitized BGG Catalog<br/>286 Games CSV")]

    C --> RP["2. Rules Pipeline<br/>SequentialAgent"]
    RP --> RR["RulesRetriever<br/>(Flash)"] --> RA["RulesAdjudicator<br/>(Pro · Citations)"]
    RR --> KB[("SQLite FTS5 Rules Store<br/>3 Synthetic Books + Local PDFs")]

    C --> CS["3. CampaignScribeAgent<br/>(Flash + HITL)"]
    CS --> HITL{"ADK request_confirmation<br/>ResumabilityConfig"}
    HITL -->|Approved| DB[("SQLite Campaign &<br/>House Rules DB")]

    C -.-> MEM["DatabaseSessionService (SQLite)<br/>EventsCompactionConfig<br/>AsyncPreferenceMemoryConsolidator"]
```

---

## Quickstart (Local Development)

### Prerequisites
- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/)
- Either a Google Cloud project authenticated via `gcloud auth application-default login` or a Gemini API key

### 1. Install Dependencies
```bash
uv sync --extra dev
```

### 2. Configure Environment (No Hardcoded Secrets)
Copy `.env.example` to `.env` and choose **either** Vertex AI ADC or a local API key:
```bash
cp .env.example .env
```
- **Vertex AI / ADC:** set `GOOGLE_GENAI_USE_VERTEXAI=true` and `GOOGLE_CLOUD_PROJECT=<your-project>`
- **Local API key:** set `GEMINI_API_KEY=<your-key>`
- **Production Cloud Run:** configure `GEMINI_API_KEY_SECRET_NAME` (Secret Manager resource path)

### 3. Run Tests & Golden Evaluation Suite
```bash
uv run ruff check .
uv run pytest -v
uv run python -m eval.run_eval --mode deterministic
```

### 4. Run the Agent Locally
Launch the ADK interactive web UI:
```bash
uv run adk web .
```
Or run the persistent CLI with HITL pause/resume support:
```bash
uv run tabletop-concierge --session-id friday_night_01
```

---

## Cloud Deployment & Evaluation Workflow

This repository ships with Terraform IaC (`terraform/`), a non-root Cloud Run `Dockerfile`, and both offline and live ADK evaluation runners:

```bash
# Run ADK live evaluation against eval/tabletop_concierge.evalset.json
uv run python -m eval.run_eval --mode adk

# Build and run the production ADK FastAPI server container locally
docker build -t tabletop-concierge:local .
docker run --rm -p 8080:8080 --env-file .env tabletop-concierge:local

# Provision Cloud Run, Artifact Registry, Secret Manager, and least-privilege IAM via Terraform
cd terraform
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform plan
terraform apply
```

---

## AgentOps Rubric Traceability

| Category | Criterion | Implementation |
| --- | --- | --- |
| **1. Tool & Interface Design** | Comprehensive Tool Docstrings | `tabletop_concierge/tools/{matchmaker,rules,campaign}_tools.py` |
| | Descriptive Naming | `filter_owned_games_by_constraints`, `get_game_details_and_expansions`, `get_saved_group_preferences`, `lookup_rulebook_citations`, `ingest_local_rulebook_pdf`, `read_campaign_and_house_rules`, `propose_campaign_checkpoint_update`, `save_group_house_rule` |
| | Explicit JSON Schemas | Strict Pydantic v2 `extra="forbid"` schemas for all tools in `tabletop_concierge/schemas/models.py` |
| | Guided Error Handling | `GuidedToolError` with `error_code`, `recovery_hint`, and `suggested_alternatives` returned instead of crashing |
| **2. Context & Memory** | Robust System Instructions | Role constitutions in `tabletop_concierge/agents/instructions.py` |
| | History Compaction | Native ADK `EventsCompactionConfig` in `tabletop_concierge/agent.py` |
| | Persistent Session State | `DatabaseSessionService` (SQLite locally; Cloud SQL via `SESSION_DB_URL` for multi-instance Cloud Run) + SQLite FTS5 rules & single-table campaign stores in `tabletop_concierge/storage/` |
| | Async Memory Operations | Non-blocking `asyncio.create_task` preference consolidation (`tabletop_concierge/memory/async_memory.py`) consumed by `matchmaker_agent` via `get_saved_group_preferences` and ADK `load_memory` |
| **3. Orchestration & Logic** | Multi-Agent Patterns | Coordinator (`LlmAgent`) + `SequentialAgent` rules pipeline + specialist sub-agents in `tabletop_concierge/agents/orchestrator.py` |
| | Strategic Model Routing | `FAST_MODEL_NAME` (`gemini-helium`) for routing/filtering/retrieval/scribing vs. `REASONING_MODEL_NAME` (`gemini-4-neon`) for `rules_adjudicator_agent` |
| | Guardrails & Policy Plugins | `TabletopPolicyGuardrailPlugin` (`BasePlugin`) blocking prompt injections, tiered legacy spoilers, and ungrounded/fabricated citations (`tabletop_concierge/plugins/guardrail_plugin.py`) |
| | Human-in-the-Loop Hooks | Native ADK `ToolContext.request_confirmation(...)` + `ResumabilityConfig(is_resumable=True)` on campaign overwrites and house rules (`tabletop_concierge/tools/campaign_tools.py`, `main.py`) |
| **4. Observability & Tracing** | Structured JSON Logging | `JsonLogFormatter` emitting single-line trace-correlated JSON (`tabletop_concierge/observability/logging.py`) |
| | Intent vs. Outcome Capture | `AgentOpsObservabilityPlugin` (registered before guardrails) logging `tool_intent` and `tool_outcome` with span correlation (`tabletop_concierge/plugins/observability_plugin.py`) |
| | Distributed Tracing | OpenTelemetry parent/child spans with OTLP & Google Cloud Trace (`ENABLE_CLOUD_TRACE=true`) export (`tabletop_concierge/observability/tracing.py`) |
| | PII Redaction | Active scrubber + optional Google Cloud DLP hook across user input, logs, and SQLite memory (`tabletop_concierge/observability/pii_redactor.py`) |
| **5. Infrastructure & CI/CD** | Automated Evaluation Suites | 13-case golden dataset, ADK `EvalSet`, offline & live runners (`eval/`), plus `pytest` CI (`.github/workflows/ci.yml`) |
| | Infrastructure as Code | Terraform Cloud Run v2 + Artifact Registry + Secret Manager + least-privilege IAM (`terraform/`) + production `Dockerfile` |
| | Secure Secret Management | `tabletop_concierge/config/secrets.py` (Secret Manager + ADC + local `.env` fallback), `.env.example`, `.gitignore` |
