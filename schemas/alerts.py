from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import date
from typing import List, Dict, Any
from enum import Enum
class AlertFilter(str, Enum):
    """
    Enum used for dropdown selection in Swagger UI.
    Specifies the valid filter types for the alerts API.
    """
    all = "all"
    active = "active"
    resolved_today = "resolved_today"
    acknowledged = "acknowledged"

async def get_alert_summary(db: AsyncSession) -> Dict[str, int]:
    """
    Get count summary of alerts in each main category.
    """
    today = date.today().isoformat()
    queries = {
        "active_alerts": "SELECT count(*) FROM alerts WHERE is_active = TRUE",
        "resolved_today": f"SELECT count(*) FROM alerts WHERE is_active = FALSE AND DATE(resolved_at) = '{today}'",
        "total_alerts": "SELECT count(*) FROM alerts",
        "acknowledged": "SELECT count(*) FROM alerts WHERE acknowledged_at IS NOT NULL",
    }
    result = {}
    for key, sql_query in queries.items():
        res = await db.execute(text(sql_query))
        result[key] = res.scalar() or 0
    return result

async def get_alerts(db: AsyncSession, filter_type: str) -> List[Dict[str, Any]]:
    """
    Get a list of alerts, optionally filtered by type.
    """
    today = date.today().isoformat()
    base_query = "SELECT * FROM alerts"
    if filter_type == "active":
        base_query += " WHERE is_active = TRUE"
    elif filter_type == "acknowledged":
        base_query += " WHERE acknowledged_at IS NOT NULL"    
    elif filter_type == "resolved_today":
        base_query += f" WHERE is_active = FALSE AND DATE(resolved_at) = '{today}'"

    base_query += " ORDER BY created_at DESC"
    res = await db.execute(text(base_query))
    return [dict(row._mapping) for row in res.fetchall()]
