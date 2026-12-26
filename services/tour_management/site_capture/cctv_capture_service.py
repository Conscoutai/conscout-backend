"""Owner-scoped, idempotent flat snapshot import. Does not run any analysis."""
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, UploadFile
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from core.auth import ensure_admin_user
from core.auth_context import AuthenticatedUser
from core.capture_settings import capture_access_for_user, project_capture_type
from core.database import (
    raw_cctv_cameras_collection, raw_floorplans_collection,
    raw_tours_collection, raw_users_collection,
)
from services.tour_management.site_capture.shared.storage_service import (
    build_storage_key, build_streetview_url, resolve_storage_dir_for_tour,
)

MAX_FILE_BYTES = 12 * 1024 * 1024
MAX_CAPTURE_BYTES = 32 * 1024 * 1024


class CameraInput(BaseModel):
    camera_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
    name: str = Field(min_length=1, max_length=100)
    file_index: int = Field(ge=0, le=15)
    x: Optional[float] = Field(default=None, allow_inf_nan=False)
    y: Optional[float] = Field(default=None, allow_inf_nan=False)
    sha256: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class CaptureInput(BaseModel):
    client_reference: str = Field(min_length=1, max_length=150)
    captured_at: str = Field(min_length=10, max_length=50)
    # IANA name of the site's timezone, used to show the capture's local time.
    timezone: str = Field(default="", max_length=64)
    name: str = Field(default="", max_length=150)
    source_kind: Literal["camera_snapshot", "synthetic_demo"] = "camera_snapshot"
    source_label: str = Field(default="", max_length=300)
    cameras: list[CameraInput] = Field(min_length=1, max_length=16)


def require_cctv_project(project_id: str, user: AuthenticatedUser, *, write: bool) -> dict:
    project = raw_floorplans_collection.find_one({"id": project_id})
    if not project:
        raise HTTPException(404, "Project not found.")
    owner = project.get("owner_user_id") == user.user_id
    member = (project_id in user.accessible_floorplan_ids or
              user.email.lower() in project.get("stakeholder_emails", []))
    if not owner and (write or not member):
        raise HTTPException(403, "This project is not available to your account.")
    if project_capture_type(project) != "cctv":
        raise HTTPException(409, "This project uses the 360 viewer. Enable its CCTV viewer first.")
    if write:
        ensure_admin_user(user)
        account = raw_users_collection.find_one({"user_id": user.user_id})
        if capture_access_for_user(account) not in {"cctv", "both"}:
            raise HTTPException(403, "CCTV capture is not enabled for this account.")
    return project


def camera_registry_key(owner_id: str, project_id: str, camera_id: str) -> str:
    return hashlib.sha256((owner_id + "|" + project_id + "|" + camera_id).encode()).hexdigest()


def list_camera_setup(project_id: str, user: AuthenticatedUser) -> dict:
    project = require_cctv_project(project_id, user, write=False)
    owned = {"project_id": project_id, "owner_user_id": project["owner_user_id"]}
    cameras = list(raw_cctv_cameras_collection.find(
        owned, {"_id": 0, "camera_id": 1, "name": 1, "x": 1, "y": 1,
                "heading": 1, "latitude": 1, "longitude": 1},
    ).sort("camera_id", 1))
    bounds = project.get("bounds") or {}
    latest = raw_tours_collection.find_one(
        {**owned, "capture_timezone": {"$nin": [None, ""]}}, {"capture_timezone": 1}, sort=[("uploaded_at", -1)])
    return {
        "cameras": cameras,
        "plan": {"width": bounds.get("width"), "height": bounds.get("height")},
        # An ID with saved photos must not be given to a different new camera.
        "used_camera_ids": sorted(filter(None, raw_tours_collection.distinct("nodes.camera_id", owned))),
        "has_map_location": len(project.get("calibration_points") or []) >= 2,
        "timezone": (latest or {}).get("capture_timezone", ""),
        "has_demo_captures": raw_tours_collection.find_one({**owned, "synthetic": True}, {"_id": 1}) is not None,
    }


def _zone(name: str) -> Optional[ZoneInfo]:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        raise HTTPException(422, "Choose a valid timezone.") from error


def _timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("timezone required")
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as error:
        raise HTTPException(422, "A valid capture timestamp with timezone is required.") from error


