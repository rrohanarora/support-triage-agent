"""Schema-validated tools backed by persistent SQLite storage."""

import sqlite3
import uuid

from pydantic import ValidationError

from . import database
from .schemas import (
    EscalationTicketInput,
    IssueRefundInput,
    KnowledgeSearchInput,
    OrderDetails,
    OrderLookupInput,
    RefundEligibilityInput,
    RefundEligibilityResult,
    ToolErrorResponse,
)

_DEFECT_KEYWORDS = {"damaged", "defective", "broken", "cracked", "torn", "faulty", "warranty"}
_STOP_WORDS = {
    "a", "an", "the", "is", "are", "do", "does", "how", "what",
    "i", "my", "to", "for", "of", "in", "on", "can", "you", "your",
}
_MAX_AUTO_TOOL_REFUND_USD = 1000.0


def _error(
    error_code: str,
    message: str,
    recovery_instructions: str,
    *,
    recoverable: bool = True,
) -> dict:
    """Build a schema-validated error dictionary with recovery guidance."""
    return ToolErrorResponse(
        error_code=error_code,
        message=message,
        recoverable=recoverable,
        recovery_instructions=recovery_instructions,
    ).model_dump()


def _db_error() -> dict:
    """Return a safe generic error without exposing raw SQL details."""
    return _error(
        "DATABASE_UNAVAILABLE",
        "Unable to access support records right now.",
        "Apologize for the temporary system issue and ask the customer to try again shortly.",
    )


def lookup_customer_order_details(order_id: str) -> dict:
    """Look up the details and delivery status of a customer order by its order ID.

    Use this tool whenever a customer asks about their order status, item,
    amount, or delivery age, or before evaluating a refund request.

    Args:
        order_id: Unique order ID in the format ``ORD-XXX`` (3 to 6 digits,
            for example ``ORD-101``). Case-insensitive.

    Returns:
        ``{"status": "success", "order": <OrderDetails>}`` if found, otherwise
        a ``ToolErrorResponse`` dictionary with ``recovery_instructions``.
    """
    try:
        payload = OrderLookupInput(order_id=order_id.strip().upper())
    except ValidationError:
        return _error(
            "INVALID_ORDER_ID_FORMAT",
            f"'{order_id}' does not match the required ORD-XXX format.",
            "Ask the customer to share their order ID in the format ORD-XXX "
            "(for example, ORD-101) from their order confirmation.",
        )

    try:
        raw_order = database.get_order(payload.order_id)
    except sqlite3.Error:
        return _db_error()

    if raw_order is None:
        return _error(
            "ORDER_NOT_FOUND",
            f"No order was found with ID '{payload.order_id}'.",
            "Inform the customer the order ID could not be found, ask them to "
            "double-check the number, and offer to escalate if needed.",
        )

    validated_order = OrderDetails(**raw_order).model_dump()
    return {"status": "success", "order": validated_order}


