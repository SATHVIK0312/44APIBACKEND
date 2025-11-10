# ApiEndpoints/database.py
import os
import re
import aiosqlite
from contextlib import asynccontextmanager
from fastapi import FastAPI
from .config import DB_URL

def _sqlite_path_from_url(url: str) -> str:
    # Accept forms: sqlite:///C:/path/to/file.db or direct filesystem 'C:/...'
    if url.startswith("sqlite:///"):
        return url[len("sqlite:///"):]
    return url

_PLACEHOLDER_RE = re.compile(r"\$(\d+)")

def _pg_to_sqlite_placeholders(query: str):
    """
    Convert Postgres $1, $2 placeholders to sqlite ? placeholders.
    Returns converted query.
    """
    converted = _PLACEHOLDER_RE.sub("?", query)
    return converted

class SQLiteDBWrapper:
    """
    Light wrapper around an aiosqlite connection to provide asyncpg-like convenience methods:
      - fetchrow(sql, *args) -> dict-like row or None
      - fetch(sql, *args) -> list of rows
      - execute(sql, *args) -> execution result (rowcount or None)
      - executemany(sql, seq_of_args)
      - close()
    """
    def __init__(self, conn: aiosqlite.Connection):
        self._conn = conn
        # Make rows accessible by name
        self._conn.row_factory = aiosqlite.Row

    async def fetchrow(self, query: str, *args):
        sql = _pg_to_sqlite_placeholders(query)
        async with self._conn.execute(sql, args) as cur:
            row = await cur.fetchone()
            if row is None:
                return None
            return dict(row)

    async def fetch(self, query: str, *args):
        sql = _pg_to_sqlite_placeholders(query)
        async with self._conn.execute(sql, args) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def execute(self, query: str, *args):
        sql = _pg_to_sqlite_placeholders(query)
        cur = await self._conn.execute(sql, args)
        await self._conn.commit()
        try:
            return cur.rowcount
        except Exception:
            return None

    async def executemany(self, query: str, seq_of_args):
        sql = _pg_to_sqlite_placeholders(query)
        cur = await self._conn.executemany(sql, seq_of_args)
        await self._conn.commit()
        try:
            return cur.rowcount
        except Exception:
            return None

    async def close(self):
        await self._conn.close()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Optional startup/shutdown logic can be added here
    yield

async def get_db_connection():
    """
    Return a SQLiteDBWrapper instance that provides fetchrow/fetch/execute similar to asyncpg.
    Callers should `await db.close()` when done, or rely on GC at program exit.
    """
    path = _sqlite_path_from_url(DB_URL)
    # Ensure parent dir exists
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    # Ensure file exists (touch). SQLite will create on connect usually, but this avoids 'dir missing' problems.
    open(path, "a").close()
    conn = await aiosqlite.connect(path)
    return SQLiteDBWrapper(conn)

