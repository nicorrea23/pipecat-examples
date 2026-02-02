import json
import os
from datetime import datetime

import aiosqlite

DB_PATH = os.path.join(os.path.dirname(__file__), "calls.db")


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                call_sid TEXT UNIQUE,
                to_number TEXT,
                from_number TEXT,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ended_at TIMESTAMP,
                status TEXT DEFAULT 'active'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                call_id INTEGER REFERENCES calls(id),
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                channel TEXT DEFAULT 'voice',
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await _ensure_calls_columns(db)
        await db.commit()

def normalize_context(context: dict | None) -> dict[str, str]:
    if not context:
        return {}
    return {str(k): "" if v is None else str(v) for k, v in context.items()}


def dump_context(context: dict | str | None) -> str | None:
    if context is None:
        return None
    if isinstance(context, str):
        return context
    return json.dumps(context, ensure_ascii=False)


def load_context(context_json: str | None) -> dict[str, str]:
    if not context_json:
        return {}
    try:
        data = json.loads(context_json)
    except Exception:
        return {}
    if isinstance(data, dict):
        return normalize_context(data)
    return {}


async def create_call(
    call_sid: str,
    to_number: str,
    from_number: str,
    context: dict | str | None = None,
    system_prompt: str | None = None,
) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_calls_columns(db)
        context_json = dump_context(context)
        cursor = await db.execute(
            "INSERT INTO calls (call_sid, to_number, from_number, context_json, system_prompt) VALUES (?, ?, ?, ?, ?)",
            (call_sid, to_number, from_number, context_json, system_prompt),
        )
        await db.commit()
        return cursor.lastrowid


async def add_message(call_id: int, role: str, content: str, channel: str = "voice"):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO messages (call_id, role, content, channel) VALUES (?, ?, ?, ?)",
            (call_id, role, content, channel),
        )
        await db.commit()


async def mark_call_ended(call_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE calls SET ended_at = ?, status = 'paused' WHERE id = ?",
            (datetime.utcnow().isoformat(), call_id),
        )
        await db.commit()


async def reactivate_call(call_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE calls SET status = 'active', ended_at = NULL WHERE id = ?",
            (call_id,),
        )
        await db.commit()


async def update_call_metadata(
    call_id: int,
    context: dict | str | None = None,
    system_prompt: str | None = None,
):
    fields = []
    values = []
    if context is not None:
        fields.append("context_json = ?")
        values.append(dump_context(context))
    if system_prompt is not None:
        fields.append("system_prompt = ?")
        values.append(system_prompt)
    if not fields:
        return
    values.append(call_id)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_calls_columns(db)
        await db.execute(
            f"UPDATE calls SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        await db.commit()


async def get_call(call_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM calls WHERE id = ?", (call_id,))
        row = await cursor.fetchone()
        return _row_to_dict(cursor.description, row) if row else None


async def get_calls():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM calls ORDER BY started_at DESC"
        )
        rows = await cursor.fetchall()
        return [_row_to_dict(cursor.description, row) for row in rows]


def _row_to_dict(cursor_description, row):
    """Convert a raw database row to a dict using cursor column names."""
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    try:
        return dict(row)
    except (TypeError, ValueError):
        # Fallback: use cursor description to map columns
        columns = [col[0] for col in cursor_description]
        return dict(zip(columns, row))


async def get_call_with_messages(call_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_calls_columns(db)
        cursor = await db.execute("SELECT * FROM calls WHERE id = ?", (call_id,))
        call_row = await cursor.fetchone()
        if not call_row:
            return None
        call = _row_to_dict(cursor.description, call_row)

        cursor = await db.execute(
            "SELECT * FROM messages WHERE call_id = ? ORDER BY timestamp ASC",
            (call_id,),
        )
        msg_rows = await cursor.fetchall()
        messages = [_row_to_dict(cursor.description, m) for m in msg_rows]

        return {
            "call": call,
            "messages": messages,
        }


async def save_summary(call_id: int, summary: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await _ensure_calls_columns(db)
        await db.execute(
            "UPDATE calls SET summary = ? WHERE id = ?",
            (summary, call_id),
        )
        await db.commit()


async def update_call_status(call_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE calls SET status = ? WHERE id = ?",
            (status, call_id),
        )
        await db.commit()


async def _ensure_calls_columns(db: aiosqlite.Connection):
    cursor = await db.execute("PRAGMA table_info(calls)")
    columns = {row["name"] for row in await cursor.fetchall()}
    if "context_json" not in columns:
        await db.execute("ALTER TABLE calls ADD COLUMN context_json TEXT")
    if "system_prompt" not in columns:
        await db.execute("ALTER TABLE calls ADD COLUMN system_prompt TEXT")
    if "summary" not in columns:
        await db.execute("ALTER TABLE calls ADD COLUMN summary TEXT")
