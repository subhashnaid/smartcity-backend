# services/alerts.py
from datetime import date, datetime, timezone
from typing import List, Dict, Any, Optional

from sqlalchemy import text, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.drainages import DrainConditionAlert, Drainage
from models.sewerages import SewerAlert, SewerManhole

CONDITION_ALERT_PREFIX = "cond_"
SEWER_ALERT_PREFIX = "sew_"


def _sort_timestamp(val: Any) -> float:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).timestamp()
        return val.timestamp()
    return 0.0


def _prefixed_alert_to_dict(
    alert: Any,
    device: Any,
    *,
    prefix: str,
    node_type: str,
) -> Dict[str, Any]:
    return {
        "alert_id": f"{prefix}{alert.id}",
        "device_id": alert.device_id,
        "node_type": node_type,
        "alert_title": f"[{alert.severity}] {alert.title}",
        "message": alert.description,
        "city": device.city if device and device.city else "Mangalagiri-Tadepalli",
        "area": device.area if device and device.area else "",
        "is_active": alert.is_active,
        "acknowledged_at": alert.acknowledged_at,
        "resolved_at": alert.resolved_at,
        "gateway_id": "",
        "created_at": alert.created_at,
    }


async def get_alert_summary(db: AsyncSession) -> Dict[str, int]:
    today = date.today().isoformat()
    queries = {
        "active_alerts": (
            "SELECT (SELECT count(*) FROM alerts WHERE is_active = TRUE) + "
            "(SELECT count(*) FROM drain_condition_alerts WHERE is_active = TRUE) + "
            "(SELECT count(*) FROM sewer_alerts WHERE is_active = TRUE)"
        ),
        "resolved_today": (
            f"SELECT (SELECT count(*) FROM alerts WHERE is_active = FALSE AND DATE(resolved_at) = '{today}') + "
            f"(SELECT count(*) FROM drain_condition_alerts WHERE is_active = FALSE AND DATE(resolved_at) = '{today}') + "
            f"(SELECT count(*) FROM sewer_alerts WHERE is_active = FALSE AND DATE(resolved_at) = '{today}')"
        ),
        "total_alerts": (
            "SELECT (SELECT count(*) FROM alerts) + "
            "(SELECT count(*) FROM drain_condition_alerts) + "
            "(SELECT count(*) FROM sewer_alerts)"
        ),
        "acknowledged": (
            "SELECT (SELECT count(*) FROM alerts WHERE acknowledged_at IS NOT NULL AND resolved_at IS NULL) + "
            "(SELECT count(*) FROM drain_condition_alerts WHERE acknowledged_at IS NOT NULL AND resolved_at IS NULL) + "
            "(SELECT count(*) FROM sewer_alerts WHERE acknowledged_at IS NOT NULL AND resolved_at IS NULL)"
        ),
    }
    result: Dict[str, int] = {}
    for key, sql_query in queries.items():
        res = await db.execute(text(sql_query))
        result[key] = res.scalar() or 0
    return result


async def get_alerts(db: AsyncSession, filter_type: str) -> List[Dict[str, Any]]:
    today = date.today()
    today_iso = today.isoformat()

    base_query = "SELECT * FROM alerts"
    if filter_type == "active":
        base_query += " WHERE is_active = TRUE"
    elif filter_type == "resolved_today":
        base_query += f" WHERE is_active = FALSE AND DATE(resolved_at) = '{today_iso}'"
    elif filter_type == "acknowledged":
        base_query += " WHERE acknowledged_at IS NOT NULL AND resolved_at IS NULL"

    base_query += " ORDER BY created_at DESC"
    res = await db.execute(text(base_query))
    combined: List[Dict[str, Any]] = [dict(row._mapping) for row in res.fetchall()]

    async def _append_model_alerts(alert_model, device_model, prefix: str, node_type: str):
        q = select(alert_model, device_model).outerjoin(
            device_model, alert_model.device_id == device_model.device_id
        )
        if filter_type == "active":
            q = q.where(alert_model.is_active == True)  # noqa: E712
        elif filter_type == "resolved_today":
            q = q.where(
                alert_model.is_active == False,  # noqa: E712
                func.date(alert_model.resolved_at) == today,
            )
        elif filter_type == "acknowledged":
            q = q.where(
                alert_model.acknowledged_at.is_not(None),
                alert_model.resolved_at.is_(None),
            )
        rows = await db.execute(q)
        for alert_row, device_row in rows.all():
            combined.append(_prefixed_alert_to_dict(alert_row, device_row, prefix=prefix, node_type=node_type))

    await _append_model_alerts(DrainConditionAlert, Drainage, CONDITION_ALERT_PREFIX, "drain_condition")
    await _append_model_alerts(SewerAlert, SewerManhole, SEWER_ALERT_PREFIX, "sewerage")

    combined.sort(key=lambda item: _sort_timestamp(item.get("created_at")), reverse=True)
    return combined


async def _update_prefixed_alert(
    db: AsyncSession,
    alert_id: str,
    *,
    resolve: bool,
    operator_name: str = "Operator",
) -> Optional[Dict[str, Any]]:
    mapping = [
        (CONDITION_ALERT_PREFIX, DrainConditionAlert, Drainage, "drain_condition"),
        (SEWER_ALERT_PREFIX, SewerAlert, SewerManhole, "sewerage"),
    ]
    for prefix, alert_model, device_model, node_type in mapping:
        if alert_id.startswith(prefix):
            raw_id = alert_id[len(prefix):]
            alert_obj = await db.get(alert_model, raw_id)
            if not alert_obj:
                return None
            now = datetime.now(timezone.utc)
            if resolve:
                alert_obj.is_active = False
                alert_obj.resolved_at = now
            else:
                alert_obj.acknowledged_at = now
                alert_obj.acknowledged_by = operator_name
            db.add(alert_obj)
            await db.commit()
            await db.refresh(alert_obj)
            device_obj = await db.get(device_model, alert_obj.device_id)
            return _prefixed_alert_to_dict(alert_obj, device_obj, prefix=prefix, node_type=node_type)
    return None


async def resolve_alert(db: AsyncSession, alert_id: str) -> Optional[Dict[str, Any]]:
    if alert_id.startswith((CONDITION_ALERT_PREFIX, SEWER_ALERT_PREFIX)):
        return await _update_prefixed_alert(db, alert_id, resolve=True)

    now_utc = datetime.utcnow()
    update_query = text("""
        UPDATE alerts
        SET is_active = FALSE,
            resolved_at = :resolved_at
        WHERE alert_id = :alert_id
        RETURNING *
    """)
    res = await db.execute(update_query, {"alert_id": alert_id, "resolved_at": now_utc})
    await db.commit()
    alert = res.fetchone()
    return dict(alert._mapping) if alert else None


async def acknowledge_alert(
    db: AsyncSession, alert_id: str, operator_name: str = "Operator"
) -> Optional[Dict[str, Any]]:
    if alert_id.startswith((CONDITION_ALERT_PREFIX, SEWER_ALERT_PREFIX)):
        return await _update_prefixed_alert(db, alert_id, resolve=False, operator_name=operator_name)

    now_utc = datetime.utcnow()
    update_query = text("""
        UPDATE alerts
        SET acknowledged_at = :acknowledged_at
        WHERE alert_id = :alert_id
        RETURNING *
    """)
    res = await db.execute(update_query, {"alert_id": alert_id, "acknowledged_at": now_utc})
    await db.commit()
    alert = res.fetchone()
    return dict(alert._mapping) if alert else None
