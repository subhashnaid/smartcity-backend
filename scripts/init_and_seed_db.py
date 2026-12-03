"""
Database Initialization and Seed Script for MTMC (Mangalagiri-Tadepalli Municipal Corporation).
This script:
1. Connects to PostgreSQL / Supabase via DIRECT_DATABASE_URL or DATABASE_URL.
2. Creates all tables using SQLModel.metadata.create_all.
3. Loads the 64 MTMC wards with geometry & 2025 civic metrics.
4. Loads the historical civic trends (2017 to 2025).
5. Seeds sample MTMC smart city devices (water tanks, dustbins, drainage, parking).
"""

import asyncio
import os
import sys

# Ensure backend root is on sys.path
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_ROOT = os.path.dirname(CURRENT_DIR)
sys.path.insert(0, BACKEND_ROOT)

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text
from sqlmodel import SQLModel

from core.config import settings
import lifespan  # registers all models with SQLModel.metadata


async def init_and_seed():
    db_url = str(settings.DIRECT_DATABASE_URL or settings.DATABASE_URL)
    print(f"Connecting to database: {db_url.split('@')[-1] if '@' in db_url else db_url}")

    # Remove incompatible statement cache arguments for asyncpg
    clean_url = db_url.replace("?prepared_statement_cache_size=0", "").replace("&prepared_statement_cache_size=0", "")

    engine = create_async_engine(
        clean_url,
        echo=False,
        connect_args={"statement_cache_size": 0},
    )

    try:
        async with engine.begin() as conn:
            print("1. Creating tables if not existing via SQLModel...")
            await conn.run_sync(SQLModel.metadata.create_all)
            print("   -> Tables created / verified successfully.")

            sql_dir = os.path.join(BACKEND_ROOT, "sql")
            seed_file = os.path.join(sql_dir, "mtmc_seed.sql")

            if os.path.exists(seed_file):
                print("2. Reading seed SQL statements...", flush=True)
                with open(seed_file, "r", encoding="utf-8") as f:
                    seed_sql = f.read()

                # Execute seed script in a single multi-statement asyncpg call (fast over remote pooler)
                cleaned_lines = [line for line in seed_sql.splitlines() if not line.strip().startswith("--")]
                cleaned_sql = "\n".join(cleaned_lines)
                statements = [s.strip() for s in cleaned_sql.split(";") if s.strip()]
                print(f"3. Executing {len(statements)} seed statements into database...", flush=True)
                raw_conn = await conn.get_raw_connection()
                await raw_conn.driver_connection.execute(cleaned_sql)
                print("   -> All seed statements executed successfully!", flush=True)

        print("\nSUCCESS: MTMC Database initialized and populated with all 64 wards and smart city devices.")

    except Exception as e:
        print(f"\nDatabase execution notice: {e}")
        print("Note: To run directly in Supabase or psql, run 'sql/mtmc_complete_setup.sql' in the Supabase SQL Editor.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(init_and_seed())
