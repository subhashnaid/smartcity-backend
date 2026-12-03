# auth/security.py
import asyncio
from dataclasses import dataclass
import time
from typing import Dict, List, Literal, Optional

import httpx
import jwt
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from db.session import get_db
from models.users import User

bearer_scheme = HTTPBearer()

_JWKS_URL = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
_JWKS_TTL_SECONDS = 3600
_jwks_cache: Dict[str, dict] = {}
_jwks_cached_at: float = 0.0
_jwks_lock = asyncio.Lock()


async def _refresh_jwks(force: bool = False) -> Dict[str, dict]:
    """Fetch and cache Supabase JWKS public keys asynchronously."""
    global _jwks_cache, _jwks_cached_at
    now = time.monotonic()
    if not force and _jwks_cache and (now - _jwks_cached_at) < _JWKS_TTL_SECONDS:
        return _jwks_cache

    async with _jwks_lock:
        now = time.monotonic()
        if not force and _jwks_cache and (now - _jwks_cached_at) < _JWKS_TTL_SECONDS:
            return _jwks_cache
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(_JWKS_URL)
            resp.raise_for_status()
            keys = resp.json().get("keys", [])
        _jwks_cache = {k["kid"]: k for k in keys if "kid" in k}
        _jwks_cached_at = time.monotonic()
        return _jwks_cache


async def _get_signing_key(token: str):
    """Resolve JWT signing key asynchronously from cached JWKS (or HS256 secret fallback)."""
    header = jwt.get_unverified_header(token)
    alg = header.get("alg", "")
    kid = header.get("kid")

    if alg == "HS256" and settings.SUPABASE_JWT_SECRET:
        return settings.SUPABASE_JWT_SECRET

    keys = await _refresh_jwks()
    jwk_dict = keys.get(kid) if kid else (next(iter(keys.values()), None))
    if not jwk_dict:
        # Force refresh once in case Supabase rotated keys
        keys = await _refresh_jwks(force=True)
        jwk_dict = keys.get(kid) if kid else (next(iter(keys.values()), None))
    if not jwk_dict:
        raise jwt.InvalidTokenError("Signing key not found in JWKS.")
    return jwt.PyJWK(jwk_dict).key


async def _decode_supabase_token(token: str) -> dict:
    try:
        key = await _get_signing_key(token)
        payload = jwt.decode(
            token,
            key,
            algorithms=["ES256", "RS256", "HS256"],
            options={"verify_aud": False},
        )
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired. Please log in again.",
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token.",
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials.",
        )


async def get_authenticated_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    Base dependency: Verifies the JWT asynchronously and retrieves the User from the database,
    but does NOT check roles. Do not use this directly in routes.
    """
    payload = await _decode_supabase_token(credentials.credentials)

    user_id: Optional[str] = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing subject claim.",
        )

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found. Please sign up.",
        )

    return user


class RoleChecker:
    """
    Dependency factory for robust Role-Based Access Control (RBAC).
    """

    def __init__(self, allowed_roles: List[str]):
        self.allowed_roles = allowed_roles

    async def __call__(self, user: User = Depends(get_authenticated_user)) -> User:
        if user.role not in self.allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied. Requires one of the following roles: {', '.join(self.allowed_roles)}.",
            )
        return user


# 1. Dashboard Routes (Blocks public users from management APIs)
get_current_user = RoleChecker(["admin", "operator"])

# 2. Public Application Routes (Blocks staff from strictly-public flows if needed)
get_current_public_user = RoleChecker(["public"])

# 3. Shared Routes (Accessible by both Dashboard staff and Public App drivers)
get_shared_user = RoleChecker(["admin", "operator", "public"])


async def verify_access_token(token: str) -> Optional[dict]:
    """
    Returns the User payload dict asynchronously if valid, None otherwise.
    Used for WebSocket query-param authentication.
    """
    try:
        key = await _get_signing_key(token)
        payload = jwt.decode(
            token,
            key,
            algorithms=["ES256", "RS256", "HS256"],
            options={"verify_aud": False},
        )
        return payload  # has "sub" = user_id
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Role dependency for Water Supply & Grievance (WG-01 / WG-03) routes
# ─────────────────────────────────────────────────────────────────────────────

WgRole = Literal["viewer", "operator", "admin"]
_WG_ROLE_RANK: dict[str, int] = {"viewer": 1, "operator": 2, "admin": 3}
_wg_optional_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedUser:
    subject: str
    role: WgRole
    auth_mode: str


def _normalize_wg_role(raw_role: Optional[str]) -> WgRole:
    if not raw_role:
        return "viewer"
    low = raw_role.lower()
    if low in ("admin", "superadmin", "administrator"):
        return "admin"
    if low in ("operator", "supervisor"):
        return "operator"
    return "viewer"


async def get_wg_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_wg_optional_bearer),
    x_dev_role: Optional[str] = Header(default=None, alias="X-Dev-Role"),
) -> AuthenticatedUser:
    if settings.WG01_AUTH_MODE == "dev":
        if settings.ENV.lower() == "production":
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Dev auth forbidden in production.",
            )
        return AuthenticatedUser(
            subject="dev-user",
            role=_normalize_wg_role(x_dev_role) if x_dev_role else "admin",
            auth_mode="dev",
        )

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Bearer token required.")
    payload = await _decode_supabase_token(credentials.credentials)
    sub = str(payload.get("sub") or payload.get("email") or "jwt-user")
    raw_role = payload.get("role")
    if raw_role is None and isinstance(payload.get("roles"), list) and payload["roles"]:
        raw_role = str(payload["roles"][0])
    return AuthenticatedUser(subject=sub, role=_normalize_wg_role(raw_role), auth_mode="jwt")


def require_role(min_role: WgRole):
    async def _dep(user: AuthenticatedUser = Depends(get_wg_user)) -> AuthenticatedUser:
        if _WG_ROLE_RANK[user.role] < _WG_ROLE_RANK[min_role]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires {min_role} role (got {user.role}).",
            )
        return user

    return _dep
