"""Fixed CCTV camera positions marked on a project's floor plan."""
import json
import math
from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from core.auth_context import AuthenticatedUser
from core.database import raw_cctv_cameras_collection
from services.tour_management.site_capture.cctv_capture_service import (
    camera_registry_key, list_camera_setup, require_cctv_project,
)

MAX_CAMERAS = 16
_METRES_PER_DEGREE = math.radians(1) * 6378137


class CameraSetup(BaseModel):
    camera_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
    name: str = Field(min_length=1, max_length=100)
    x: float = Field(ge=0, allow_inf_nan=False)
    y: float = Field(ge=0, allow_inf_nan=False)
    # Clockwise degrees from the top edge of the plan, not a compass bearing.
    heading: float = Field(default=0, ge=0, lt=360, allow_inf_nan=False)


class CameraSetupInput(BaseModel):
    cameras: list[CameraSetup]


def parse_cameras(value: str) -> list[CameraSetup]:
    if len(value) > 32000:
        raise HTTPException(413, "Camera setup is too large.")
    try:
        return TypeAdapter(list[CameraSetup]).validate_python(json.loads(value))
    except (ValueError, ValidationError) as error:
        raise HTTPException(422, "Check the camera names and positions.") from error


def validate_cameras(cameras: list[CameraSetup], width: float, height: float) -> None:
    if not 1 <= len(cameras) <= MAX_CAMERAS:
        raise HTTPException(422, f"Mark between 1 and {MAX_CAMERAS} cameras on the floor plan.")
    if len({camera.camera_id for camera in cameras}) != len(cameras):
        raise HTTPException(422, "Each camera needs its own ID.")
    for camera in cameras:
        if not camera.name.strip():
            raise HTTPException(422, "Give every camera a name.")
        if camera.x > width or camera.y > height:
            raise HTTPException(422, f"{camera.camera_id} is outside the floor plan.")


def _calibration(project: dict) -> list[tuple[float, float, float, float]]:
    """Return (x, y, latitude, longitude) for each saved map point."""
    rows = []
    for point in project.get("calibration_points") or []:
        pixel = point.get("pixel") or {}
        values = (pixel.get("x"), pixel.get("y"), point.get("latitude"), point.get("longitude"))
        if all(isinstance(value, (int, float)) for value in values):
            rows.append(values)
    return rows


def plan_to_gps(project: dict, x: float, y: float) -> Optional[tuple[float, float]]:
    """Convert a plan pixel to (latitude, longitude), or None without map points.

    Fits one scale, rotation and shift to every map point, because a floor plan
    is uniformly scaled. Works for two points or more, even in a straight line.
    """
    points = _calibration(project)
    if len(points) < 2:
        return None
    count = len(points)
    lat0 = sum(point[2] for point in points) / count
    lon0 = sum(point[3] for point in points) / count
    east_scale = _METRES_PER_DEGREE * math.cos(math.radians(lat0))
    if abs(east_scale) < 1e-6:
        return None
    # Image y grows downwards, map north grows upwards.
    plan = [complex(px, -py) for px, py, _, _ in points]
    ground = [complex((lon - lon0) * east_scale, (lat - lat0) * _METRES_PER_DEGREE)
              for _, _, lat, lon in points]
    centre = sum(plan) / count
    spread = sum(abs(value - centre) ** 2 for value in plan)
    if spread < 1e-9:
        return None
    turn = sum((value - centre).conjugate() * target for value, target in zip(plan, ground)) / spread
    position = turn * (complex(x, -y) - centre)
    return (round(lat0 + position.imag / _METRES_PER_DEGREE, 8),
            round(lon0 + position.real / east_scale, 8))


def store_cameras(project: dict, cameras: list[CameraSetup]) -> None:
    """Replace the project's camera setup. Saved captures keep their own copy."""
    bounds = project.get("bounds") or {}
    validate_cameras(cameras, bounds.get("width", 0), bounds.get("height", 0))
    project_id, owner_id = project["id"], project["owner_user_id"]
    for camera in cameras:
        gps = plan_to_gps(project, camera.x, camera.y)
        raw_cctv_cameras_collection.update_one(
            {"_id": camera_registry_key(owner_id, project_id, camera.camera_id)},
            {"$set": {
                "camera_id": camera.camera_id, "name": camera.name.strip(),
                "x": camera.x, "y": camera.y, "heading": camera.heading,
                "latitude": gps[0] if gps else None, "longitude": gps[1] if gps else None,
                "project_id": project_id, "owner_user_id": owner_id,
                "owner_email": project.get("owner_email", ""),
            }},
            upsert=True,
        )
    raw_cctv_cameras_collection.delete_many({
        "project_id": project_id, "owner_user_id": owner_id,
        "camera_id": {"$nin": [camera.camera_id for camera in cameras]},
    })


def update_cameras(project_id: str, user: AuthenticatedUser, cameras: list[CameraSetup]) -> dict:
    store_cameras(require_cctv_project(project_id, user, write=True), cameras)
    return list_camera_setup(project_id, user)
