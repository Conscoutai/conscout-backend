from __future__ import annotations

import asyncio
import os
import unittest
from io import BytesIO
from unittest.mock import patch

from fastapi import HTTPException, UploadFile

os.environ.setdefault("MONGO_URI", "mongodb://127.0.0.1:27017")

from api.routes.project_setup import create_project
from core.auth_context import AuthenticatedUser


class ProjectCreationScheduleBaselineTests(unittest.TestCase):
    def _create(self, *, filename: str, timezone_name: str = "Asia/Riyadh", capture_access: str = "360", project_start_date=None, start_date=None):
        current_user = AuthenticatedUser(
            user_id="admin-1",
            email="admin@example.com",
            name="Admin",
        )
        access = create_project.ProjectCreationAccess(
            user=current_user,
            requested_project_id="project-1",
        )
        floorplan = UploadFile(file=BytesIO(b"image"), filename="floor.png")
        baseline = UploadFile(file=BytesIO(b"baseline"), filename=filename)

        with (
            patch.object(create_project, "find_account_by_user_id", return_value={"capture_access": capture_access}),
            patch.object(
                create_project,
                "create_floorplan",
                return_value={"floorPlan": {"id": "floorplan-1"}},
            ) as floorplan_create,
            patch.object(
                create_project,
                "save_baseline_xer",
                return_value=("/sites/project-1/baseline/schedule.pdf", filename),
            ),
            patch.object(
                create_project,
                "import_schedule_baseline",
                return_value={"status": "active"},
            ) as import_baseline,
        ):
            result = asyncio.run(
                create_project.create_project_floorplan(
                    site_name="Project One",
                    file=floorplan,
                    name="Project One",
                    pointA_px=None,
                    pointA_py=None,
                    pointA_lat=None,
                    pointA_lon=None,
                    pointB_px=None,
                    pointB_py=None,
                    pointB_lat=None,
                    pointB_lon=None,
                    calibration_points=None,
                    dxf_project_id=None,
                    location="Riyadh",
                    project_location=None,
                    area_location=None,
                    site_name_form=None,
                    dxf_zip=None,
                    site_config=None,
                    baseline_xer=baseline,
                    schedule_timezone=timezone_name,
                    zone_plan_pdf=None,
                    capture_mode="indoor",
                    currency_code="SAR",
                    currency=None,
                    project_start_date=project_start_date,
                    start_date=start_date,
                    creation_access=access,
                )
            )
            self.last_capture_type = floorplan_create.call_args.kwargs["capture_type"]
            self.last_start_date = floorplan_create.call_args.kwargs["project_start_date"]
        return result, import_baseline

    def test_pdf_baseline_is_imported_with_selected_timezone(self):
        result, import_baseline = self._create(filename="schedule.pdf")

        self.assertEqual(result["schedule_baseline_import"]["status"], "active")
        import_baseline.assert_called_once_with(
            project_ref="project-1",
            filename="schedule.pdf",
            raw_bytes=b"baseline",
            timezone_name="Asia/Riyadh",
            activate=True,
        )

    def test_legacy_csv_is_rejected_as_a_schedule_baseline(self):
        with self.assertRaises(HTTPException) as raised:
            self._create(filename="schedule.csv")

        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn(".xer or .pdf", str(raised.exception.detail))

    def test_cctv_only_owner_defaults_new_project_to_cctv(self):
        self._create(filename="schedule.pdf", capture_access="cctv")
        self.assertEqual(self.last_capture_type, "cctv")

    def test_project_start_date_is_passed_to_the_project_record(self):
        self._create(filename="schedule.pdf", project_start_date="2026-12-01", start_date="2026-12-01")
        self.assertEqual(self.last_start_date, "2026-12-01")
        self._create(filename="schedule.pdf", start_date="2026-12-02")
        self.assertEqual(self.last_start_date, "2026-12-02")
        self._create(filename="schedule.pdf")
        self.assertIsNone(self.last_start_date)

    def test_invalid_project_start_date_is_rejected(self):
        with self.assertRaises(HTTPException) as raised:
            self._create(filename="schedule.pdf", project_start_date="not-a-date")
        self.assertEqual(raised.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
