# services/mapbox_routing.py
#
# Replaces the old OSMnx/Overpass/NetworkX pipeline. Given a driver start
# point and a list of target stops, returns the visiting order and the
# street-level route geometry via Mapbox — no local road-network graph.

import math
from typing import Any, Dict, List, Tuple

import httpx

from core.config import settings

# Mapbox Optimization API v1 reorders stops for the shortest total trip, but
# is capped at 12 coordinates (including the start). Mapbox Directions API
# doesn't reorder, but allows up to 25 coordinates for the driving profile.
MAPBOX_OPTIMIZATION_MAX_COORDS = 12
MAPBOX_DIRECTIONS_MAX_COORDS = 25


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def _nearest_neighbor_order(driver_lat: float, driver_lon: float, targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Straight-line nearest-neighbor ordering — used as a fallback when there
    are more stops than the Mapbox Optimization API's 12-coordinate cap."""
    unvisited = targets[:]
    ordered: List[Dict[str, Any]] = []
    cur_lat, cur_lon = driver_lat, driver_lon
    while unvisited:
        nearest = min(
            unvisited,
            key=lambda t: _haversine_km(cur_lat, cur_lon, t["location"]["latitude"], t["location"]["longitude"]),
        )
        ordered.append(nearest)
        unvisited.remove(nearest)
        cur_lat, cur_lon = nearest["location"]["latitude"], nearest["location"]["longitude"]
    return ordered


async def _call_optimization_api(
    client: httpx.AsyncClient, token: str, driver_lat: float, driver_lon: float, targets: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[List[float]], float, float]:
    # Mapbox only supports roundtrip=false when BOTH source and destination
    # are pinned (source=first, destination=last) — an unpinned destination
    # returns a "NotImplemented" error. Since we don't actually care which
    # target ends the trip, put the one farthest from the driver last, since
    # that's what an unconstrained optimal open route would tend to do anyway.
    targets = sorted(
        targets,
        key=lambda t: _haversine_km(driver_lat, driver_lon, t["location"]["latitude"], t["location"]["longitude"]),
    )
    coords = [(driver_lon, driver_lat)] + [(t["location"]["longitude"], t["location"]["latitude"]) for t in targets]
    coord_str = ";".join(f"{lon},{lat}" for lon, lat in coords)

    resp = await client.get(
        f"https://api.mapbox.com/optimized-trips/v1/mapbox/driving/{coord_str}",
        params={
            "source": "first",
            "destination": "last",
            "roundtrip": "false",
            "geometries": "geojson",
            "overview": "full",
            "access_token": token,
        },
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != "Ok" or not data.get("trips"):
        raise RuntimeError(f"Mapbox Optimization API error: {data.get('code')} - {data.get('message', '')}")

    trip = data["trips"][0]
    waypoints = data["waypoints"]  # one per input coordinate, in input order

    # waypoints[0] is the driver start (source=first); the rest map 1:1 back
    # to `targets` by input index, each carrying its position in the
    # optimized visiting order (waypoint_index).
    stop_waypoints = [(i, wp) for i, wp in enumerate(waypoints) if i != 0]
    stop_waypoints.sort(key=lambda pair: pair[1]["waypoint_index"])
    ordered_stops = [targets[i - 1] for i, _ in stop_waypoints]

    geometry_coords = [[lat, lon] for lon, lat in trip["geometry"]["coordinates"]]
    return ordered_stops, geometry_coords, trip.get("distance", 0.0), trip.get("duration", 0.0)


async def _call_directions_api(
    client: httpx.AsyncClient, token: str, driver_lat: float, driver_lon: float, ordered_stops: List[Dict[str, Any]]
) -> Tuple[List[List[float]], float, float]:
    coords = [(driver_lon, driver_lat)] + [
        (s["location"]["longitude"], s["location"]["latitude"]) for s in ordered_stops
    ]
    coord_str = ";".join(f"{lon},{lat}" for lon, lat in coords)

    resp = await client.get(
        f"https://api.mapbox.com/directions/v5/mapbox/driving/{coord_str}",
        params={"geometries": "geojson", "overview": "full", "access_token": token},
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise RuntimeError(f"Mapbox Directions API error: {data.get('code')} - {data.get('message', '')}")

    route = data["routes"][0]
    geometry_coords = [[lat, lon] for lon, lat in route["geometry"]["coordinates"]]
    return geometry_coords, route.get("distance", 0.0), route.get("duration", 0.0)


async def get_optimized_route(driver_location, targets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    driver_location: object with .latitude / .longitude
    targets: [{"device_id", "title", "location": {"latitude", "longitude"}, "percentage"}, ...]

    Returns a dict matching the existing AreaRouteResult shape:
      {"vehicle_start", "Vehicle", "street_path", "distance_meters", "duration_seconds"}
    """
    driver_lat, driver_lon = driver_location.latitude, driver_location.longitude

    if not targets:
        return {
            "vehicle_start": {"latitude": driver_lat, "longitude": driver_lon},
            "Vehicle": [],
            "street_path": [],
            "distance_meters": 0.0,
            "duration_seconds": 0.0,
        }

    token = settings.MAPBOX_ACCESS_TOKEN
    if not token:
        raise RuntimeError("MAPBOX_ACCESS_TOKEN is not configured on the backend.")

    total_points = 1 + len(targets)

    async with httpx.AsyncClient(timeout=15.0) as client:
        if total_points <= MAPBOX_OPTIMIZATION_MAX_COORDS:
            ordered_stops, geometry_coords, distance_m, duration_s = await _call_optimization_api(
                client, token, driver_lat, driver_lon, targets
            )
        else:
            # Beyond Directions API's own 25-coordinate cap, keep only the
            # nearest stops for this trip — the rest need a follow-up trip.
            if total_points > MAPBOX_DIRECTIONS_MAX_COORDS:
                targets = _nearest_neighbor_order(driver_lat, driver_lon, targets)[: MAPBOX_DIRECTIONS_MAX_COORDS - 1]
            ordered_stops = _nearest_neighbor_order(driver_lat, driver_lon, targets)
            geometry_coords, distance_m, duration_s = await _call_directions_api(
                client, token, driver_lat, driver_lon, ordered_stops
            )

    return {
        "vehicle_start": {"latitude": driver_lat, "longitude": driver_lon},
        "Vehicle": [
            {
                "device_id": s["device_id"],
                "title": s["title"],
                "location": s["location"],
                "percentage": s["percentage"],
            }
            for s in ordered_stops
        ],
        "street_path": geometry_coords,
        "distance_meters": distance_m,
        "duration_seconds": duration_s,
    }
