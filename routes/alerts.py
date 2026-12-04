# routes/alerts.py
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from auth.security import get_current_user
from db.session import get_db
from models.users import User
from schemas.alerts import AlertFilter
from services.alerts import acknowledge_alert, get_alert_summary, get_alerts, resolve_alert

router = APIRouter()


@router.get("/summary")
async def alert_summary(db: AsyncSession = Depends(get_db)):
    return await get_alert_summary(db)


@router.get("/")
async def alerts(
    filter: AlertFilter = Query(AlertFilter.all, description="Choose alert type to filter"),
    db: AsyncSession = Depends(get_db),
):
    return await get_alerts(db, filter.value)


@router.put("/{action}/{alert_id}")
async def update_alert_status(
    action: Literal["resolve", "acknowledge"],
    alert_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if action == "resolve":
        updated = await resolve_alert(db, alert_id)
        if not updated:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"message": "Alert resolved successfully", "alert": updated}

    operator = getattr(current_user, "email", None) or getattr(current_user, "username", None) or "Operator"
    updated = await acknowledge_alert(db, alert_id, operator_name=operator)
    if not updated:
        raise HTTPException(status_code=404, detail="Alert not found")
    return {"message": "Alert acknowledged successfully", "alert": updated}
