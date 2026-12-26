import os
import shutil

from core.database import floorplans_collection, tours_collection
from services.tour_management.site_capture.shared.node_path_mapper import normalize_node_paths
from services.tour_management.site_capture.shared.storage_service import (
    resolve_storage_dir_for_tour,
    resolve_storage_key_for_tour,
)


def get_latest_tour_id():
    doc = tours_collection.find_one(sort=[("_id", -1)])
    return {"tour_id": doc["tour_id"] if doc else None}


def list_all_tours():
    tours = []
    for doc in tours_collection.find():
        floorplan = None
        if doc.get("floorplan_id"):
            floorplan = floorplans_collection.find_one({"id": doc.get("floorplan_id")})
        site_name = (
            doc.get("site_name")
            or doc.get("site")
            or doc.get("project_id")
            or doc.get("dxf_project_id")
        )
        if floorplan:
            site_name = (
                floorplan.get("site_name")
                or floorplan.get("dxf_project_id")
                or site_name
            )

        storage_key = resolve_storage_key_for_tour(doc.get("tour_id"), doc)
        nodes = [normalize_node_paths(doc.get("tour_id"), n.copy(), storage_key=storage_key) for n in doc.get("nodes", [])]
        preview_image_url = ""
        thumbnail_url = ""
        if nodes:
            first_node = nodes[0]
            preview_image_url = (
                first_node.get("thumbnailUrl")
                or first_node.get("thumbnail_url")
                or first_node.get("imageUrl")
                or first_node.get("image_url")
                or ""
            )
            thumbnail_url = preview_image_url
        tours.append({
            "capture_type": doc.get("capture_type", "360"),
            "synthetic": doc.get("synthetic", False),
            "captured_at": doc.get("captured_at"),
            "capture_timezone": doc.get("capture_timezone", ""),
            "status": doc.get("status"),
            "tour_id": doc.get("tour_id"),
            "name": doc.get("name"),
            "storage_key": storage_key,
            "floorplan_id": doc.get("floorplan_id"),
            "site_name": site_name,
            "created_at": doc.get("created_at"),
            "preview_image_url": preview_image_url,
            "thumbnail_url": thumbnail_url,
            "nodes": nodes,
            "progress": doc.get("progress"),
            "coverage": doc.get("coverage"),
            "site_objects": doc.get("site_objects", []),
        })
    return {"tours": tours}


def delete_tour(tour_id: str):
    tour_doc = tours_collection.find_one({"tour_id": tour_id})
    result = tours_collection.delete_one({"tour_id": tour_id})

    storage_key = resolve_storage_key_for_tour(tour_id, tour_doc)
    sv_path = resolve_storage_dir_for_tour(
        tour_id,
        {
            "storage_key": storage_key,
            "owner_email": (tour_doc or {}).get("owner_email"),
            "owner_user_id": (tour_doc or {}).get("owner_user_id"),
        },
    )

    if os.path.exists(sv_path):
        shutil.rmtree(sv_path)

    return {
        "status": "deleted",
        "mongo_deleted": result.deleted_count,
    }


def rename_tour(tour_id: str, new_name: str):
    resolved_tour_id = (tour_id or "").strip()
    resolved_name = (new_name or "").strip()
    if not resolved_tour_id:
        raise ValueError("tour_id is required")
    if not resolved_name:
        raise ValueError("name is required")

    result = tours_collection.update_one(
        {"tour_id": resolved_tour_id},
        {"$set": {"name": resolved_name}},
    )
    if result.matched_count == 0:
        raise FileNotFoundError("Tour not found")

    return {
        "status": "renamed",
        "tour_id": resolved_tour_id,
        "name": resolved_name,
        "message": "Tour renamed successfully",
    }

