# utils/supabase_client.py
from typing import Optional
from supabase import acreate_client, AsyncClient
from core.config import settings

_supabase: Optional[AsyncClient] = None
_supabase_admin: Optional[AsyncClient] = None


async def get_supabase() -> AsyncClient:
    """Lazy-initialized async Supabase client using the anon key."""
    global _supabase
    if _supabase is None:
        _supabase = await acreate_client(
            settings.SUPABASE_URL,
            settings.SUPABASE_ANON_KEY,
        )
    return _supabase


async def get_supabase_admin() -> AsyncClient:
    """Lazy-initialized async Supabase admin client using the service role key."""
    global _supabase_admin
    if _supabase_admin is None:
        _supabase_admin = await acreate_client(
            settings.SUPABASE_URL,
            settings.SUPABASE_SERVICE_ROLE_KEY,
        )
    return _supabase_admin


async def create_fresh_supabase() -> AsyncClient:
    """Create an isolated async Supabase client (for session-mutating flows like password reset)."""
    return await acreate_client(
        settings.SUPABASE_URL,
        settings.SUPABASE_ANON_KEY,
    )
