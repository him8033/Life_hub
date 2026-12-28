# Storage Provider Connectivity Guide (Start to End)

This guide covers end-to-end credential setup, free-tier notes, permission modes, and connection testing for every cloud storage provider supported in **Life Hub Storage Hub** (`/dashboard/storage/instances`).

All guides below are also stored directly in PostgreSQL inside `storage_provider.setup_guide` (`StorageProvider` model) and rendered interactively inside the **Connect Instance** modal and **Security & Backups** page.

---

## 1. Google Drive (Personal 15 GB & Service Account)
- **Console URL:** https://console.cloud.google.com/
- **Free Tier:** 15 GB personal Google Drive + Drive API Standard Tier (**no credit card / billing required**)
- **Recommended Mode:** `read_only` (for personal 15 GB Drive)
- **Adapter Code:** `gdrive`

### Steps
1. **Create a Google Cloud Project**: Sign in to Google Cloud Console and create/select a project (no billing account needed).
2. **Enable Google Drive API**: Go to **APIs & Services → Library**, search for **Google Drive API**, and click **Enable**.
3. **Create a Service Account & JSON Key**:
   - Go to **IAM & Admin → Service Accounts → Create Service Account** (e.g., `lifehub-drive-reader`).
   - Open the created Service Account → **Keys** tab → **Add Key → Create new key → JSON** and download the `.json` file.
