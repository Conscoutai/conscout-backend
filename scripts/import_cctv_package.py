"""Reviewed operator import using the same validation/storage service as HTTP.

Dry run by default. Run from the repository root with python -m scripts.import_cctv_package.
Never creates login sessions or changes roles, schedules or commercial records.
"""
import argparse
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path

from fastapi import UploadFile
from core.auth_context import AuthenticatedUser
from core.database import db, raw_floorplans_collection, raw_tours_collection, raw_users_collection
from services.tour_management.site_capture.cctv_capture_service import CaptureInput, import_capture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--owner-email', required=True)
    parser.add_argument('--project-id', required=True)
    parser.add_argument('--record', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--enable-cctv', action='store_true', help='Explicitly authorize owner/project CCTV settings')
    args = parser.parse_args()
    manifest_path = args.manifest.resolve()
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    email = args.owner_email.strip().lower()
    assert manifest['account_email'] == email, 'Manifest owner mismatch'
    owners = list(raw_users_collection.find({'email': email}))
    assert len(owners) == 1, 'Expected exactly one existing account'
    owner = owners[0]
    project = raw_floorplans_collection.find_one({'id': args.project_id, 'owner_user_id': owner['user_id']})
    assert project and project['site_name'] == manifest['project_name'], 'Existing project does not match manifest'
    existing = list(raw_tours_collection.find({'floorplan_id': project['id']}))
    assert all(t.get('capture_type') == 'cctv' for t in existing), 'Project contains legacy tours'
    assert owner.get('role', 'admin') != 'stakeholder', 'Read-only account'
    images = manifest['images']
    assert len(images) == len(manifest['scenario_dates']) * len(manifest['camera_ids'])
    packages = []
    for day in sorted(manifest['scenario_dates']):
        selected = sorted([item for item in images if item['scenario_date'] == day], key=lambda item: item['camera_id'])
        assert [item['camera_id'] for item in selected] == sorted(manifest['camera_ids'])
        files, cameras = [], []
        for index, item in enumerate(selected):
            path = (manifest_path.parent/item['relative_path']).resolve()
            assert manifest_path.parent in path.parents, 'Image escapes package directory'
            content = path.read_bytes()
            assert len(content) == item['bytes'] and hashlib.sha256(content).hexdigest() == item['sha256'], 'Image checksum mismatch'
            assert item['synthetic'] is True, 'This package importer requires explicit demo provenance'
            files.append(UploadFile(filename=path.name, file=BytesIO(content)))
            cameras.append({'camera_id': item['camera_id'], 'name': item['name'], 'file_index': index,
                            'sha256': item['sha256'], **item['plan_pixel']})
        metadata = CaptureInput(client_reference=manifest['package_id']+'-'+day, captured_at=day+'T10:00:00+03:00',
            name='CCTV capture '+day, source_kind='synthetic_demo',
            source_label='Generated villa demo images; illustrative construction scenario.', cameras=cameras)
        packages.append((metadata, files))
    before = {'capture_access': owner.get('capture_access'), 'capture_type': project.get('capture_type')}
    record = {'actor': 'operator-cli', 'package_id': manifest['package_id'], 'owner_email': email,
              'project_id': project['id'], 'project_name': project['site_name'],
              'manifest_sha256': hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
              'before': before, 'images': len(images), 'captures': len(packages), 'results': [],
              'executed_at': datetime.now(timezone.utc).isoformat(), 'applied': args.apply}
    if args.apply:
        if args.enable_cctv:
            db.cctv_import_audit.insert_one({**record, 'action': 'enable-cctv-and-import-started'})
            raw_users_collection.update_one({'_id': owner['_id']}, {'$set': {'capture_access': 'cctv'}})
            raw_floorplans_collection.update_one({'_id': project['_id']}, {'$set': {'capture_type': 'cctv'}})
        else:
            assert owner.get('capture_access') in {'cctv', 'both'} and project.get('capture_type') == 'cctv', 'Enable CCTV settings first'
        user = AuthenticatedUser(user_id=owner['user_id'], email=email, name=owner.get('name', ''))
        for metadata, files in packages:
            record['results'].append(import_capture(project['id'], user, metadata, files))
            args.record.write_text(json.dumps(record, indent=2)+'\n', encoding='utf-8')
        record['after'] = {'capture_access': raw_users_collection.find_one({'_id': owner['_id']}).get('capture_access'),
                           'capture_type': raw_floorplans_collection.find_one({'_id': project['_id']}).get('capture_type')}
        db.cctv_import_audit.insert_one({**record, 'action': 'import-completed'})
    for _, files in packages:
        for file in files: file.file.close()
    args.record.write_text(json.dumps(record, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(record, indent=2))


if __name__ == '__main__':
    main()
