"""CCTV comment/report contracts using an in-memory database and temporary images only."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import mongomock
from fastapi import HTTPException
from fastapi import FastAPI
from fastapi.testclient import TestClient
from core.auth import require_authenticated_user
from api.routes.features.comments import router
from PIL import Image
from core.auth_context import AuthenticatedUser, set_current_user, reset_current_user
from core.database import ScopedCollection
from services.features.comments import comments_service as service
from services.features.comments.comment_anchor import evidence_crop, evidence_point, normalize_anchor
from services.features.comments import report_generation as report


class InMemoryCommentCollection(ScopedCollection):
    def update_one(self, query, update, *args, **kwargs):
        # mongomock cannot bind '$' through ScopedCollection's owner '$and'.
        # Keep the real scoped filter, resolving only its positional array index.
        if 'nodes.$.comments' in update.get('$push', {}):
            document = self.find_one(query)
            index = next(i for i, n in enumerate(document['nodes']) if n['id'] == query['nodes.id'])
            update = {'$push': {f'nodes.{index}.comments': update['$push']['nodes.$.comments']}}
        return super().update_one(query, update, *args, **kwargs)


class CctvCommentTests(TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.user = AuthenticatedUser(user_id='owner', email='owner@test', name='Engineer')
        token = set_current_user(self.user); self.addCleanup(reset_current_user, token)
        self.db.tours.insert_many([
            {'tour_id': 'day21', 'owner_user_id': 'owner', 'capture_type': 'cctv', 'nodes': [
                {'id': 'day21_C1', 'camera_id': 'C1', 'captured_at': '2026-12-21T07:00:00Z', 'comments': []},
                {'id': 'day21_C2', 'camera_id': 'C2', 'captured_at': '2026-12-21T07:00:00Z', 'comments': []}]},
            {'tour_id': 'legacy', 'owner_user_id': 'owner', 'capture_type': '360', 'nodes': [{'id': 'p1', 'comments': []}]},
            {'tour_id': 'foreign', 'owner_user_id': 'other', 'capture_type': 'cctv', 'nodes': [{'id': 'private', 'comments': []}]},
        ])
        self.collection = InMemoryCommentCollection(self.db.tours)
        for key, value in [('tours_collection', self.collection), ('create_comment_open_notification', lambda **kwargs: None),
                           ('create_comment_closed_notification', lambda **kwargs: None), ('sync_comment_delay_notifications', lambda **kwargs: None),
                           ('sync_safety_issue_notifications', lambda **kwargs: None)]:
            mock = patch.object(service, key, value); mock.start(); self.addCleanup(mock.stop)

    def draft(self, **extra):
        return {'tour_id': 'day21', 'pano_id': 'day21_C2', 'title': 'Review joint', 'anchor_type': 'image',
                'image_x': 0, 'image_y': 1, 'status': 'open', 'assigned_to': 'Inspector', 'due_date': '2027-01-02', **extra}

    def test_save_reload_exact_capture_and_server_camera_metadata(self):
        saved = service.create_comment(self.draft(camera_id='FAKE', captured_at='1999-01-01', capture_type='360', yaw=90, pitch=0), current_user=self.user)['comment']
        self.assertEqual(saved['camera_id'], 'C2'); self.assertEqual(saved['capture_type'], 'cctv')
        self.assertEqual(saved['captured_at'], '2026-12-21T07:00:00Z'); self.assertNotIn('yaw', saved)
        rows = service.get_all_comments('day21')['comments']
        self.assertEqual(len(rows), 1); self.assertEqual(rows[0]['pano_id'], 'day21_C2')
        self.assertEqual(evidence_point(rows[0]), (0, 1))
        self.assertEqual(service.get_comments_for_pano('day21', 'day21_C1')['comments'], [])

    def test_invalid_coordinates_missing_camera_and_foreign_tour_do_not_write(self):
        for value in [None, True, -.01, 1.01, float('nan'), float('inf'), '0.5']:
            with self.assertRaises(HTTPException): service.create_comment(self.draft(image_x=value), current_user=self.user)
        for draft in [self.draft(anchor_type='panorama'), self.draft(pano_id='missing'), self.draft(tour_id='foreign', pano_id='private')]:
            with self.assertRaises(HTTPException): service.create_comment(draft, current_user=self.user)
        self.assertEqual(service.get_all_comments('day21')['comments'], [])
        self.assertEqual(self.db.tours.find_one({'tour_id': 'foreign'})['nodes'][0]['comments'], [])

    def test_http_routes_preserve_image_fields_and_reject_invalid_anchors(self):
        app = FastAPI(); app.include_router(router)
        app.dependency_overrides[require_authenticated_user] = lambda: self.user
        with TestClient(app) as client:
            response = client.post('/api/comments', json=self.draft())
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['comment']['image_x'], 0)
            rows = client.get('/api/comments/all/day21').json()['comments']
            self.assertEqual(len(rows), 1); self.assertEqual(rows[0]['camera_id'], 'C2')
            self.assertEqual(client.post('/api/comments', json=self.draft(image_y=2)).status_code, 400)
            self.assertEqual(client.post('/api/comments', json=self.draft(tour_id='foreign', pano_id='private')).status_code, 404)

    def test_legacy_panorama_contract_is_preserved(self):
        old = {'tour_id': 'legacy', 'pano_id': 'p1', 'title': 'Legacy', 'yaw': 20, 'pitch': -10}
        saved = service.create_comment(old, current_user=self.user)['comment']
        self.assertEqual(saved['yaw'], 20); self.assertNotIn('image_x', saved)
        with self.assertRaises(HTTPException): service.create_comment({**old, 'anchor_type': 'image', 'image_x': .5, 'image_y': .5}, current_user=self.user)
        self.assertEqual(normalize_anchor(old, {'capture_type': '360'}, {}), old)

    def test_reply_status_round_trip_keeps_image_anchor_immutable(self):
        saved = service.create_comment(self.draft(), current_user=self.user)['comment']
        original_update = self.collection.update_one
        # mongomock lacks array_filters. Translate only the existing service's
        # positional update to concrete indexes, then use its real Mongo updates.
        def update(query, changes, array_filters=None):
            if array_filters:
                comment_id = array_filters[1]['b.id']
                doc = self.collection.find_one(query)
                fields = {}
                for ni, node in enumerate(doc['nodes']):
                    for ci, comment in enumerate(node['comments']):
                        if comment['id'] == comment_id:
                            fields.update({k.replace('nodes.$[n].comments.$[b].', f'nodes.{ni}.comments.{ci}.'): v for k, v in changes['$set'].items()})
                return original_update(query, {'$set': fields})
            return original_update(query, changes)
        with patch.object(self.collection, 'update_one', update):
            service.update_comment(saved['id'], {'status': 'closed', 'action_taken': 'Repaired', 'action_taken_by': 'Inspector', 'image_x': .9}, current_user=self.user)
        row = service.get_all_comments('day21')['comments'][0]
        self.assertEqual(row['status'], 'closed'); self.assertEqual(row['action_taken'], 'Repaired')
        self.assertEqual(evidence_point(row), (0, 1)); self.assertEqual(row['assigned_to'], 'Inspector')


class CctvReportAnchorTests(TestCase):
    def test_full_cctv_pdf_uses_its_original_and_scoped_tour_directory(self):
        self.assertEqual(report._format_capture_date('2026-12-21T07:00:00Z'), '21 Dec 2026 10:00 AST')
        self.assertEqual(report._format_capture_date('2026-12-21T22:00:00Z'), '22 Dec 2026 01:00 AST')
        with TemporaryDirectory() as directory:
            root = Path(directory); (root / 'raw').mkdir()
            source = root / 'raw' / 'camera.png'
            Image.new('RGB', (1000, 500), 'white').save(source); original = source.read_bytes()
            tour = {'tour_id': 'local-capture', 'site_name': 'Local fixture', 'capture_type': 'cctv', 'owner_user_id': 'owner', 'captured_at': '2026-12-21T07:00:00Z'}
            node = {'id': 'local-C2', 'camera_id': 'C2', 'filename': 'camera.png', 'captured_at': tour['captured_at']}
            issue = {'id': 'local-issue', 'title': 'Corner review', 'anchor_type': 'image', 'image_x': 1, 'image_y': 0, 'status': 'open'}
            with patch.object(report, 'resolve_storage_dir_for_tour', return_value=str(root)), patch.object(report, '_resolve_local_image_path_for_owner', return_value=None), patch.object(report, '_download_remote_image', return_value=None):
                path = Path(report.generate_issue_report_pdf(issue=issue, tour=tour, node=node, floorplan=None))
            self.assertTrue(path.is_relative_to(root)); self.assertTrue(path.read_bytes().startswith(b'%PDF-'))
            self.assertEqual(source.read_bytes(), original)

    def test_crops_and_markers_use_flat_image_edges_without_editing_source(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'source.png'
            Image.new('RGB', (1000, 500), 'white').save(source); original = source.read_bytes()
            for x in [0, .5, 1]:
                for y in [0, .5, 1]:
                    issue = {'capture_type': 'cctv', 'anchor_type': 'image', 'image_x': x, 'image_y': y, 'camera_id': 'C2'}
                    crop = evidence_crop(1000, 500, (x, y))
                    self.assertEqual((crop[2] - crop[0], crop[3] - crop[1]), (140, 90))
                    self.assertTrue(0 <= crop[0] < crop[2] <= 1000 and 0 <= crop[1] < crop[3] <= 500)
                    output = report._annotate_pano_image(str(source), issue, directory)
                    with Image.open(output) as image: self.assertEqual(image.getpixel((min(999, int(x * 1000)), min(499, int(y * 500)))), (255, 0, 0))
                    self.assertIn('Camera C2', report._format_view(issue)); self.assertNotIn('Yaw', report._format_view(issue))
            self.assertEqual(source.read_bytes(), original)
            self.assertIsNone(report._crop_issue_area(str(source), {'capture_type': 'cctv'}, directory))
            self.assertIsNone(evidence_point({'capture_type': 'cctv', 'yaw': 0, 'pitch': 0}))
            self.assertEqual(evidence_point({'yaw': 0, 'pitch': 0}), (.5, .5))
