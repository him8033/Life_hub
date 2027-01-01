# System Settings & Database Backup Developer Guide

**Backend App:** `Life_hub/system_settings/`  
**API Prefix:** `/api/v1/settings/`  
**Frontend Routes:** `/dashboard/settings` (Settings Hub), `/dashboard/settings/general`, `/dashboard/settings/variables` (Project Variables), `/dashboard/settings/database`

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

- **`GlobalSystemSetting` (`sys_`)**: Singleton configuration for site name/tagline, support/contact email, maintenance mode, registration/social login toggles, backup defaults (`backup_filename_prefix`, `backup_retention_days`, `exclude_sessions_by_default`, `excluded_tables`, `backup_notify_email`, `backup_status_poll_interval_seconds`), `common_bucket_path`, branding/theme fields (`logo_url`, `dark_logo_url`, `favicon_url`, `font_key`, `editorial_font_key`, `theme_config`), and cached public storefront snapshot (`public_home_summary_cache`, `public_snapshot_updated_at`).
- **`SystemSettingItem` (`ssi_`)**: Dynamic key-value settings across `general`, `branding`, `seo`, `social`, `contact`, `public`, `database`, `security`, `notifications`, and `features` groups with typed parsing (`string`, `integer`, `boolean`, `json`), Fernet encryption (`enc_v1:`) for `is_secret=True` entries, and `is_public=True` opt-in to expose future non-secret variables automatically inside `/api/v1/public/site-bootstrap/` (`is_secret=True` and `is_public=True` together are rejected). `GET /api/v1/settings/items/` supports `?is_public=true|false` filtering.
- **`DatabaseBackupLog` (`dbb_`)**: Audit log for all exports, restores, clones, and CLI operations (`mask_database_url()` strips credentials so passwords are never stored).

---

## 4. Branding, Theme, Public Snapshot & Next.js SSR Cache (`site-bootstrap`)

To prevent browser-side API waterfalls and color/logo/font flash (FOUC) on Vercel/multi-server deployments, public configuration and `home-summary` metrics flow through a **single cached SSR bootstrap payload**:

1. **Unified Backend Endpoint**: `GET /api/v1/public/site-bootstrap/` (`PublicSiteBootstrapView`, unauthenticated, whitelisted by `/api/v1/public/`) returns `{ schema_version, updated_at, snapshot_updated_at, site, theme, home_summary, public_variables }`.
   - `logo_url`, `dark_logo_url`, and `favicon_url` support `http(s)://`, local `/...`, and `$bucket_path/<relative-path>` templates (resolved dynamically via `common_bucket_path`).
   - `theme_config` stores 18 semantic color tokens per mode (`light` & `dark`: `primary`, `primary_foreground`, `secondary`, `secondary_surface`, `secondary_foreground`, `background`, `foreground`, `card`, `card_foreground`, `border`, `muted`, `muted_foreground`, `accent`, `accent_foreground`, `success`, `warning`, `error`, `info`) plus CSS `radius`, strictly validated against hex/radius injection. Both backend (`normalize_theme_config`) and frontend (`siteTheme.js`) enforce WCAG contrast safety so unreadable pairs (e.g. `#ffffff` on `#f9fafb`) are rejected on save (`HTTP 400`) and auto-repaired at read/render time. `Button.module.css` uses `--primary-foreground`, `--destructive-foreground`, and `--success-foreground` instead of hardcoded white.
   - `home_summary` reads from `GlobalSystemSetting.public_home_summary_cache` (auto-populated once if empty and refreshed whenever global settings or `is_public` items are saved, or via `POST /api/v1/settings/public-cache/refresh/`).
   - `public_variables` automatically includes every active non-secret `SystemSettingItem` with `is_public=True`, enabling arbitrary future variables (`contact_phone`, `contact_address`, `business_hours`, feature flags, etc.) with zero migrations or extra API endpoints.
   - `GET /api/v1/public/home-summary/` remains available for backward compatibility.
2. **Next.js Server Cache & Zero-Flash Injection (`Life_hub_frontend`)**:
   - `src/app/layout.jsx` is an async Server Component that reads `getSiteBootstrap()` (`src/lib/siteBootstrap.server.js`, tagged `"site-bootstrap"` with 4s timeout fallback to `DEFAULT_SITE_BOOTSTRAP` / `globals.css`), generates dynamic `<title>`/`favicon` via `generateMetadata()` (using `inferIconMimeType()` and falling back to `public/default-favicon.ico`; `src/app/favicon.ico` is intentionally absent so Next.js does not prepend its static triangle icon), attaches preloaded font variables (`src/lib/siteFonts.js` — only defaults `Assistant` and `Instrument Serif` preload eagerly), and injects validated `:root` and `.dark` CSS custom properties (`<style id="site-theme-overrides">` via `src/lib/siteTheme.js`).
   - `src/components/Application/ClientProviders.jsx` wraps `SiteSettingsProvider` (`src/context/SiteSettingsContext.jsx`), exposing `useSiteSettings()`, `usePublicHomeSummary()`, `useSiteVariable()`, and `applyBootstrapPreview()` for instant dashboard live preview (updating `<style>` and `document.title`; favicon `<link>` tags are intentionally left to Next.js `router.refresh()` / React 19 reconciliation rather than manual DOM removal to avoid `removeChild` crashes).
   - Public pages (`/`, `/about`, `/locations`, `/services`, `/contact`), public `Header`/`Footer`, and dashboard `Header` (`src/components/dashboard/Header.jsx` + `src/styles/dashboard/Header.module.css`, which mirrors public `Header` by switching `logo_url` and `dark_logo_url` via `:global(.dark)` CSS with single-logo fallback) read exclusively from `SiteSettingsContext` with **zero client API calls** to `home-summary/`.
