import json

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import ValidationError

from core.auth import require_authenticated_user
from core.auth_context import AuthenticatedUser
from services.tour_management.site_capture.cctv_capture_service import CaptureInput, import_capture, list_camera_setup
from services.tour_management.site_capture.cctv_camera_setup_service import CameraSetupInput, update_cameras
from services.tour_management.site_capture.cctv_image_service import display_image, SnapshotSize, SnapshotVariant

router = APIRouter(tags=["CCTV"])


@router.get('/cctv/captures/{tour_id}/nodes/{node_id}/image')
def image(tour_id: str, node_id: str, size: SnapshotSize = 'preview', variant: SnapshotVariant = 'original',
          user: AuthenticatedUser = Depends(require_authenticated_user)):
    return display_image(tour_id, node_id, user, size, variant)


@router.get("/projects/{project_id}/cctv/cameras")
def cameras(project_id: str, user: AuthenticatedUser = Depends(require_authenticated_user)):
    return list_camera_setup(project_id, user)


@router.put("/projects/{project_id}/cctv/cameras")
def save_cameras(project_id: str, payload: CameraSetupInput,
                 user: AuthenticatedUser = Depends(require_authenticated_user)):
    return update_cameras(project_id, user, payload.cameras)


@router.post("/projects/{project_id}/cctv/captures")
def upload_capture(project_id: str, metadata_json: str = Form(...),
                   files: list[UploadFile] = File(...),
                   user: AuthenticatedUser = Depends(require_authenticated_user)):
    if len(metadata_json) > 32000:
        raise HTTPException(413, "Capture metadata is too large.")
    try:
        metadata = CaptureInput.model_validate(json.loads(metadata_json))
    except (ValueError, ValidationError) as error:
        raise HTTPException(422, "Check the capture date, source description and camera details.") from error
    return import_capture(project_id, user, metadata, files)
