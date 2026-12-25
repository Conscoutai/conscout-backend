from unittest import TestCase
from unittest.mock import patch

import mongomock
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.routes import auth as routes
from core import auth
from core.auth_context import AuthenticatedUser
from core.capture_settings import choose_project_capture_type, project_capture_type


class CaptureSettingsTests(TestCase):
    def setUp(self):
        self.mongo = mongomock.MongoClient()
        self.users = self.mongo[routes.DB_NAME].users
        self.sites = self.users.database.sites
        self.users.insert_one({"user_id": "owner", "email": "owner@example.test", "account_role": auth.ACCOUNT_ROLE_MAIN_USER})
        self.sites.insert_one({"id": "villa", "site_name": "Villa", "owner_user_id": "owner"})
        self.sites.insert_one({"id": "unrelated", "site_name": "Other", "owner_user_id": "other"})
        admins = self.mongo.admin_test.admins
        admins.insert_one({"user_id": "operator", "email": "admin@example.test", "account_role": "technical_admin"})
        self.current = AuthenticatedUser(user_id="operator", email="admin@example.test")
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[auth.require_authenticated_user] = lambda: self.current
        self.client_patch = patch.object(routes, "client", self.mongo)
        self.admin_patch = patch.object(auth, "raw_admins_collection", admins)
        self.client_patch.start()
        self.admin_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.addCleanup(self.admin_patch.stop)
        self.client = TestClient(app)

    def test_legacy_defaults_and_owner_creation_capability(self):
        self.assertEqual(project_capture_type({"capture_mode": "outdoor"}), "360")
        self.assertEqual(choose_project_capture_type({}), "360")
        self.assertEqual(choose_project_capture_type({"capture_access": "cctv"}), "cctv")
        self.assertEqual(choose_project_capture_type({"capture_access": "both"}, "cctv"), "cctv")
        with self.assertRaises(HTTPException) as error:
            choose_project_capture_type({}, "cctv")
        self.assertEqual(error.exception.status_code, 403)

    def test_admin_setting_and_project_setting_are_separate(self):
        response = self.client.patch('/auth/admin/users/main/owner/capture-access', json={"capture_access": "cctv"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.users.find_one({"user_id": "owner"})["capture_access"], "cctv")
        self.assertNotIn("capture_type", self.sites.find_one({"id": "villa"}))
        response = self.client.patch('/auth/admin/projects/main/villa/capture-type', json={"capture_type": "cctv"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.sites.find_one({"id": "villa"})["capture_type"], "cctv")
        self.assertNotIn("capture_type", self.sites.find_one({"id": "unrelated"}))
        response = self.client.get('/auth/users?app=main')
        self.assertEqual(response.json()['users'][0]['capture_access'], 'cctv')
        response = self.client.get('/auth/admin/projects?app=main')
        self.assertEqual(next(p for p in response.json()['projects'] if p['site_name']=='Villa')['capture_type'], 'cctv')

    def test_project_owner_must_have_capability(self):
        response = self.client.patch('/auth/admin/projects/main/villa/capture-type', json={"capture_type": "cctv"})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('capture_type', self.sites.find_one({'id': 'villa'}))

    def test_account_creation_records_selected_capability(self):
        response = self.client.post('/auth/admin/users', json={"name": "CCTV Customer", "email": "cctv@example.test", "password": "local-test-password", "app": "main", "capture_access": "cctv"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['user']['capture_access'], 'cctv')

    def test_customer_cannot_change_admin_configuration(self):
        self.current = AuthenticatedUser(user_id="owner", email="owner@example.test")
        response = self.client.patch('/auth/admin/users/main/owner/capture-access', json={"capture_access": "cctv"})
        self.assertIn(response.status_code, [401, 403])
        response = self.client.patch('/auth/admin/projects/main/villa/capture-type', json={"capture_type": "cctv"})
        self.assertIn(response.status_code, [401, 403])

    def test_invalid_and_lite_values_are_rejected(self):
        response = self.client.patch('/auth/admin/users/main/owner/capture-access', json={"capture_access": "outdoor"})
        self.assertEqual(response.status_code, 422)
        response = self.client.patch('/auth/admin/users/lite/owner/capture-access', json={"capture_access": "cctv"})
        self.assertEqual(response.status_code, 400)

    def test_accounts_can_no_longer_be_saved_with_both_types(self):
        response = self.client.post('/auth/admin/users', json={"name": "Customer", "email": "both@example.test", "password": "local-test-password", "app": "main", "capture_access": "both"})
        self.assertEqual(response.status_code, 422)
        self.assertIsNone(self.users.find_one({"email": "both@example.test"}))
        response = self.client.patch('/auth/admin/users/main/owner/capture-access', json={"capture_access": "both"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("capture_access", self.users.find_one({"user_id": "owner"}))

    def test_existing_both_account_keeps_working_and_can_be_changed(self):
        self.users.update_one({"user_id": "owner"}, {"$set": {"capture_access": "both"}})
        self.assertEqual(choose_project_capture_type(self.users.find_one({"user_id": "owner"}), "cctv"), "cctv")
        response = self.client.get('/auth/users?app=main')
        self.assertEqual(response.json()['users'][0]['capture_access'], 'both')
        response = self.client.patch('/auth/admin/users/main/owner/capture-access', json={"capture_access": "cctv"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.users.find_one({"user_id": "owner"})["capture_access"], "cctv")

    def test_existing_panorama_is_not_reinterpreted_as_cctv(self):
        self.users.update_one({'user_id': 'owner'}, {'$set': {'capture_access': 'both'}})
        self.users.database.tours.insert_one({'floorplan_id': 'villa', 'site_name': 'Villa', 'nodes': [{'image_url': '/original.jpg'}]})
        response = self.client.patch('/auth/admin/projects/main/villa/capture-type', json={'capture_type': 'cctv'})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertNotIn('capture_type', self.sites.find_one({'id': 'villa'}))
