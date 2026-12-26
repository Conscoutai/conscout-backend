import os
import shutil

from fastapi import HTTPException

from core.database import (
    budget_audit_events_collection,
    budget_boq_items_collection,
    budget_boqs_collection,
    budget_invoices_collection,
    budget_variations_collection,
    budget_verification_runs_collection,
    floorplans_collection,
    project_documents_collection,
    document_metadata_collection,
    document_groups_collection,
    document_events_collection,
    inspections_collection,
    material_audit_events_collection,
    material_documents_collection,
    notifications_collection,
    safety_analysis_jobs_collection,
    safety_audit_events_collection,
    safety_records_collection,
    project_materials_collection,
    raw_cctv_cameras_collection,
    tours_collection,
    work_schedules_collection,
)
from core.config import (
    SITES_DIR,
    DEFAULT_SITE_NAME,
    site_dir,
    site_floorplan_dir,
    site_storage_roots,
)
from services.tour_management.site_capture.shared.storage_service import (
    resolve_storage_dir_for_tour,
)


def delete_floorplan_image(fp: dict) -> None:
    image_url = fp.get("imageUrl", "")
    image_name = os.path.basename(image_url)
    site_name = fp.get("site_name") or fp.get("dxf_project_id") or DEFAULT_SITE_NAME
    image_path = os.path.join(site_floorplan_dir(site_name), image_name)
    if image_url.startswith("/sites/"):
        rel = image_url.replace("/sites/", "").lstrip("/").replace("/", os.sep)
        for root in site_storage_roots(
            owner_email=fp.get("owner_email"),
            owner_user_id=fp.get("owner_user_id"),
        ):
            candidate = os.path.join(root, rel)
            if os.path.exists(candidate):
                image_path = candidate
                break
    if os.path.exists(image_path):
        os.remove(image_path)


def delete_project(site_name: str) -> None:
    normalized_site = (site_name or "").strip()
    if not normalized_site:
        raise HTTPException(400, "Project name is required")

    # IDs identify a single project. Keep the name filter only for legacy
    # clients that still call this route with a display name.
    site_filter = {
        "$or": [
            {"id": normalized_site},
            {"project_id": normalized_site},
            {"site_name": normalized_site},
            {"dxf_project_id": normalized_site},
        ]
    }
    floorplans = list(floorplans_collection.find(site_filter))
    floorplan_ids = [
        str(doc.get("id") or "").strip()
        for doc in floorplans
        if str(doc.get("id") or "").strip()
    ]
    project_ids = [
        str(doc.get("project_id") or doc.get("id") or "").strip()
        for doc in floorplans
        if str(doc.get("project_id") or doc.get("id") or "").strip()
    ]
    tour_filter = {
        "$or": [
            {"site_name": normalized_site},
            {"site": normalized_site},
            {"project_id": normalized_site},
            {"dxf_project_id": normalized_site},
            *([{"floorplan_id": {"$in": floorplan_ids}}] if floorplan_ids else []),
        ]
    }
    tours = list(
        tours_collection.find(tour_filter)
    )

    removed_dirs: set[str] = set()

    for tour in tours:
        tour_id = str(tour.get("tour_id") or "").strip()
        if not tour_id:
            continue
        tour_dir = os.path.abspath(resolve_storage_dir_for_tour(tour_id, tour))
        if tour_dir in removed_dirs:
            continue
        if os.path.isdir(tour_dir):
            shutil.rmtree(tour_dir, ignore_errors=True)
            removed_dirs.add(tour_dir)

    site_dirs_to_remove: set[str] = set()
    site_dirs_to_remove.add(os.path.abspath(site_dir(normalized_site)))
    site_dirs_to_remove.add(os.path.abspath(os.path.join(SITES_DIR, normalized_site)))

    for doc in [*floorplans, *tours]:
        directory_names = {
            normalized_site,
            str(doc.get("project_id") or "").strip(),
            str(doc.get("id") or "").strip(),
        }
        for directory_name in directory_names:
            if not directory_name:
                continue
            site_dirs_to_remove.add(
                os.path.abspath(
                    site_dir(
                        directory_name,
                        owner_email=doc.get("owner_email"),
                        owner_user_id=doc.get("owner_user_id"),
                    )
                )
            )

    floorplans_collection.delete_many(
        site_filter
    )
    tours_collection.delete_many(
        tour_filter
    )
    # Camera records belong to the exact project IDs found above.
    if floorplan_ids:
        raw_cctv_cameras_collection.delete_many({"project_id": {"$in": floorplan_ids}})
    work_schedules_collection.delete_many(
        {"$or": [{"project_id": normalized_site}, {"site_name": normalized_site}]}
    )
    inspections_collection.delete_many({"site_name": normalized_site})
    notifications_collection.delete_many({"site_name": normalized_site})
    safety_filter = {
        "$or": [
            {"project_id": normalized_site},
            {"site_name": normalized_site},
            *([{"project_id": {"$in": project_ids}}] if project_ids else []),
            *([{"floorplan_id": {"$in": floorplan_ids}}] if floorplan_ids else []),
        ]
    }
    safety_records_collection.delete_many(safety_filter)
    safety_analysis_jobs_collection.delete_many(safety_filter)
    safety_audit_events_collection.delete_many(safety_filter)
    material_filter = {
        "$or": [
            {"project_id": normalized_site},
            {"site_name": normalized_site},
            *([{"project_id": {"$in": project_ids}}] if project_ids else []),
            *([{"floorplan_id": {"$in": floorplan_ids}}] if floorplan_ids else []),
        ]
    }
    material_documents_collection.delete_many(material_filter)
    project_materials_collection.delete_many(material_filter)
    material_audit_events_collection.delete_many(material_filter)
    for collection in (
        budget_boqs_collection,
        budget_boq_items_collection,
        budget_variations_collection,
        budget_invoices_collection,
        budget_verification_runs_collection,
        budget_audit_events_collection,
        project_documents_collection,
        document_metadata_collection,
        document_groups_collection,
        document_events_collection,
    ):
        collection.delete_many(material_filter)

    for project_dir in site_dirs_to_remove:
        if os.path.isdir(project_dir):
            shutil.rmtree(project_dir, ignore_errors=True)


