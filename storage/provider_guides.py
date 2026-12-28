"""
Start-to-end connectivity and API credential setup guides for every StorageProvider.
Stored in `storage_provider.setup_guide` so admins see live onboarding steps directly in the UI.
"""

PROVIDER_SETUP_GUIDES = {
    "google_drive": {
        "console_url": "https://console.cloud.google.com/",
        "free_tier": "15 GB personal Google Drive + Drive API Standard Tier (no billing card required)",
        "recommended_mode": "read_only",
        "steps": [
            {
                "step": 1,
                "title": "Create a Google Cloud Project",
                "description": "Sign in to Google Cloud Console, click the project dropdown at the top, and create a new project (no billing account or card is required).",
            },
            {
                "step": 2,
                "title": "Enable Google Drive API",
                "description": "Navigate to APIs & Services -> Library, search for 'Google Drive API', and click Enable.",
            },
            {
                "step": 3,
                "title": "Create a Service Account & Download JSON Key",
                "description": "Go to IAM & Admin -> Service Accounts -> Create Service Account. Open the account -> Keys -> Add Key -> Create new key -> JSON and save the downloaded file.",
            },
            {
                "step": 4,
                "title": "Create & Share Your Google Drive Folder",
                "description": "In drive.google.com, create a folder and copy its ID from the URL (after /folders/). Share the folder with the Service Account's client_email (Viewer for read-only, Editor if using a Google Workspace Shared Drive). Set General Access to 'Anyone with the link -> Viewer' for public image rendering.",
            },
            {
                "step": 5,
                "title": "Connect & Test in Life Hub",
                "description": "Choose Operational Mode ('Read Only' for personal 15 GB Drive manual uploads), paste the Folder ID and the full Service Account JSON contents, save, and click Test Connection.",
            },
        ],
        "notes": [
            "Personal 15 GB Google Drive accounts enforce 0 bytes storage quota for Service Accounts, so automated API uploads fail with storageQuotaExceeded. Upload manually to your shared folder and keep Mode as 'Read Only'.",
            "Service Account JSON is encrypted with Fernet before saving to the database.",
        ],
    },
    "cloudflare_r2": {
        "console_url": "https://dash.cloudflare.com/",
        "free_tier": "10 GB/month storage + Unlimited Free Egress Bandwidth (0 egress fees)",
        "recommended_mode": "read_write",
        "steps": [
            {
                "step": 1,
                "title": "Open Cloudflare R2 & Create a Bucket",
                "description": "Log in to Cloudflare Dashboard -> R2 Object Storage -> Create Bucket. Choose automatic location and create your bucket.",
            },
            {
                "step": 2,
                "title": "Enable Public Access / Custom Domain",
                "description": "Open Bucket Settings -> Public Access. Either connect a custom domain (e.g., https://cdn.yourdomain.com) or enable the managed r2.dev subdomain, and copy the URL as Public Custom Domain.",
            },
            {
                "step": 3,
                "title": "Generate R2 S3 API Token",
                "description": "Go to R2 Overview -> Manage R2 API Tokens -> Create API Token. Grant 'Object Read & Write' permission scoped to your bucket, and copy Access Key ID, Secret Access Key, and the S3 Endpoint URL (https://<account_id>.r2.cloudflarestorage.com).",
            },
            {
                "step": 4,
                "title": "Connect & Test in Life Hub",
                "description": "Enter Endpoint URL, Bucket Name, Access Key ID, Secret Access Key, optional Public Custom Domain, and set Region to 'auto'. Save and click Test Connection.",
            },
        ],
        "notes": [
            "Cloudflare R2 has zero egress bandwidth fees, making it ideal as Priority #1 for public images and documents.",
        ],
    },
    "aws_s3": {
        "console_url": "https://s3.console.aws.amazon.com/",
        "free_tier": "AWS Free Tier (5 GB S3 standard storage for 12 months)",
        "recommended_mode": "read_write",
        "steps": [
            {
                "step": 1,
                "title": "Create an S3 Bucket",
                "description": "In AWS S3 Console, click Create Bucket, select your AWS Region (e.g., ap-south-1), and configure Object Ownership / Public Access or CloudFront CDN distribution.",
            },
            {
                "step": 2,
                "title": "Create a Scoped IAM User & Policy",
                "description": "Open IAM -> Users -> Create User. Attach an inline policy granting s3:PutObject, s3:GetObject, s3:DeleteObject, and s3:ListBucket on arn:aws:s3:::<bucket_name> and arn:aws:s3:::<bucket_name>/*.",
            },
            {
                "step": 3,
                "title": "Generate Access Key & Secret Key",
                "description": "Under the IAM user's Security Credentials tab, click Create Access Key -> Application running outside AWS, and copy the Access Key ID and Secret Access Key.",
            },
            {
                "step": 4,
                "title": "Configure Bucket Policy or Presigned Mode",
                "description": "For public reads, enable public read policy or attach CloudFront as Public Domain. For private files, uncheck 'Public CDN Read Access' in Life Hub so pre-signed S3 URLs are generated automatically.",
            },
            {
                "step": 5,
                "title": "Connect & Test in Life Hub",
                "description": "Enter Bucket Name, AWS Region, Access Key ID, Secret Access Key (leave Endpoint URL blank for standard AWS S3), save, and click Test Connection.",
            },
        ],
        "notes": [
            "Set Allowed Extensions (e.g., jpg, png, webp, pdf) if you want S3 reserved strictly for images and documents while routing videos to Vimeo.",
        ],
    },
    "supabase": {
        "console_url": "https://supabase.com/dashboard",
        "free_tier": "1 GB storage + 2 GB bandwidth/month on Supabase Free Plan",
        "recommended_mode": "read_write",
        "steps": [
            {
                "step": 1,
                "title": "Create a Storage Bucket in Supabase",
                "description": "Open your Supabase project -> Storage -> New Bucket. Enter a Bucket Name (case-sensitive, e.g., LifeHub) and toggle Public Bucket ON for fast direct public image URLs (or OFF for private signed URLs).",
            },
            {
                "step": 2,
                "title": "Copy Project URL & Secret / Service Role Key",
                "description": "Navigate to Project Settings -> Data API / API Keys. Copy the Project URL (https://<project-ref>.supabase.co — NOT the .storage.supabase.co/storage/v1/s3 endpoint) and either your Secret key (sb_secret_...) or Legacy service_role JWT (eyJ...). Do NOT paste S3 Access Keys or anon/publishable keys.",
            },
            {
                "step": 3,
                "title": "Connect & Test in Life Hub",
                "description": "Paste Supabase Project URL, Bucket Name, and Service Role / Secret Key (encrypted at rest on the backend). Set Public CDN Read Access to match your bucket's public toggle, save, and click Test Connection.",
            },
        ],
        "notes": [
            "Both Legacy service_role JWTs (eyJ...) and newer Supabase Secret keys (sb_secret_...) are supported automatically.",
            "Private Supabase buckets automatically generate expiring signed URLs via /storage/v1/object/sign/ when Public CDN Read Access is unchecked.",
        ],
    },
    "cloudinary": {
        "console_url": "https://console.cloudinary.com/",
        "free_tier": "25 Monthly Credits (shared across storage, bandwidth, and transformations)",
        "recommended_mode": "read_write",
        "steps": [
            {
                "step": 1,
                "title": "Locate Product Environment Credentials",
                "description": "Log in to Cloudinary Console -> Settings (gear icon) -> Access Keys (or Programmable Media Dashboard).",
            },
            {
                "step": 2,
                "title": "Copy Cloud Name, API Key & API Secret",
                "description": "Copy your Cloud Name, API Key, and reveal/copy your API Secret. Generate a dedicated API key pair if sharing multiple environments.",
            },
            {
                "step": 3,
                "title": "Connect & Test in Life Hub",
                "description": "Enter Cloud Name, API Key, API Secret, and an optional Base Folder (e.g., lifehub). Life Hub passes these encrypted credentials per call without mutating global config. Save and click Test Connection.",
            },
        ],
        "notes": [
            "You can connect multiple Cloudinary instances with distinct routing prefixes (e.g., cld-1, cld-2) and set older ones to 'Read Only' when approaching the 25-credit cap.",
        ],
    },
    "vimeo": {
        "console_url": "https://developer.vimeo.com/apps",
        "free_tier": "Vimeo Free / Starter plans (video hosting & adaptive player embeds)",
        "recommended_mode": "read_write",
        "steps": [
            {
                "step": 1,
                "title": "Create a Vimeo Developer App",
                "description": "Visit developer.vimeo.com/apps, click 'Create an app', enter an app name and description, and accept the API terms.",
            },
            {
                "step": 2,
                "title": "Request Upload Scope (if required) & Generate Token",
                "description": "In your app settings under 'Generate an access token', select Authenticated (you), check scopes: public, private, create, edit, delete, upload, and video_files, then click Generate.",
            },
            {
                "step": 3,
                "title": "Connect & Restrict Extensions to Video",
                "description": "Paste the Personal Access Token (and optional Client ID/Secret). Set Allowed Extensions to 'mp4, mov, webm' so only videos route to Vimeo. Save and click Test Connection.",
            },
        ],
        "notes": [
            "Vimeo free tiers do not expose raw MP4 download links for ZIP backup exports; Pro/Business accounts are required for raw file backups from Vimeo.",
        ],
    },
    "backblaze_b2": {
        "console_url": "https://secure.backblaze.com/b2_buckets.htm",
        "free_tier": "10 GB free storage + free egress up to 3x storage via Cloudflare CDN partnership",
        "recommended_mode": "read_write",
        "steps": [
            {
                "step": 1,
                "title": "Create a B2 Bucket & Note Endpoint",
                "description": "In Backblaze B2 Console -> Buckets -> Create a Bucket (Public or Private). Note the S3 Endpoint URL displayed on the bucket card (e.g., https://s3.us-west-004.backblazeb2.com) and the region.",
            },
            {
                "step": 2,
                "title": "Create an Application Key",
                "description": "Go to App Keys -> Add a New Application Key. Scope it to your bucket with Read and Write access, then copy the keyID and applicationKey immediately (shown once).",
            },
            {
                "step": 3,
                "title": "Connect & Test in Life Hub",
                "description": "Enter Endpoint URL, Bucket Name, Region, Key ID (Access Key), and Application Key (Secret Key). Save and click Test Connection.",
            },
        ],
        "notes": [
            "Uses the unified S3-compatible adapter with v4 signatures.",
        ],
    },
    "local_disk": {
        "console_url": "",
        "free_tier": "Bounded by local server/VPS disk capacity",
        "recommended_mode": "read_write",
        "steps": [
            {
                "step": 1,
                "title": "Choose a Local Subfolder Name",
                "description": "Specify a safe relative subfolder name (default: 'storage_local'). Files are stored safely inside Django's MEDIA_ROOT/<base_dir> with path traversal protection.",
            },
            {
                "step": 2,
                "title": "Set Public Base URL & Test",
                "description": "Set Public Base URL (default: '/media/storage_local'), save the instance, and click Test Connection to verify the folder is writable.",
            },
        ],
        "notes": [
            "Intended for local development, automated testing, or single-server deployments; avoid ephemeral container disks in cloud PaaS environments like Render.",
        ],
    },
}