3. **On-Demand Revalidation Webhook (`POST /api/revalidate-settings`)**:
   - Secured via constant-time `crypto.timingSafeEqual` check against `x-revalidate-secret` (returns `503` if `REVALIDATE_SECRET` is unset, `401` on mismatch).
   - Calls `revalidateTag("site-bootstrap", { expire: 0 })` (or `"max"` when `mode: "swr"`), `revalidatePath("/", "layout")`, and immediately warms the Data Cache (`warmSiteBootstrapCache()`).
4. **Dedicated `Project Variables` Module (`/dashboard/settings/variables`) & Bulk API**:
   - Canonical registry `Life_hub/system_settings/constants.py` (`PROJECT_VARIABLE_DEFINITIONS`) seeded via `0009_seed_project_variables.py` covers:
     - **SEO, Meta & Open Graph**: `meta_title`, `meta_title_template`, `meta_description`, `meta_keywords`, `meta_author`, `canonical_base_url`, `robots_index`, `robots_follow`, `og_title`, `og_description`, `og_image_url` (`$bucket_path/...` auto-resolved), `og_type`, `og_locale`, `og_site_name`, `twitter_card`, `twitter_site`, `twitter_creator`, `google_site_verification`, `google_analytics_id`.
     - **Footer & Social Share URLs**: `social_facebook_url`, `social_twitter_url`, `social_instagram_url`, `social_linkedin_url`, `social_youtube_url`, `social_github_url`, `social_whatsapp_url`, `footer_description`, `copyright_text` (`{year}` / `{site_name}` tokens).
     - **Footer Contact Us Details**: `contact_address`, `contact_city`, `contact_phone`, `business_hours`, `support_response_sla` (paired with `support_email` and `contact_email`).
     - **Branding Extra**: `theme_color` (mobile browser chrome via Next.js `generateViewport()`).
     - **Notification Snackbar Settings** (group `notifications`, zero migrations required): `snackbar_position`, `snackbar_duration_ms`, `snackbar_force_global_duration`, `snackbar_min_width`, `snackbar_max_width`, `snackbar_min_height`, `snackbar_border_radius`, `snackbar_offset_px`, `snackbar_show_close_button`, `snackbar_show_countdown`, `snackbar_show_progress_bar`, `snackbar_show_left_strip`, `snackbar_show_icon`, `snackbar_pause_on_hover`, and 7 optional color overrides (`snackbar_bg_color`, `snackbar_text_color`, `snackbar_muted_text_color`, `snackbar_success_color`, `snackbar_error_color`, `snackbar_warning_color`, `snackbar_info_color` — blank inherits `globals.css` theme tokens). `validate_project_variable_value()` validates `kind="integer"` bounds and enforces `snackbar_min_width <= snackbar_max_width`.
     - **Scheduled Updates, Offers, Announcements & Maintenance** (group `public`, zero migrations required): `update_*`, `offer_*` (with `offer_code`), `announcement_*`, and `maintenance_*` (`maintenance_title`, `maintenance_display_mode`, `maintenance_start_at`, `maintenance_end_at`, `maintenance_show_before_start`, `maintenance_show_timer`, `maintenance_allow_dashboard_access`, colors) paired with `GlobalSystemSetting.maintenance_mode`/`maintenance_message` in `ProjectVariablesUpdateSerializer`. Each channel also includes `{prefix}_show_timer` to show/hide the visible schedule time pill while auto start/end scheduling remains active. `validate_project_variable_value()` validates `kind="datetime"` (normalized to UTC ISO-8601 `...Z`) and `kind="link_url"`, enforcing `end_at > start_at` across all 4 channels.
   - `GET/PUT /api/v1/settings/project-variables/` (`ProjectVariablesView`) atomically updates `GlobalSystemSetting` branding/theme fields and bulk-upserts all provided `variables` inside `transaction.atomic()`, then refreshes `public_home_summary_cache` and triggers Next.js revalidation once **after commit**.
   - `/dashboard/settings/general` stays focused exclusively on user registration/social login access controls and backup defaults (no duplicated branding name/tagline/`$bucket_path`, contact emails, maintenance fields, or custom-items table; `PUT /api/v1/settings/config/` runs with `partial=True`).
   - `/dashboard/settings/variables` is the single unified CRUD table for **all** `SystemSettingItem` records (public SSR bootstrap variables **and** internal/secret items across all 10 groups, with a **Visibility** filter: `All Variables`, `Public (SSR Bootstrap)`, `Internal / Secret`).
