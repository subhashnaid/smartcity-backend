# lifespan.py

from contextlib import asynccontextmanager
import httpx
from fastapi import FastAPI
from sqlmodel import SQLModel

from core.config import settings

# Import all your models here so they are registered with SQLModel's metadata
from models.users import User
from models.logs import Log
from models.wards import MTMCWard, MTMCWardCivicHistory
from models.water_tanks import WaterTank, WaterTankDailyKPI
from models.dustbins import Dustbin, DustbinDailyKPI, DustbinCollectionEvent
from models.drainages import Drainage, DrainageDailyKPI, DrainInspection, DrainConditionAlert
from models.sewerages import SewerManhole, SewerDailyKPI, SewerInspection, SewerAlert
from models.parking import ParkingSlot, ParkingDailyKPI, ParkingPayment, ParkingBooking

from scheduler import setup_scheduler, shutdown_scheduler
from services.mqtt_service import MqttService


async def create_db_and_tables():
    print("Creating database tables if they don't exist...")
    from sqlalchemy.ext.asyncio import create_async_engine
    
    # Use direct connection (port 5432) for DDL — bypasses pgbouncer
    direct_engine = create_async_engine(
        str(settings.DIRECT_DATABASE_URL),  # add this to your .env
        connect_args={"statement_cache_size": 0},
    )
    async with direct_engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await direct_engine.dispose()
    print("Database tables created/verified.")

async def create_influx_bucket():
    """
    Startup event: Creates the InfluxDB bucket asynchronously if missing.
    """
    print("Checking InfluxDB bucket...")
    base_url = settings.INFLUX_URL.rstrip("/")
    headers = {
        "Authorization": f"Token {settings.INFLUX_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            check_resp = await client.get(
                f"{base_url}/api/v2/buckets",
                params={"name": settings.INFLUX_BUCKET},
                headers=headers,
            )
            if check_resp.status_code == 404:
                buckets = []
            else:
                check_resp.raise_for_status()
                buckets = check_resp.json().get("buckets", [])
            if buckets:
                print(f"InfluxDB bucket '{settings.INFLUX_BUCKET}' already exists.")
                return

            org_resp = await client.get(
                f"{base_url}/api/v2/orgs",
                params={"org": settings.INFLUX_ORG},
                headers=headers,
            )
            org_resp.raise_for_status()
            orgs = org_resp.json().get("orgs", [])
            if not orgs:
                print(f"InfluxDB org '{settings.INFLUX_ORG}' not found.")
                return

            create_resp = await client.post(
                f"{base_url}/api/v2/buckets",
                headers=headers,
                json={
                    "name": settings.INFLUX_BUCKET,
                    "orgID": orgs[0]["id"],
                    "retentionRules": [],
                },
            )
            create_resp.raise_for_status()
            print(f"InfluxDB bucket '{settings.INFLUX_BUCKET}' created.")
    except Exception as e:
        print(f"Could not configure InfluxDB bucket: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Handles application startup and shutdown events.
    """
    print("Server starting up...")
    
    # Initialize databases
    await create_db_and_tables()
    await create_influx_bucket()

    print("Initializing KPI background updater...")
    setup_scheduler()

    print("Starting MQTT broker telemetry subscriber...")
    MqttService.start()

    yield

    print("Server shutting down...")
    MqttService.stop()
    shutdown_scheduler()
    # You can add cleanup code here if needed
