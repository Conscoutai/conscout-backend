from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import mongomock
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
from PIL import Image

from core.auth import require_authenticated_user
from core.auth_context import AuthenticatedUser
from core.capture_settings import ensure_panorama_capture
from api.routes.tour_management.site_capture import cctv as routes
from services.tour_management.site_capture import cctv_capture_service as service


class CctvCaptureTests(TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        for name, collection in [('raw_floorplans_collection', 'sites'), ('raw_users_collection', 'users'),
                                 ('raw_tours_collection', 'tours'), ('raw_cctv_cameras_collection', 'cameras')]:
            mock = patch.object(service, name, self.db[collection]); mock.start(); self.addCleanup(mock.stop)
        self.db.sites.insert_one({'id': 'villa', 'site_name': 'Villa', 'owner_user_id': 'owner',
                                 'capture_type': 'cctv', 'bounds': {'width': 2000, 'height': 1660}})
        self.db.users.insert_one({'user_id': 'owner', 'capture_access': 'cctv'})
        self.owner = AuthenticatedUser(user_id='owner', email='owner@example.test')
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        storage = patch.object(service, 'resolve_storage_dir_for_tour',
                               side_effect=lambda tour_id, tour: str(Path(self.temp.name)/tour_id))
        storage.start(); self.addCleanup(storage.stop)
        output = BytesIO(); Image.new('RGB', (32, 18), '#345678').save(output, format='PNG')
        self.image = output.getvalue()

    def metadata(self, day=7):
        return service.CaptureInput(client_reference=f'review-{day}', captured_at=f'2026-12-{day:02}T10:00:00+03:00',
            source_kind='synthetic_demo', source_label='Generated demo snapshots',
            cameras=[service.CameraInput(camera_id=f'C{i+1}', name=f'Camera {i+1}', file_index=i, x=100+i*50, y=100) for i in range(4)])

    def files(self, data=None):
        return [UploadFile(filename='snapshot.png', file=BytesIO(self.image if data is None else data)) for _ in range(4)]

    def test_three_dates_four_stable_cameras_and_private_unmodified_images(self):
        ids = []
        for day in [7, 14, 21]:
            result = service.import_capture('villa', self.owner, self.metadata(day), self.files())
            ids.append(result['tour_id']); self.assertFalse(result['duplicate'])
            tour = self.db.tours.find_one({'tour_id': result['tour_id']})
            self.assertEqual(tour['captured_at'], f'2026-12-{day:02}T07:00:00+00:00')
            self.assertTrue(tour['synthetic']); self.assertFalse(tour['analysis_eligible'])
            self.assertNotIn('progress', tour)
            self.assertEqual([n['camera_id'] for n in tour['nodes']], ['C1', 'C2', 'C3', 'C4'])
            for node in tour['nodes']:
                self.assertEqual((Path(self.temp.name)/tour['tour_id']/'raw'/node['filename']).read_bytes(), self.image)
                self.assertIsNone(node['lat']); self.assertIsNone(node['lon'])
        self.assertEqual(len(set(ids)), 3); self.assertEqual(self.db.cameras.count_documents({}), 4)
        repeat = service.import_capture('villa', self.owner, self.metadata(7), self.files())
        self.assertTrue(repeat['duplicate']); self.assertEqual(self.db.tours.count_documents({}), 3)

    def test_site_timezone_names_the_local_day_and_is_remembered(self):
        first = service.list_camera_setup('villa', self.owner)
        self.assertEqual((first['timezone'], first['has_demo_captures']), ('', False))
        metadata = self.metadata(); metadata.captured_at = '2026-12-07T02:00:00+05:30'; metadata.timezone = 'Asia/Kolkata'
        tour = self.db.tours.find_one({'tour_id': service.import_capture('villa', self.owner, metadata, self.files())['tour_id']})
        self.assertEqual(tour['captured_at'], '2026-12-06T20:30:00+00:00')
        self.assertEqual((tour['name'], tour['capture_timezone']), ('CCTV capture 2026-12-07', 'Asia/Kolkata'))
        after = service.list_camera_setup('villa', self.owner)
        self.assertEqual((after['timezone'], after['has_demo_captures']), ('Asia/Kolkata', True))
        for bad in ['Mars/Base', '../etc/passwd']:
            wrong = self.metadata(9); wrong.timezone = bad
            with self.assertRaises(HTTPException) as error: service.import_capture('villa', self.owner, wrong, self.files())
            self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(self.db.tours.count_documents({}), 1)

    def test_invalid_image_hash_position_or_date_creates_no_capture(self):
        cases = [('image', self.metadata(), self.files(b'not a PNG'))]
        metadata = self.metadata(); metadata.cameras[0].sha256 = '0'*64
        cases.append(('hash', metadata, self.files()))
        metadata = self.metadata(); metadata.cameras[0].x = 2001
        cases.append(('position', metadata, self.files()))
        metadata = self.metadata(); metadata.captured_at = '2026-12-07T10:00:00'
        cases.append(('date', metadata, self.files()))
        for label, metadata, files in cases:
            with self.subTest(label=label), self.assertRaises(HTTPException) as caught:
                service.import_capture('villa', self.owner, metadata, files)
            self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(self.db.tours.count_documents({}), 0)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_same_timestamp_different_content_and_moved_camera_rejected(self):
        service.import_capture('villa', self.owner, self.metadata(), self.files())
        metadata = self.metadata(); metadata.source_label = 'Different source'
        with self.assertRaises(HTTPException) as caught:
            service.import_capture('villa', self.owner, metadata, self.files())
        self.assertEqual(caught.exception.status_code, 409)
        metadata = self.metadata(14); metadata.cameras[0].x += 1
        with self.assertRaises(HTTPException) as caught:
            service.import_capture('villa', self.owner, metadata, self.files())
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.db.tours.count_documents({}), 1)

    def test_tenant_role_and_360_guards(self):
        for user in [AuthenticatedUser(user_id='other', email='other@test'),
                     AuthenticatedUser(user_id='owner', email='owner@test', role='stakeholder')]:
            with self.assertRaises(HTTPException) as caught:
                service.import_capture('villa', user, self.metadata(), self.files())
            self.assertEqual(caught.exception.status_code, 403)
        self.db.sites.update_one({'id': 'villa'}, {'$set': {'capture_type': '360'}})
        with self.assertRaises(HTTPException) as caught:
            service.import_capture('villa', self.owner, self.metadata(), self.files())
        self.assertEqual(caught.exception.status_code, 409)
        ensure_panorama_capture({})
        with self.assertRaises(HTTPException): ensure_panorama_capture({'capture_type': 'cctv'})

    def test_recovery_after_database_failure(self):
        with patch.object(self.db.tours, 'insert_one', side_effect=RuntimeError('temporary failure')):
            with self.assertRaises(RuntimeError):
                service.import_capture('villa', self.owner, self.metadata(), self.files())
        result = service.import_capture('villa', self.owner, self.metadata(), self.files())
        self.assertFalse(result['duplicate']); self.assertEqual(self.db.tours.count_documents({}), 1)
        self.assertEqual(len(list(Path(self.temp.name).iterdir())), 1)

    def test_authenticated_http_import_and_member_read_only(self):
        app = FastAPI(); app.include_router(routes.router)
        current = self.owner
        app.dependency_overrides[require_authenticated_user] = lambda: current
        client = TestClient(app)
        response = client.post('/projects/villa/cctv/captures', data={'metadata_json': self.metadata().model_dump_json()},
                               files=[('files', ('camera.png', self.image, 'image/png')) for _ in range(4)])
        self.assertEqual(response.status_code, 200, response.text)
        current = AuthenticatedUser(user_id='member', email='member@test', role='stakeholder', accessible_floorplan_ids=('villa',))
        self.assertEqual(len(client.get('/projects/villa/cctv/cameras').json()['cameras']), 4)
        app.dependency_overrides.clear()
        self.assertEqual(client.get('/projects/villa/cctv/cameras').status_code, 401)
