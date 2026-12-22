# CCTV snapshot import

Main projects explicitly configured as `capture_type=cctv` use a separate authenticated import. Legacy projects default to 360.

Display images: `GET /cctv/captures/{tour_id}/nodes/{node_id}/image?size=preview` checks owner/project membership on every request, including cache hits. Allowed sizes are `thumbnail` (480 px, quality 78), `preview` (960 px, quality 82) and `full` (1920 px, quality 90), bounded by the longest edge and never upscaled. WebP renditions are generated atomically in protected tour storage and reused; original images, checksums and database records are unchanged. Missing/legacy panorama nodes cannot use this route. Existing panorama asset routes remain unchanged.

- `GET /projects/{floorplan_id}/cctv/cameras`: owner or invited project member; returns stable camera IDs, names and optional plan-pixel coordinates.
- `POST /projects/{floorplan_id}/cctv/captures`: project owner with CCTV capability; multipart `metadata_json` plus repeated `files`.

Metadata: `client_reference`, timezone-aware `captured_at`, optional `name`, `source_kind` (`camera_snapshot` or `synthetic_demo`), `source_label` (required for synthetic content), and 1–16 `cameras`. Each camera supplies `camera_id`, `name`, zero-based `file_index`, optional paired `x`/`y` plan pixels and optional SHA-256 checksum. PNG/JPEG only, maximum 12 MiB per file, 32 MiB per capture, 40 megapixels per image.

All images are validated before storage. Stable camera setup cannot silently change on later dates. Owner/project/time identifies a capture: identical retries return its existing ID, changed content at the same timestamp returns 409. Storage uses an atomic staged directory with recovery for identical content after a database interruption. Original image bytes and checksums are retained in protected owner storage. Imported captures preserve capture time separately from upload time.

Snapshots do not invoke panorama stitching, coverage, progress, manpower or safety analysis. Legacy panorama upload/save and Main AI sync reject CCTV captures. Schedule and commercial records remain independent.

`python -m scripts.import_cctv_package --help` documents a dry-run-first operator workflow for reviewed manifest packages. Applying account/project CCTV settings requires the explicit `--enable-cctv` flag. Operator actions record their actor, prior settings, package checksum and created capture IDs; they never mint authentication sessions or change roles. Prepared package files and local fixtures are excluded from the release image.

Validation: `MONGO_URI` may point at an unreachable test address with a short server selection timeout; the focused tests patch collections with mongomock. Run `python -m pytest tests/test_cctv_capture.py tests/test_capture_settings.py tests/test_admin_directory.py tests/test_project_creation_schedule_baseline.py -q`.