def evaluate_refund_policy_eligibility(order_id: str, reason: str) -> dict:
    """Evaluate whether a specific order qualifies for a refund under store policy.

    Checks delivery status, whether the order was already refunded, the 30-day
    standard return window, and the 90-day damaged/defective item warranty.

    Args:
        order_id: Unique order ID in the format ``ORD-XXX`` (e.g., ``ORD-101``).
        reason: Short description (3-300 characters) of why the customer wants
            a refund (e.g., ``"item arrived damaged"`` or ``"changed mind"``).

    Returns:
        ``{"status": "success", "eligibility": <RefundEligibilityResult>}`` or
        a ``ToolErrorResponse`` dictionary with ``recovery_instructions``.
    """
    try:
        payload = RefundEligibilityInput(
            order_id=order_id.strip().upper(),
            reason=reason.strip(),
        )
    except ValidationError as exc:
        return _error(
            "INVALID_REFUND_CHECK_INPUT",
            f"Invalid input for refund eligibility check: {exc.errors()[0]['msg']}.",
            "Ensure order_id matches ORD-XXX and ask the customer for a brief "
            "reason (at least 3 characters) explaining why they want a refund.",
        )

    try:
        order = database.get_order(payload.order_id)
    except sqlite3.Error:
        return _db_error()

    if order is None:
        return _error(
            "ORDER_NOT_FOUND",
            f"Cannot evaluate refund because order '{payload.order_id}' was not found.",
            "Verify the order ID with the customer using lookup_customer_order_details.",
        )

    if order["status"] == "refunded":
        result = RefundEligibilityResult(
            order_id=payload.order_id,
            eligible=False,
            max_refund_usd=0.0,
            policy_rule="ALREADY_REFUNDED",
            reason_summary="This order has already been refunded.",
        )
    elif order["status"] != "delivered" or order["days_since_delivery"] is None:
        result = RefundEligibilityResult(
            order_id=payload.order_id,
            eligible=False,
            max_refund_usd=0.0,
            policy_rule="NOT_YET_DELIVERED",
            reason_summary=(
                f"Order is currently '{order['status']}'. Refunds can only be "
                "evaluated after delivery, unless escalated as a lost package."
            ),
        )
    else:
        days = order["days_since_delivery"]
        reason_words = {
            word.strip(".,!?;:").lower() for word in payload.reason.split()
        }
        is_defect = bool(reason_words & _DEFECT_KEYWORDS)

        if days <= 30:
            over_cap_note = (
                " Note: amount exceeds the 1,000 USD tool limit and requires escalation."
                if order["amount_usd"] > _MAX_AUTO_TOOL_REFUND_USD
                else ""
            )
            result = RefundEligibilityResult(
                order_id=payload.order_id,
                eligible=True,
                max_refund_usd=order["amount_usd"],
                policy_rule="STANDARD_30_DAY_WINDOW",
                reason_summary=(
                    f"Delivered {days} days ago (within the 30-day return window)."
                    f"{over_cap_note}"
                ),
            )
        elif is_defect and days <= 90:
            result = RefundEligibilityResult(
                order_id=payload.order_id,
                eligible=True,
                max_refund_usd=order["amount_usd"],
                policy_rule="DEFECT_WARRANTY_90_DAY",
                reason_summary=(
                    f"Delivered {days} days ago (past 30 days), but eligible under "
                    "the 90-day damaged/defective item warranty."
                ),
            )
        else:
            result = RefundEligibilityResult(
                order_id=payload.order_id,
                eligible=False,
                max_refund_usd=0.0,
                policy_rule="OUTSIDE_RETURN_WINDOW",
                reason_summary=(
                    f"Delivered {days} days ago, which is outside the 30-day "
                    "standard return window with no reported defect."
                ),
            )

    return {"status": "success", "eligibility": result.model_dump()}


def search_support_knowledge_base(query: str) -> dict:
    """Search Northstar Goods help and policy articles by keyword query.

    Use this tool to answer general questions about shipping times, return
    windows, warranties, exchanges, or store credit. Never invent store policies.

    Args:
        query: Short keyword search string (2-200 characters), such as
            ``"shipping delivery times"`` or ``"damaged warranty"``.

    Returns:
        ``{"status": "success", "articles": [...]}`` containing up to 2 best
        matching articles, or a ``ToolErrorResponse`` if nothing matches.
    """
    try:
        payload = KnowledgeSearchInput(query=query.strip())
    except ValidationError:
        return _error(
            "INVALID_SEARCH_QUERY",
            "Search query must be between 2 and 200 characters.",
            "Retry with 1 to 5 clear keywords such as 'shipping', 'refund', or 'warranty'.",
        )

    query_terms = {
        word.strip(".,!?;:").lower()
        for word in payload.query.split()
        if word.strip(".,!?;:").lower() not in _STOP_WORDS
    }

    try:
        top_articles = database.search_articles(query_terms, limit=2)
    except sqlite3.Error:
        return _db_error()

    if not top_articles:
        return _error(
            "NO_MATCHING_ARTICLES",
            f"No knowledge base articles matched '{payload.query}'.",
            "Try broader keywords (available topics: returns/refunds, damaged "
            "warranty, shipping/delivery, exchanges/store credit), or offer to "
            "escalate the customer's question to a human specialist.",
        )

    return {"status": "success", "articles": top_articles}


