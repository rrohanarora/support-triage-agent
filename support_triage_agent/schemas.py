"""Strict Pydantic input/output schemas (JSON Schemas) for all agent tools."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictSchema(BaseModel):
    """Base class that rejects any unexpected extra fields."""

    model_config = ConfigDict(extra="forbid")


class ToolErrorResponse(StrictSchema):
    """Standardized error returned by tools so the LLM knows how to recover."""

    status: Literal["error"] = "error"
    error_code: str = Field(description="Short machine-readable error code.")
    message: str = Field(description="Human-readable summary of what went wrong.")
    recoverable: bool = Field(
        default=True,
        description="Whether the agent or user can fix the issue and retry.",
    )
    recovery_instructions: str = Field(
        description="Clear next step for the agent to take or ask the customer."
    )


class OrderLookupInput(StrictSchema):
    """Validated input for looking up a customer order."""

    order_id: str = Field(
        pattern=r"^ORD-\d{3,6}$",
        description="Order ID starting with ORD- followed by 3 to 6 digits (e.g., ORD-101).",
    )


class OrderDetails(StrictSchema):
    """Validated output shape for a single customer order."""

    order_id: str = Field(pattern=r"^ORD-\d{3,6}$")
    customer_name: str = Field(min_length=1, max_length=100)
    item: str = Field(min_length=1, max_length=200)
    category: str = Field(min_length=1, max_length=50)
    amount_usd: float = Field(gt=0, description="Total order amount in USD.")
    status: Literal["processing", "in_transit", "delivered", "refunded"]
    days_since_delivery: int | None = Field(
        default=None,
        ge=0,
        description="Days since delivery, or None if not yet delivered.",
    )


class RefundEligibilityInput(StrictSchema):
    """Validated input for checking whether an order qualifies for a refund."""

    order_id: str = Field(pattern=r"^ORD-\d{3,6}$")
    reason: str = Field(
        min_length=3,
        max_length=300,
        description="Customer's stated reason for requesting a refund.",
    )


class RefundEligibilityResult(StrictSchema):
    """Validated output describing refund eligibility under store policy."""

    order_id: str = Field(pattern=r"^ORD-\d{3,6}$")
    eligible: bool
    max_refund_usd: float = Field(ge=0)
    policy_rule: str
    reason_summary: str


class KnowledgeSearchInput(StrictSchema):
    """Validated input for searching store help/policy articles."""

    query: str = Field(
        min_length=2,
        max_length=200,
        description="Keywords describing the customer's policy or FAQ question.",
    )


class IssueRefundInput(StrictSchema):
    """Validated input for issuing an approved customer refund."""

    order_id: str = Field(pattern=r"^ORD-\d{3,6}$")
    amount_usd: float = Field(
        gt=0,
        le=1000.0,
        description="Refund amount in USD (must be > 0 and <= 1000).",
    )
    reason: str = Field(min_length=3, max_length=300)
    human_approved: bool = Field(
        description="Must be True (confirmed by a human reviewer) before issuing."
    )


class EscalationTicketInput(StrictSchema):
    """Validated input for creating a critical support escalation ticket."""

    order_id: str | None = Field(default=None, pattern=r"^ORD-\d{3,6}$")
    severity: Literal["medium", "high", "critical"]
    summary: str = Field(min_length=5, max_length=500)
    human_approved: bool = Field(
        description="Must be True (confirmed by a human reviewer) before escalating."
    )


class HumanApprovalDecision(StrictSchema):
    """Structured response schema for human-in-the-loop approval prompts."""

    approved: bool = Field(description="True to approve the action, False to reject.")
    reviewer_note: str = Field(default="", max_length=300)


def export_tool_json_schemas() -> dict[str, dict]:
    """Return explicit JSON Schema dictionaries for all tool inputs and errors."""
    return {
        "lookup_customer_order_details": OrderLookupInput.model_json_schema(),
        "evaluate_refund_policy_eligibility": RefundEligibilityInput.model_json_schema(),
        "search_support_knowledge_base": KnowledgeSearchInput.model_json_schema(),
        "issue_approved_customer_refund": IssueRefundInput.model_json_schema(),
        "create_critical_escalation_ticket": EscalationTicketInput.model_json_schema(),
        "order_details_output": OrderDetails.model_json_schema(),
        "refund_eligibility_output": RefundEligibilityResult.model_json_schema(),
        "tool_error_output": ToolErrorResponse.model_json_schema(),
    }
