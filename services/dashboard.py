# services/dashboard.py
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from typing import Dict
import asyncio

from db.session import influx_query
from core.config import settings
from influx_repos.water_tanks import WaterTankInfluxRepo
from influx_repos.drainages import DrainageInfluxRepo
from influx_repos.sewerages import SewerageInfluxRepo
from influx_repos.dustbins import DustbinInfluxRepo
from influx_repos.parking import ParkingInfluxRepo
from services.mqtt_service import MqttService

TABLE_MAPPING = {
    "water_tank": "water_tanks",
    "drainage": "drainages",
    "sewerage": "sewer_manholes",
    "parking": "parking_slots",
    "dustbin": "dustbins"
}

REPO_MAPPING = {
    "water_tank": WaterTankInfluxRepo,
    "drainage": DrainageInfluxRepo,
    "sewerage": SewerageInfluxRepo,
    "parking": ParkingInfluxRepo,
    "dustbin": DustbinInfluxRepo
}

# Temperature threshold for overheating alert (°C)
OVERHEAT_THRESHOLD = 45.0
# Battery threshold for low battery alert (%)
LOW_BATTERY_THRESHOLD = 20.0

# Same thresholds already used by /water-tanks/analytics/overview.
WATER_TANK_LOW_PERCENT = 20.0
WATER_TANK_CRITICAL_PERCENT = 5.0
# Same collection threshold already used by /dustbins/analytics/overview
# and /analytics/status-distribution (overflow itself comes straight from
# each bin's own is_overflow_alert flag, no separate constant needed here).
DUSTBIN_COLLECTION_PERCENT = 80.0
# Drainages have no existing "elevated" concept anywhere else in the app
# (only each device's own critical_level_percent) — this is a new judgment
# call, easy to change.
DRAINAGE_HIGH_FLOW_PERCENT = 70.0


