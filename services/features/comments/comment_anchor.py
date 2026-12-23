"""Flat-image anchors are distinct from legacy spherical panorama coordinates."""
import math
from fastapi import HTTPException


def image_point(issue):
    values = (issue.get("image_x"), issue.get("image_y"))
    if any(isinstance(v, bool) or not isinstance(v, (int, float))
           or not 0 <= v <= 1 or not math.isfinite(v) for v in values):
        return None
    return tuple(float(v) for v in values)


def normalize_anchor(payload, tour, node):
    data = dict(payload)
    if tour.get("capture_type") == "cctv":
        point = image_point(data)
        if data.get("anchor_type") != "image" or point is None:
            raise HTTPException(400, "Choose a valid position within the camera image.")
        data.update(anchor_type="image", image_x=point[0], image_y=point[1],
                    capture_type="cctv", camera_id=node.get("camera_id", ""),
                    captured_at=node.get("captured_at") or tour.get("captured_at"))
        data.pop("yaw", None)
        data.pop("pitch", None)
    elif data.get("anchor_type") == "image" or "image_x" in data or "image_y" in data:
        raise HTTPException(400, "Image coordinates are only supported for CCTV captures.")
    elif "capture_type" in data:
        data["capture_type"] = tour.get("capture_type") or "360"
    return data


def evidence_point(issue):
    if issue.get("capture_type") == "cctv" or issue.get("anchor_type") == "image":
        return image_point(issue)
    try:
        yaw, pitch = float(issue.get("yaw")), float(issue.get("pitch"))
        if not math.isfinite(yaw) or not math.isfinite(pitch):
            return None
        return ((yaw + 180) / 360, .5 - pitch / 180)
    except (TypeError, ValueError):
        return None


def evidence_crop(width, height, point, ratio=.14):
    """Retain the full crop size at all four edges, without wrapping a flat image."""
    crop_w, crop_h = min(width, max(120, int(width * ratio))), min(height, max(90, int(height * ratio)))
    x, y = min(width - 1, max(0, point[0] * width)), min(height - 1, max(0, point[1] * height))
    left, top = max(0, min(width - crop_w, int(x - crop_w / 2))), max(0, min(height - crop_h, int(y - crop_h / 2)))
    return left, top, left + crop_w, top + crop_h
