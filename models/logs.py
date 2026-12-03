# models/logs.py

from datetime import datetime
from typing import Optional
from sqlmodel import Field, SQLModel
from sqlalchemy import Column, DateTime
from sqlalchemy.sql import func

class Log(SQLModel, table=True):
    """
    Represents the logs table to track admin actions.
    """
    __tablename__ = "logs"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_email: str = Field(index=True)
    action: str
    description: str
    timestamp: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )