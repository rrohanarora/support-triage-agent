"""Interactive CLI with proactive greeting, persistent sessions, HITL, and async memory."""

import argparse
import asyncio
import uuid

from google.adk import Runner
from google.genai import types

from support_triage_agent.agent import app
from support_triage_agent.memory import AsyncMemoryManager, create_session_service
from support_triage_agent.pii_redactor import redact_text

WELCOME_GREETING = (
    "Hello! Welcome to Northstar Goods Support. I can help you check order "
    "status, review shipping or return policies, evaluate refund eligibility, "
    "or escalate complex issues. How can I help you today?"
)


async def run_turn(
    runner: Runner,
    user_id: str,
    session_id: str,
    message: types.Content,
) -> str:
    """Run one user turn and interactively pause for any HITL confirmation requests."""
    pending_message: types.Content | None = message
    last_reply = ""

    while pending_message is not None:
        confirmation_call = None
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=pending_message,
        ):
            for call in event.get_function_calls():
                if call.name == "adk_request_confirmation":
                    confirmation_call = call
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if part.text:
                        print(f"[{event.author}]: {part.text}")
                        last_reply = part.text

        if confirmation_call is None:
            break

        orig = (confirmation_call.args or {}).get("originalFunctionCall", {})
        print("\n=== HUMAN APPROVAL REQUIRED ===")
        print(f"Tool:      {orig.get('name', 'unknown_tool')}")
        print(f"Arguments: {orig.get('args', {})}")
        choice = input("Approve this action? (yes/no): ").strip().lower()
        approved = choice in {"y", "yes"}
        print(f"Decision recorded: {'APPROVED' if approved else 'REJECTED'}\n")

        pending_message = types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        id=confirmation_call.id,
                        name="adk_request_confirmation",
                        response={"confirmed": approved},
                    )
                )
            ],
        )

    return last_reply


async def run_chat(user_id: str, session_id: str) -> None:
    """Start or resume a persistent support session."""
    memory_manager = AsyncMemoryManager(redactor=redact_text)
    async with create_session_service() as session_service:
        existing = await session_service.get_session(
            app_name=app.name, user_id=user_id, session_id=session_id
        )
        if existing is None:
            await session_service.create_session(
                app_name=app.name, user_id=user_id, session_id=session_id
            )
            print(f"\n[support_coordinator]: {WELCOME_GREETING}\n")
        else:
            print(
                f"\n[support_coordinator]: Welcome back! Resuming session "
                f"'{session_id}'. How can I help?\n"
            )

        runner = Runner(app=app, session_service=session_service)
        try:
            while True:
                try:
                    user_text = input("[user]: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if not user_text:
                    continue
                if user_text.lower() in {"exit", "quit"}:
                    break

                message = types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=user_text)],
                )
                reply = await run_turn(runner, user_id, session_id, message)
                if reply:
                    memory_manager.schedule_consolidation(
                        user_id=user_id,
                        session_id=session_id,
                        user_text=user_text,
                        agent_text=reply,
                    )
        finally:
            await memory_manager.flush()
            print("Goodbye! Session and memory notes saved.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Northstar Goods support agent.")
    parser.add_argument("--user-id", default="demo_customer", help="Customer user ID.")
    parser.add_argument(
        "--session-id",
        default=f"session-{uuid.uuid4().hex[:6]}",
        help="Session ID (reuse the same ID to resume a previous conversation).",
    )
    args = parser.parse_args()
    asyncio.run(run_chat(user_id=args.user_id, session_id=args.session_id))


if __name__ == "__main__":
    main()
