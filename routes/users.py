# routes/users.py
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from supabase_auth.errors import AuthApiError
from datetime import datetime, timezone

from db.session import get_db
from models.users import User
from models.logs import Log
from schemas.users import (
    SignUpRequest, LoginRequest, TokenResponse, RefreshTokenRequest,
    UserRead, UserUpdate, Message, ForgotPasswordRequest, ResetPasswordRequest
)
from auth.security import get_current_user
from utils.supabase_client import get_supabase, get_supabase_admin, create_fresh_supabase
from core.config import settings

router = APIRouter()


# ── POST /users/signup ─────────────────────────────────────────────────────────
@router.post("/signup", status_code=status.HTTP_201_CREATED)
async def sign_up(
    body: SignUpRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    # Check if already exists in local DB
    result = await db.execute(select(User).where(User.email == body.email))
    existing = result.scalar_one_or_none()

    supabase_admin = await get_supabase_admin()

    if existing:
        if existing.is_verified:
            raise HTTPException(status_code=400, detail="User already exists.")
        else:
            # Resend verification email
            await supabase_admin.auth.resend({
                "type": "signup",
                "email": body.email,
                "options": {"emailRedirectTo": f"{settings.FRONTEND_URL}/auth"},
            })
            return {"message": "Verification email resent. Please check your inbox."}

    # Create in Supabase Auth
    try:
        response = await supabase_admin.auth.sign_up({
            "email":    body.email,
            "password": body.password,
            "options": {
                "emailRedirectTo": f"{settings.FRONTEND_URL}/auth",
                "data": {"fullname": body.fullname, "role": "operator"},
            },
        })
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to reach authentication server.")

    supabase_user = response.user
    if not supabase_user:
        raise HTTPException(status_code=400, detail="Signup failed.")

    # Sync to local DB
    new_user = User(
        id          = supabase_user.id,
        fullname    = body.fullname,
        email       = body.email,
        role        = "operator",
        is_verified = False,
    )
    db.add(new_user)
    await db.commit()

    return {"message": "Account created. Please verify your email before logging in."}


# ── POST /users/login ──────────────────────────────────────────────────────────
@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        supabase = await get_supabase()
        response = await supabase.auth.sign_in_with_password({
            "email":    body.email,
            "password": body.password,
        })
    except AuthApiError as e:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to reach authentication server.")

    session = response.session
    if not session:
        raise HTTPException(status_code=401, detail="Authentication failed.")

    # --- SILENT SYNC ---
    # If Supabase has confirmed their email but our local DB missed it, update it now.
    db_user = await db.get(User, session.user.id)
    if db_user and not db_user.is_verified and response.user and getattr(response.user, "email_confirmed_at", None):
        db_user.is_verified = True
        db.add(db_user)
        await db.commit()

    return TokenResponse(
        message       = "Login successful",
        access_token  = session.access_token,   # Supabase JWT (1hr)
        refresh_token = session.refresh_token,  # Long-lived refresh token
        expires_in    = session.expires_in,     # 3600 seconds
    )


# ── POST /users/refresh ────────────────────────────────────────────────────────
@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(body: RefreshTokenRequest):
    """
    Exchange a refresh_token for a new access_token.
    Frontend calls this automatically before the 1hr expiry.
    """
    try:
        supabase = await get_supabase()
        response = await supabase.auth.refresh_session(body.refresh_token)
    except AuthApiError:
        raise HTTPException(status_code=401, detail="Refresh token invalid or expired. Please log in again.")
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to reach authentication server.")

    session = response.session
    if not session:
        raise HTTPException(status_code=401, detail="Could not refresh session.")

    return TokenResponse(
        message       = "Token refreshed successfully",
        access_token  = session.access_token,
        refresh_token = session.refresh_token,
        expires_in    = session.expires_in,
    )


# ── POST /users/logout ─────────────────────────────────────────────────────────
@router.post("/logout", response_model=Message)
async def logout(current_user: User = Depends(get_current_user)):
    """Invalidate the Supabase session server-side."""
    try:
        supabase = await get_supabase()
        await supabase.auth.sign_out()
    except Exception:
        pass  # Even if this fails, frontend clears tokens
    return {"message": "Logged out successfully."}


# ── GET /users/me ──────────────────────────────────────────────────────────────
@router.get("/me", response_model=UserRead)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user


# ── POST /users/forgot-password ────────────────────────────────────────────────
@router.post("/forgot-password", response_model=Message)
async def forgot_password(body: ForgotPasswordRequest):
    supabase = await get_supabase()
    await supabase.auth.reset_password_email(
        body.email,
        options={"redirect_to": f"{settings.FRONTEND_URL}/reset-password"},
    )
    return {"message": "If an account exists, a reset link has been sent."}

# ── POST /users/reset-password ─────────────────────────────────────────────────
@router.post("/reset-password", response_model=Message)
async def reset_password(
    body: ResetPasswordRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Called after user clicks the email link.
    Frontend extracts access_token from URL hash and sends it here
    with the new password. We set the session then update the password.
    """
    try:
        # Use an isolated client so concurrent password resets do not share session state
        reset_client = await create_fresh_supabase()
        session_response = await reset_client.auth.set_session(
            access_token=body.token,
            refresh_token=body.token,  # Supabase accepts token here for recovery flow
        )

        if not session_response.user:
            raise HTTPException(status_code=400, detail="Invalid or expired reset token.")

        # Now update the password within that session
        await reset_client.auth.update_user({"password": body.new_password})

        # Mark user as verified in local DB if not already
        user_id = session_response.user.id
        db_user = await db.get(User, user_id)
        if db_user and not db_user.is_verified:
            db_user.is_verified = True
            db.add(db_user)
            await db.commit()

    except HTTPException:
        raise
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail="Password reset failed.")

    return {"message": "Password reset successfully. You can now log in."}

# ── POST /users/create (Admin creates operator) ────────────────────────────────
@router.post("/create", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def create_user_by_admin(
    body: SignUpRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")

    result = await db.execute(select(User).where(User.email == body.email))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="User already exists.")

    # Create in Supabase with email pre-confirmed
    supabase_admin = await get_supabase_admin()
    response = await supabase_admin.auth.admin.create_user({
        "email":         body.email,
        "password":      body.password,
        "email_confirm": True,
        "user_metadata": {"fullname": body.fullname, "role": "operator"},
    })

    if hasattr(response, "error") and response.error:
        raise HTTPException(status_code=400, detail=response.error.message)

    new_user = User(
        id          = response.user.id,
        fullname    = body.fullname,
        email       = body.email,
        role        = "operator",
        is_verified = True,
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)

    log_entry = Log(
        user_email  = current_user.email,
        action      = "CREATE_USER",
        description = f"Admin {current_user.email} created user {new_user.email}.",
    )
    db.add(log_entry)
    await db.commit()

    return new_user


# ── PATCH /users/{user_id} ─────────────────────────────────────────────────────
@router.patch("/me", response_model=UserRead)
async def update_me(
    user_in: UserUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = Depends(get_current_user),
):
    """Any logged-in user can update their own fullname."""
    update_data = user_in.model_dump(exclude_unset=True)

    # Only allow fullname to be self-updated (not role, not is_verified)
    allowed_fields = {"fullname"}
    update_data = {k: v for k, v in update_data.items() if k in allowed_fields}

    for key, value in update_data.items():
        setattr(current_user, key, value)
    current_user.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)

    db.add(current_user)
    await db.commit()
    await db.refresh(current_user)

    return current_user


# ── DELETE /users/{user_id} ────────────────────────────────────────────────────
@router.delete("/{user_id}", response_model=Message)
async def delete_user(
    user_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")

    db_user = await db.get(User, user_id)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found.")

    deleted_email = db_user.email

    # Remove from Supabase Auth too
    supabase_admin = await get_supabase_admin()
    await supabase_admin.auth.admin.delete_user(user_id)

    await db.delete(db_user)
    await db.commit()

    log_entry = Log(
        user_email  = current_user.email,
        action      = "DELETE_USER",
        description = f"Admin {current_user.email} deleted user {deleted_email}.",
    )
    db.add(log_entry)
    await db.commit()

    return {"message": "User deleted successfully."}