# test_sqlite_connection.py
import asyncio
import aiosqlite
from pathlib import Path

DB_PATH = "C:/Users/R_TEJA/Downloads/Database1vscode/temp1.db"

async def main():
    p = Path(DB_PATH)
    print("DB path:", p)
    print("Exists:", p.exists())
    print("Is file:", p.is_file())
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch(exist_ok=True)

    try:
        async with aiosqlite.connect(str(p)) as db:
            db.row_factory = aiosqlite.Row
            print("Connected OK")
            async with db.execute("SELECT name FROM sqlite_master WHERE type='table';") as cur:
                tables = await cur.fetchall()
                print("Tables:", tables)
            # Create a simple users table for testing (adjust columns to match your app)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL
                );
            """)
            # Insert test user (plaintext) — if your app expects hashed password, see below
            await db.execute("INSERT OR IGNORE INTO users (username, password) VALUES (?, ?);", ("pranav", "chetanedc"))
            await db.commit()
            print("Ensured users table and inserted test user (plaintext password).")
    except Exception as e:
        print("DB error:", e)

if __name__ == "__main__":
    asyncio.run(main())