4. **Create & Share Your Google Drive Folder**:
   - Open [drive.google.com](https://drive.google.com/), create a folder (e.g., `LifeHub_TravelSpots`), and copy its **Folder ID** from the URL (`https://drive.google.com/drive/folders/<FOLDER_ID>`).
   - Click **Share** → add the Service Account's `client_email` (`...@...iam.gserviceaccount.com`) with **Viewer** permission (or **Editor** for Workspace Shared Drives).
   - Under **General access**, set **Anyone with the link → Viewer** so public `<img>` links (`https://lh3.googleusercontent.com/d/<FILE_ID>`) load in user browsers.
5. **Connect & Test in Life Hub**:
   - Select **Google Drive**, set Mode to **`Read Only`** (for manual uploads on personal 15 GB Drive), paste `folder_id` and the entire `service_account_json`, save, and click **Test Connection**.

> **Important Personal Drive Rule:** Google assigns 0 bytes quota to Service Accounts on personal My Drive accounts, causing automated API uploads to fail with `storageQuotaExceeded`. Upload files manually via drive.google.com / Google Drive for Desktop and use `Read Only` mode.

#### Incremental TravelSpot Image Syncing (`travelhub/travelspots/<travelspot_id>/spot_images`)
1. Upload images manually inside `LifeHub_TravelSpots/travelhub/travelspots/<travelspot_id>/spot_images/` (plus optional `metadata.json`). Point the Storage Instance `folder_id` at `LifeHub_TravelSpots` (or directly at `travelspots`).
2. Run **Sync Drive Images** from `/dashboard/travelspots` (global sync), **Sync from Google Drive** inside a spot's Step 4 Gallery, or CLI:
   ```bash
   python manage.py sync_travelspot_drive_images --mode missing --limit 100              # fast chunked scan for remaining spots
   python manage.py sync_travelspot_drive_images --mode full --limit 100 --offset 0      # incremental rescan chunk by chunk
   ```
   Choose **Chunk Size** (`10`, `25`, `100`, `250`, `500`, or `All`) in `/dashboard/travelspots` → **Sync Drive Images** to avoid multi-minute timeouts, then click **Continue Batch** to resume. Existing synced files `(instance, remote_file_key)` and `is_primary` selections are preserved automatically across multi-day uploads.

---

## 2. Cloudflare R2 (Zero Egress S3-Compatible)
- **Console URL:** https://dash.cloudflare.com/
- **Free Tier:** 10 GB/month storage + **Unlimited Free Egress Bandwidth**
- **Recommended Mode:** `read_write`
- **Adapter Code:** `s3`

### Steps
1. Open Cloudflare Dashboard → **R2 Object Storage → Create Bucket**.
2. Open Bucket **Settings → Public Access**: attach a Custom Domain (`https://cdn.yourdomain.com`) or enable the managed `r2.dev` subdomain; copy it as `public_domain`.
3. Open **R2 Overview → Manage R2 API Tokens → Create API Token**:
   - Grant **Object Read & Write** scoped to your bucket.
   - Copy **Access Key ID**, **Secret Access Key**, and S3 **Endpoint URL** (`https://<account_id>.r2.cloudflarestorage.com`).
4. In Life Hub, enter `endpoint_url`, `bucket_name`, `access_key`, `secret_key`, `public_domain`, and set `region` to `auto`. Save and click **Test Connection**.

---

## 3. AWS S3
- **Console URL:** https://s3.console.aws.amazon.com/
- **Free Tier:** 5 GB standard S3 storage (12-month AWS Free Tier)
- **Recommended Mode:** `read_write`
- **Adapter Code:** `s3`

### Steps
1. In AWS S3 Console, click **Create Bucket** and pick your region (e.g., `ap-south-1`).
2. In **IAM → Users → Create User**, attach a scoped inline policy with `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`, and `s3:ListBucket` on `arn:aws:s3:::<bucket_name>` and `arn:aws:s3:::<bucket_name>/*`.
3. Under **Security Credentials → Create Access Key**, generate and copy `access_key` and `secret_key`.
4. For public CDN serving, set bucket read policy or CloudFront URL in `public_domain`. For private buckets, uncheck **Public CDN Read Access** in Life Hub to serve expiring pre-signed URLs.
5. Leave `endpoint_url` blank for standard AWS S3, enter `bucket_name`, `region`, `access_key`, `secret_key`, save, and click **Test Connection**.

---

## 4. Supabase Storage
- **Console URL:** https://supabase.com/dashboard
- **Free Tier:** 1 GB storage + 2 GB bandwidth/month
- **Recommended Mode:** `read_write`
- **Adapter Code:** `supabase`

### Steps
1. Open your Supabase project → **Storage → New Bucket**, set a bucket name (case-sensitive, e.g., `LifeHub`), and toggle **Public Bucket** ON for fast direct public image URLs (or OFF for private signed URLs).
2. Open **Left Sidebar → Project Settings (⚙️) → Data API / API Keys** *(not Storage → Settings "URL Signing Keys" or "Access keys", which cause `Invalid Compact JWS`)* and copy:
   - **Project URL** (`https://<project-ref>.supabase.co` — **NOT** the `.storage.supabase.co/storage/v1/s3` S3 endpoint, though Life Hub auto-normalizes `.storage.supabase.co` if pasted)
   - **Secret key** (`sb_secret_...`) or **Legacy `service_role` JWT** (`eyJ...`) — **do not** paste S3 Access Keys, URL Signing Keys (`HS512`/`ES256` UUIDs), or `anon`/`sb_publishable_` keys.
3. Enter `supabase_url`, `bucket_name`, and `service_role_key` in Life Hub (encrypted at rest via Fernet). Match **Public CDN Read Access** to your bucket setting, save, and click **Test Connection**.
   *(Alternatively, if using Supabase S3 Access Keys from Storage → Settings, select **AWS S3**, enter `endpoint_url = https://<ref>.storage.supabase.co/storage/v1/s3`, `region`, `access_key`, `secret_key`, and `public_domain = https://<ref>.supabase.co/storage/v1/object/public/<BucketName>` — path-style addressing is enabled automatically.)*

---

## 5. Cloudinary
- **Console URL:** https://console.cloudinary.com/
- **Free Tier:** 25 monthly credits (storage + bandwidth + transformations)
- **Recommended Mode:** `read_write`
- **Adapter Code:** `cloudinary`

### Steps
1. Log in to Cloudinary Console → **Settings → Access Keys** (or Programmable Media Dashboard).
2. Copy **Cloud Name**, **API Key**, and **API Secret**.
3. Enter `cloud_name`, `api_key`, `api_secret`, and optional `folder` in Life Hub. Save and click **Test Connection**.
4. You can register multiple Cloudinary instances with distinct prefixes (`cld-1`, `cld-2`) and flip full ones to `Read Only` without breaking existing URLs.

---

## 6. Vimeo (Video Hosting)
- **Console URL:** https://developer.vimeo.com/apps
- **Free Tier:** Vimeo Free / Starter plans (TUS video uploads & embed player)
- **Recommended Mode:** `read_write`
- **Adapter Code:** `vimeo`

### Steps
1. Open **developer.vimeo.com/apps** and click **Create an app**.
2. Under **Generate an access token**, select **Authenticated (you)** and enable scopes: `public`, `private`, `create`, `edit`, `delete`, `upload`, `video_files`.
3. Copy the generated `access_token` (and optional `client_id` / `client_secret`).
4. In Life Hub, set **Allowed Extensions** to `mp4, mov, webm` so only videos route to Vimeo. Save and click **Test Connection**.

---

## 7. Backblaze B2
- **Console URL:** https://secure.backblaze.com/b2_buckets.htm
- **Free Tier:** 10 GB storage + free egress via Cloudflare Bandwidth Alliance
- **Recommended Mode:** `read_write`
- **Adapter Code:** `s3`

### Steps
1. Create a Bucket in Backblaze B2 Console and copy its S3 Endpoint (`https://s3.us-west-004.backblazeb2.com`) and region (`us-west-004`).
2. Go to **App Keys → Add a New Application Key**, scope it to your bucket (`Read and Write`), and copy `keyID` (`access_key`) and `applicationKey` (`secret_key`).
3. Enter all fields in Life Hub, save, and click **Test Connection**.

---

## 8. Local Disk (Development / Staging)
- **Recommended Mode:** `read_write`
- **Adapter Code:** `local`

### Steps
1. Specify a safe relative subfolder under `MEDIA_ROOT` (`base_dir`, default `storage_local`) and `public_base_url` (`/media/storage_local`).
2. Save and click **Test Connection** to confirm filesystem access.

---

## Troubleshooting Quick Checks
- **`403` or `401` on Test Connection**: Verify the API secret/JSON has no trailing whitespace or missing permissions (`ListBucket`, Drive folder share with `client_email`, Vimeo `upload` scope).
- **Secrets on Edit**: Masked placeholders (`••••1234`) preserve existing encrypted secrets automatically — only overwrite a secret field if rotating keys.
- **Manual Files, Folder Uploads & Bucket Sync**:
  - From `/dashboard/storage/instances` or `/dashboard/storage/assets`, click **Upload Files / Folder** to upload individual files, batches, or entire directory trees (preserving subfolder structure) straight into any active `Read & Write` instance (e.g., Supabase, R2, S3, Local Disk).
  - If you drag-and-drop files or folders directly inside the Supabase/S3/R2/Drive web console instead, click **Scan & Sync Manual Cloud Files** on the instance row (`POST /api/v1/storage/instances/<id>/sync/`) to register untracked files into `StorageAsset` idempotently.
- **Changing Database Setup Guides**: Guides are stored in `storage_provider.setup_guide` (`0004_populate_provider_setup_guides.py` / `0005_refresh_provider_setup_guides.py`) and editable via `PUT /api/v1/storage/providers/<storageprovider_id>/edit/`.
