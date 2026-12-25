"""Capture capabilities are separate from indoor/outdoor and account roles."""
from typing import Literal, Optional

from fastapi import HTTPException

CaptureType = Literal["360", "cctv"]
# "both" is only read from older accounts. New accounts choose one CaptureType.
CaptureAccess = Literal["360", "cctv", "both"]


def capture_access_for_user(user: Optional[dict]) -> str:
    value = (user or {}).get("capture_access", "360")
    return value if value in {"360", "cctv", "both"} else "360"


def project_capture_type(project: dict) -> str:
    return "cctv" if project.get("capture_type") == "cctv" else "360"


def ensure_panorama_capture(tour: dict) -> None:
    if project_capture_type(tour) == "cctv" or tour.get("media_projection") == "rectilinear":
        raise HTTPException(409, "CCTV snapshots use the camera capture workflow; panorama processing is unavailable.")


def choose_project_capture_type(user: Optional[dict], requested=None) -> str:
    access = capture_access_for_user(user)
    value = requested if isinstance(requested, str) else None
    value = value or ("cctv" if access == "cctv" else "360")
    if value not in {"360", "cctv"}:
        raise HTTPException(422, "Choose 360 or CCTV capture type.")
    if access != "both" and value != access:
        raise HTTPException(403, "This capture type is not enabled for the project owner.")
    return value
