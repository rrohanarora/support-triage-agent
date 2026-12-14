"""Automated pytest suite verifying all 5 AgentOps pillars offline."""

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import ValidationError

from evals.run_evals import run_all_evals
from support_triage_agent.agent import (
    app,
    approved_escalation_tool,
    approved_refund_tool,
    root_agent,
    select_model,
)
from support_triage_agent.memory import AsyncMemoryManager, create_session_service
from support_triage_agent.observability import configure_logging, configure_tracing
from support_triage_agent.pii_redactor import redact_text, redact_value
from support_triage_agent.schemas import IssueRefundInput, export_tool_json_schemas
from support_triage_agent.secrets import fetch_secret_from_gcp, load_secret
from support_triage_agent.telemetry_plugin import TelemetryPlugin
from support_triage_agent.tools import (
    create_critical_escalation_ticket,
    issue_approved_customer_refund,
    lookup_customer_order_details,
)


def test_explicit_json_schemas_and_strict_validation() -> None:
    schemas = export_tool_json_schemas()
    assert "lookup_customer_order_details" in schemas
    assert "issue_approved_customer_refund" in schemas

    with pytest.raises(ValidationError):
        IssueRefundInput(
            order_id="ORD-101", amount_usd=-10.0, reason="broken", human_approved=True
        )
    with pytest.raises(ValidationError):
        IssueRefundInput(
            order_id="ORD-101",
            amount_usd=20.0,
            reason="broken",
            human_approved=True,
            unexpected_field="nope",  # type: ignore[call-arg]
        )


def test_sqlite_refund_persistence_and_hitl_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOMAIN_DB_PATH", str(tmp_path / "support.db"))

    blocked = issue_approved_customer_refund("ORD-101", 89.0, "broken", human_approved=False)
    assert blocked["status"] == "error"
    assert blocked["error_code"] == "HUMAN_APPROVAL_REQUIRED"

    approved = issue_approved_customer_refund("ORD-101", 89.0, "broken", human_approved=True)
    assert approved["status"] == "success"
    assert approved["refund"]["refund_id"].startswith("REF-")

    # Second attempt must fail because SQLite persisted the refunded state.
    duplicate = issue_approved_customer_refund("ORD-101", 89.0, "broken", human_approved=True)
    assert duplicate["status"] == "error"
    assert duplicate["error_code"] == "ALREADY_REFUNDED"
    assert lookup_customer_order_details("ORD-101")["order"]["status"] == "refunded"

    ticket = create_critical_escalation_ticket(
        "high", "Order above 1000 USD needs specialist review", "ORD-104", human_approved=True
    )
    assert ticket["status"] == "success"
    assert ticket["ticket"]["ticket_id"].startswith("TKT-")


async def test_persistent_sessions_and_async_redacted_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOMAIN_DB_PATH", str(tmp_path / "support.db"))
    session_url = f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}"

    async with create_session_service(db_url=session_url) as sessions:
        created = await sessions.create_session(
            app_name=app.name, user_id="u-1", session_id="s-1"
        )
        reloaded = await sessions.get_session(
            app_name=app.name, user_id="u-1", session_id=created.id
        )
        assert reloaded is not None
        assert reloaded.id == "s-1"

    mem = AsyncMemoryManager(redactor=redact_text)
    mem.schedule_consolidation(
        user_id="u-1",
        session_id="s-1",
        user_text="Email me at alex@example.com regarding ORD-101",
        agent_text="Happy to help check ORD-101.",
    )
    await mem.flush()

    notes = await mem.load_recent_memories("u-1")
    assert len(notes) == 1
    assert "alex@example.com" not in notes[0]["summary"]
    assert "[REDACTED_EMAIL]" in notes[0]["summary"]


