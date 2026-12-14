"""Multi-agent orchestration, strategic model routing, guardrails, and HITL."""

import os
from typing import Literal

from dotenv import load_dotenv
from google.adk import Agent
from google.adk.apps.app import App, ResumabilityConfig
from google.adk.tools import FunctionTool

from .guardrails import PolicyGuardrailPlugin
from .memory import create_compaction_config, create_context_filter_plugin
from .observability import configure_logging, configure_tracing
from .prompts import (
    COORDINATOR_INSTRUCTION,
    ORDER_AND_KB_INSTRUCTION,
    REFUND_SPECIALIST_INSTRUCTION,
)
from .secrets import bootstrap_secrets
from .telemetry_plugin import TelemetryPlugin
from .tools import (
    create_critical_escalation_ticket,
    evaluate_refund_policy_eligibility,
    issue_approved_customer_refund,
    lookup_customer_order_details,
    search_support_knowledge_base,
)

load_dotenv(override=False)
bootstrap_secrets()
configure_tracing()
configure_logging()


def select_model(tier: Literal["fast", "reasoning"]) -> str:
    """Route each agent to the right Gemini model based on task complexity."""
    if tier == "reasoning":
        return os.getenv("REASONING_MODEL", "gemini-4-neon").strip()
    return os.getenv("FAST_MODEL", "gemini-3.8-flash").strip()


# Wrap high-stakes tools in ADK's native Human-in-the-Loop confirmation gate.
approved_refund_tool = FunctionTool(
    issue_approved_customer_refund,
    require_confirmation=True,
)
approved_escalation_tool = FunctionTool(
    create_critical_escalation_ticket,
    require_confirmation=True,
)

order_and_kb_agent = Agent(
    name="order_and_kb_agent",
    model=select_model("fast"),
    description=(
        "Handles simple order status lookups and general Northstar Goods FAQ or "
        "policy questions (shipping times, return window, warranty info, exchanges)."
    ),
    instruction=ORDER_AND_KB_INSTRUCTION,
    tools=[
        lookup_customer_order_details,
        search_support_knowledge_base,
    ],
)

refund_dispute_specialist = Agent(
    name="refund_dispute_specialist",
    model=select_model("reasoning"),
    description=(
        "Handles refund eligibility checks, damaged/defective warranty exceptions, "
        "refund issuance, high-value orders over 1,000 USD, and escalation tickets."
    ),
    instruction=REFUND_SPECIALIST_INSTRUCTION,
    tools=[
        lookup_customer_order_details,
        evaluate_refund_policy_eligibility,
        approved_refund_tool,
        approved_escalation_tool,
    ],
)

root_agent = Agent(
    name="support_coordinator",
    model=select_model("fast"),
    description="Frontline coordinator that greets customers and routes to specialists.",
    instruction=COORDINATOR_INSTRUCTION,
    sub_agents=[
        order_and_kb_agent,
        refund_dispute_specialist,
    ],
)

app = App(
    name="support_triage_agent",
    root_agent=root_agent,
    plugins=[
        PolicyGuardrailPlugin(),
        TelemetryPlugin(),
        create_context_filter_plugin(),
    ],
    events_compaction_config=create_compaction_config(),
    resumability_config=ResumabilityConfig(is_resumable=True),
)
