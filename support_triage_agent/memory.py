"""Persistent session factory, history compaction, and async memory consolidation."""

import asyncio
import logging
import os
from collections.abc import Callable
from pathlib import Path

from google.adk.apps.app import EventsCompactionConfig
from google.adk.plugins.context_filter_plugin import ContextFilterPlugin
from google.adk.sessions import DatabaseSessionService

from . import database

logger = logging.getLogger(__name__)


def create_session_service(db_url: str | None = None) -> DatabaseSessionService:
    """Create a persistent ADK session service backed by SQLite (or PostgreSQL).

    Uses ``sqlite+aiosqlite`` locally so conversation history and state persist
    across restarts. Set ``SESSION_DB_URL`` to a PostgreSQL ``postgresql+asyncpg``
    URL for production deployments.
    """
    resolved_url = db_url or os.getenv(
        "SESSION_DB_URL", "sqlite+aiosqlite:///./data_local/sessions.db"
    )
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if resolved_url.startswith(prefix):
            raw_path = resolved_url.removeprefix(prefix)
            if raw_path and raw_path != ":memory:":
                Path(raw_path).expanduser().resolve().parent.mkdir(
                    parents=True, exist_ok=True
                )
            break
    return DatabaseSessionService(db_url=resolved_url)


def create_compaction_config(
    interval: int | None = None,
    overlap: int | None = None,
) -> EventsCompactionConfig:
    """Configure ADK sliding-window event compaction to prevent context bloat."""
    compaction_interval = interval or int(os.getenv("COMPACTION_INTERVAL_TURNS", "4"))
    overlap_size = overlap if overlap is not None else int(
        os.getenv("COMPACTION_OVERLAP_TURNS", "1")
    )
    return EventsCompactionConfig(
        compaction_interval=compaction_interval,
        overlap_size=overlap_size,
    )


def create_context_filter_plugin(
    max_invocations: int | None = None,
) -> ContextFilterPlugin:
    """Create a plugin that trims the prompt context to the latest N turns."""
    keep = max_invocations or int(os.getenv("MAX_INVOCATIONS_IN_CONTEXT", "6"))
    return ContextFilterPlugin(num_invocations_to_keep=keep)


def _build_compact_note(user_text: str, agent_text: str, max_chars: int = 240) -> str:
    """Condense a single user/agent turn into a short, bounded memory note."""
    user_clean = " ".join(user_text.split())[:100]
    agent_clean = " ".join(agent_text.split())[:120]
    return f"User asked: {user_clean} | Agent replied: {agent_clean}"[:max_chars]


class AsyncMemoryManager:
    """Writes consolidated customer memory notes in non-blocking background tasks."""

    def __init__(self, redactor: Callable[[str], str] | None = None) -> None:
        self._redactor = redactor
        # Keep strong references to background tasks so Python doesn't drop them early.
        self._pending_tasks: set[asyncio.Task[None]] = set()

    @property
    def pending_count(self) -> int:
        """Number of background memory writes currently in flight."""
        return len(self._pending_tasks)

    def schedule_consolidation(
        self,
        user_id: str,
        session_id: str,
        user_text: str,
        agent_text: str,
    ) -> asyncio.Task[None]:
        """Queue a non-blocking background task to summarize and persist a turn."""
        task = asyncio.create_task(
            self._consolidate_and_store(user_id, session_id, user_text, agent_text)
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task

    async def _consolidate_and_store(
        self,
        user_id: str,
        session_id: str,
        user_text: str,
        agent_text: str,
    ) -> None:
        """Build, redact (if configured), and save the note off the main event loop."""
        try:
            summary = _build_compact_note(user_text, agent_text)
            if self._redactor is not None:
                summary = self._redactor(summary)
            await asyncio.to_thread(database.save_memory_note, user_id, session_id, summary)
        except Exception as exc:
            # Never log raw user text here; background memory errors must not crash chat.
            logger.warning("Background memory save failed: %s", type(exc).__name__)

    async def load_recent_memories(self, user_id: str, limit: int = 5) -> list[dict]:
        """Load recent memory notes for a user without blocking the event loop."""
        return await asyncio.to_thread(database.get_recent_memory_notes, user_id, limit)

    async def flush(self) -> None:
        """Wait for all pending background memory tasks to finish (for clean shutdown)."""
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)
