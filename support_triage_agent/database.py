"""Persistent SQLite storage for orders, policies, refunds, tickets, and memories.

# TODO(security): For production cloud deployments, swap local SQLite for
# Cloud SQL (PostgreSQL) using a least-privilege database user and mTLS.
"""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

_INITIALIZED_PATHS: set[Path] = set()

_SEED_ORDERS = [
    ("ORD-101", "Alex Rivera", "Ceramic Pour-Over Coffee Set", "kitchen", 89.00, "delivered", 5),
    ("ORD-102", "Jordan Lee", "Linen Duvet Cover", "bedding", 240.00, "delivered", 45),
    ("ORD-103", "Sam Patel", "Bamboo Cutting Board Set", "kitchen", 54.50, "in_transit", None),
    ("ORD-104", "Taylor Kim", "Solid Oak Dining Table", "furniture", 1250.00, "delivered", 10),
]

_SEED_ARTICLES = [
    (
        "KB-001",
        "Standard Return & Refund Policy",
        "return,refund,policy,window,days,money,back",
        "Delivered items can be returned for a full refund within 30 days of "
        "delivery. Automated refunds are capped at 1,000 USD per order; "
        "orders above 1,000 USD require an escalation ticket for specialist review. "
        "Refunds appear on the original payment method within 5 to 7 business days.",
    ),
    (
        "KB-002",
        "Damaged & Defective Item Warranty",
        "damaged,defective,broken,warranty,torn,cracked",
        "Items that arrive damaged, broken, or defective are covered by our "
        "90-day defect warranty, even after the standard 30-day return window "
        "has passed. Eligible orders receive a full refund or free replacement.",
    ),
    (
        "KB-003",
        "Shipping & Delivery Times",
        "shipping,delivery,transit,track,tracking,carrier",
        "Standard shipping takes 5 to 7 business days after an order ships. "
        "Express shipping takes 2 business days. Orders currently in transit "
        "cannot be refunded until delivered; if a package is more than 10 days "
        "overdue, escalate to a specialist.",
    ),
    (
        "KB-004",
        "Exchanges & Store Credit",
        "exchange,credit,swap,replace,size,color",
        "Customers outside the 30-day window (without a defect) are not eligible "
        "for a cash refund, but may request a specialist review via an escalation "
        "ticket to discuss one-time store credit options.",
    ),
]


def get_db_path() -> Path:
    """Return the resolved path to the local SQLite database file."""
    raw = os.getenv("DOMAIN_DB_PATH", "./data_local/northstar_support.db")
    return Path(raw).expanduser().resolve()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with auto-commit, rollback on error, and clean close."""
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create tables if missing and insert synthetic starter records once."""
    db_path = get_db_path()
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                customer_name TEXT NOT NULL,
                item TEXT NOT NULL,
                category TEXT NOT NULL,
                amount_usd REAL NOT NULL,
                status TEXT NOT NULL,
                days_since_delivery INTEGER
            );

            CREATE TABLE IF NOT EXISTS knowledge_base (
                article_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                keywords TEXT NOT NULL,
                content TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS refunds (
                refund_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                amount_usd REAL NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id)
            );

            CREATE TABLE IF NOT EXISTS escalation_tickets (
                ticket_id TEXT PRIMARY KEY,
                order_id TEXT,
                severity TEXT NOT NULL,
                summary TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id)
            );

            CREATE TABLE IF NOT EXISTS customer_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        # INSERT OR IGNORE preserves existing updates (e.g., already-refunded orders).
        conn.executemany(
            """
            INSERT OR IGNORE INTO orders
                (order_id, customer_name, item, category, amount_usd, status, days_since_delivery)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            _SEED_ORDERS,
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO knowledge_base (article_id, title, keywords, content)
            VALUES (?, ?, ?, ?)
            """,
            _SEED_ARTICLES,
        )
    _INITIALIZED_PATHS.add(db_path)


def ensure_db() -> None:
    """Initialize the database if it has not been set up yet or was deleted."""
    db_path = get_db_path()
    if db_path not in _INITIALIZED_PATHS or not db_path.exists():
        init_db()


def get_order(order_id: str) -> dict | None:
    """Fetch a single order by ID, or return None if not found."""
    ensure_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT order_id, customer_name, item, category, amount_usd, status, "
            "days_since_delivery FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def search_articles(query_terms: set[str], limit: int = 2) -> list[dict]:
    """Return knowledge base articles ranked by keyword overlap."""
    ensure_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT article_id, title, keywords, content FROM knowledge_base"
        ).fetchall()

    scored: list[tuple[int, dict]] = []
    for row in rows:
        searchable = (
            set(row["keywords"].split(","))
            | {w.lower().strip(".,!?;:") for w in row["title"].split()}
            | {w.lower().strip(".,!?;:") for w in row["content"].split()}
        )
        score = len(query_terms & searchable)
        if score > 0:
            scored.append(
                (
                    score,
                    {
                        "article_id": row["article_id"],
                        "title": row["title"],
                        "content": row["content"],
                    },
                )
            )

    scored.sort(key=lambda item: item[0], reverse=True)
    return [article for _, article in scored[:limit]]


def record_refund(
    refund_id: str,
    order_id: str,
    amount_usd: float,
    reason: str,
) -> dict | None:
    """Atomically mark a delivered order as refunded and save the refund row."""
    ensure_db()
    created_at = datetime.now(UTC).isoformat()
    rounded_amount = round(amount_usd, 2)
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE orders SET status = 'refunded' WHERE order_id = ? AND status = 'delivered'",
            (order_id,),
        )
        if cursor.rowcount != 1:
            return None
        conn.execute(
            "INSERT INTO refunds (refund_id, order_id, amount_usd, reason, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (refund_id, order_id, rounded_amount, reason, "completed", created_at),
        )
    return {
        "refund_id": refund_id,
        "order_id": order_id,
        "amount_usd": rounded_amount,
        "reason": reason,
        "status": "completed",
        "created_at": created_at,
    }


def record_escalation_ticket(
    ticket_id: str,
    order_id: str | None,
    severity: str,
    summary: str,
) -> dict:
    """Save a new escalation ticket in SQLite and return its details."""
    ensure_db()
    created_at = datetime.now(UTC).isoformat()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO escalation_tickets "
            "(ticket_id, order_id, severity, summary, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ticket_id, order_id, severity, summary, "open", created_at),
        )
    return {
        "ticket_id": ticket_id,
        "order_id": order_id,
        "severity": severity,
        "summary": summary,
        "status": "open",
        "created_at": created_at,
    }


def save_memory_note(user_id: str, session_id: str, summary: str) -> None:
    """Persist a short, PII-redacted customer interaction memory note."""
    ensure_db()
    created_at = datetime.now(UTC).isoformat()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO customer_memories (user_id, session_id, summary, created_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, session_id, summary, created_at),
        )


def get_recent_memory_notes(user_id: str, limit: int = 5) -> list[dict]:
    """Fetch the most recent memory notes saved for a given user."""
    ensure_db()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT user_id, session_id, summary, created_at "
            "FROM customer_memories WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]