class DashboardService:

    # --------------- System Status ---------------

    @staticmethod
    async def get_water_tanks_status(db: AsyncSession) -> Dict:
        """
        Device connectivity (online/offline, real — used for the card's
        subtext) plus a Normal Level / Low level / Critical breakdown
        (used for the donut legend), globally across all cities. The
        breakdown reuses the exact same thresholds as
        /water-tanks/analytics/overview (low=20%, critical=5%), read from
        each tank's most recent water_tank_daily_kpis row. Tanks with no
        cached reading yet count as Normal — this card only has 3 legend
        rows, no separate "unknown" slot.
        """
        status_row = (await db.execute(text("""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'online') AS online,
                COUNT(*) FILTER (WHERE status = 'offline') AS offline
            FROM water_tanks
        """))).fetchone()
        total = status_row.total or 0
        if total == 0:
            return {"total": 0, "online": 0, "offline": 0, "not_connected": 0, "normal": 0, "low": 0, "critical": 0}

        levels = [row[0] for row in (await db.execute(text("""
            SELECT DISTINCT ON (device_id) fill_level_percent
            FROM water_tank_daily_kpis
            ORDER BY device_id, kpi_date DESC
        """))).fetchall()]

        critical = sum(1 for level in levels if level < WATER_TANK_CRITICAL_PERCENT)
        low = sum(1 for level in levels if WATER_TANK_CRITICAL_PERCENT <= level < WATER_TANK_LOW_PERCENT)
        normal = total - critical - low

        return {
            "total": total,
            "online": status_row.online or 0,
            "offline": status_row.offline or 0,
            "not_connected": status_row.offline or 0,
            "normal": normal,
            "low": low,
            "critical": critical,
        }

    @staticmethod
    async def get_smart_parking_status(db: AsyncSession) -> Dict:
        """
        Occupied / Available / Reserved breakdown for the Smart Parking
        dashboard card. Classification, in priority order:
        - Occupied: the slot's latest sensor reading shows a vehicle
          physically present right now — ground truth, takes priority
          even over an active booking (someone may have parked without
          booking, or arrived early for their reservation).
        - Reserved: no vehicle currently detected, but booking_status ==
          'booked' (an active reservation, kept in sync by
          ParkingBookingExpiryUpdater) — booked for later today or right
          now, just not physically occupied yet.
        - Available: neither of the above.
        """
        result = await db.execute(text("SELECT device_id, booking_status FROM parking_slots"))
        rows = result.fetchall()
        total = len(rows)
        if total == 0:
            return {"total": 0, "occupied": 0, "available": 0, "reserved": 0}

        device_ids = [row.device_id for row in rows]
        booking_status_map = {row.device_id: row.booking_status for row in rows}

        latest_readings_map = await ParkingInfluxRepo.get_latest_readings_bulk(device_ids)

        occupied = 0
        reserved = 0
        for device_id in device_ids:
            reading = latest_readings_map.get(device_id)
            if reading and reading.get("occupied"):
                occupied += 1
            elif booking_status_map.get(device_id) == "booked":
                reserved += 1

        return {
            "total": total,
            "occupied": occupied,
            "reserved": reserved,
            "available": total - occupied - reserved,
        }

    @staticmethod
    async def get_drainage_monitoring_status(db: AsyncSession) -> Dict:
        """
        Device connectivity (online/offline, real — used for the card's
        subtext) plus a Normal Flow / High Flow / Critical Flow breakdown
        (used for the donut legend), globally across all cities. Critical
        reuses each drain's own is_critical_breach flag (water_level_percent
        vs. that specific device's own critical_level_percent — there's no
        single global critical cutoff, since it's configurable per device).
        High Flow uses DRAINAGE_HIGH_FLOW_PERCENT — see its definition for
        why that one's a judgment call. Drains with no cached reading yet
        count as Normal Flow.
        """
        status_row = (await db.execute(text("""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'online') AS online,
                COUNT(*) FILTER (WHERE status = 'offline') AS offline
            FROM drainages
        """))).fetchone()
        total = status_row.total or 0
        if total == 0:
            return {"total": 0, "online": 0, "offline": 0, "not_connected": 0, "normal": 0, "high": 0, "critical": 0}

        rows = (await db.execute(text("""
            SELECT DISTINCT ON (device_id) water_level_percent, is_critical_breach
            FROM drainage_daily_kpis
            ORDER BY device_id, kpi_date DESC
        """))).fetchall()

        critical = 0
        high = 0
        for water_level, is_critical_breach in rows:
            if is_critical_breach:
                critical += 1
            elif water_level is not None and water_level >= DRAINAGE_HIGH_FLOW_PERCENT:
                high += 1

        normal = total - critical - high

        return {
            "total": total,
            "online": status_row.online or 0,
            "offline": status_row.offline or 0,
            "not_connected": status_row.offline or 0,
            "normal": normal,
            "high": high,
            "critical": critical,
        }

    @staticmethod
    async def get_smart_bins_status(db: AsyncSession) -> Dict:
        """
        Device connectivity (online/offline, real — used for the card's
        subtext) plus a Normal / Need collection / Overflow breakdown (used
        for the donut legend), globally across all cities. Reuses the exact
        same thresholds as /dustbins/analytics/overview and
        /analytics/status-distribution (collection=80%, overflow=95%), read
        from each bin's most recent dustbin_daily_kpis row. "Need
        collection" is >=80% and not yet overflowing; Overflow is its own
        is_overflow_alert flag (>95%). Bins with no cached reading yet
        count as Normal.
        """
        status_row = (await db.execute(text("""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'online') AS online,
                COUNT(*) FILTER (WHERE status = 'offline') AS offline
            FROM dustbins
        """))).fetchone()
        total = status_row.total or 0
        if total == 0:
            return {"total": 0, "online": 0, "offline": 0, "not_connected": 0, "normal": 0, "need_collection": 0, "overflow": 0}

        rows = (await db.execute(text("""
            SELECT DISTINCT ON (device_id) fill_level_percent, is_overflow_alert
            FROM dustbin_daily_kpis
            ORDER BY device_id, kpi_date DESC
        """))).fetchall()

        overflow = sum(1 for (_, is_overflow) in rows if is_overflow)
        need_collection = sum(
            1 for (level, is_overflow) in rows if not is_overflow and level >= DUSTBIN_COLLECTION_PERCENT
        )
        normal = total - overflow - need_collection

        return {
            "total": total,
            "online": status_row.online or 0,
            "offline": status_row.offline or 0,
            "not_connected": status_row.offline or 0,
            "normal": normal,
            "need_collection": need_collection,
            "overflow": overflow,
        }

    @staticmethod
    async def get_sewerage_monitoring_status(db: AsyncSession) -> Dict:
        """
        Device connectivity plus Normal / Warning / Critical overflow risk breakdown
        across all registered sewer manholes.
        """
        status_row = (await db.execute(text("""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'online') AS online,
                COUNT(*) FILTER (WHERE status = 'offline') AS offline
            FROM sewer_manholes
        """))).fetchone()
        total = status_row.total or 0
        if total == 0:
            return {
                "total": 0, "online": 0, "offline": 0, "not_connected": 0,
                "normal": 0, "warning": 0, "critical": 0, "blocked": 0,
            }

        rows = (await db.execute(text("""
            SELECT DISTINCT ON (device_id) overflow_risk_class, is_blockage_detected
            FROM sewer_daily_kpis
            ORDER BY device_id, kpi_date DESC
        """))).fetchall()

        critical = sum(1 for risk, _ in rows if risk == "Critical")
        warning = sum(1 for risk, _ in rows if risk == "Warning")
        blocked = sum(1 for _, is_blk in rows if is_blk)
        normal = max(0, total - critical - warning)

        return {
            "total": total,
            "online": status_row.online or 0,
            "offline": status_row.offline or 0,
            "not_connected": status_row.offline or 0,
            "normal": normal,
            "warning": warning,
            "critical": critical,
            "blocked": blocked,
        }

    # --------------- Top Row Cards ---------------

    @staticmethod
    async def get_active_alerts_status(db: AsyncSession) -> Dict:
        """
        Returns live active alert count across alerts, drain_condition_alerts, and sewer_alerts,
        plus yesterday's count for the change indicator.
        """
        result = await db.execute(text(
            "SELECT (SELECT COUNT(*) FROM alerts WHERE is_active = TRUE) + "
            "(SELECT COUNT(*) FROM drain_condition_alerts WHERE is_active = TRUE) + "
            "(SELECT COUNT(*) FROM sewer_alerts WHERE is_active = TRUE)"
        ))
        active_count = result.scalar() or 0

        yesterday_result = await db.execute(text(
            """
            SELECT (
                SELECT COUNT(*) FROM alerts
                WHERE is_active = TRUE
                  AND DATE(created_at) = CURRENT_DATE - INTERVAL '1 day'
            ) + (
                SELECT COUNT(*) FROM drain_condition_alerts
                WHERE is_active = TRUE
                  AND DATE(created_at) = CURRENT_DATE - INTERVAL '1 day'
            ) + (
                SELECT COUNT(*) FROM sewer_alerts
                WHERE is_active = TRUE
                  AND DATE(created_at) = CURRENT_DATE - INTERVAL '1 day'
            )
            """
        ))
        yesterday_count = yesterday_result.scalar() or 0

        change = active_count - yesterday_count
        change_str = f"{change:+d} from yesterday"
        change_type = "positive" if change <= 0 else "negative"

        return {
            "active_alerts": active_count,
            "change_from_yesterday": change_str,
            "change_type": change_type,
        }

    @staticmethod
    async def get_data_points_status() -> Dict:
        """
        Counts total InfluxDB records written across all measurements
        in the last 24 hours.
        """
        measurements = {
            "water_tanks": "water_tanks",
            "drainages": "drainages",
            "sewerages": "sewerages",
            "dustbins": "dustbins",
            "parking": "parking_data",
        }
        async def _count_measurement(measurement: str) -> int:
            flux_query = f'''
                from(bucket: "{settings.INFLUX_BUCKET}")
                    |> range(start: -24h)
                    |> filter(fn: (r) => r._measurement == "{measurement}")
                    |> count()
                    |> group()
                    |> sum()
            '''
            subtotal = 0
            try:
                result = await influx_query(flux_query)
                if result:
                    for table in result:
                        for record in table.records:
                            subtotal += record.get_value()
            except Exception as e:
                print(f"[Dashboard] InfluxDB count error for {measurement}: {e}")
            return subtotal

        counts = await asyncio.gather(
            *(_count_measurement(m) for m in measurements.values())
        )
        total = sum(counts)

        # Divide by field count per record (~5 fields per payload)
        payloads = int(total // 5)

        if payloads >= 1_000_000:
            display = f"{payloads / 1_000_000:.1f}M"
        elif payloads >= 1_000:
            display = f"{payloads / 1_000:.1f}K"
        else:
            display = str(payloads)

        return {
            "data_points": display,
            "raw_count": payloads,
            "description": "Records in last 24h",
        }

    @staticmethod
    async def get_device_health_status(db: AsyncSession) -> Dict:
        """
        Counts total registered devices across water_tanks, drainages, and
        dustbins, plus devices with temperature > 45°C (overheating) or
        battery_percent < 20% (low battery).

        None of the three device types' cached KPIs actually carry
        temperature_celsius/battery_percent (those only exist on the raw
        InfluxDB reading, not the computed KPI snapshot) — drainages'
        "battery" KPI is battery_life_forecast_days (a forecast in days, not
        a percent), and none of the three track temperature at all — so
        overheating/low_battery are always 0 today; every table just
        contributes a plain row count. All three now have their cache in
        their own *_daily_kpis table (one row per device per day; see
        models/water_tanks.py for the rationale) rather than JSONB on the
        device row itself.
        """
        overheating = 0
        low_battery = 0
        total = 0

        for table in ["water_tanks", "dustbins", "drainages", "sewer_manholes"]:
            count_result = await db.execute(text(f"SELECT count(*) FROM {table}"))
            total += count_result.scalar_one() or 0

        healthy = total - overheating - low_battery
        issues = overheating + low_battery
        status = "warning" if issues > 0 else "online"

        return {
            "total": total,
            "healthy": healthy,
            "overheating": overheating,
            "low_battery": low_battery,
            "value": f"{healthy}/{total}",
            "status": status,
            "description": f"{overheating} overheating · {low_battery} low battery",
        }

    @staticmethod
    async def get_gateways_status() -> Dict:
        """
        MQTT broker connectivity + active network/device summary replacing
        the previous LORIOT gateways card on the main dashboard.
        """
        try:
            return MqttService.get_broker_summary()
        except Exception as e:
            print(f"[Dashboard] MQTT broker summary error: {e}")
            return {"total_networks": 0, "total_gateways": 0, "online": 0, "offline": 0, "never_seen": 1}