5. **Environment Variables**:
   - Backend (`Life_hub/.env` / host env): `FRONTEND_REVALIDATE_URL` (comma-separated URLs allowed, e.g. `http://127.0.0.1:3000/api/revalidate-settings` or `https://lifehub-teal.vercel.app/api/revalidate-settings`), `FRONTEND_REVALIDATE_SECRET`. `life_hub/settings.py` loads `BASE_DIR / ".env"` with `override=False` so `.env` works regardless of CWD or `StatReloader` reloads while host/production env vars always take precedence.
   - Frontend (`Life_hub_frontend/.env.local` / Vercel env): `REVALIDATE_SECRET` (must match `FRONTEND_REVALIDATE_SECRET`), optional `API_INTERNAL_URL` (defaults to `NEXT_PUBLIC_API_BASE_URL`).
5. **Migrations**: Applied `0007_globalsystemsetting_dark_logo_url_and_more`, `0008_alter_systemsettingitem_group`, and `0009_seed_project_variables`.
6. **Single-Call Save + Asset Upload (`PUT /api/v1/settings/project-variables/`)**: Accepts both JSON and `multipart/form-data` (`logo_file`, `dark_logo_file`, `favicon_file`, `og_image_file` + JSON-encoded `theme_config`/`variables`). Validates all files (`<= 5 MB`, safe extensions, Pillow raster integrity, SVG script blocking) and serializer fields **before** uploading to Cloudinary (`lifehub/branding/<asset_type>`), saving everything in one request with zero orphaned uploads. `POST /api/v1/settings/assets/upload/` remains available for standalone use.
7. **Separate Setting Module Pages with Live Previews & Cropper**:
   - `/dashboard/settings` now lists 9 dedicated module rows: **General Settings**, **Branding & Theme** (`/branding`), **SEO, Meta & Open Graph** (`/seo`), **Footer & Social Links** (`/social`), **Contact Us Details** (`/contact`), **Notification Snackbar** (`/notifications`), **Updates, Offers, Announcements & Maintenance** (`/notices`), **Variables & SSR Cache** (`/variables`), and **Database Backup & Migration** (`/database`).
   - `SnackbarLivePreview.jsx` + `src/lib/snackbarConfig.js` + `SnackbarContext.jsx` + `GlobalSnackbarRenderer.jsx` + `SnackBar.jsx` apply global notification settings directly from SSR `site-bootstrap` with pause-on-hover, live draft preview, and **Test Real Toast**.
   - `SiteNoticesHost.jsx` + `SiteNotices.module.css` + `src/lib/siteNotices.js` + `SiteNoticesLivePreview.jsx` render active scheduled banners and the full-page **503 Maintenance** screen (split-card layout mirroring `PageNotFound` 404 with floating icon, schedule pill, and `Try Again` / `Contact Support` / `Admin Login` actions) directly in SSR HTML with **zero flash** using `serverNowMs` from `RootLayout` plus an inline pre-paint guard script (`buildMaintenanceGuardScript`) and `html[data-maintenance-active="true"] [data-site-content="true"]` CSS rule for future scheduled windows. `/dashboard/settings/notices` protects admins with `useConfirm()` confirmations when selecting `full_page`, turning off `maintenance_allow_dashboard_access`, or saving a full lockout.
   - Shared `SettingsAssetField.jsx` wraps `SquareImageUpload.jsx` (`layout="dropzone"` horizontal drag-and-drop bar with `helperText`/`buttonText`, `outputFormat="auto"`, `cropTitle`, `aspectOptions`, and SVG/ICO crop bypass) with aligned **Upload & Crop** (staged locally with live preview and `"uploads on Save"` badge — zero API call until Save!) vs **Manual URL / `$bucket_path`** tabs, surface-labeled preview stage (`Light BG` / `Dark BG` / `1200×630` + rounded favicon frame), broken-image fallback, and single-line footer with truncated URL + `Clear` button.
   - Dedicated live preview sandboxes mirror real site surfaces: `BrandingLivePreview.jsx` (browser tab favicon + theme color, light/dark toggle, navbar logo, fonts, radius, card/input/buttons/status pills), `SeoLivePreview.jsx` (Google SERP snippet, robots badges, OG banner, X/Twitter `summary_large_image` vs `summary` card), `FooterSocialLivePreview.jsx` (light/dark footer matching `Footer.jsx`), and `ContactUsLivePreview.jsx` (`/contact` hero banner + 3 contact cards + hours/SLA).
