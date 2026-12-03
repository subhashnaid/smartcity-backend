# models/users.py
from __future__ import annotations
from datetime import datetime, timezone
from sqlmodel import SQLModel, Field


def get_utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(SQLModel, table=True):
    __tablename__ = "users"

    # ✅ Supabase Auth UUID as primary key — no more auto-increment
    id:          str      = Field(primary_key=True)   # UUID from Supabase Auth

    fullname:    str      = Field(index=True)
    email:       str      = Field(unique=True, index=True)
    role:        str      = Field(default="operator") # admin | operator
    is_verified: bool     = Field(default=False)

    created_at:  datetime = Field(default_factory=get_utc_now)
    updated_at:  datetime = Field(default_factory=get_utc_now)