def issue_approved_customer_refund(
    order_id: str,
    amount_usd: float,
    reason: str,
    human_approved: bool = False,
) -> dict:
    """Issue a refund for a delivered, eligible order AFTER explicit human approval.

    High-stakes action: only call with ``human_approved=True`` after a human
    reviewer has explicitly approved the exact order ID and refund amount.
    Maximum single refund allowed by this tool is 1,000.00 USD.

    Args:
        order_id: Unique order ID in the format ``ORD-XXX``.
        amount_usd: Positive refund amount in USD (must be ``<= 1000.00`` and
            no greater than the order total).
        reason: Brief explanation (3-300 characters) for the refund record.
        human_approved: Must be ``True`` only after explicit human approval.

    Returns:
        ``{"status": "success", "refund": {...}}`` on completion, or a
        ``ToolErrorResponse`` explaining why the refund was blocked.
    """
    try:
        payload = IssueRefundInput(
            order_id=order_id.strip().upper(),
            amount_usd=amount_usd,
            reason=reason.strip(),
            human_approved=human_approved,
        )
    except ValidationError as exc:
        return _error(
            "INVALID_REFUND_REQUEST",
            f"Refund input validation failed: {exc.errors()[0]['msg']}.",
            "Verify order_id is ORD-XXX and amount_usd is between 0.01 and "
            "1000.00 USD. For refunds over 1,000 USD, use "
            "create_critical_escalation_ticket instead.",
        )

    if not payload.human_approved:
        return _error(
            "HUMAN_APPROVAL_REQUIRED",
            f"Refund of {payload.amount_usd:.2f} USD for {payload.order_id} requires human approval.",
            "Do NOT issue the refund yet. Clearly summarize the order ID, item, "
            "refund amount, and reason, and ask a human for explicit approval.",
        )

    try:
        order = database.get_order(payload.order_id)
    except sqlite3.Error:
        return _db_error()

    if order is None:
        return _error(
            "ORDER_NOT_FOUND",
            f"Order '{payload.order_id}' does not exist.",
            "Confirm the order ID with the customer before retrying.",
        )

    if order["status"] == "refunded":
        return _error(
            "ALREADY_REFUNDED",
            f"Order '{payload.order_id}' has already been refunded.",
            "Inform the customer that a refund has already been processed for this order.",
            recoverable=False,
        )

    if order["status"] != "delivered":
        return _error(
            "ORDER_NOT_DELIVERED",
            f"Order '{payload.order_id}' has status '{order['status']}' and cannot be refunded yet.",
            "Explain that refunds require delivery first, or offer to create an "
            "escalation ticket if the shipment is overdue.",
        )

    if payload.amount_usd > order["amount_usd"]:
        return _error(
            "REFUND_EXCEEDS_ORDER_TOTAL",
            f"Requested {payload.amount_usd:.2f} USD exceeds order total of {order['amount_usd']:.2f} USD.",
            f"Retry with an amount no greater than {order['amount_usd']:.2f} USD.",
        )

    refund_id = f"REF-{uuid.uuid4().hex[:8].upper()}"
    try:
        record = database.record_refund(
            refund_id=refund_id,
            order_id=payload.order_id,
            amount_usd=payload.amount_usd,
            reason=payload.reason,
        )
    except sqlite3.Error:
        return _db_error()

    if record is None:
        return _error(
            "ALREADY_REFUNDED",
            f"Order '{payload.order_id}' could not be refunded because its status changed.",
            "Re-check the order using lookup_customer_order_details.",
            recoverable=False,
        )

    return {"status": "success", "refund": record}


def create_critical_escalation_ticket(
    severity: str,
    summary: str,
    order_id: str | None = None,
    human_approved: bool = False,
) -> dict:
    """Create a support escalation ticket for a human specialist to review.

    Use this for refunds over 1,000 USD, overdue/lost shipments, policy
    exceptions, or unresolved customer disputes. Requires human approval.

    Args:
        severity: Ticket priority — one of ``"medium"``, ``"high"``, or ``"critical"``.
        summary: Concise description (5-500 characters) of the issue and context.
        order_id: Optional related order ID in the format ``ORD-XXX``.
        human_approved: Must be ``True`` only after explicit human approval.

    Returns:
        ``{"status": "success", "ticket": {...}}`` on creation, or a
        ``ToolErrorResponse`` with ``recovery_instructions``.
    """
    cleaned_order_id = order_id.strip().upper() if order_id and order_id.strip() else None
    try:
        payload = EscalationTicketInput(
            order_id=cleaned_order_id,
            severity=severity.strip().lower(),  # type: ignore[arg-type]
            summary=summary.strip(),
            human_approved=human_approved,
        )
    except ValidationError as exc:
        return _error(
            "INVALID_ESCALATION_INPUT",
            f"Escalation ticket validation failed: {exc.errors()[0]['msg']}.",
            "Use severity 'medium', 'high', or 'critical', a summary of 5-500 "
            "characters, and an optional order_id in ORD-XXX format.",
        )

    if not payload.human_approved:
        return _error(
            "HUMAN_APPROVAL_REQUIRED",
            f"Creating a '{payload.severity}' escalation ticket requires human approval.",
            "Summarize the proposed escalation ticket (severity, order ID, and "
            "summary) and ask a human to confirm before creating it.",
        )

    try:
        if payload.order_id and database.get_order(payload.order_id) is None:
            return _error(
                "ORDER_NOT_FOUND",
                f"Cannot attach unknown order '{payload.order_id}' to the escalation ticket.",
                "Verify the order ID with the customer, or omit order_id if unrelated to an order.",
            )

        ticket = database.record_escalation_ticket(
            ticket_id=f"TKT-{uuid.uuid4().hex[:8].upper()}",
            order_id=payload.order_id,
            severity=payload.severity,
            summary=payload.summary,
        )
    except sqlite3.Error:
        return _db_error()

    return {"status": "success", "ticket": ticket}
