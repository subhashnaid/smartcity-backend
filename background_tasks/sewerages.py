# background_tasks/sewerages.py

import asyncio
from datetime import date, timedelta
from typing import List
import numpy as np
from sqlmodel import select
from sqlalchemy import delete as sa_delete, func
from sqlalchemy.dialects.postgresql import insert as pg_insert

from models.sewerages import SewerManhole, SewerDailyKPI, SewerAlert
from influx_repos.sewerages import SewerageInfluxRepo

KPI_RETENTION_DAYS = 60


class SewerageKPIUpdater:
    """
    Calculates abnormal sewage level rises, suspected blockages,
    overflow risk classification, and generates overflow/blockage alerts for sewer manholes.
    """

    @staticmethod
    def _calculate_sewage_level(manhole_depth: float, distance: float) -> float:
        if manhole_depth <= 0 or distance is None or distance < 0:
            return 0.0
        level = ((manhole_depth - distance) / manhole_depth) * 100.0
        return max(0.0, min(100.0, round(level, 2)))

    @staticmethod
    def _calculate_rate_of_rise(level_history: list, manhole_depth: float) -> float:
        """Rate of sewage rise in %/min over the last 60 minutes."""
        if len(level_history) < 2:
            return 0.0
        recent = [
            item for item in level_history
            if (level_history[-1][0] - item[0]).total_seconds() <= 3600
        ]
        if len(recent) < 2:
            return 0.0
        start_level = SewerageKPIUpdater._calculate_sewage_level(manhole_depth, recent[0][1])
        end_level = SewerageKPIUpdater._calculate_sewage_level(manhole_depth, recent[-1][1])
        time_diff_min = (recent[-1][0] - recent[0][0]).total_seconds() / 60.0
        if time_diff_min <= 0:
            return 0.0
        return round((end_level - start_level) / time_diff_min, 2)

    @staticmethod
    def _detect_abnormal_rise(
        level_history: list, manhole_depth: float, current_level: float, rate_of_rise: float
    ) -> bool:
        """Identifies abnormal rising patterns from short-term rate of rise or 24h reading jumps."""
        if rate_of_rise > 3.0:
            return True
        if len(level_history) >= 2 and current_level >= 55.0:
            levels = [
                SewerageKPIUpdater._calculate_sewage_level(manhole_depth, dist)
                for _, dist in level_history
            ]
            if (current_level - min(levels)) >= 25.0:
                return True
        return False

    @staticmethod
    def _detect_blockage(level_history: list, manhole_depth: float) -> bool:
        """
        Blockage identification from threshold exceedance and low-variance stagnant high flow.
        """
        if len(level_history) < 6:
            return False
        levels = [
            SewerageKPIUpdater._calculate_sewage_level(manhole_depth, dist)
            for _, dist in level_history
        ]
        if len(levels) >= 10 and float(np.mean(levels)) > 75.0 and float(np.var(levels)) < 5.0:
            return True
        if float(np.mean(levels)) >= 55.0 and (levels[0] - levels[-1]) < 3.0 and float(np.var(levels)) < 4.0:
            return True
        return False

    @staticmethod
    def _forecast_battery_life(battery_history: list) -> float:
        if len(battery_history) < 2:
            return -1.0
        t0 = battery_history[0][0]
        days = np.array([(t - t0).total_seconds() / 86400.0 for t, _ in battery_history])
        levels = np.array([lvl for _, lvl in battery_history])
        if days[-1] <= 0:
            return -1.0
        if np.all(levels == levels[0]):
            return 3650.0
        try:
            coeffs = np.polyfit(days, levels, 1)
        except np.linalg.LinAlgError:
            return -1.0
        daily_drain_rate = -coeffs[0]
        if daily_drain_rate <= 0:
            return 3650.0
        return round(min(float(levels[-1] / daily_drain_rate), 3650.0), 1)

    @staticmethod
    async def run_update(session_factory):
        print("Starting sewerage KPI update process...")

        async with session_factory() as db:
            result = await db.execute(select(SewerManhole))
            manholes: List[SewerManhole] = result.scalars().all()

        if not manholes:
            print("No sewer manhole sensors found to update.")
            return

        device_ids = [m.device_id for m in manholes]
        level_history_24h_map, battery_history_30d_map, latest_readings_map = await asyncio.gather(
            SewerageInfluxRepo.get_sewage_level_history_bulk(device_ids, 24),
            SewerageInfluxRepo.get_battery_history_bulk(device_ids, 30),
            SewerageInfluxRepo.get_latest_readings_bulk(device_ids),
        )

        rows = []
        for manhole in manholes:
            latest_reading = latest_readings_map.get(manhole.device_id)
            if not latest_reading:
                continue

            level_history_24h = level_history_24h_map.get(manhole.device_id, [])
            battery_history_30d = battery_history_30d_map.get(manhole.device_id, [])

            sewage_level = SewerageKPIUpdater._calculate_sewage_level(
                manhole.manhole_depth, latest_reading.get("distance_cm")
            )
            rate_of_rise = SewerageKPIUpdater._calculate_rate_of_rise(
                level_history_24h, manhole.manhole_depth
            )

            is_critical = sewage_level >= manhole.critical_level_percent
            is_warning = not is_critical and sewage_level >= manhole.warning_level_percent
            is_abnormal_rise = SewerageKPIUpdater._detect_abnormal_rise(
                level_history_24h, manhole.manhole_depth, sewage_level, rate_of_rise
            )
            is_blockage = SewerageKPIUpdater._detect_blockage(
                level_history_24h, manhole.manhole_depth
            )

            if is_critical or ((is_abnormal_rise or is_blockage) and sewage_level >= manhole.warning_level_percent):
                risk_class = "Critical"
            elif is_warning or is_abnormal_rise or is_blockage:
                risk_class = "Warning"
            else:
                risk_class = "Normal"

            rows.append({
                "device_id": manhole.device_id,
                "kpi_date": date.today(),
                "sewage_level_percent": sewage_level,
                "is_critical_overflow": is_critical,
                "is_overflow_warning": is_warning,
                "is_abnormal_rise": is_abnormal_rise,
                "rate_of_rise_percent_per_min": rate_of_rise,
                "is_blockage_detected": is_blockage,
                "overflow_risk_class": risk_class,
                "battery_life_forecast_days": SewerageKPIUpdater._forecast_battery_life(battery_history_30d),
            })

        if not rows:
            print("Sewerage KPI update finished. Updated 0 manholes.")
            return

        async with session_factory() as db:
            insert_stmt = pg_insert(SewerDailyKPI).values(rows)
            upsert_stmt = insert_stmt.on_conflict_do_update(
                index_elements=["device_id", "kpi_date"],
                set_={
                    "sewage_level_percent": insert_stmt.excluded.sewage_level_percent,
                    "is_critical_overflow": insert_stmt.excluded.is_critical_overflow,
                    "is_overflow_warning": insert_stmt.excluded.is_overflow_warning,
                    "is_abnormal_rise": insert_stmt.excluded.is_abnormal_rise,
                    "rate_of_rise_percent_per_min": insert_stmt.excluded.rate_of_rise_percent_per_min,
                    "is_blockage_detected": insert_stmt.excluded.is_blockage_detected,
                    "overflow_risk_class": insert_stmt.excluded.overflow_risk_class,
                    "battery_life_forecast_days": insert_stmt.excluded.battery_life_forecast_days,
                    "updated_at": func.now(),
                },
            )
            await db.execute(upsert_stmt)

            cutoff = date.today() - timedelta(days=KPI_RETENTION_DAYS)
            await db.execute(sa_delete(SewerDailyKPI).where(SewerDailyKPI.kpi_date < cutoff))

            # Centralized Overflow & Blockage Alerts
            device_map = {m.device_id: m for m in manholes}
            active_res = await db.execute(
                select(SewerAlert).where(SewerAlert.is_active == True)  # noqa: E712
            )
            existing_pairs = {(a.device_id, a.alert_type) for a in active_res.scalars().all()}

            for row in rows:
                dev_id = row["device_id"]
                manhole_obj = device_map.get(dev_id)
                label = (manhole_obj.title or dev_id) if manhole_obj else dev_id

                if row["is_critical_overflow"] and (dev_id, "overflow_critical") not in existing_pairs:
                    db.add(SewerAlert(
                        device_id=dev_id,
                        alert_type="overflow_critical",
                        severity="Critical",
                        title=f"Critical Sewer Overflow Risk: {label}",
                        description=(
                            f"Sewage level reached {row['sewage_level_percent']:.1f}%, exceeding critical overflow limit."
                        ),
                        is_active=True,
                    ))
                elif row["is_overflow_warning"] and (dev_id, "overflow_warning") not in existing_pairs:
                    db.add(SewerAlert(
                        device_id=dev_id,
                        alert_type="overflow_warning",
                        severity="Warning",
                        title=f"High Sewage Level Warning: {label}",
                        description=(
                            f"Sewage level at {row['sewage_level_percent']:.1f}% approaching manhole surcharge limit."
                        ),
                        is_active=True,
                    ))

                if row["is_blockage_detected"] and (dev_id, "blockage_suspected") not in existing_pairs:
                    db.add(SewerAlert(
                        device_id=dev_id,
                        alert_type="blockage_suspected",
                        severity="Critical",
                        title=f"Suspected Sewer Blockage: {label}",
                        description=(
                            f"Stagnant elevated sewage at {row['sewage_level_percent']:.1f}% indicates downstream blockage."
                        ),
                        is_active=True,
                    ))

                if row["is_abnormal_rise"] and (dev_id, "abnormal_rise") not in existing_pairs:
                    db.add(SewerAlert(
                        device_id=dev_id,
                        alert_type="abnormal_rise",
                        severity="Warning",
                        title=f"Abnormal Sewage Level Rise: {label}",
                        description=(
                            f"Sewage level rising abnormally at {row['rate_of_rise_percent_per_min']:.2f}%/min."
                        ),
                        is_active=True,
                    ))

            await db.commit()

        print(f"Sewerage KPI update finished. Updated {len(rows)} manholes.")
