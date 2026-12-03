# routers/alerts.py
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from db.session import get_db
from auth.security import get_current_user
from models.users import User
from services.alerts import get_alert_summary, get_alerts, resolve_alert
from schemas.alerts import AlertFilter  # Make sure this enum excludes 'acknowledged'
from services.alerts import acknowledge_alert

router = APIRouter()

@router.get("/summary")
async def alert_summary(db: AsyncSession = Depends(get_db)):
    return await get_alert_summary(db)

@router.get("/")
async def alerts(
    filter: AlertFilter = Query(AlertFilter.all, description="Choose alert type to filter"),
    db: AsyncSession = Depends(get_db)
):
    alerts_data = await get_alerts(db, filter.value)
    return alerts_data

@router.put("/resolve/{alert_id}")
async def resolve(
    alert_id: str, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    updated = await resolve_alert(db, alert_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Alert not found")
    return {"message": "Alert resolved successfully", "alert": updated}

@router.put("/acknowledge/{alert_id}")
async def acknowledge(
    alert_id: str, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    operator = getattr(current_user, "email", None) or getattr(current_user, "username", None) or "Operator"
    updated = await acknowledge_alert(db, alert_id, operator_name=operator)
    if not updated:
        raise HTTPException(status_code=404, detail="Alert not found")
    return {"message": "Alert acknowledged successfully", "alert": updated}