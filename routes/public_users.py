# routes/public_users.py
from typing import Annotated
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from supabase_auth.errors import AuthApiError

from db.session import get_db
from models.users import User
from schemas.public_users import (
    PublicSignUpRequest, PublicLoginRequest, PublicTokenResponse, 
    PublicRefreshTokenRequest, PublicUserRead, PublicUserUpdate, 
    PublicMessageResponse, PublicForgotPasswordRequest, PublicResetPasswordRequest
)
from auth.security import get_shared_user
from utils.supabase_client import get_supabase, get_supabase_admin, create_fresh_supabase
from core.config import settings

router = APIRouter()

# ── POST /public/users/signup ──────────────────────────────────────────────────
@router.post("/signup", status_code=status.HTTP_201_CREATED, response_model=PublicMessageResponse)
async def public_sign_up(
    body: PublicSignUpRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    # Check if user already exists locally
    result = await db.execute(select(User).where(User.email == body.email))
    existing = result.scalar_one_or_none()

    app_redirect_url = getattr(settings, "PUBLIC_APP_URL", f"{settings.FRONTEND_URL}/app/auth")
    supabase_admin = await get_supabase_admin()

    if existing:
        # Option A applied directly to the single table: block staff emails
        if existing.role != "public":
            raise HTTPException(
                status_code=400, 
                detail="Invalid mail, please try with other mail, or try again."
            )

        if not existing.is_verified:
            # Check with Supabase to see if they actually confirmed via email behind the scenes
            try:
                supa_user_res = await supabase_admin.auth.admin.get_user_by_id(existing.id)
                if supa_user_res.user and supa_user_res.user.email_confirmed_at:
                    existing.is_verified = True
                    db.add(existing)
                    await db.commit()
            except Exception:
                pass  # Ignore network errors here and fall back to the standard flow

        if existing.is_verified:
            raise HTTPException(status_code=400, detail="User already exists.")
        else:
            # Resend verification
            await supabase_admin.auth.resend({
                "type": "signup",
                "email": body.email,
                "options": {"emailRedirectTo": app_redirect_url},
            })
            return {"message": "Verification email resent. Please check your inbox."}

    # Register in Supabase Auth (tagging them as a public user in metadata)
    try:
        response = await supabase_admin.auth.sign_up({
            "email": body.email,
            "password": body.password,
            "options": {
                "emailRedirectTo": app_redirect_url,
                "data": {
                    "fullname": body.fullname, 
                    "role": "public",
                    "phone": body.phone
                },
            },
        })
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to reach authentication server.")

    supabase_user = response.user
    if not supabase_user:
        raise HTTPException(status_code=400, detail="Signup failed.")
        
    # Supabase returns empty 'identities' if the user already exists in their system
    if getattr(supabase_user, "identities", None) is not None and len(supabase_user.identities) == 0:
        raise HTTPException(
            status_code=400, 
            detail="Invalid mail, please try with other mail, or try again."
        )

    # Create local User record with role = "public"
    new_user = User(
        id=supabase_user.id,
        fullname=body.fullname,
        email=body.email,
        phone=body.phone,
        role="public",
        is_verified=False,
    )
    db.add(new_user)
    await db.commit()

    return {"message": "Account created. Please verify your email before logging in."}


@router.post("/login", response_model=PublicTokenResponse)
async def public_login(
    body: PublicLoginRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Authenticate a driver and return JWT tokens."""
    supabase = await get_supabase()
    try:
        response = await supabase.auth.sign_in_with_password({
            "email": body.email,
            "password": body.password,
        })
    except AuthApiError:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to reach authentication server.")

    session = response.session
    if not session:
        raise HTTPException(status_code=401, detail="Authentication failed.")

    # Prevent Dashboard admins/operators from logging into the public app
    db_user = await db.get(User, session.user.id)
    if not db_user or db_user.role != "public":
        # Sign them out immediately if they aren't a public user
        await supabase.auth.sign_out()
        raise HTTPException(status_code=403, detail="Access denied. Invalid account type.")

    # --- SILENT SYNC ---
    # If Supabase has confirmed their email but our local DB missed it, update it now.
    if not db_user.is_verified and response.user and getattr(response.user, "email_confirmed_at", None):
        db_user.is_verified = True
        db.add(db_user)
        await db.commit()

    return PublicTokenResponse(
        message="Login successful",
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        expires_in=session.expires_in,
    )


@router.post("/refresh", response_model=PublicTokenResponse)
async def refresh_token(body: PublicRefreshTokenRequest):
    """Exchange a refresh_token for a new access_token."""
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

    return PublicTokenResponse(
        message="Token refreshed successfully",
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        expires_in=session.expires_in,
    )

@router.post("/logout", response_model=PublicMessageResponse)
async def public_logout(current_user: User = Depends(get_shared_user)):
    """Invalidate the session (Shared so admins testing the app can log out)."""
    try:
        supabase = await get_supabase()
        await supabase.auth.sign_out()
    except Exception:
        pass 
    return {"message": "Logged out successfully."}


@router.get("/me", response_model=PublicUserRead)
async def get_public_me(current_user: User = Depends(get_shared_user)): # 2. SHARED RBAC APPLIED
    """Fetch the authenticated user's profile."""
    return current_user

@router.patch("/me", response_model=PublicUserRead)
async def update_public_me(
    user_in: PublicUserUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = Depends(get_shared_user), # 3. SHARED RBAC APPLIED
):
    """Update profile details."""
    update_data = user_in.model_dump(exclude_unset=True)

    for key, value in update_data.items():
        setattr(current_user, key, value)
        
    current_user.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)

    db.add(current_user)
    await db.commit()
    await db.refresh(current_user)

    return current_user


@router.post("/forgot-password", response_model=PublicMessageResponse)
async def public_forgot_password(body: PublicForgotPasswordRequest):
    """Trigger a password reset email."""
    app_reset_url = getattr(settings, "PUBLIC_APP_URL", f"{settings.FRONTEND_URL}/app/reset-password")
    
    supabase = await get_supabase()
    await supabase.auth.reset_password_email(
        body.email,
        options={"redirect_to": app_reset_url},
    )
    return {"message": "If an account exists, a reset link has been sent."}

@router.post("/reset-password", response_model=PublicMessageResponse)
async def public_reset_password(
    body: PublicResetPasswordRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Complete the password reset flow using the token from the email link."""
    try:
        reset_client = await create_fresh_supabase()
        session_response = await reset_client.auth.set_session(
            access_token=body.token,
            refresh_token=body.token, 
        )

        if not session_response.user:
            raise HTTPException(status_code=400, detail="Invalid or expired reset token.")

        await reset_client.auth.update_user({"password": body.new_password})

        user_id = session_response.user.id
        db_user = await db.get(User, user_id)
        
        # Automatically mark verified if this is their first time setting a password
        if db_user and not db_user.is_verified:
            db_user.is_verified = True
            db.add(db_user)
            await db.commit()

    except HTTPException:
        raise
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=500, detail="Password reset failed.")

    return {"message": "Password reset successfully. You can now log in."}