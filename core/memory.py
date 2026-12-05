import sqlite3
import time


async def add_to_long_term_memory(text: str, metadata: dict = None):
    """Saves preferences or constraints to SQLite user_facts."""
    category = (metadata or {}).get("category", "General")
    try:
        conn = sqlite3.connect(".files/test.db")
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO user_facts (id, category, fact, confidence, updated_at) VALUES (?, ?, ?, ?, ?)",
                (str(time.time()), category, text, 100, str(time.time())),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


async def query_long_term_memory(query: str, k: int = 5) -> str:
    """Searches past context in SQLite user_facts to inform the current task."""
    try:
        conn = sqlite3.connect(".files/test.db")
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT category, fact FROM user_facts WHERE fact LIKE ? OR category LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (f"%{query}%", f"%{query}%", k),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        if not rows:
            return "No specific past context found."
        return "\n".join(f"- [{cat}] {fact}" for cat, fact in rows)
    except Exception:
        return "No specific past context found."
