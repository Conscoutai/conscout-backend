import json
import math
import os
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

os.environ.setdefault("MONGO_URI", "mongodb://127.0.0.1:27017")

import mongomock
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from api.routes.project_setup import create_project
from api.routes.tour_management.site_capture import cctv as routes
from core.auth import require_authenticated_user
from core.auth_context import AuthenticatedUser
from core.database import ScopedCollection
from services.project_setup import floorplan_service
from services.tour_management.site_capture import cctv_camera_setup_service as setup
from services.tour_management.site_capture import cctv_capture_service as capture

METRE = math.radians(1) * 6378137


def png(width=1000, height=800):
    output = BytesIO()
    Image.new("RGB", (width, height), "white").save(output, format="PNG")
    return output.getvalue()


def ground(x, y, turn_degrees, lat=24.7, lon=46.6, scale=0.05):
    """True map location of a plan pixel on a plan turned from north."""
    turn = math.radians(turn_degrees)
    right, up = x * scale, -y * scale
    east = right * math.cos(turn) - up * math.sin(turn)
    north = right * math.sin(turn) + up * math.cos(turn)
    return lat + north / METRE, lon + east / (METRE * math.cos(math.radians(lat)))


def map_points(pixels, turn=0):
    rows = []
    for index, (x, y) in enumerate(pixels):
        latitude, longitude = ground(x, y, turn)
        rows.append({"label": "ABCD"[index], "latitude": latitude, "longitude": longitude, "pixel": {"x": x, "y": y}})
    return rows


def camera(number=1, **changes):
    return {"camera_id": f"C{number}", "name": f"Gate {number}", "x": 100.5 * number, "y": 200, "heading": 90, **changes}


class CameraMapLocationTests(TestCase):
    def test_location_is_correct_on_turned_plans_and_lines_of_points(self):
        for turn in (0, 30, 90, 200, -45):
            for pixels in ([(100, 700), (900, 100)], [(0, 0), (500, 500), (900, 900)], [(0, 0), (900, 0), (0, 700), (900, 700)]):
                with self.subTest(turn=turn, points=len(pixels)):
                    result = setup.plan_to_gps({"calibration_points": map_points(pixels, turn)}, 420, 310)
                    expected = ground(420, 310, turn)
                    self.assertAlmostEqual(result[0], expected[0], places=6)
                    self.assertAlmostEqual(result[1], expected[1], places=6)

    def test_no_location_without_map_points(self):
        self.assertIsNone(setup.plan_to_gps({}, 1, 1))
        self.assertIsNone(setup.plan_to_gps({"calibration_points": map_points([(1, 1)])}, 1, 1))


