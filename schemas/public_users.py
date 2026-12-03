# schemas/public_users.py
from typing import Optional
from sqlmodel import SQLModel

class PublicSignUpRequest(SQLModel):
    """Payload for registering a new driver account."""
    fullname: str
    email: str
    password: str
    phone: Optional[str] = None

class PublicLoginRequest(SQLModel):
    """Payload for driver login."""
    email: str
    password: str

class PublicRefreshTokenRequest(SQLModel):
    """Payload for refreshing JWT sessions."""
    refresh_token: str

class PublicForgotPasswordRequest(SQLModel):
    """Payload for requesting a password reset email."""
    email: str

class PublicResetPasswordRequest(SQLModel):
    """Payload for completing the password reset flow."""
    token: str
    new_password: str

class PublicMessageResponse(SQLModel):
    """Standard message response structure."""
    message: str

class PublicTokenResponse(SQLModel):
    """Structure for returning JWT tokens upon successful authentication."""
    message: str
    access_token: str
    refresh_token: str
    expires_in: int

class PublicUserRead(SQLModel):
    """Payload returned when fetching driver profile details."""
    id: str
    fullname: str
    email: str
    phone: Optional[str] = None
    is_verified: bool

class PublicUserUpdate(SQLModel):
    """Payload for updating a driver's profile details."""
    fullname: Optional[str] = None
    phone: Optional[str] = None