# schemas/users.py
from typing import Literal, Optional
from sqlmodel import SQLModel


class SignUpRequest(SQLModel):
    fullname: str
    email:    str
    password: str


class LoginRequest(SQLModel):
    email:    str
    password: str


class TokenResponse(SQLModel):
    message:       str
    access_token:  str
    refresh_token: str
    expires_in:    int


class RefreshTokenRequest(SQLModel):
    refresh_token: str


class UserRead(SQLModel):
    id:          str
    fullname:    str
    email:       str
    phone:       Optional[str] = None
    role:        str
    is_verified: bool


class UserResponse(SQLModel):
    user_id:  str
    email:    str
    fullname: str
    role:     str
    message:  str


class UserUpdate(SQLModel):
    fullname: Optional[str] = None
    phone:    Optional[str] = None
    role:     Optional[str] = None


class Message(SQLModel):
    message: str


class ForgotPasswordRequest(SQLModel):
    email: str


class ResetPasswordRequest(SQLModel):
    token: str
    new_password: str


class PasswordResetActionRequest(SQLModel):
    action: Literal["forgot", "reset"]
    email: Optional[str] = None
    token: Optional[str] = None
    new_password: Optional[str] = None