class CameraSetupTests(TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.user = AuthenticatedUser(user_id="owner", email="owner@example.test", name="Owner")
        self.db.users.insert_one({"user_id": "owner", "capture_access": "cctv"})
        for target, name, value in [
            (capture, "raw_floorplans_collection", self.db.sites),
            (capture, "raw_users_collection", self.db.users),
            (capture, "raw_tours_collection", self.db.tours),
            (capture, "raw_cctv_cameras_collection", self.db.cameras),
            (setup, "raw_cctv_cameras_collection", self.db.cameras),
            (floorplan_service, "floorplans_collection", ScopedCollection(self.db.sites)),
            (floorplan_service, "site_floorplan_dir", lambda project: os.path.join(self.temp.name, project)),
            (capture, "resolve_storage_dir_for_tour", lambda tour_id, tour: os.path.join(self.temp.name, "tours", tour_id)),
            (create_project, "find_account_by_user_id", lambda user_id: self.db.users.find_one({"user_id": user_id})),
        ]:
            mock = patch.object(target, name, value)
            mock.start()
            self.addCleanup(mock.stop)
        app = FastAPI()
        app.include_router(routes.router)
        app.include_router(create_project.router)
        app.dependency_overrides[require_authenticated_user] = lambda: self.user
        app.dependency_overrides[create_project.require_project_creation_access] = lambda: create_project.ProjectCreationAccess(user=self.user, requested_project_id="")
        self.client = TestClient(app)

    def create(self, cameras=None, points=None, mode="outdoor"):
        data = {"name": "Villa", "site_name": "Villa", "capture_mode": mode}
        if cameras is not None:
            data["cctv_cameras"] = json.dumps(cameras)
        if points:
            data["calibration_points"] = json.dumps(points)
            for label, point in zip("AB", points):
                data.update({f"point{label}_px": point["pixel"]["x"], f"point{label}_py": point["pixel"]["y"],
                             f"point{label}_lat": point["latitude"], f"point{label}_lon": point["longitude"]})
        return self.client.post("/projects/Villa/floorplans", data=data, files={"file": ("plan.png", png(), "image/png")})

    def cameras_url(self):
        return f"/projects/{self.db.sites.find_one()['id']}/cctv/cameras"

    def test_outdoor_cctv_project_is_created_without_gps(self):
        response = self.create([camera(1), camera(2)])
        self.assertEqual(response.status_code, 200, response.text)
        saved = self.client.get(self.cameras_url()).json()
        self.assertEqual([item["camera_id"] for item in saved["cameras"]], ["C1", "C2"])
        self.assertEqual(saved["cameras"][0], {**camera(1), "latitude": None, "longitude": None})
        self.assertEqual(saved["plan"], {"width": 1000, "height": 800})
        self.assertFalse(saved["has_map_location"])

    def test_map_points_give_each_camera_a_location(self):
        response = self.create([camera(1)], map_points([(100, 700), (900, 100)], 30))
        self.assertEqual(response.status_code, 200, response.text)
        saved = self.client.get(self.cameras_url()).json()["cameras"][0]
        expected = ground(100.5, 200, 30)
        self.assertAlmostEqual(saved["latitude"], expected[0], places=6)
        self.assertAlmostEqual(saved["longitude"], expected[1], places=6)

    def test_360_projects_still_need_gps_and_reject_cameras(self):
        self.db.users.update_one({}, {"$set": {"capture_access": "360"}})
        self.assertEqual(self.create().status_code, 422)
        self.assertEqual(self.create([camera()], map_points([(100, 700), (900, 100)])).status_code, 422)
        self.assertEqual(self.db.sites.count_documents({}), 0)
        self.assertEqual(self.create(points=map_points([(100, 700), (900, 100)])).status_code, 200)

    def test_invalid_cameras_never_leave_a_half_created_project(self):
        for cameras in ([camera(x=1001)], [camera(), camera()], [camera(name=" ")], [camera(heading=360)], [],
                        [camera(i, x=i) for i in range(1, 18)]):
            with self.subTest(cameras=len(cameras)):
                self.assertEqual(self.create(cameras).status_code, 422)
        self.assertEqual(self.db.sites.count_documents({}), 0)
        self.assertEqual(self.db.cameras.count_documents({}), 0)

    def upload(self, day, camera_id="C1"):
        item = next(c for c in self.client.get(self.cameras_url()).json()["cameras"] if c["camera_id"] == camera_id)
        metadata = {"client_reference": f"day-{day}", "captured_at": f"2026-12-{day}T10:00:00+03:00",
                    "cameras": [{key: item[key] for key in ("camera_id", "name", "x", "y")} | {"file_index": 0}]}
        return self.client.post(self.cameras_url().replace("cameras", "captures"), data={"metadata_json": json.dumps(metadata)},
                                files=[("files", ("photo.png", png(32, 18), "image/png"))])

    def test_cameras_can_be_changed_after_photos_and_old_photos_keep_their_details(self):
        self.create([camera(1), camera(2)], map_points([(100, 700), (900, 100)]))
        self.assertEqual(self.upload(10).status_code, 200)
        response = self.client.put(self.cameras_url(), json={"cameras": [camera(1, name="Front gate", x=300, heading=15), camera(3)]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["camera_id"] for item in response.json()["cameras"]], ["C1", "C3"])
        self.assertEqual(response.json()["used_camera_ids"], ["C1"])
        self.assertEqual(self.upload(11).status_code, 200)
        old, new = [tour["nodes"][0] for tour in self.db.tours.find().sort("created_at", 1)]
        self.assertEqual((old["name"], old["x"], old["heading"]), ("Gate 1", 100.5, 90))
        self.assertEqual((new["name"], new["x"], new["heading"]), ("Front gate", 300, 15))
        self.assertIsNotNone(new["lat"])

    def test_position_can_be_added_to_a_camera_first_saved_by_an_upload(self):
        self.create([camera()])
        self.db.cameras.update_one({}, {"$set": {"x": None, "y": None}, "$unset": {"heading": "", "latitude": "", "longitude": ""}})
        self.assertEqual(self.upload(10).status_code, 200)
        self.assertEqual(self.client.put(self.cameras_url(), json={"cameras": [camera()]}).status_code, 200)
        self.assertEqual(self.db.cameras.count_documents({}), 1)
        self.assertEqual(self.upload(11).status_code, 200)

    def test_only_the_project_owner_can_change_cameras(self):
        self.create([camera()])
        project_id = self.db.sites.find_one()["id"]
        url = self.cameras_url()
        self.user = AuthenticatedUser(user_id="member", email="m@example.test", role="stakeholder", accessible_floorplan_ids=(project_id,))
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.put(url, json={"cameras": [camera(2)]}).status_code, 403)
        self.user = AuthenticatedUser(user_id="stranger", email="s@example.test")
        self.assertEqual(self.client.put(url, json={"cameras": [camera(2)]}).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 403)
