from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import mongomock
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from api.routes.tour_management.site_capture import cctv as routes
from core.auth import require_authenticated_user
from core.auth_context import AuthenticatedUser
from services.tour_management.site_capture import cctv_capture_service as captures
from services.tour_management.site_capture import cctv_image_service as images


class CctvImageTests(TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); (self.root/'raw').mkdir()
        self.original = self.root/'raw'/'camera.png'
        Image.effect_noise((1672, 941), 40).convert('RGB').save(self.original)
        self.bytes = self.original.read_bytes()
        self.db.sites.insert_one({'id': 'villa', 'owner_user_id': 'owner', 'capture_type': 'cctv'})
        self.db.tours.insert_one({'tour_id': 'capture', 'floorplan_id': 'villa', 'capture_type': 'cctv',
                                 'media_projection': 'rectilinear', 'nodes': [{'id': 'capture_C1', 'filename': 'camera.png'}]})
        for module, attribute, value in [
            (captures, 'raw_floorplans_collection', self.db.sites),
            (captures, 'resolve_storage_dir_for_tour', lambda *args: str(self.root)),
            (images, 'raw_tours_collection', self.db.tours),
        ]:
            mock = patch.object(module, attribute, value); mock.start(); self.addCleanup(mock.stop)
        self.user = AuthenticatedUser(user_id='owner', email='owner@test')
        app = FastAPI(); app.include_router(routes.router)
        app.dependency_overrides[require_authenticated_user] = lambda: self.user
        self.app = app; self.client = TestClient(app)
        self.url = '/cctv/captures/capture/nodes/capture_C1/image'

    def test_smaller_preview_cached_privately_and_full_resolution_preserves_original(self):
        preview = self.client.get(self.url)
        self.assertEqual(preview.status_code, 200, preview.text[:200] if preview.status_code != 200 else '')
        self.assertEqual(preview.headers['content-type'], 'image/webp')
        self.assertIn('private', preview.headers['cache-control'])
        self.assertEqual(preview.headers['x-cctv-cache'], 'miss')
        with Image.open(BytesIO(preview.content)) as image: self.assertEqual(image.size, (960, 540))
        self.assertLess(len(preview.content), len(self.bytes) / 3)
        cached = self.client.get(self.url)
        self.assertEqual(cached.content, preview.content)
        self.assertEqual(cached.headers['x-cctv-cache'], 'hit')
        full = self.client.get(self.url+'?size=full')
        with Image.open(BytesIO(full.content)) as image: self.assertEqual(image.size, (1672, 941))
        self.assertEqual(self.original.read_bytes(), self.bytes)

    def test_access_is_rechecked_for_cached_images_and_members_can_read(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.user = AuthenticatedUser(user_id='other', email='other@test')
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.user = AuthenticatedUser(user_id='member', email='member@test', role='stakeholder', accessible_floorplan_ids=('villa',))
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.app.dependency_overrides.clear()
        self.assertEqual(self.client.get(self.url).status_code, 401)

    def test_legacy_panorama_invalid_size_and_missing_nodes_are_rejected(self):
        self.assertEqual(self.client.get(self.url+'?size=huge').status_code, 422)
        self.assertEqual(self.client.get(self.url.replace('capture_C1','missing')).status_code, 404)
        self.db.tours.update_one({'tour_id': 'capture'}, {'$set': {'capture_type': '360'}})
        self.assertEqual(self.client.get(self.url).status_code, 409)
        self.assertFalse((self.root/'renditions').exists())

    def test_processed_variants_are_separate_optional_files_with_private_cache(self):
        self.assertEqual(self.client.get(self.url+'?variant=detection').status_code,404)
        self.assertEqual(self.client.get(self.url+'?variant=segmentation').status_code,404)
        (self.root/'detect').mkdir(); (self.root/'detect+seg').mkdir()
        Image.new('RGB',(1672,941),'red').save(self.root/'detect'/'boxes.jpg')
        Image.new('RGB',(1672,941),'blue').save(self.root/'detect+seg'/'masks.jpg')
        self.db.tours.update_one({'tour_id':'capture'},{'$set':{'nodes.0.detection_filename':'boxes.jpg','nodes.0.segmentation_filename':'masks.jpg'}})
        detection=self.client.get(self.url+'?variant=detection')
        segmentation=self.client.get(self.url+'?variant=segmentation')
        self.assertEqual(detection.status_code,200); self.assertEqual(segmentation.status_code,200)
        self.assertNotEqual(detection.content,segmentation.content)
        self.assertIn('private',detection.headers['cache-control'])
        self.assertEqual(self.original.read_bytes(),self.bytes)
        self.db.tours.update_one({'tour_id':'capture'},{'$set':{'nodes.0.detection_filename':'../raw/camera.png'}})
        self.assertEqual(self.client.get(self.url+'?variant=detection').status_code,404)
        self.assertEqual(self.client.get(self.url+'?variant=anything').status_code,422)

    def test_existing_ai_url_metadata_is_resolved_within_the_capture_only(self):
        (self.root/'detect').mkdir()
        Image.new('RGB',(400,200),'green').save(self.root/'detect'/'camera_count.jpg')
        self.db.tours.update_one({'tour_id':'capture'},{'$set':{'nodes.0.detectedImageUrl':'/streetview/capture/detect/camera_count.jpg'}})
        response = self.client.get(self.url+'?variant=detection')
        self.assertEqual(response.status_code,200)
        self.db.tours.update_one({'tour_id':'capture'},{'$set':{'nodes.0.detectedImageUrl':'/streetview/other/raw/camera.png'}})
        self.assertEqual(self.client.get(self.url+'?variant=detection').status_code,404)
