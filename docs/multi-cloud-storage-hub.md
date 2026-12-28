# Multi-Cloud Storage Hub Developer Reference

**App:** `Life_hub/storage/`  
**API Prefix:** `/api/v1/storage/`  
**Frontend Routes:** `/dashboard/storage/instances`, `/dashboard/storage/assets`, `/dashboard/storage/security`

---

## 1. Overview

The **Multi-Cloud Storage Hub** enables Life Hub to connect and route uploads across multiple cloud storage providers and accounts simultaneously from the admin dashboard without hardcoding provider credentials or choice enums.

Supported out-of-the-box adapters (`storage/adapters/`):
- **`s3`** (`s3_storage.py`) — AWS S3, Cloudflare R2, Backblaze B2, and any S3-compatible object store (`boto3`).
- **`supabase`** (`supabase_storage.py`) — Supabase Storage REST API v1.
- **`cloudinary`** (`cloudinary_storage.py`) — Multi-account Cloudinary uploads passing explicit per-instance keys (never mutating global `cloudinary.config()`).
- **`vimeo`** (`vimeo_storage.py`) — Video uploads via Vimeo REST API v3.4 + TUS resumable upload protocol.
- **`gdrive`** (`gdrive_storage.py`) — Google Drive API v3 authenticated via Service Account JSON (`google-auth`).
- **`local`** (`local_storage.py`) — Path-traversal-safe local disk adapter for development, testing, or offline staging.

> See [storage-provider-connectivity-guides.md](./storage-provider-connectivity-guides.md) for complete start-to-end API key & credential setup guides for all 8 providers (also stored dynamically in `storage_provider.setup_guide`).

---

## 2. Credential Encryption at Rest

All provider credentials (`api_key`, `api_secret`, `access_key`, `secret_key`, `service_role_key`, `access_token`, `client_secret`, `service_account_json`, etc.) are encrypted before storage via `storage/encryption.py`:

- **Cipher:** `cryptography.fernet.Fernet` (`AES-128-CBC` + `HMAC-SHA256`), prefixed with `enc_v1:`.
- **Key Source:** Reads `STORAGE_ENCRYPTION_KEY` from environment/settings. When omitted in development, derives a deterministic 32-byte key from `settings.SECRET_KEY`.
- **Safety Guarantees:**
  - `StorageInstance.save()` raises `ValueError` if non-empty `credentials_encrypted` lacks the `enc_v1:` prefix.
  - Serializers only return `masked_credentials` (e.g., `••••9876` for secrets, plain display for non-secrets like `bucket_name` or `cloud_name`).
  - Editing an instance merges incoming credentials over decrypted existing credentials and ignores masked (`••••...`) or empty secret placeholders so admins never have to re-enter secrets when changing priority, mode, or quota.

---

## 3. Global Helper Usage Across Apps

Any backend app (`account`, `travelhub`, `portfoliohub`) can interact with the storage hub through `StorageService`:

```python
from storage.services import StorageService

# Upload (automatically validates security, picks best instance, applies failover)
asset = StorageService.upload_file(
    file_obj=request.FILES["file"],
    entity_type="travel_spot",
    entity_id="trv_01...",
    uploaded_by=request.user,
)

# Read URL (respects instance.is_active and mode.allow_reads)
url = StorageService.get_file_url(asset)

# Delete remote object and update quota counters
StorageService.delete_file(asset)
```

---

## 4. Security Validation Pipeline

Before any file reaches a provider adapter, `storage/services/security_validator.py` (`validate_file_safety`) checks `GlobalStorageConfig`:
1. Non-empty check & global/instance max file size limits.
2. Filename sanitization & path traversal stripping.
3. Explicit `blocked_extensions` rejection (e.g., `.exe`, `.php`, `.sh`, `.js`, `.html`).
4. Double-extension spoofing guard (`shell.php.jpg`).
5. Binary executable signature checks (`MZ`, `\x7fELF`, Mach-O, `#!`, embedded `<?php`/`<script`).
6. `puremagic` binary header inspection matching declared extension family (`image/*`, `application/pdf`, `video/*`).
7. SHA-256 checksum computation.

---

## 5. Backup, Restore & Migration

Implemented in `storage/services/backup_service.py` (`StorageBackupService`):
- **Export ZIP (`GET /api/v1/storage/instances/<id>/backup/`):** Downloads every active asset on the instance and packages `manifest.json` + `/files/...` into a ZIP archive sent directly to the browser.
- **Restore / Manual Bulk Upload (`POST /api/v1/storage/instances/<id>/restore/`):** Accepts a ZIP archive (with or without `manifest.json`), validates SHA-256 hashes (when manifest is present) and security policies, and uploads files to the target instance.
- **Cross-Instance Migration (`POST /api/v1/storage/instances/<id>/migrate/`):** Streams active assets from source to target instance, updates `StorageAsset` prefixes/URLs and byte/file counters, and optionally cleans up source objects.
- **Deletion Protection:** `DELETE /api/v1/storage/instances/<id>/delete/` returns HTTP `409 Conflict` when active files exist unless `?force=true` is confirmed after reviewing `/impact/`.
