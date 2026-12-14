# Northstar Goods — Customer Support & Refund Triage Agent

A strictly synthetic, production-patterned multi-agent customer support system built with **Google Agent Development Kit (ADK-Python v2)**.

> **Synthetic Demo Notice:** *Northstar Goods*, its sample orders (`ORD-101`–`ORD-104`), and its knowledge base articles are 100% fictional. No real customer data, internal systems, or hardcoded credentials are included.

---

## Problem & Solution

* **Problem:** E-commerce support teams spend significant manual effort verifying order records, cross-checking return windows and warranty exceptions, answering repetitive policy questions, and drafting responses—while risking unauthorized refunds, hallucinated order details, or accidental PII leaks in logs.
* **Solution:** A multi-agent **Support & Refund Triage Agent** that routes inquiries to specialized Gemini agents, grounds every fact in strictly schema-validated SQLite tools, enforces code-level security/policy guardrails and output self-evaluation, pauses for **explicit human-in-the-loop (HITL) approval** before executing refunds or escalations, compacts long conversations, saves redacted memories asynchronously, and emits PII-scrubbed structured JSON logs linked to OpenTelemetry traces.

---

## Architecture

```text
                       Customer / Support Operator
                                   │
       ┌───────────────────────────▼───────────────────────────┐
       │               ADK App (support_triage_agent)          │
       │  • PolicyGuardrailPlugin (injection, caps, self-eval) │
       │  • TelemetryPlugin (JSON logs, intent/outcome, OTel)  │
       │  • ContextFilterPlugin + EventsCompactionConfig       │
       │  • Active PII Redactor (regex + optional Cloud DLP)   │
       └───────────────────────────┬───────────────────────────┘
                                   │
                    ┌──────────────▼──────────────┐
                    │     support_coordinator     │  ← FAST_MODEL (gemini-3.8-flash)
                    │  Greets & delegates tasks   │
                    └──────┬──────────────┬───────┘
       FAQ / order status  │              │  refund / warranty / dispute / >$1k
            ┌──────────────▼──┐      ┌────▼────────────────────────┐
            │ order_and_kb_   │      │  refund_dispute_specialist  │  ← REASONING_MODEL
            │     agent       │      │                             │     (gemini-4-neon)
            │   (FAST_MODEL)  │      │  • lookup_customer_order…   │
            │ • lookup_order  │      │  • evaluate_refund_policy…  │
            │ • search_kb     │      │  • issue_approved_refund  [HITL]
            └─────────────────┘      │  • create_escalation_tkt  [HITL]
                                     └─────────────────────────────┘
                                                    │
         ┌──────────────────────────────────────────┼──────────────────────────────────┐
         ▼                                          ▼                                  ▼
   SQLite / Cloud SQL                     AsyncMemoryManager                 Structured JSON Logs
   (Orders, KB, Refunds,                  (Non-blocking background           + OpenTelemetry Spans
    Tickets, ADK Sessions)                 PII-redacted summaries)            (trace_id / span_id)
```

---

## Quickstart (Local Setup)

### 1. Create a virtual environment & install
```bash
python3 -m venv .venv   # or: python3 -m virtualenv .venv
source .venv/bin/activate
pip install -e ".[dev]"
# Optional GCP extras (Secret Manager, Cloud DLP, Cloud Trace):
# pip install -e ".[dev,gcp]"
```

### 2. Configure environment variables
```bash
cp .env.example .env
```
Edit `.env` (gitignored) and choose either:
* **Option A (Google AI Studio):** Set `GOOGLE_GENAI_USE_ENTERPRISE=FALSE` and `GOOGLE_API_KEY=<your-key>`.
* **Option B (Vertex AI):** Run `gcloud auth application-default login` and set `GOOGLE_GENAI_USE_ENTERPRISE=TRUE`, `GOOGLE_CLOUD_PROJECT=<your-project>`, and `GOOGLE_CLOUD_LOCATION=us-central1`.

### 3. Run the agent

#### Interactive CLI (Proactive Greeting + Persistent Sessions + Live HITL Approval)
```bash
python -m scripts.run_cli --session-id demo-1
```
Reuse `--session-id demo-1` after exiting to resume your conversation from SQLite. To reset the synthetic order database back to its initial state, remove `data_local/northstar_support.db`.

#### Google ADK CLI Commands
```bash
# Terminal chat runner
adk run support_triage_agent

# Local visual Web UI (inspect agent handoffs, tool calls, and traces)
adk web . --host 127.0.0.1 --port 8000

# Local HTTP API server (with persistent SQLite sessions)
adk api_server . --host 127.0.0.1 --port 8000 \
  --session_service_uri sqlite+aiosqlite:///./data_local/sessions.db

# Deploy via ADK CLI (examples)
# adk deploy cloud_run --project=<PROJECT_ID> --region=us-central1 support_triage_agent
# adk deploy agent_engine --project=<PROJECT_ID> --region=us-central1 support_triage_agent
```