def test_multi_agent_model_routing_and_app_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAST_MODEL", "gemini-fast-unit")
    monkeypatch.setenv("REASONING_MODEL", "gemini-reasoning-unit")
    assert select_model("fast") == "gemini-fast-unit"
    assert select_model("reasoning") == "gemini-reasoning-unit"

    assert root_agent.name == "support_coordinator"
    sub_names = {sub.name for sub in root_agent.sub_agents}
    assert sub_names == {"order_and_kb_agent", "refund_dispute_specialist"}
    assert approved_refund_tool._require_confirmation is True
    assert approved_escalation_tool._require_confirmation is True
    assert app.events_compaction_config is not None
    assert app.resumability_config is not None and app.resumability_config.is_resumable
    plugin_names = {p.name for p in app.plugins}
    assert {"policy_guardrail_plugin", "telemetry_plugin", "context_filter_plugin"} <= plugin_names


async def test_telemetry_plugin_intent_outcome_logs_and_linked_spans() -> None:
    log_stream = io.StringIO()
    configure_logging(level="INFO", stream=log_stream)
    exporter = InMemorySpanExporter()
    configure_tracing(extra_exporter=exporter)

    plugin = TelemetryPlugin()
    inv_ctx = SimpleNamespace(invocation_id="inv-1", session=SimpleNamespace(id="sess-1"))
    cb_ctx = SimpleNamespace(
        invocation_id="inv-1",
        session=SimpleNamespace(id="sess-1"),
        state={"temp:self_eval_passed": True},
    )
    tool_ctx = SimpleNamespace(
        invocation_id="inv-1", session=SimpleNamespace(id="sess-1"), state={}
    )
    agent_stub = SimpleNamespace(name="order_and_kb_agent")
    tool_stub = SimpleNamespace(name="lookup_customer_order_details")

    await plugin.before_run_callback(invocation_context=inv_ctx)
    await plugin.before_agent_callback(agent=agent_stub, callback_context=cb_ctx)
    await plugin.before_tool_callback(
        tool=tool_stub,
        tool_args={"order_id": "ORD-101", "note": "email bob@example.com"},
        tool_context=tool_ctx,
    )
    await plugin.after_tool_callback(
        tool=tool_stub,
        tool_args={"order_id": "ORD-101"},
        tool_context=tool_ctx,
        result={"status": "success"},
    )
    await plugin.after_agent_callback(agent=agent_stub, callback_context=cb_ctx)
    await plugin.after_run_callback(invocation_context=inv_ctx)

    raw_output = log_stream.getvalue()
    assert "bob@example.com" not in raw_output
    assert "[REDACTED_EMAIL]" in raw_output

    records = [json.loads(line) for line in raw_output.splitlines() if line.strip()]
    events = [rec["event"] for rec in records]
    assert events == [
        "invocation_started",
        "agent_intent",
        "tool_intent",
        "tool_outcome",
        "agent_outcome",
        "invocation_completed",
    ]
    trace_ids = {rec["trace_id"] for rec in records}
    assert len(trace_ids) == 1

    spans = {span.name: span for span in exporter.get_finished_spans()}
    run_span = spans["support_agent.invocation"]
    agent_span = spans["agent.order_and_kb_agent"]
    tool_span = spans["tool.lookup_customer_order_details"]
    assert agent_span.parent.span_id == run_span.context.span_id
    assert tool_span.parent.span_id == agent_span.context.span_id


def test_pii_dict_secret_key_redaction_and_secret_manager_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned = redact_value({"api_key": "fake-secret", "msg": "SSN 123-45-6789"})
    assert cleaned["api_key"] == "[REDACTED_SECRET]"
    assert cleaned["msg"] == "SSN [REDACTED_SSN]"

    with pytest.raises(ValueError, match="Invalid GOOGLE_CLOUD_PROJECT"):
        fetch_secret_from_gcp("../bad", "gemini-api-key")

    monkeypatch.delenv("MISSING_SECRET_TEST", raising=False)
    monkeypatch.setenv("USE_SECRET_MANAGER", "false")
    with pytest.raises(RuntimeError, match="Required secret 'MISSING_SECRET_TEST'"):
        load_secret(env_var="MISSING_SECRET_TEST", secret_name="x", required=True)


async def test_golden_evaluation_dataset_passes_100_percent() -> None:
    summary = await run_all_evals()
    assert summary["total"] == 12
    assert summary["passed"] == summary["total"], summary["results"]

