from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from models.water_tanks import TankHourly, WardDaily, WardHourly
from services.wg01_calc import DerivedTankHour, DerivedWardDaily, DerivedWardHour


class PostgresWG01WriteMixin:
    db: Session

    def upsert_derived_tables(
        self,
        tank_hourly: list[DerivedTankHour],
        ward_hourly: list[DerivedWardHour],
        ward_daily: list[DerivedWardDaily],
    ) -> None:
        if tank_hourly:
            th_cols = set(TankHourly.__table__.columns.keys())
            vals = [{k: v for k, v in vars(r).items() if k in th_cols} for r in tank_hourly]
            stmt = pg_insert(TankHourly).values(vals)
            self.db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["tank_id", "ts"],
                    set_={
                        c: getattr(stmt.excluded, c) for c in vals[0] if c not in ("tank_id", "ts")
                    },
                )
            )
        if ward_hourly:
            wh_cols = set(WardHourly.__table__.columns.keys())
            vals_wh = [{k: v for k, v in vars(r).items() if k in wh_cols} for r in ward_hourly]
            stmt_wh = pg_insert(WardHourly).values(vals_wh)
            self.db.execute(
                stmt_wh.on_conflict_do_update(
                    index_elements=["ward_no", "tank_id", "ts"],
                    set_={
                        c: getattr(stmt_wh.excluded, c)
                        for c in vals_wh[0]
                        if c not in ("ward_no", "tank_id", "ts")
                    },
                )
            )
        if ward_daily:
            wd_cols = set(WardDaily.__table__.columns.keys())
            vals_wd = [{k: v for k, v in vars(r).items() if k in wd_cols} for r in ward_daily]
            stmt_wd = pg_insert(WardDaily).values(vals_wd)
            self.db.execute(
                stmt_wd.on_conflict_do_update(
                    index_elements=["ward_no", "tank_id", "date"],
                    set_={
                        c: getattr(stmt_wd.excluded, c)
                        for c in vals_wd[0]
                        if c not in ("ward_no", "tank_id", "date")
                    },
                )
            )
        self.db.commit()