---

## Automated Tests, Golden Evaluations & Linting

All tests and evaluations run deterministically offline in `< 2` seconds (no live API key required):

```bash
# 12-case golden dataset regression harness
python -m evals.run_evals
python -m evals.run_evals --json

# Full pytest suite (schemas, DB, sessions, memory, multi-agent, guardrails, telemetry, secrets)
pytest

# Linter
ruff check support_triage_agent tests evals scripts
```

GitHub Actions (`.github/workflows/ci.yml`) automatically runs `ruff`, `pytest`, `evals.run_evals`, a secret-leak check, and `terraform validate` on every push and pull request.

---

## Infrastructure as Code (Terraform) & Secret Management

`terraform/` declaratively provisions:
* Required GCP APIs (Cloud Run, Secret Manager, Vertex AI, Cloud Trace, Cloud Logging, Artifact Registry, Cloud DLP)
* A least-privilege runtime Service Account (scoped only to the single Secret Manager secret)
* A Secret Manager secret container (`gemini-api-key`) injected into Cloud Run at runtime
* An Artifact Registry Docker repository and an IAM-authenticated Cloud Run v2 service

```bash
# Validate Terraform locally
terraform -chdir=terraform init -backend=false
terraform -chdir=terraform validate

# Deploy (after pushing your Docker image and adding the secret version out-of-band)
# printf "%s" "$GOOGLE_API_KEY" | gcloud secrets versions add gemini-api-key --data-file=-
# terraform -chdir=terraform apply \
#   -var="project_id=<YOUR_GCP_PROJECT>" \
#   -var="container_image=<REGION>-docker.pkg.dev/<YOUR_GCP_PROJECT>/support-triage-agent/app:latest"
```

---

## AgentOps Code Review Matrix Mapping (95 / 95)

| Pillar | Criterion | Code Evidence |
|---|---|---|
| **1. Tool & Interface Design** | Comprehensive Tool Docstrings | `support_triage_agent/tools.py` (all 5 tools) |
| | Descriptive Naming | `lookup_customer_order_details`, `evaluate_refund_policy_eligibility`, `search_support_knowledge_base`, `issue_approved_customer_refund`, `create_critical_escalation_ticket` |
| | Explicit JSON Schemas | `support_triage_agent/schemas.py` (`StrictSchema`, `export_tool_json_schemas`) |
| | Guided Error Handling | `support_triage_agent/tools.py` (`ToolErrorResponse` with `recovery_instructions`) |
| **2. Context & Memory** | Robust System Instructions | `support_triage_agent/prompts.py` (`GLOBAL_CONSTITUTION` + role instructions) |
| | History Compaction | `support_triage_agent/memory.py` (`EventsCompactionConfig`, `ContextFilterPlugin`) |
| | Persistent Session State | `support_triage_agent/memory.py` (`DatabaseSessionService`) & `database.py` (SQLite) |
| | Async Memory Operations | `support_triage_agent/memory.py` (`AsyncMemoryManager` with `asyncio.create_task`) |
| **3. Orchestration & Logic** | Multi-Agent Patterns | `support_triage_agent/agent.py` (`support_coordinator` → 2 specialist sub-agents) |
| | Strategic Model Routing | `support_triage_agent/agent.py` (`select_model`: `FAST_MODEL` vs `REASONING_MODEL`) |
| | Guardrails & Policy Plugins | `support_triage_agent/guardrails.py` (`PolicyGuardrailPlugin`: input guard, caps, output self-eval) |
| | Human-in-the-Loop Hooks | `support_triage_agent/agent.py` (`FunctionTool(..., require_confirmation=True)`) & `scripts/run_cli.py` |
| **4. Observability & Tracing** | Structured JSON Logging | `support_triage_agent/observability.py` (`structlog` `JSONRenderer`) |
| | Intent vs. Outcome Capture | `support_triage_agent/telemetry_plugin.py` (`tool_intent`/`tool_outcome`, `agent_intent`/`agent_outcome`) |
| | Distributed Tracing | `support_triage_agent/observability.py` & `telemetry_plugin.py` (linked OpenTelemetry spans + log `trace_id`) |
| | PII Redaction | `support_triage_agent/pii_redactor.py` (local regex + optional Google Cloud DLP adapter) |
| **5. Infrastructure & CI/CD** | Automated Evaluation Suites | `evals/golden_dataset.json`, `evals/run_evals.py`, `tests/test_agent_suite.py` |
| | Infrastructure as Code | `terraform/*.tf`, `Dockerfile`, `.github/workflows/ci.yml`, ADK CLI docs above |
| | Secure Secret Management | `support_triage_agent/secrets.py` (Google Cloud Secret Manager + fail-closed prod checks), `.env.example` |
