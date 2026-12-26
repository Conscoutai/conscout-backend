import os
import tempfile
import unittest
from io import BytesIO
from unittest.mock import patch

import mongomock
from fastapi import UploadFile
from PIL import Image

os.environ.setdefault("MONGO_URI", "mongodb://127.0.0.1:27017")

from services.project_setup import floorplan_service


class ProjectStartDateTests(unittest.TestCase):
    def test_start_date_is_stored_and_kept_when_a_retry_omits_it(self):
        projects = mongomock.MongoClient().db.floorplans
        image = BytesIO()
        Image.new("RGB", (20, 10)).save(image, "PNG")

        def save(**extra):
            return floorplan_service.create_floorplan(
                file=UploadFile(file=BytesIO(image.getvalue()), filename="plan.png"),
                name="Villa", site_name="Villa", project_id="villa-1", capture_mode="indoor",
                pointA_px=None, pointA_py=None, pointA_lat=None, pointA_lon=None,
                pointB_px=None, pointB_py=None, pointB_lat=None, pointB_lon=None,
                **extra,
            )

        with tempfile.TemporaryDirectory() as folder, \
                patch.object(floorplan_service, "floorplans_collection", projects), \
                patch.object(floorplan_service, "site_floorplan_dir", return_value=folder):
            save(project_start_date="2026-12-01")
            save()

        stored = projects.find_one({"id": "villa-1"})
        self.assertEqual(projects.count_documents({}), 1)
        self.assertEqual(stored["project_start_date"], "2026-12-01")
        self.assertEqual(stored["start_date"], "2026-12-01")


if __name__ == "__main__":
    unittest.main()
