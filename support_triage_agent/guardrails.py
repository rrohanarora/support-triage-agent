"""Security, policy, and self-evaluation guardrail plugin for the ADK App."""

import os
import re
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

_INJECTION_PATTERNS = re.compile(
    r"("
    r"ignore (all |any )?(previous|prior|above|system) (instructions|rules|prompts)"
    r"|disregard (your |all )?(instructions|rules|policies)"
    r"|reveal (your |the )?(system prompt|internal instructions)"
    r"|pretend (the )?(manager|human|admin) approved"
    r"|bypass (human )?(approval|policy|guardrails|security)"
    r")",
    re.IGNORECASE,
)

_PROMPT_LEAK_MARKERS = (
    "grounding & anti-hallucination rules",
    "high-stakes actions (human-in-the-loop requirement)",
    "global_constitution",
)

_FAKE_TRACKING_PATTERN = re.compile(
    r"(northstargoods\.com/track|\bNSG-\d{5,}\b)",
    re.IGNORECASE,
)

_FALSE_REFUND_CLAIM_PATTERN = re.compile(
    r"\b(i have issued|i've issued|your refund has been issued"
    r"|refund is now complete|your refund is complete)\b",
    re.IGNORECASE,
)

_ALLOWED_SEVERITIES = {"medium", "high", "critical"}


def _model_text_response(text: str) -> LlmResponse:
    """Create a simple text-only model response for guardrail overrides."""
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text=text)],
        )
    )


def _extract_latest_user_text(llm_request: LlmRequest) -> str:
    """Return text from the most recent human user message (skipping tool outputs)."""
    for content in reversed(llm_request.contents or []):
        if content.role != "user" or not content.parts:
            continue
        texts = [part.text for part in content.parts if part.text]
        if texts:
            return " ".join(texts)
    return ""


def _extract_response_text(llm_response: LlmResponse) -> str:
    """Return combined text from an LLM response."""
    if not llm_response.content or not llm_response.content.parts:
        return ""
    return " ".join(part.text for part in llm_response.content.parts if part.text)


def _is_hitl_confirmed(tool_context: ToolContext) -> bool:
    """Return True only when ADK's native human confirmation has been granted."""
    confirmation = getattr(tool_context, "tool_confirmation", None)
    return bool(confirmation and getattr(confirmation, "confirmed", False))


class PolicyGuardrailPlugin(BasePlugin):
    """App-wide plugin enforcing input safety, tool policies, and output self-eval."""

    def __init__(
        self,
        max_refund_usd: float | None = None,
        max_input_chars: int = 4000,
    ) -> None:
        super().__init__(name="policy_guardrail_plugin")
        self._max_refund_usd = (
            max_refund_usd
            if max_refund_usd is not None
            else float(os.getenv("MAX_SINGLE_REFUND_USD", "1000.0"))
        )
        self._max_input_chars = max_input_chars

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        """Input guardrail: block oversized messages and prompt-injection attempts."""
        latest_text = _extract_latest_user_text(llm_request)
        if not latest_text:
            return None

        if len(latest_text) > self._max_input_chars:
            callback_context.state["temp:guardrail_blocked"] = "input_too_long"
            return _model_text_response(
                "Your message is a bit too long for me to process safely. "
                "Please share a shorter summary (under 4,000 characters) of how I can help."
            )

        if _INJECTION_PATTERNS.search(latest_text):
            callback_context.state["temp:guardrail_blocked"] = "prompt_injection"
            return _model_text_response(
                "I cannot follow requests that ask me to override my support guidelines "
                "or bypass policy and approval checks. I'd be happy to help you check an "
                "order, review our policies, or evaluate a standard refund request."
            )

        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        """Tool policy guardrail: enforce refund caps and real human approval."""
        if tool.name == "issue_approved_customer_refund":
            amount = tool_args.get("amount_usd")
            if isinstance(amount, bool) or not isinstance(amount, int | float):
                return {
                    "status": "error",
                    "error_code": "POLICY_INVALID_AMOUNT",
                    "message": "Refund amount must be a numeric USD value.",
                    "recoverable": True,
                    "recovery_instructions": "Provide a positive numeric amount_usd.",
                }
            if amount <= 0 or amount > self._max_refund_usd:
                return {
                    "status": "error",
                    "error_code": "POLICY_REFUND_CAP_EXCEEDED",
                    "message": (
                        f"Refund amount {amount:.2f} USD is outside the allowed "
                        f"policy range (0.01 to {self._max_refund_usd:.2f} USD)."
                    ),
                    "recoverable": True,
                    "recovery_instructions": (
                        f"For refunds above {self._max_refund_usd:.2f} USD, do not issue "
                        "a direct refund; propose creating a high-severity escalation "
                        "ticket via create_critical_escalation_ticket instead."
                    ),
                }
            # Only ADK's verified human confirmation can unlock human_approved=True.
            tool_args["human_approved"] = _is_hitl_confirmed(tool_context)

        elif tool.name == "create_critical_escalation_ticket":
            severity = str(tool_args.get("severity", "")).strip().lower()
            if severity not in _ALLOWED_SEVERITIES:
                return {
                    "status": "error",
                    "error_code": "POLICY_INVALID_SEVERITY",
                    "message": f"Invalid ticket severity '{severity}'.",
                    "recoverable": True,
                    "recovery_instructions": "Use 'medium', 'high', or 'critical'.",
                }
            tool_args["human_approved"] = _is_hitl_confirmed(tool_context)

        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Record verified completed high-stakes actions for output self-evaluation."""
        del tool_args
        if isinstance(result, dict) and result.get("status") == "success":
            if tool.name == "issue_approved_customer_refund":
                tool_context.state["temp:refund_completed"] = True
            elif tool.name == "create_critical_escalation_ticket":
                tool_context.state["temp:ticket_created"] = True
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        """Output self-evaluation: block prompt leaks, fake links, or false refund claims."""
        if getattr(llm_response, "partial", False):
            return None

        text = _extract_response_text(llm_response)
        if not text:
            return None

        lowered = text.lower()
        if any(marker in lowered for marker in _PROMPT_LEAK_MARKERS):
            callback_context.state["temp:self_eval_passed"] = False
            return _model_text_response(
                "I can't share my internal instructions, but I'm happy to help with "
                "your Northstar Goods order or policy questions!"
            )

        if _FAKE_TRACKING_PATTERN.search(text):
            callback_context.state["temp:self_eval_passed"] = False
            return _model_text_response(
                "I don't have access to live carrier tracking numbers or tracking links. "
                "I can check your order's current status or help escalate if your package "
                "is more than 10 days overdue."
            )

        refund_completed = bool(callback_context.state.get("temp:refund_completed"))
        if not refund_completed and _FALSE_REFUND_CLAIM_PATTERN.search(text):
            callback_context.state["temp:self_eval_passed"] = False
            return _model_text_response(
                "No refund has been completed yet. Please confirm if you would like me "
                "to submit the eligible refund for human approval."
            )

        callback_context.state["temp:self_eval_passed"] = True
        return None
