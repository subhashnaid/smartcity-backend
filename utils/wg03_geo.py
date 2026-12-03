from __future__ import annotations

from typing import Any


def _point_in_ring(lon: float, lat: float, ring: list[list[float]]) -> bool:
    if len(ring) < 3:
        return False
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / ((yj - yi) if (yj - yi) != 0 else 1e-12) + xi
        ):
            inside = not inside
        j = i
    return inside


def point_in_geojson_geometry(lat: float, lon: float, geometry: dict[str, Any] | None) -> bool:
    """Ray-casting point-in-polygon check for GeoJSON Polygon or MultiPolygon."""
    if not geometry:
        return False
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if not coords:
        return False
    if gtype == "Polygon":
        if not coords or not _point_in_ring(lon, lat, coords[0]):
            return False
        return all(not _point_in_ring(lon, lat, hole) for hole in coords[1:])
    if gtype == "MultiPolygon":
        for poly in coords:
            if (
                poly
                and _point_in_ring(lon, lat, poly[0])
                and all(not _point_in_ring(lon, lat, hole) for hole in poly[1:])
            ):
                return True
    return False


def resolve_ward_from_geojson(
    lat: float | None,
    lon: float | None,
    ward_polygons: dict[int, dict[str, Any]],
) -> int | None:
    """Resolve ward_no from (lat, lon) using GeoJSON polygons (e.g. mtmc_wards.boundary_geojson)."""
    if lat is None or lon is None:
        return None
    for ward_no, geom in sorted(ward_polygons.items()):
        if point_in_geojson_geometry(lat, lon, geom):
            return ward_no
    return None
