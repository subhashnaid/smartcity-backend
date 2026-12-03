# db/session.py
from contextlib import contextmanager
from typing import Any, AsyncGenerator, Callable, Generator
from uuid import uuid4
from fastapi import Depends
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
from core.config import Settings, settings

# Pgbouncer URL (port 6543) — every normal app connection (HTTP requests,
# WebSockets, the scheduler) goes through here so pgbouncer can multiplex
# them into far fewer real Postgres backend connections. DIRECT_DATABASE_URL
# (port 5432) is reserved for one-off DDL/schema work — see
# lifespan.py's create_db_and_tables(), which opens its own short-lived
# direct-connection engine for that instead of using this one.
_db_url = str(settings.DATABASE_URL)
for _stale in ("prepared_statement_cache_size=0", "statement_cache_size=0"):
    _db_url = _db_url.replace(f"?{_stale}", "").replace(f"&{_stale}", "")

# NullPool + a unique name per prepared statement — the documented SQLAlchemy
# fix for asyncpg + pgbouncer (see the "Prepared Statement Name with
# PGBouncer" section of sqlalchemy.dialects.postgresql.asyncpg, and
# https://github.com/MagicStack/asyncpg/issues/837). SQLAlchemy's asyncpg
# dialect calls asyncpg's .prepare() directly for every query, using an
# auto-incrementing name (__asyncpg_stmt_1__, _2__, ...) scoped to each
# pooled connection object — statement_cache_size=0 does NOT change this, it
# only disables a different, unused code path. Under pgbouncer's
# transaction-pooling mode, two long-lived SQLAlchemy-pooled connections can
# each get proxied to the same real backend at different times; if their
# counters ever line up, the second PREPARE collides with a statement the
# first one never got to clean up (DuplicatePreparedStatementError). NullPool
# means every checkout is a fresh asyncpg connection with its own counter
# starting at 1 and a short lifetime (pgbouncer itself still pools the real
# backend connections, so this isn't "no pooling" — it's "let pgbouncer be
# the only pool"); prepared_statement_name_func makes each statement's name
# additionally unique so even that narrow window can't collide.
engine = create_async_engine(
    _db_url,
    echo=False,
    poolclass=NullPool,
    connect_args={
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
        "command_timeout": 60,
        "server_settings": {"application_name": "smart_city_backend"},
    },
)

async_session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

def get_session_factory() -> Callable[[], AsyncSession]:
    return async_session_maker

async def influx_query(flux: str):
    """Execute a Flux query asynchronously against InfluxDB."""
    async with InfluxDBClientAsync(
        url=settings.INFLUX_URL,
        token=settings.INFLUX_TOKEN,
        org=settings.INFLUX_ORG,
        timeout=5000,
    ) as client:
        return await client.query_api().query(flux)

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session


# ─────────────────────────────────────────────────────────────────────────────
# Synchronous SQLAlchemy engine/session helpers for WG-01 & WG-03 services
# ─────────────────────────────────────────────────────────────────────────────

_WG_ENGINE_CACHE: dict[str, Engine] = {}
_WG_SESSION_FACTORY_CACHE: dict[str, sessionmaker[Session]] = {}
WG01_ADVISORY_LOCK_KEY = 901001


def _build_wg_connect_args(url: str, *, pooled: bool) -> dict[str, Any]:
    args: dict[str, Any] = {}
    if "supabase.com" in url or "supabase.co" in url:
        args["sslmode"] = "require"
    if pooled or ":6543/" in url:
        args["prepare_threshold"] = None
    return args


def get_engine(cfg: Settings | None = None, *, direct: bool = False) -> Engine:
    active_cfg = cfg or settings
    url = active_cfg.effective_direct_url if direct else active_cfg.database_url
    if not url:
        raise RuntimeError("DATABASE_URL is not configured.")
    cache_key = f"{url}|{active_cfg.wg01_db_schema or ''}|{direct}"
    eng = _WG_ENGINE_CACHE.get(cache_key)
    if eng is None:
        eng = create_engine(
            url,
            pool_pre_ping=True,
            future=True,
            connect_args=_build_wg_connect_args(url, pooled=not direct),
        )
        if active_cfg.wg01_db_schema:
            schema_name = active_cfg.wg01_db_schema

            @event.listens_for(eng, "connect")
            def _set_search_path(dbapi_conn: Any, _rec: Any) -> None:
                with dbapi_conn.cursor() as cur:
                    cur.execute(f'SET search_path TO "{schema_name}", public')

        _WG_ENGINE_CACHE[cache_key] = eng
    return eng


def get_session_factory_sync(cfg: Settings | None = None, *, direct: bool = False) -> sessionmaker[Session]:
    active_cfg = cfg or settings
    eng = get_engine(active_cfg, direct=direct)
    cache_key = f"{eng.url}|{active_cfg.wg01_db_schema or ''}|{direct}"
    factory = _WG_SESSION_FACTORY_CACHE.get(cache_key)
    if factory is None:
        factory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
        _WG_SESSION_FACTORY_CACHE[cache_key] = factory
    return factory


@contextmanager
def session_scope(cfg: Settings | None = None, *, direct: bool = True) -> Generator[Session, None, None]:
    session = get_session_factory_sync(cfg, direct=direct)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_wg_db() -> Generator[Session, None, None]:
    session = get_session_factory_sync(settings, direct=False)()
    try:
        yield session
    finally:
        session.close()


def try_advisory_lock(session: Session, lock_key: int = WG01_ADVISORY_LOCK_KEY) -> bool:
    result = session.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": lock_key}).scalar()
    return bool(result)


def release_advisory_lock(session: Session, lock_key: int = WG01_ADVISORY_LOCK_KEY) -> None:
    session.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": lock_key})


def get_wg01_repository(session: Session = Depends(get_wg_db)):
    from services.wg01_repository import PostgresWG01Repository
    return PostgresWG01Repository(session)


def get_wg03_repository(session: Session = Depends(get_wg_db)):
    from services.wg03_repository import PostgresWG03Repository
    return PostgresWG03Repository(session)
