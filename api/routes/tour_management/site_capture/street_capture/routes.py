import time
import json
from datetime import datetime, timezone
from typing import Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
)

from core.auth import ensure_admin_user, require_authenticated_user
from core.auth_context import AuthenticatedUser
from core.database import floorplans_collection, tours_collection
from core.capture_settings import ensure_panorama_capture
from services.progress.overall.coverage_service import build_coverage_payload
from services.progress.overall.progress_engine import calculate_progress
from services.tour_management.tour_completion_notification_service import (
    notify_tour_completion,
)
from services.tour_management.site_capture.street_capture import (
    build_street_capture_graph,
    delete_street_capture_tour,
    get_latest_street_capture_tour_id,
    list_all_street_capture_tours,
    rename_street_capture_tour,
    upload_street_capture_image,
)
from services.progress.work_schedule.evidence_service import analyze_tour_schedule
from services.progress.work_schedule.work_schedule_notification_service import (
    sync_schedule_delay_notifications,
)
from services.safety.safety_service import create_analysis_job, run_analysis_job

router = APIRouter(tags=["StreetCapture"])


@router.post("/site-capture/street-capture/upload/{tour_id}")
@router.post("/upload-streetview/{tour_id}")
async def upload_street_capture(
    tour_id: str,
    image: UploadFile = File(...),
    tour_name: str = Form(""),
    floorplan_id: Optional[str] = Form(None),
    latitude: Optional[float] = Form(None),
    longitude: Optional[float] = Form(None),
    captured_at: Optional[str] = Form(None),
    metadata_json: Optional[str] = Form(None),
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    ensure_admin_user(current_user)
    metadata = None
    if metadata_json:
        try:
            metadata = json.loads(metadata_json)
        except json.JSONDecodeError as error:
            raise HTTPException(
                status_code=400,
                detail="metadata_json must be valid JSON",
            ) from error
    return upload_street_capture_image(
        tour_id=tour_id,
        image=image,
        tour_name=tour_name,
        floorplan_id=floorplan_id,
        latitude=latitude,
        longitude=longitude,
        captured_at=captured_at,
        metadata=metadata,
    )


@router.get("/site-capture/street-capture/graph")
@router.get("/streetview-graph")
def street_capture_graph(
    tour_id: str,
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    return build_street_capture_graph(tour_id)


@router.get("/site-capture/street-capture/latest-tour")
@router.get("/latest-tour")
def latest_street_capture_tour(
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    return get_latest_street_capture_tour_id()


@router.get("/site-capture/street-capture/all-tours")
@router.get("/all-streetview-tours")
def all_street_capture_tours(
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    return list_all_street_capture_tours()


@router.delete("/site-capture/street-capture/delete/{tour_id}")
@router.delete("/delete-streetview-tour/{tour_id}")
def delete_street_capture(
    tour_id: str,
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    ensure_admin_user(current_user)
    return delete_street_capture_tour(tour_id)


@router.put("/site-capture/street-capture/rename/{tour_id}")
@router.put("/rename-streetview-tour/{tour_id}")
async def rename_street_capture(
    tour_id: str,
    payload: dict,
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    ensure_admin_user(current_user)
    try:
        return rename_street_capture_tour(tour_id, payload.get("name", ""))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/site-capture/street-capture/save/{tour_id}")
@router.post("/save-tour/{tour_id}")
async def save_street_capture_tour(
    tour_id: str,
    payload: dict,
    background_tasks: BackgroundTasks,
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    ensure_admin_user(current_user)
    tour = tours_collection.find_one({"tour_id": tour_id})
    if not tour:
        raise HTTPException(404, "Tour not found")

    ensure_panorama_capture(tour)

    if "coverage" not in tour:
        raise HTTPException(400, "Coverage not generated for this tour")

    floorplan_id = tour.get("floorplan_id")
    floorplan = None
    if floorplan_id:
        floorplan = floorplans_collection.find_one({"id": floorplan_id})

    tour_name = payload.get("tour_name")

    floorplan_site_objects = floorplan.get("site_objects", []) if floorplan else []
    tour_site_objects = tour.get("site_objects", [])
    site_objects_for_calc = floorplan_site_objects or tour_site_objects
    tour_for_calc = {**tour, "site_objects": site_objects_for_calc}
    result = calculate_progress(tour_for_calc)
    resolved_tour_name = tour_name or tour.get("name") or "Street Capture Tour"
    resolved_site_name = str(
        tour.get("site_name")
        or (floorplan or {}).get("site_name")
        or (floorplan or {}).get("dxf_project_id")
        or ""
    ).strip()

    finalized_at = datetime.now(timezone.utc)
    tours_collection.update_one(
        {"tour_id": tour_id},
        {"$set": {
            "name": resolved_tour_name,
            "progress": result["progress"],
            "coverage": tour["coverage"],
            "site_objects": result["site_objects"],
            "status": "completed",
            "tour_finalized_at": finalized_at,
            "schedule_analysis_started_at": finalized_at,
            "site_name": resolved_site_name or tour.get("site_name"),
            "updated_at": time.time(),
        }}
    )

    schedule_analysis = {
        "status": "skipped",
        "reason": "Schedule analysis was not available",
    }
    try:
        schedule_analysis = analyze_tour_schedule(tour_id)
    except Exception as error:
        schedule_analysis = {"status": "failed", "reason": str(error)}
    analysis_completed_at = datetime.now(timezone.utc)
    tours_collection.update_one(
        {"tour_id": tour_id},
        {
            "$set": {
                "schedule_analysis": schedule_analysis,
                "schedule_analysis_completed_at": analysis_completed_at,
            }
        },
    )

    schedule_notifications = {
        "created_count": 0,
        "updated_count": 0,
        "resolved_count": 0,
    }
    schedule_project_ref = str(
        (floorplan or {}).get("project_id")
        or (floorplan or {}).get("id")
        or resolved_site_name
    ).strip()
    if schedule_project_ref and schedule_analysis.get("status") != "skipped":
        try:
            schedule_notifications = sync_schedule_delay_notifications(
                project_id=schedule_project_ref,
                current_user=current_user,
            )
        except Exception:
            # Schedule evidence has already been persisted; notification delivery
            # must never make tour finalization fail.
            pass

    safety_analysis = {
        "status": "skipped",
        "reason": "Project identity was unavailable",
    }
    if schedule_project_ref:
        try:
            safety_job, created = create_analysis_job(
                schedule_project_ref,
                tour_id=tour_id,
                user=current_user,
            )
            if created:
                background_tasks.add_task(run_analysis_job, safety_job["job_id"])
            safety_analysis = {
                "status": str(safety_job.get("status") or "queued"),
                "created": created,
                "job_id": safety_job.get("job_id"),
                "analysis_version": safety_job.get("analysis_version"),
            }
        except Exception as error:
            # Tour save is authoritative. Safety analysis can be retried from
            # its own endpoint without rolling back a completed upload.
            safety_analysis = {"status": "failed_to_queue", "reason": str(error)}

    notification_result = {
        "created_count": 0,
        "duplicate_count": 0,
        "skipped_count": 0,
    }
    try:
        notification_result = notify_tour_completion(
            tour={
                **tour,
                "tour_id": tour_id,
                "name": resolved_tour_name,
                "site_name": resolved_site_name or tour.get("site_name"),
                "floorplan_id": floorplan_id,
                "status": "completed",
            },
            floorplan=floorplan,
            current_user=current_user,
        )
    except Exception:
        notification_result = {
            "created_count": 0,
            "duplicate_count": 0,
            "skipped_count": 0,
        }

    return {
        "message": "Tour finalized",
        "progress": result["progress"],
        "schedule_analysis": schedule_analysis,
        "schedule_notifications": schedule_notifications,
        "safety_analysis": safety_analysis,
        "notifications": notification_result,
    }


@router.post("/site-capture/street-capture/coverage/{tour_id}")
@router.post("/tour-coverage/{tour_id}")
async def save_street_capture_coverage(
    tour_id: str,
    payload: dict,
    current_user: AuthenticatedUser = Depends(require_authenticated_user),
):
    ensure_admin_user(current_user)
    tour = tours_collection.find_one({"tour_id": tour_id})
    if not tour:
        raise HTTPException(status_code=404, detail="Tour not found")

    coverage = payload.get("coverage")
    if not coverage or "points" not in coverage:
        raise HTTPException(status_code=400, detail="coverage.points missing")

    path = coverage["points"]
    if not isinstance(path, list) or len(path) < 2:
        raise HTTPException(status_code=400, detail="Invalid camera path")

    floorplan = None
    if tour.get("floorplan_id"):
        floorplan = floorplans_collection.find_one({"id": tour.get("floorplan_id")})
    if not floorplan:
        raise HTTPException(status_code=400, detail="Tour has no valid floorplan")

    scale = floorplan.get("scale")
    camera_model = payload.get("camera_model", "insta360_x5")
    radius_m = payload.get("camera_radius_m")

    coverage_data = build_coverage_payload(
        path=path,
        camera_model=camera_model,
        floorplan_scale=scale,
        radius_m_override=radius_m,
    )

    tours_collection.update_one(
        {"tour_id": tour_id},
        {"$set": {"coverage": coverage_data}}
    )

    return {"coverage": coverage_data}

