# scheduler.py

import asyncio
from datetime import datetime, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ─────────────────────────────────────────────────────────────────────────────
# CRITICAL: Import the session factory from db.session — do NOT create a new
# engine here. The engine in db.session has statement_cache_size=0 which is
# required for pgbouncer (Supabase port 6543). A second engine without that
# setting will still cause DuplicatePreparedStatementError in background jobs
# even if the API routes work fine.
# ─────────────────────────────────────────────────────────────────────────────
from db.session import async_session_maker

from background_tasks.water_tanks import WaterTankKPIUpdater
from background_tasks.dustbins import DustbinKPIUpdater
from background_tasks.drainages import DrainageKPIUpdater
from background_tasks.sewerages import SewerageKPIUpdater
from background_tasks.parking import ParkingBookingExpiryUpdater, ParkingKPIUpdater
from core.config import get_settings
from background_tasks.wg_jobs import create_scheduler as create_wg_scheduler


async def run_update_job(updater_class):
    """
    Generic wrapper that hands the shared session factory to the updater.
    Each updater opens its own short-lived sessions internally (one for its
    Postgres read, one for its Postgres write) instead of holding a single
    session for the job's entire duration — that previously meant a pool
    connection sat idle for as long as the updater's InfluxDB calls took.
    """
    print(f"Scheduler triggered: running {updater_class.__name__}...")
    try:
        await updater_class.run_update(async_session_maker)
    except asyncio.CancelledError:
        print(f"{updater_class.__name__} job cancelled during shutdown.")
    except Exception as e:
        print(f"An error occurred during the {updater_class.__name__} job: {e}")


# --- Scheduler Initialization ---
scheduler = AsyncIOScheduler()
wg_scheduler = None


def setup_scheduler():
    """
    Adds all recurring jobs to the scheduler and starts it.
    Initial runs are deferred slightly so uvicorn finishes binding port 8000
    before background jobs open DB connections.
    """
    global wg_scheduler
    initial_run = datetime.now() + timedelta(seconds=5)

    # Water Tank KPIs — every hour + initial run after startup
    scheduler.add_job(run_update_job, 'interval', args=[WaterTankKPIUpdater], hours=1, id='water_tank_kpi_job', replace_existing=True)
    scheduler.add_job(run_update_job, 'date',     args=[WaterTankKPIUpdater], run_date=initial_run, id='initial_water_tank_run', replace_existing=True)

    # Dustbin Levels — every hour + initial run after startup
    scheduler.add_job(run_update_job, 'interval', args=[DustbinKPIUpdater], hours=1, id='dustbin_level_job', replace_existing=True)
    scheduler.add_job(run_update_job, 'date',     args=[DustbinKPIUpdater], run_date=initial_run, id='initial_dustbin_run', replace_existing=True)

    # Drainage KPIs — every hour + initial run after startup
    scheduler.add_job(run_update_job, 'interval', args=[DrainageKPIUpdater], hours=1, id='drainage_kpi_job', replace_existing=True)
    scheduler.add_job(run_update_job, 'date',     args=[DrainageKPIUpdater], run_date=initial_run, id='initial_drainage_run', replace_existing=True)

    # Sewerage KPIs — every hour + initial run after startup
    scheduler.add_job(run_update_job, 'interval', args=[SewerageKPIUpdater], hours=1, id='sewerage_kpi_job', replace_existing=True)
    scheduler.add_job(run_update_job, 'date',     args=[SewerageKPIUpdater], run_date=initial_run, id='initial_sewerage_run', replace_existing=True)

    # Parking booking expiry — every 5 minutes
    scheduler.add_job(run_update_job, 'interval', args=[ParkingBookingExpiryUpdater], minutes=5, id='parking_booking_expiry_job', replace_existing=True)
    scheduler.add_job(run_update_job, 'date',     args=[ParkingBookingExpiryUpdater], run_date=initial_run, id='initial_parking_booking_expiry_run', replace_existing=True)

    # Parking KPIs — every hour + initial run after startup
    scheduler.add_job(run_update_job, 'interval', args=[ParkingKPIUpdater], hours=1, id='parking_kpi_job', replace_existing=True)
    scheduler.add_job(run_update_job, 'date',     args=[ParkingKPIUpdater], run_date=initial_run, id='initial_parking_kpi_run', replace_existing=True)

    if not scheduler.running:
        scheduler.start()
        print("Background job scheduler started.")
    else:
        print("Scheduler is already running.")

    wg_settings = get_settings()
    if wg_settings.wg01_enable_jobs and wg_settings.database_url and wg_scheduler is None:
        wg_scheduler = create_wg_scheduler(wg_settings)
        wg_scheduler.start()
        print("WG-01/WG-03 background scheduler started.")


def shutdown_scheduler():
    """Cleanly stop background scheduler on app shutdown."""
    global wg_scheduler
    if wg_scheduler is not None:
        wg_scheduler.shutdown(wait=False)
        wg_scheduler = None
        print("WG-01/WG-03 background scheduler stopped.")
    if scheduler.running:
        scheduler.shutdown(wait=False)
        print("Background job scheduler stopped.")