# Admin-managed CCTV capture settings

This Main API change adds explicit capture capabilities while keeping existing accounts and projects on the legacy 360 default. Indoor/outdoor `capture_mode` and account/admin roles remain independent.

## Stored fields

| Record | Field | Values | Missing-field default |
| --- | --- | --- | --- |
| Main user | `capture_access` | `360`, `cctv`, `both` | `360` |
| Project/floorplan | `capture_type` | `360`, `cctv` | `360` |

Each account now uses one capture type. The Admin endpoints accept only `360` or `cctv`; `both` is rejected with 422. Accounts already stored as `both` keep working until an administrator chooses one type.

Account creation through Admin accepts optional `capture_access`. Lite accounts retain `360`. Public profiles and the admin user directory expose the value; the admin project registry exposes `capture_type`.

Changing account capture access does not rewrite existing projects, captures or account roles. New projects owned by CCTV-only accounts default to `cctv`; legacy and Both accounts default to `360`. Explicit requested types must be enabled for the project owner.

## Administrative endpoints

Both PATCH endpoints require an authenticated administrator through the existing Admin Console authorization checks.

```http
PATCH /auth/admin/users/main/{user_id}/capture-access
Content-Type: application/json

{"capture_access": "cctv"}
```

```http
PATCH /auth/admin/projects/main/{project_id}/capture-type
Content-Type: application/json

{"capture_type": "cctv"}
```

Project updates support the stored project ID and MongoDB record ID. The project owner must exist and have the selected capability. A format change is rejected when existing project captures use a different format, including legacy captures with no type metadata.

## Release scope and compatibility

This release deploys only the Main API. No existing user or project needs a migration, and deploying the code alone does not enable a real account/project for CCTV. Existing 360 creation and profile workflows keep their defaults. The optional metadata is compatible with current clients.

Web viewer deployment and supported CCTV snapshot ingestion/import remain separate steps. Deploying this metadata API does not import demo files, connect cameras, activate image analysis or add mobile CCTV support. Local review launchers and fixture data are not included in this production release.

## Focused validation

```bash
MONGO_URI='mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=200' \
python -m pytest tests/test_capture_settings.py tests/test_admin_directory.py tests/test_project_creation_schedule_baseline.py -q
```

The 13 tests cover legacy defaults, owner capabilities, selected capture access during account creation, administrator-only configuration, invalid/Lite settings, directory projections, preservation of existing panorama captures, and project baseline import/CCTV defaults. Test collections are mocked; they do not use production database records.

Follow the [VPS deployment notes](./VPS_BACKEND_DEPLOYMENT.md), using the Main-API-only rollout with a versioned image and retained stopped rollback container. Preserve the running API's environment, data/model/credential mounts, port bindings, restart policy and Docker network. Verify Main health, new endpoint registration/authentication, database connectivity and API-to-AI health; AI/Lite services do not need replacement for this change.
