# System Settings & Database Backup Developer Guide

**Backend App:** `Life_hub/system_settings/`  
**API Prefix:** `/api/v1/settings/`  
**Frontend Routes:** `/dashboard/settings` (Settings Hub), `/dashboard/settings/general`, `/dashboard/settings/database`

---

## 1. Purpose & Monthly Free-DB Replacement Workflow

Free-tier PostgreSQL providers (such as Render Free PostgreSQL) can expire or reach capacity limits regularly. Because the primary database underpins Django authentication, sessions (`SessionValidationMiddleware`), and RBAC permissions, replacing a live DB directly inside the dashboard without external state is unsafe.

Instead, `system_settings` provides a **safe, zero-lockout 3-step replacement workflow**:

1. **Download Portable Backup (`/dashboard/settings/database` -> `GET /api/v1/settings/database/backup/download/?file_format=csv|sql`)**
   - **CSV Format (`file_format=csv`, `.zip`)**: Streams all database tables in foreign-key topological order into a compressed `.zip` archive (`manifest.json` + `tables/<table>.csv`) with per-table and archive SHA-256 checksums via PostgreSQL `COPY ... TO STDOUT`.
   - **SQL Format (`file_format=sql`, `.sql`)**: Generates a pure-Python PostgreSQL `.sql` script (`CREATE TABLE`, batched multi-row `INSERT INTO ... VALUES`, constraints, indexes, and `setval` sequence resets) without requiring `pg_dump`, runnable directly in `psql`, pgAdmin, Supabase SQL Editor, or dashboard restore.
   - Both formats stream through a temporary file unlinked immediately after HTTP delivery (`CleanupTempFileWrapper`).
2. **Provision & Restore to New Target DB (`POST /api/v1/settings/database/test-target/`, `restore-target/`, or `clone-target/`)**
   - Provision a new empty free PostgreSQL instance, test its `postgresql://...` URL from the dashboard, and either upload a downloaded `.zip` (CSV) or `.sql` (SQL) backup file, or run **1-Click Clone** directly from the live database.
   - `split_database_url()` in `system_settings/encryption.py` parses credentials before `urllib.parse` / `dj_database_url` so passwords containing `[`, `]`, `@`, or `#` do not trigger Python 3.15 bracketed-IPv6 `ValueError`s, and surfaces clear guidance if `[YOUR-PASSWORD]` / `[YOUR-DATABASE-PASSWORD]` is left unreplaced or if Supabase direct IPv6 hosts (`db.*.supabase.co`) require the Session Pooler (`*.pooler.supabase.com:5432`).
   - `restore-target/` and `clone-target/` validate the ZIP and target DB connectivity synchronously, return `HTTP 202 Accepted` with `dbbackup_id`, and execute the restore in a background daemon worker (`connections.close_all()` on exit).
   - `RestoreProgressTracker` and `_BinaryCopyReader` record throttled live telemetry (`phase`, `percent`, `tables_done`/`tables_total`, `rows_restored`/`rows_total`, `current_table`, byte throughput, and ETA) in `DatabaseBackupLog.details["progress"]`, polled via `GET /api/v1/settings/database/backups/<dbbackup_id>/status/` at the configurable `backup_status_poll_interval_seconds` setting (default `10s`, range `3–300s`, exposed in `config/` and `database/overview/`) alongside XHR upload progress (`uploadAuthenticatedFormData`), a live 1s start-to-end stopwatch timer (`MM:SS` + exact seconds), and manual `Check Now` refresh in `DatabaseRestoreProgressCard`.
   - `DatabaseBackupService` connects to the temporary target alias, creates schema tables one-by-one on empty targets via `MigrationLoader(None).project_state()` + `schema_editor.create_model()` (reporting live `schema_tables_total`, `schema_tables_done`, `schema_tables_remaining`, and `current_schema_table`, and skipping redundant seed rows before `TRUNCATE`) or runs `MigrationExecutor` with `progress_callback` inside `target_db_migration_context(alias)` on existing databases. It then clears seeded rows (`TRUNCATE ... RESTART IDENTITY CASCADE`), restores every table in parent-first FK order inside `SET CONSTRAINTS ALL DEFERRED` (requiring **no** PostgreSQL superuser role), resets serial sequences (`pg_get_serial_sequence` + `setval`), and verifies row counts against `manifest.json`.
3. **Update `DATABASE_URL` in Host Environment**
   - Update `DATABASE_URL` in Render (or `.env` locally) to the new PostgreSQL URL and restart.
   - **Important:** Keep the same `SECRET_KEY` and `STORAGE_ENCRYPTION_KEY` / `SYSTEM_SETTINGS_ENCRYPTION_KEY` so encrypted `StorageInstance` credentials and secret `SystemSettingItem` entries decrypt seamlessly on the new DB.
4. **Email Notifications & Audit Log Duration (`DatabaseBackupLog`)**
   - Whenever `GlobalSystemSetting.backup_notify_email` is configured, `DatabaseBackupService` automatically dispatches HTML summary notifications (via `EmailService.send_templated_email` + seeded `database_backup_notification` `EmailTemplate` seeded in `0005_seed_backup_email_template`) upon `EXPORT`, `RESTORE`, `CLONE`, `CLI_EXPORT`, and `CLI_RESTORE` completion or failure, recording delivery metadata under `details["notification"]`.
   - `DatabaseBackupLogSerializer` exposes `duration_ms` alongside `details["duration_ms"]`, rendered in `DatabaseBackupLogTable.jsx` and paginated via shared `components/common/table/TableLayout` (`TableHeader` + `TablePagination` with `dataLength`, `totalCount`, `isFetching`).

---

## 2. Offline CLI Recovery Commands

If an old free DB already expired before exporting or restoring via the dashboard, use the management commands directly after pointing `DATABASE_URL` (or passing `--target-url`) to the replacement database:

```bash
# Export full database archive locally (CSV ZIP or SQL script)
python manage.py backup_db --format csv --output backups/lifehub_backup.zip
python manage.py backup_db --format sql --output backups/lifehub_backup.sql

# Restore into a separate target PostgreSQL URL (.zip or .sql)
python manage.py restore_db backups/lifehub_backup.zip --target-url "postgresql://user:pass@host:5432/dbname?sslmode=require"

# Restore onto the active default DATABASE_URL (e.g. a brand-new empty DB after expiry)
python manage.py restore_db backups/lifehub_backup.sql --confirm-default
```

---

## 3. Platform Settings Models

- **`GlobalSystemSetting` (`sys_`)**: Singleton configuration for site name/tagline, support/contact email, maintenance mode, registration/social login toggles, and backup defaults (`backup_filename_prefix`, `backup_retention_days`, `exclude_sessions_by_default`, `excluded_tables`, `backup_notify_email`, `backup_status_poll_interval_seconds`).
- **`SystemSettingItem` (`ssi_`)**: Dynamic key-value settings across `general`, `database`, `security`, `notifications`, and `features` groups with typed parsing (`string`, `integer`, `boolean`, `json`) and Fernet encryption (`enc_v1:`) for `is_secret=True` entries.
- **`DatabaseBackupLog` (`dbb_`)**: Audit log for all exports, restores, clones, and CLI operations (`mask_database_url()` strips credentials so passwords are never stored).