def _result(tour: dict, duplicate: bool) -> dict:
    return {"tour_id": tour["tour_id"], "site_name": tour["site_name"],
            "captured_at": tour["captured_at"], "camera_count": len(tour["nodes"]),
            "duplicate": duplicate, "capture_type": "cctv", "synthetic": tour["synthetic"]}


def import_capture(project_id: str, user: AuthenticatedUser,
                   metadata: CaptureInput, files: list[UploadFile]) -> dict:
    project = require_cctv_project(project_id, user, write=True)
    captured = _timestamp(metadata.captured_at)
    captured_iso = captured.isoformat()
    zone = _zone(metadata.timezone)
    source_label = metadata.source_label.strip()
    if not metadata.client_reference.strip():
        raise HTTPException(422, "An import reference is required.")
    if metadata.source_kind == "synthetic_demo" and not source_label:
        raise HTTPException(422, "Add a source description for demo images.")
    if len(files) != len(metadata.cameras):
        raise HTTPException(422, "Choose one image for each selected camera.")
    if {c.file_index for c in metadata.cameras} != set(range(len(files))):
        raise HTTPException(422, "Camera images must have unique, consecutive file indexes.")
    if len({c.camera_id for c in metadata.cameras}) != len(metadata.cameras):
        raise HTTPException(422, "Camera IDs must be unique within a capture.")

    prepared = []
    total = 0
    bounds = project.get("bounds") or {}
    for camera in sorted(metadata.cameras, key=lambda c: c.camera_id):
        if not camera.name.strip():
            raise HTTPException(422, "Camera names cannot be blank.")
        if (camera.x is None) != (camera.y is None):
            raise HTTPException(422, "Provide both plan coordinates or leave both empty.")
        if camera.x is not None and not (
            0 <= camera.x <= bounds.get("width", 0) and
            0 <= camera.y <= bounds.get("height", 0)
        ):
            raise HTTPException(422, "Camera position is outside the project floorplan.")
        upload = files[camera.file_index]
        data = upload.file.read(MAX_FILE_BYTES + 1)
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_CAPTURE_BYTES:
            raise HTTPException(413, "Images exceed the capture upload limit.")
        digest = hashlib.sha256(data).hexdigest()
        if camera.sha256 and digest != camera.sha256:
            raise HTTPException(422, "An image did not match its expected checksum.")
        try:
            with Image.open(BytesIO(data)) as image:
                if image.format not in {"PNG", "JPEG"}:
                    raise ValueError("unsupported format")
                if not 0 < image.width * image.height <= 40_000_000:
                    raise ValueError("image dimensions")
                info = {"extension": "png" if image.format == "PNG" else "jpg",
                        "width": image.width, "height": image.height}
                image.verify()
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
            raise HTTPException(422, "Images must be valid PNG or JPEG snapshots.") from error
        prepared.append({"camera_id": camera.camera_id, "name": camera.name.strip(),
                         "x": camera.x, "y": camera.y, "sha256": digest,
                         "data": data, **info})

    identity = user.user_id + "|" + project_id + "|" + captured_iso
    key = hashlib.sha256(identity.encode()).hexdigest()[:32]
    tour_id = "cctv_" + key
    fingerprint_data = {"captured_at": captured_iso, "name": metadata.name.strip(),
                        "source_kind": metadata.source_kind, "source_label": source_label,
                        "cameras": [{k: v for k, v in item.items() if k != "data"} for item in prepared]}
    fingerprint = hashlib.sha256(json.dumps(fingerprint_data, sort_keys=True).encode()).hexdigest()
    existing = raw_tours_collection.find_one({"_id": tour_id})
    if existing:
        if existing.get("import_fingerprint") != fingerprint:
            raise HTTPException(409, "Different photos are already saved for this date and time. Check the time.")
        return _result(existing, True)

    # Registry documents use deterministic primary keys, so concurrent imports
    # cannot create two identities for one physical camera.
    for item in prepared:
        camera_key = camera_registry_key(user.user_id, project_id, item["camera_id"])
        registry = {"camera_id": item["camera_id"], "name": item["name"],
                    "x": item["x"], "y": item["y"], "project_id": project_id,
                    "owner_user_id": user.user_id, "owner_email": user.email}
        raw_cctv_cameras_collection.update_one({"_id": camera_key}, {"$setOnInsert": registry}, upsert=True)
        saved = raw_cctv_cameras_collection.find_one({"_id": camera_key})
        if any(saved.get(k) != registry[k] for k in registry):
            raise HTTPException(409, "Camera name or plan position differs from its existing setup.")
        # Direction and map location come from the saved setup, not the upload.
        item.update(heading=saved.get("heading"), lat=saved.get("latitude"), lon=saved.get("longitude"))

    title = metadata.name.strip() or ("CCTV capture " + captured.astimezone(zone or timezone.utc).date().isoformat())
    storage_key = build_storage_key(tour_id, title)
    tour = {"_id": tour_id, "tour_id": tour_id, "floorplan_id": project_id,
            "project_id": project_id, "site_name": project["site_name"], "name": title,
            "owner_user_id": user.user_id, "owner_email": user.email,
            "storage_key": storage_key, "capture_type": "cctv", "media_projection": "rectilinear",
            "status": "complete", "created_at": int(captured.timestamp() * 1000),
            "captured_at": captured_iso, "capture_timezone": metadata.timezone, "capture_started_at": captured_iso, "capture_ended_at": captured_iso,
            "uploaded_at": datetime.now(timezone.utc).isoformat(), "synthetic": metadata.source_kind == "synthetic_demo",
            "source_kind": metadata.source_kind, "source_label": source_label,
            "client_reference": metadata.client_reference.strip(), "import_fingerprint": fingerprint,
            "analysis_eligible": False, "nodes": []}
    destination = Path(resolve_storage_dir_for_tour(tour_id, tour)).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".cctv-import-", dir=str(destination.parent)))
    try:
        (staging/"raw").mkdir()
        for item in prepared:
            node_id = tour_id + "_" + item["camera_id"]
            filename = node_id + "." + item["extension"]
            (staging/"raw"/filename).write_bytes(item["data"])
            tour["nodes"].append({"id": node_id, "tour_id": tour_id, "camera_id": item["camera_id"],
                "name": item["name"], "filename": filename,
                "imageUrl": build_streetview_url(storage_key, "raw", filename),
                "floorplan_id": project_id, "x": item["x"], "y": item["y"],
                "heading": item["heading"], "lat": item["lat"], "lon": item["lon"],
                "captured_at": captured_iso,
                "synthetic": tour["synthetic"], "media_projection": "rectilinear",
                "analysis_eligible": False, "source_kind": metadata.source_kind, "source_label": source_label,
                "content_sha256": item["sha256"], "width": item["width"], "height": item["height"],
                "comments": [], "object_counts": {}})
        (staging/"capture-import.json").write_text(json.dumps({"fingerprint": fingerprint,
            "files": {n["filename"]: n["content_sha256"] for n in tour["nodes"]}}))
        try:
            os.rename(staging, destination)
        except OSError:
            if not destination.is_dir():
                raise
            # A completed directory can survive a transient DB failure. Recover
            # only identical content; never overwrite a previous import.
            try:
                saved = json.loads((destination/"capture-import.json").read_text())
            except (OSError, ValueError) as error:
                raise HTTPException(409, "Stored capture files require review before retrying.") from error
            if saved.get("fingerprint") != fingerprint:
                raise HTTPException(409, "A different capture is already being imported at this timestamp.")
            for node in tour["nodes"]:
                stored_file = destination/"raw"/node["filename"]
                if not stored_file.is_file() or hashlib.sha256(stored_file.read_bytes()).hexdigest() != node["content_sha256"]:
                    raise HTTPException(409, "Stored capture files require review before retrying.")
        try:
            raw_tours_collection.insert_one(tour)
        except DuplicateKeyError:
            saved = raw_tours_collection.find_one({"_id": tour_id})
            if not saved or saved.get("import_fingerprint") != fingerprint:
                raise HTTPException(409, "Different photos are already saved for this date and time. Check the time.")
            return _result(saved, True)
        return _result(tour, False)
    finally:
        if (staging.exists() and staging.resolve().parent == destination.parent
                and staging.name.startswith(".cctv-import-")):
            shutil.rmtree(staging)
