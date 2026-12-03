# main.py
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Import the centralized settings object and other components
from core.config import settings
from lifespan import lifespan

# Import routers from different modules
from routes.users import router as users_router
from routes.water_tanks import router as  water_tanks_router
from routes.dustbins import router as dustbins_router
from routes.drainages import router as drainages_router
from routes.sewerages import router as sewerages_router
from routes.parking import router as parking_router
from routes.alerts import router as alerts_router
from routes.dashboard import router as dashboard_router
from routes.gateWays import router as gateways_router
from routes.optimized_route_map import router as route_optimizer
from routes.wards import router as wards_router

# Water Governance (WG-01 & WG-03) routers
from routes.water_tanks import wg01_router
from routes.wg03 import router as wg03_router

# Public users router
from routes.public_users import router as public_users_router
from routes.public_parking import router as public_parking

# Initialize the FastAPI application using settings
app = FastAPI(
    title=settings.APP_NAME,
    debug=settings.DEBUG,
    lifespan=lifespan
)

# Add CORS (Cross-Origin Resource Sharing) middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(dashboard_router, prefix="/dashboard", tags=["Dashboard"])
app.include_router(users_router, prefix="/users", tags=["Users"])
# Include the public users router for handling public user-related endpoints
app.include_router(public_users_router, prefix="/public/users", tags=["Public Users"])
app.include_router(public_parking, prefix="/public/parking", tags=["Public Parking"])

app.include_router(alerts_router, prefix="/alerts", tags=["Alerts"])
app.include_router(water_tanks_router, prefix="/water-tanks", tags=["Water Tanks"])
app.include_router(dustbins_router, prefix="/dustbins", tags=["Dustbins"])
app.include_router(drainages_router, prefix="/drainages", tags=["Drainages"])
app.include_router(sewerages_router, prefix="/sewerages", tags=["Sewerage Monitoring"])
app.include_router(parking_router, prefix="/parking", tags=["Parking Slots"])
app.include_router(wards_router, prefix="/wards", tags=["MTMC Wards"])
app.include_router(gateways_router, prefix="/loriot/gateways", tags=["Gateways"])
app.include_router(route_optimizer, prefix="/map", tags=["OpmizedPath"])

app.include_router(wg01_router, prefix="/wg01")
app.include_router(wg03_router, prefix="/wg03")

# A simple root endpoint to confirm the API is running
@app.get("/")
async def read_root():
    return {"message": f"Welcome to the {settings.APP_NAME} API's !"}

