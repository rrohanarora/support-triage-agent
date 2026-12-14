"""ADK plugin capturing intent vs. outcome JSON logs and nested OpenTelemetry spans."""

import time
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from .observability import get_logger, get_tracer


def _extract_ids(ctx: Any) -> tuple[str, str]:
    """Safely extract (invocation_id, session_id) from any ADK context object."""
    invocation_id = getattr(ctx, "invocation_id", None) or "unknown"
    session = getattr(ctx, "session", None)
    session_id = getattr(session, "id", None) or getattr(ctx, "session_id", None) or "unknown"
    return str(invocation_id), str(session_id)


class TelemetryPlugin(BasePlugin):
    """Records structured intent/outcome logs and links OpenTelemetry spans end-to-end."""

    def __init__(self) -> None:
        super().__init__(name="telemetry_plugin")
        self._logger = get_logger("telemetry_plugin")
        self._tracer = get_tracer("support_triage_agent")
        self._run_spans: dict[str, tuple[Span, float]] = {}
        self._agent_spans: dict[str, list[tuple[Span, float]]] = {}
        self._tool_spans: dict[tuple[str, str], list[tuple[Span, float]]] = {}

    def _current_parent_context(self, inv_id: str) -> Any:
        """Return OpenTelemetry context for the innermost active span in this invocation."""
        agent_stack = self._agent_spans.get(inv_id)
        if agent_stack:
            return trace.set_span_in_context(agent_stack[-1][0])
        run_entry = self._run_spans.get(inv_id)
        if run_entry:
            return trace.set_span_in_context(run_entry[0])
        return None

    async def before_run_callback(
        self, *, invocation_context: InvocationContext
    ) -> types.Content | None:
        inv_id, session_id = _extract_ids(invocation_context)
        span = self._tracer.start_span(
            "support_agent.invocation",
            attributes={"session.id": session_id, "invocation.id": inv_id},
        )
        self._run_spans[inv_id] = (span, time.perf_counter())
        with trace.use_span(span, end_on_exit=False):
            self._logger.info(
                "invocation_started",
                session_id=session_id,
                invocation_id=inv_id,
            )
        return None

    async def before_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> types.Content | None:
        inv_id, session_id = _extract_ids(callback_context)
        span = self._tracer.start_span(
            f"agent.{agent.name}",
            context=self._current_parent_context(inv_id),
            attributes={"agent.name": agent.name, "session.id": session_id},
        )
        self._agent_spans.setdefault(inv_id, []).append((span, time.perf_counter()))
        with trace.use_span(span, end_on_exit=False):
            self._logger.info(
                "agent_intent",
                agent_name=agent.name,
                session_id=session_id,
                invocation_id=inv_id,
            )
        return None

    async def after_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> types.Content | None:
        inv_id, session_id = _extract_ids(callback_context)
        stack = self._agent_spans.get(inv_id, [])
        if not stack:
            return None
        span, start = stack.pop()
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        span.set_attribute("agent.duration_ms", duration_ms)
        with trace.use_span(span, end_on_exit=False):
            self._logger.info(
                "agent_outcome",
                agent_name=agent.name,
                outcome="completed",
                duration_ms=duration_ms,
                self_eval_passed=callback_context.state.get("temp:self_eval_passed"),
                session_id=session_id,
                invocation_id=inv_id,
            )
        span.end()
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        inv_id, session_id = _extract_ids(tool_context)
        span = self._tracer.start_span(
            f"tool.{tool.name}",
            context=self._current_parent_context(inv_id),
            attributes={"tool.name": tool.name, "session.id": session_id},
        )
        self._tool_spans.setdefault((inv_id, tool.name), []).append(
            (span, time.perf_counter())
        )
        with trace.use_span(span, end_on_exit=False):
            self._logger.info(
                "tool_intent",
                tool_name=tool.name,
                intended_args=dict(tool_args),
                session_id=session_id,
                invocation_id=inv_id,
            )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        del tool_args
        inv_id, session_id = _extract_ids(tool_context)
        stack = self._tool_spans.get((inv_id, tool.name), [])
        span, start = stack.pop() if stack else (None, time.perf_counter())
        duration_ms = round((time.perf_counter() - start) * 1000, 2)

        outcome = result.get("status", "completed") if isinstance(result, dict) else "completed"
        error_code = result.get("error_code") if isinstance(result, dict) else None

        if span is not None:
            span.set_attribute("tool.outcome", str(outcome))
            span.set_attribute("tool.duration_ms", duration_ms)
            if error_code:
                span.set_attribute("tool.error_code", str(error_code))
            with trace.use_span(span, end_on_exit=False):
                self._logger.info(
                    "tool_outcome",
                    tool_name=tool.name,
                    outcome=outcome,
                    error_code=error_code,
                    duration_ms=duration_ms,
                    session_id=session_id,
                    invocation_id=inv_id,
                )
            span.end()
        else:
            self._logger.info(
                "tool_outcome",
                tool_name=tool.name,
                outcome=outcome,
                error_code=error_code,
                duration_ms=duration_ms,
                session_id=session_id,
                invocation_id=inv_id,
            )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        del tool_args
        inv_id, session_id = _extract_ids(tool_context)
        stack = self._tool_spans.get((inv_id, tool.name), [])
        span, start = stack.pop() if stack else (None, time.perf_counter())
        duration_ms = round((time.perf_counter() - start) * 1000, 2)

        if span is not None:
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            with trace.use_span(span, end_on_exit=False):
                self._logger.error(
                    "tool_outcome",
                    tool_name=tool.name,
                    outcome="exception",
                    error_type=type(error).__name__,
                    duration_ms=duration_ms,
                    session_id=session_id,
                    invocation_id=inv_id,
                )
            span.end()
        return None

    async def after_run_callback(
        self, *, invocation_context: InvocationContext
    ) -> None:
        inv_id, session_id = _extract_ids(invocation_context)
        # Clean up any spans that stayed open if a step exited early.
        for key in [k for k in self._tool_spans if k[0] == inv_id]:
            for span, _ in self._tool_spans.pop(key, []):
                span.end()
        for span, _ in self._agent_spans.pop(inv_id, []):
            span.end()

        run_entry = self._run_spans.pop(inv_id, None)
        if run_entry is not None:
            span, start = run_entry
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            span.set_attribute("invocation.duration_ms", duration_ms)
            with trace.use_span(span, end_on_exit=False):
                self._logger.info(
                    "invocation_completed",
                    duration_ms=duration_ms,
                    session_id=session_id,
                    invocation_id=inv_id,
                )
            span.end()