def _rewrite_site_path(value: str, old_site_name: str, new_site_name: str) -> str:
    if not isinstance(value, str):
        return value
    old_token = f"/sites/{old_site_name}/"
    new_token = f"/sites/{new_site_name}/"
    if old_token in value:
        return value.replace(old_token, new_token)
    return value


def rename_project(old_site_name: str, new_site_name: str) -> None:
    old_site = (old_site_name or "").strip()
    new_site = (new_site_name or "").strip()

    if not old_site or not new_site:
        raise HTTPException(400, "Both old and new site names are required")
    if old_site == new_site:
        raise HTTPException(400, "New site name must be different")

    project_by_id = floorplans_collection.find_one(
        {"$or": [{"id": old_site}, {"project_id": old_site}]}
    )
    if project_by_id:
        project_id = str(project_by_id.get("id") or old_site).strip()
        floorplans_collection.update_one(
            {"_id": project_by_id["_id"]},
            {"$set": {"site_name": new_site, "name": new_site}},
        )
        tours_collection.update_many(
            {"floorplan_id": project_id},
            {"$set": {"site_name": new_site}},
        )
        safety_records_collection.update_many(
            {"project_id": project_id}, {"$set": {"site_name": new_site}}
        )
        safety_analysis_jobs_collection.update_many(
            {"project_id": project_id}, {"$set": {"site_name": new_site}}
        )
        safety_audit_events_collection.update_many(
            {"project_id": project_id}, {"$set": {"site_name": new_site}}
        )
        material_documents_collection.update_many(
            {"project_id": project_id}, {"$set": {"site_name": new_site}}
        )
        project_materials_collection.update_many(
            {"project_id": project_id}, {"$set": {"site_name": new_site}}
        )
        for collection in (
            budget_boqs_collection,
            budget_boq_items_collection,
            budget_variations_collection,
            budget_invoices_collection,
            budget_verification_runs_collection,
            budget_audit_events_collection,
        ):
            collection.update_many(
                {"project_id": project_id}, {"$set": {"site_name": new_site}}
            )
        return

    existing = floorplans_collection.find_one(
        {"$or": [{"site_name": new_site}, {"dxf_project_id": new_site}]}
    )
    if existing or os.path.isdir(site_dir(new_site)):
        raise HTTPException(409, "Project with this name already exists")

    floorplans = list(
        floorplans_collection.find(
            {"$or": [{"site_name": old_site}, {"dxf_project_id": old_site}]}
        )
    )
    if not floorplans:
        raise HTTPException(404, "Project not found")

    old_dir = site_dir(old_site)
    new_dir = site_dir(new_site)
    if os.path.isdir(old_dir):
        shutil.move(old_dir, new_dir)

    for fp in floorplans:
        updates = {
            "site_name": new_site,
            "dxf_project_id": new_site,
        }
        image_url = fp.get("imageUrl")
        if isinstance(image_url, str):
            updates["imageUrl"] = _rewrite_site_path(image_url, old_site, new_site)
        baseline_url = fp.get("baseline_xer_url")
        if isinstance(baseline_url, str):
            updates["baseline_xer_url"] = _rewrite_site_path(
                baseline_url, old_site, new_site
            )
        floorplans_collection.update_one({"_id": fp["_id"]}, {"$set": updates})

    tours_collection.update_many(
        {"site_name": old_site},
        {"$set": {"site_name": new_site}},
    )
    work_schedules_collection.update_many(
        {"project_id": old_site},
        {"$set": {"project_id": new_site}},
    )
    for collection in (
        material_documents_collection,
        project_materials_collection,
        material_audit_events_collection,
        budget_boqs_collection,
        budget_boq_items_collection,
        budget_variations_collection,
        budget_invoices_collection,
        budget_verification_runs_collection,
        budget_audit_events_collection,
        project_documents_collection,
        document_metadata_collection,
        document_groups_collection,
        document_events_collection,
    ):
        collection.update_many(
            {"$or": [{"project_id": old_site}, {"site_name": old_site}]},
            {"$set": {"project_id": new_site, "site_name": new_site}},
        )
    for collection in (
        safety_records_collection,
        safety_analysis_jobs_collection,
        safety_audit_events_collection,
    ):
        collection.update_many(
            {"site_name": old_site},
            {"$set": {"site_name": new_site}},
        )
