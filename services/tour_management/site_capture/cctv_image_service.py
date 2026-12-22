"""Private, reusable display renditions for flat CCTV snapshots only."""
import hashlib
import os
from pathlib import Path
import tempfile
from typing import Literal

from fastapi import HTTPException
from fastapi.responses import FileResponse
from PIL import Image, ImageOps

from core.auth_context import AuthenticatedUser
from core.database import raw_tours_collection
from services.tour_management.site_capture import cctv_capture_service as captures

SnapshotSize = Literal['thumbnail', 'preview', 'full']
SIZES = {'thumbnail': (480, 78), 'preview': (960, 82), 'full': (1920, 90)}


def display_image(tour_id: str, node_id: str, user: AuthenticatedUser, size: SnapshotSize = 'preview'):
    tour = raw_tours_collection.find_one({'tour_id': tour_id})
    if not tour:
        raise HTTPException(404, 'Capture not found.')
    captures._project(tour.get('floorplan_id', ''), user, write=False)
    if tour.get('capture_type') != 'cctv' or tour.get('media_projection') != 'rectilinear':
        raise HTTPException(409, 'Display renditions are available for CCTV snapshots only.')
    node = next((n for n in tour.get('nodes', []) if n.get('id') == node_id), None)
    if not node:
        raise HTTPException(404, 'Camera snapshot not found.')
    if size not in SIZES:
        raise HTTPException(422, 'Choose thumbnail, preview or full display size.')
    root = Path(captures.resolve_storage_dir_for_tour(tour_id, tour)).resolve()
    source = (root/'raw'/node['filename']).resolve()
    if source.parent != (root/'raw').resolve() or not source.is_file():
        raise HTTPException(404, 'Camera image unavailable.')
    # Authentication and project membership are checked on every request, even
    # when the generated file already exists. Nothing is published to a CDN.
    width, quality = SIZES[size]
    stat = source.stat()
    key = hashlib.sha256((str(source)+'|'+str(stat.st_size)+'|'+str(stat.st_mtime_ns)
                          +'|'+str(width)+'|'+str(quality)+'|v1').encode()).hexdigest()
    cache = root/'renditions'
    destination = cache/(key+'.webp')
    hit = destination.is_file()
    if not hit:
        cache.mkdir(exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix='.rendition-', suffix='.webp', dir=cache)
        temporary = Path(temporary_name)
        os.close(fd)
        try:
            with Image.open(source) as original:
                image = ImageOps.exif_transpose(original).convert('RGB')
                image.thumbnail((width, width), Image.Resampling.LANCZOS)
                image.save(temporary, format='WEBP', quality=quality, method=4)
            os.replace(temporary, destination)
        finally:
            if temporary.exists() and temporary.resolve().parent == cache.resolve():
                temporary.unlink()
    return FileResponse(destination, media_type='image/webp', headers={
        'Cache-Control': 'private, max-age=3600, must-revalidate',
        'Vary': 'Authorization', 'X-Content-Type-Options': 'nosniff',
        'X-CCTV-Rendition': size, 'X-CCTV-Cache': 'hit' if hit else 'miss',
    })
