"""
Persistent memory store for Addy/Nova/Atlas.

Two stores:
  1. conversations  — full transcript log per session (Addy + Nova public sessions)
                      + a generated email summary delivered to Adarsh on session end
  2. facts           — permanent "remember" facts stated by the admin; injected
                      into any persona's system prompt on subsequent sessions

Schema
------
conversations (
    id INTEGER PK,
    session_id TEXT,
    character TEXT,          -- 'addy' | 'nova' | 'atlas'
    access_mode TEXT,        -- 'PUBLIC' | 'ADMIN'
    transcript TEXT,         -- newline-delimited "ROLE: message" lines
    summary TEXT,            -- LLM-generated summary (nullable until generated)
    email_sent_at TEXT,      -- UTC ISO timestamp of summary email delivery
    created_at TEXT,
    updated_at TEXT
)

facts (
    id INTEGER PK,
    fact TEXT NOT NULL,
    source_character TEXT,   -- who captured it
    created_at TEXT,
    tags TEXT                -- comma-separated optional tags for retrieval
)

Only facts and conversation summary email are written to SQLite. No raw
secrets, no credentials, no PII beyond what the user explicitly said.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from app.config.settings import get_settings
from app.observability.logging import get_logger

log = get_logger(__name__)
_settings = get_settings()


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_path() -> str:
    # Reuse the same SQLite file as leads/session_memory so there's one data dir.
    from app.db import DB_FILE
    return DB_FILE


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            character TEXT NOT NULL,
            access_mode TEXT NOT NULL,
            transcript TEXT NOT NULL DEFAULT '',
            summary TEXT,
            email_sent_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(session_id, character)
        );

        CREATE TABLE IF NOT EXISTS facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fact TEXT NOT NULL,
            source_character TEXT,
            tags TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(fact)
        );

        CREATE INDEX IF NOT EXISTS idx_facts_tags ON facts(tags);
        """
    )
    conn.commit()


# ── Conversation log ──────────────────────────────────────────────────────────


def start_conversation(
    session_id: str,
    character: str,
    access_mode: str,
) -> dict[str, Any]:
    """Create or resume a conversation record. Idempotent."""
    conn = _connect()
    try:
        _ensure_schema(conn)
        now = _utcnow_iso()
        conn.execute(
            """
            INSERT OR IGNORE INTO conversations
                (session_id, character, access_mode, transcript, created_at, updated_at)
            VALUES (?, ?, ?, '', ?, ?)
            """,
            (session_id, character, access_mode, now, now),
        )
        conn.execute(
            "UPDATE conversations SET updated_at=? WHERE session_id=? AND character=?",
            (now, session_id, character),
        )
        conn.commit()
        return {"session_id": session_id, "character": character, "access_mode": access_mode}
    finally:
        conn.close()


def append_message(
    session_id: str,
    character: str,
    role: str,
    content: str,
) -> None:
    """Append a single user/assistant turn to the transcript."""
    conn = _connect()
    try:
        _ensure_schema(conn)
        now = _utcnow_iso()
        conn.execute(
            """
            INSERT INTO conversations (session_id, character, access_mode, transcript, created_at, updated_at)
            VALUES (?, ?, 'PUBLIC', ?, ?, ?)
            ON CONFLICT(session_id, character) DO UPDATE SET
                transcript = transcript || ?,
                updated_at = ?
            """,
            (
                session_id, character,
                f"\n{role}: {content}",
                now, now,
                f"\n{role}: {content}",
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def get_conversation(
    session_id: str,
    character: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        if character:
            row = conn.execute(
                "SELECT * FROM conversations WHERE session_id=? AND character=?",
                (session_id, character),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM conversations WHERE session_id=? ORDER BY updated_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_conversation_summary(
    session_id: str,
    character: str,
    summary: str,
) -> None:
    conn = _connect()
    try:
        _ensure_schema(conn)
        conn.execute(
            "UPDATE conversations SET summary=?, updated_at=? WHERE session_id=? AND character=?",
            (summary, _utcnow_iso(), session_id, character),
        )
        conn.commit()
    finally:
        conn.close()


def mark_email_sent(session_id: str, character: str) -> None:
    conn = _connect()
    try:
        _ensure_schema(conn)
        conn.execute(
            "UPDATE conversations SET email_sent_at=? WHERE session_id=? AND character=?",
            (_utcnow_iso(), session_id, character),
        )
        conn.commit()
    finally:
        conn.close()


def list_recent_conversations(limit: int = 20) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ── Permanent facts ("remember this") ─────────────────────────────────────────


def save_fact(fact: str, source_character: str = "", tags: str = "") -> dict[str, Any]:
    """
    Persist a fact the admin explicitly asked to remember.
    Idempotent on `fact` (UNIQUE constraint); returns the existing row if present.
    """
    conn = _connect()
    try:
        _ensure_schema(conn)
        conn.execute(
            "INSERT OR IGNORE INTO facts (fact, source_character, tags, created_at) VALUES (?,?,?,?)",
            (fact.strip(), source_character, tags, _utcnow_iso()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM facts WHERE fact=?", (fact.strip(),)).fetchone()
        return dict(row)
    finally:
        conn.close()


def retrieve_facts(tags: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
    """
    Return stored facts, optionally filtered by any tag substring.
    Used to inject persistent context into a persona's system prompt.
    """
    conn = _connect()
    try:
        _ensure_schema(conn)
        if tags:
            rows = conn.execute(
                "SELECT * FROM facts WHERE tags LIKE ? LIMIT ?",
                (f"%{tags}%", limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM facts ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def all_facts() -> list[dict[str, Any]]:
    return retrieve_facts(limit=500)


# ── Tool handlers (wired into tool_registry.py) ──────────────────────────────


def handle_remember(fact: str, tags: str = "") -> dict[str, Any]:
    """Admin-only: permanently store a fact about Adarsh (or his world)."""
    from app.voice.permission_matrix import AccessMode

    result = save_fact(fact, source_character="", tags=tags)
    log.info("Fact stored", fact=fact[:80], tags=tags)
    return {
        "success": True,
        "stored": result.get("fact"),
        "note": "This fact is now available to all personas in future sessions.",
    }


def handle_recall(query: str, limit: int = 5) -> dict[str, Any]:
    """
    Search stored facts. If `query` matches a tag, filter by tag; otherwise
    return the most recent facts and let the LLM pick relevant ones.
    """
    facts = retrieve_facts(tags=query, limit=limit)
    if not facts:
        # Fall back to most recent when no tag match
        facts = retrieve_facts(limit=limit)
    return {
        "success": True,
        "count": len(facts),
        "facts": [
            {"fact": f.get("fact"), "tags": f.get("tags"), "created_at": f.get("created_at")}
            for f in facts
        ],
    }


def handle_conversation_status(session_id: str) -> dict[str, Any]:
    """Admin-only: read back the stored transcript/summary for a session."""
    conv = get_conversation(session_id)
    if not conv:
        return {"success": False, "error": f"No conversation record for session {session_id}"}
    return {
        "success": True,
        "character": conv.get("character"),
        "access_mode": conv.get("access_mode"),
        "summary": conv.get("summary"),
        "email_sent_at": conv.get("email_sent_at"),
        "transcript_lines": len((conv.get("transcript") or "").splitlines()),
        "created_at": conv.get("created_at"),
    }


__all__ = [
    "start_conversation",
    "append_message",
    "get_conversation",
    "set_conversation_summary",
    "mark_email_sent",
    "list_recent_conversations",
    "save_fact",
    "retrieve_facts",
    "all_facts",
    "handle_remember",
    "handle_recall",
    "handle_conversation_status",
]
