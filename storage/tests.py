import io
import json
import tempfile
import zipfile
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from account.models import Role, User, UserRole, UserStatus
from storage.adapters.base import StorageAdapterError, UploadResult
from storage.encryption import ENCRYPTION_PREFIX, decrypt_credentials, encrypt_credentials
from storage.models import (
    GlobalStorageConfig,
    StorageAsset,
    StorageBackup,
    StorageInstance,
    StorageMode,
    StorageProvider,
)
from storage.services import StorageBackupService, StorageService


# Valid 1x1 PNG header + chunks (minimal valid PNG magic signature)
VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

# Valid minimal PDF bytes
VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"

# Valid MP4 ftyp box header
VALID_MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 64)


class StorageHubTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.admin_role, _ = Role.objects.get_or_create(
            slug="admin", defaults={"name": "Admin", "is_active": True}
        )
        self.user_role, _ = Role.objects.get_or_create(
            slug="user", defaults={"name": "User", "is_active": True}
        )
        self.active_status, _ = UserStatus.objects.get_or_create(
            slug="active", defaults={"name": "Active", "is_active": True}
        )

        self.admin = User.objects.create_superuser(
            email="storage_admin@example.com",
            password="StrongPassword123!",
            first_name="Storage",
            last_name="Admin",
            tc=True,
        )
        self.admin.status = self.active_status
        self.admin.save()

        self.regular_user = User.objects.create_user(
            email="storage_user@example.com",
            password="StrongPassword123!",
            first_name="Regular",
            last_name="User",
            tc=True,
        )
        self.regular_user.status = self.active_status
        self.regular_user.save()
        UserRole.objects.get_or_create(user=self.regular_user, role=self.user_role)

        # Ensure seeded lookup records are available
        self.local_provider = StorageProvider.objects.get(slug="local_disk")
        self.s3_provider = StorageProvider.objects.get(slug="aws_s3")
        self.vimeo_provider = StorageProvider.objects.get(slug="vimeo")
        self.cloudinary_provider = StorageProvider.objects.get(slug="cloudinary")

        self.rw_mode = StorageMode.objects.get(slug="read_write")
        self.ro_mode = StorageMode.objects.get(slug="read_only")
        self.disabled_mode = StorageMode.objects.get(slug="disabled")

    def test_credentials_encryption_at_rest_and_masking(self):
        raw_creds = {
            "cloud_name": "lifehub-cloud",
            "api_key": "123456789012345",
            "api_secret": "super_secret_cloudinary_key_9876",
        }
        inst = StorageInstance(
            name="Encrypted Cloudinary",
            prefix="cld-enc",
            provider=self.cloudinary_provider,
            mode=self.rw_mode,
        )
        inst.set_credentials(raw_creds)
        inst.save()

        inst.refresh_from_db()
        self.assertTrue(inst.credentials_encrypted.startswith(ENCRYPTION_PREFIX))
        self.assertNotIn("super_secret_cloudinary_key_9876", inst.credentials_encrypted)
        self.assertNotIn("123456789012345", inst.credentials_encrypted)

        decrypted = decrypt_credentials(inst.credentials_encrypted)
        self.assertEqual(decrypted, raw_creds)

        masked = inst.get_masked_credentials()
        self.assertEqual(masked["cloud_name"], "lifehub-cloud")
        self.assertEqual(masked["api_secret"], "••••9876")
        self.assertEqual(masked["api_key"], "••••2345")

        # Direct plaintext storage must fail
        with self.assertRaises(ValueError):
            bad_inst = StorageInstance(
                name="Bad",
                prefix="bad-plain",
                provider=self.cloudinary_provider,
                mode=self.rw_mode,
                credentials_encrypted='{"api_secret": "plaintext"}',
            )
            bad_inst.save()

    def test_api_permissions_and_instance_crud_with_masked_secrets(self):
        # Unauthenticated rejected
        res_anon = self.client.get("/api/v1/storage/instances/")
        self.assertEqual(res_anon.status_code, 401)

        # Standard user rejected
        self.client.force_authenticate(user=self.regular_user)
        res_user = self.client.get("/api/v1/storage/instances/")
        self.assertEqual(res_user.status_code, 403)

        # Admin creates instance via API
        self.client.force_authenticate(user=self.admin)
        create_res = self.client.post(
            "/api/v1/storage/instances/create/",
            data={
                "name": "Primary R2",
                "prefix": "r2-primary",
                "provider_id": "cloudflare_r2",
                "mode_id": "read_write",
                "priority": 1,
                "allowed_extensions": ["jpg", "png", "pdf"],
                "credentials": {
                    "endpoint_url": "https://acct.r2.cloudflarestorage.com",
                    "bucket_name": "lifehub-bucket",
                    "access_key": "R2ACCESSKEY1234",
                    "secret_key": "R2SECRETKEY_ABCD9999",
                    "public_domain": "https://cdn.lifehub.test",
                },
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 201, create_res.content)
        payload = create_res.json()["data"]
        inst_id = payload["storageinstance_id"]
        self.assertEqual(payload["masked_credentials"]["bucket_name"], "lifehub-bucket")
        self.assertEqual(payload["masked_credentials"]["secret_key"], "••••9999")
        self.assertNotIn("R2SECRETKEY_ABCD9999", create_res.content.decode("utf-8"))

        # Edit priority and bucket while passing masked secret -> original secret must be preserved
        edit_res = self.client.put(
            f"/api/v1/storage/instances/{inst_id}/edit/",
            data={
                "priority": 2,
                "credentials": {
                    "endpoint_url": "https://acct.r2.cloudflarestorage.com",
                    "bucket_name": "lifehub-bucket-v2",
                    "access_key": "••••1234",
                    "secret_key": "••••9999",
                },
            },
            format="json",
        )
        self.assertEqual(edit_res.status_code, 200, edit_res.content)
        inst_obj = StorageInstance.objects.get(storageinstance_id=inst_id)
        self.assertEqual(inst_obj.priority, 2)
        creds = inst_obj.get_credentials()
        self.assertEqual(creds["bucket_name"], "lifehub-bucket-v2")
        self.assertEqual(creds["secret_key"], "R2SECRETKEY_ABCD9999")

    def test_security_validator_blocks_malicious_and_spoofed_files(self):
        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            inst = StorageInstance(
                name="Local Test",
                prefix="loc-sec",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=1,
            )
            inst.set_credentials({"base_dir": "sec_test"})
            inst.save()

            # 1. Blocked extension (.php, .exe)
            php_file = SimpleUploadedFile("shell.php", b"<?php system($_GET['c']); ?>", content_type="text/x-php")
            with self.assertRaises(ValidationError):
                StorageService.upload_file(php_file)

            # 2. Double extension attack (shell.php.jpg)
            double_ext = SimpleUploadedFile("shell.php.jpg", VALID_PNG_BYTES, content_type="image/jpeg")
            with self.assertRaises(ValidationError):
                StorageService.upload_file(double_ext)

            # 3. Spoofed Windows PE executable (MZ header) renamed to .jpg
            spoofed_exe = SimpleUploadedFile("avatar.jpg", b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 64, content_type="image/jpeg")
            with self.assertRaises(ValidationError):
                StorageService.upload_file(spoofed_exe)

            # 4. Embedded PHP script inside fake .png
            fake_png = SimpleUploadedFile("evil.png", b"<?php echo 'hacked'; ?>", content_type="image/png")
            with self.assertRaises(ValidationError):
                StorageService.upload_file(fake_png)

            # 5. Valid PNG succeeds
            ok_png = SimpleUploadedFile("photo.png", VALID_PNG_BYTES, content_type="image/png")
            asset = StorageService.upload_file(ok_png, entity_type="user_profile", entity_id="usr_1")
            self.assertEqual(asset.instance_prefix, "loc-sec")
            self.assertTrue(asset.remote_file_key.startswith("loc-sec/user_profile/ast_"))

            # 6. Browser compressed image named 'blob' with genuine image signature infers extension safely,
            #    while non-image 'blob' payloads or arbitrary extensionless filenames remain blocked
            ok_blob = SimpleUploadedFile("blob", VALID_PNG_BYTES, content_type="image/png")
            blob_asset = StorageService.upload_file(ok_blob, entity_type="travel_spot", entity_id="trv_blob")
            self.assertEqual(blob_asset.file_extension, "png")

            bad_blob = SimpleUploadedFile("blob", b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 64, content_type="image/jpeg")
            with self.assertRaises(ValidationError):
                StorageService.upload_file(bad_blob)

            no_ext = SimpleUploadedFile("payload", VALID_PNG_BYTES, content_type="image/png")
            with self.assertRaises(ValidationError):
                StorageService.upload_file(no_ext)

    def test_routing_by_file_type_mode_permissions_and_failover(self):
        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            # Instance 1: S3/Local only for images & pdf, priority 1
            inst_img = StorageInstance(
                name="Image & PDF Store",
                prefix="img-pdf",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=1,
                allowed_extensions=["png", "jpg", "pdf"],
            )
            inst_img.set_credentials({"base_dir": "img_pdf"})
            inst_img.save()

            # Instance 2: Vimeo only for videos, priority 1
            inst_vid = StorageInstance(
                name="Vimeo Video Store",
                prefix="vim-1",
                provider=self.vimeo_provider,
                mode=self.rw_mode,
                priority=1,
                allowed_extensions=["mp4", "mov"],
            )
            inst_vid.set_credentials({"access_token": "vimeo_tok_123"})
            inst_vid.save()

            # Upload PDF -> goes to img-pdf
            pdf_file = SimpleUploadedFile("resume.pdf", VALID_PDF_BYTES, content_type="application/pdf")
            pdf_asset = StorageService.upload_file(pdf_file, entity_type="resume", entity_id="res_1")
            self.assertEqual(pdf_asset.instance_prefix, "img-pdf")

            # Upload MP4 -> routed specifically to Vimeo
            mp4_file = SimpleUploadedFile("intro.mp4", VALID_MP4_BYTES, content_type="video/mp4")
            with patch(
                "storage.adapters.vimeo_storage.VimeoStorageAdapter.upload",
                return_value=UploadResult(
                    remote_key="/videos/999001",
                    public_url="https://player.vimeo.com/video/999001",
                    file_size_bytes=len(VALID_MP4_BYTES),
                    mime_type="video/mp4",
                    metadata={"player_embed_url": "https://player.vimeo.com/video/999001"},
                ),
            ):
                vid_asset = StorageService.upload_file(mp4_file, entity_type="travel_spot", entity_id="trv_1")
            self.assertEqual(vid_asset.instance_prefix, "vim-1")
            self.assertEqual(vid_asset.public_url, "https://player.vimeo.com/video/999001")

            # Switch img-pdf to READ_ONLY -> existing PDF URL still works, new PNG upload fails over to fallback!
            inst_img.mode = self.ro_mode
            inst_img.save()
            self.assertIsNotNone(StorageService.get_file_url(pdf_asset))

            # Add fallback local instance at priority 2
            inst_fallback = StorageInstance(
                name="Fallback Store",
                prefix="loc-fb",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=2,
                allowed_extensions=["png", "jpg"],
            )
            inst_fallback.set_credentials({"base_dir": "fallback"})
            inst_fallback.save()

            png2 = SimpleUploadedFile("spot.png", VALID_PNG_BYTES, content_type="image/png")
            png2_asset = StorageService.upload_file(png2, entity_type="travel_spot", entity_id="trv_2")
            self.assertEqual(png2_asset.instance_prefix, "loc-fb")

            # Switch img-pdf to DISABLED -> reads blocked (returns None)
            inst_img.mode = self.disabled_mode
            inst_img.save()
            self.assertIsNone(StorageService.get_file_url(pdf_asset))

            # Failover test: Priority 1 S3 instance raises StorageAdapterError -> seamlessly falls back to Priority 2 local!
            inst_s3_fail = StorageInstance(
                name="Failing S3",
                prefix="s3-fail",
                provider=self.s3_provider,
                mode=self.rw_mode,
                priority=1,
                allowed_extensions=["png"],
            )
            inst_s3_fail.set_credentials({"bucket_name": "b", "access_key": "a", "secret_key": "s", "region": "us-east-1"})
            inst_s3_fail.save()

            png3 = SimpleUploadedFile("failover.png", VALID_PNG_BYTES, content_type="image/png")
            with patch(
                "storage.adapters.s3_storage.S3StorageAdapter.upload",
                side_effect=StorageAdapterError("Simulated S3 outage"),
            ):
                failover_asset = StorageService.upload_file(png3, entity_type="travel_spot", entity_id="trv_3")
            self.assertEqual(failover_asset.instance_prefix, "loc-fb")

    def test_backup_zip_restore_migration_and_delete_warning(self):
        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            inst_a = StorageInstance(
                name="Instance A",
                prefix="inst-a",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=1,
            )
            inst_a.set_credentials({"base_dir": "inst_a"})
            inst_a.save()

            inst_b = StorageInstance(
                name="Instance B",
                prefix="inst-b",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=2,
            )
            inst_b.set_credentials({"base_dir": "inst_b"})
            inst_b.save()

            # Upload 2 files to Instance A
            f1 = SimpleUploadedFile("one.png", VALID_PNG_BYTES, content_type="image/png")
            f2 = SimpleUploadedFile("two.pdf", VALID_PDF_BYTES, content_type="application/pdf")
            a1 = StorageService.upload_file(f1, entity_type="travel_spot", entity_id="trv_10", instance_id=inst_a.storageinstance_id)
            a2 = StorageService.upload_file(f2, entity_type="resume", entity_id="res_10", instance_id=inst_a.storageinstance_id)

            self.client.force_authenticate(user=self.admin)

            # 1. Impact check & Delete protection (409 Conflict without force=true)
            del_blocked = self.client.delete(f"/api/v1/storage/instances/{inst_a.storageinstance_id}/delete/")
            self.assertEqual(del_blocked.status_code, 409)

            impact_res = self.client.get(f"/api/v1/storage/instances/{inst_a.storageinstance_id}/impact/")
            self.assertEqual(impact_res.status_code, 200)
            self.assertEqual(impact_res.json()["data"]["active_assets_count"], 2)

            # 2. Download full instance backup ZIP
            backup_res = self.client.get(f"/api/v1/storage/instances/{inst_a.storageinstance_id}/backup/")
            self.assertEqual(backup_res.status_code, 200)
            self.assertEqual(backup_res["Content-Type"], "application/zip")

            with zipfile.ZipFile(io.BytesIO(backup_res.content), "r") as zf:
                names = zf.namelist()
                self.assertIn("manifest.json", names)
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                self.assertEqual(manifest["total_files"], 2)

            # 3. Restore backup ZIP onto Instance B
            zip_upload = SimpleUploadedFile("backup.zip", backup_res.content, content_type="application/zip")
            restore_res = self.client.post(
                f"/api/v1/storage/instances/{inst_b.storageinstance_id}/restore/",
                data={"file": zip_upload},
                format="multipart",
            )
            self.assertEqual(restore_res.status_code, 200, restore_res.content)
            self.assertEqual(restore_res.json()["data"]["restored_count"], 2)
            inst_b.refresh_from_db()
            self.assertEqual(inst_b.files_count, 2)

            # 4. Migrate remaining active assets from Instance A to Instance B
            migrate_res = self.client.post(
                f"/api/v1/storage/instances/{inst_a.storageinstance_id}/migrate/",
                data={"target_instance_id": inst_b.storageinstance_id, "delete_source": True},
                format="json",
            )
            self.assertEqual(migrate_res.status_code, 200, migrate_res.content)
            self.assertEqual(migrate_res.json()["data"]["migrated_count"], 2)

            inst_a.refresh_from_db()
            inst_b.refresh_from_db()
            a1.refresh_from_db()
            self.assertEqual(inst_a.files_count, 0)
            self.assertEqual(inst_b.files_count, 4)
            self.assertEqual(a1.instance_prefix, "inst-b")

            # 5. Now Instance A has 0 active files and deletes cleanly without force=true!
            del_ok = self.client.delete(f"/api/v1/storage/instances/{inst_a.storageinstance_id}/delete/")
            self.assertEqual(del_ok.status_code, 200)
            self.assertFalse(StorageInstance.objects.filter(storageinstance_id=inst_a.storageinstance_id).exists())

    def test_assets_api_global_config_health_check_and_custom_provider_mode(self):
        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            self.client.force_authenticate(user=self.admin)

            # 1. Create custom provider and mode without migrations
            prov_res = self.client.post(
                "/api/v1/storage/providers/create/",
                data={
                    "name": "Custom Wasabi S3",
                    "slug": "wasabi_s3",
                    "adapter_code": "s3",
                    "supported_file_types": ["image", "document"],
                    "credential_fields": [
                        {"name": "bucket_name", "label": "Bucket", "type": "text", "secret": False, "required": True},
                        {"name": "access_key", "label": "Access Key", "type": "password", "secret": True, "required": True},
                        {"name": "secret_key", "label": "Secret Key", "type": "password", "secret": True, "required": True},
                    ],
                },
                format="json",
            )
            self.assertEqual(prov_res.status_code, 201, prov_res.content)

            mode_res = self.client.post(
                "/api/v1/storage/modes/create/",
                data={
                    "name": "Cold Archive",
                    "slug": "cold_archive",
                    "allow_uploads": False,
                    "allow_reads": True,
                    "badge_variant": "muted",
                },
                format="json",
            )
            self.assertEqual(mode_res.status_code, 201, mode_res.content)

            # 2. Create active local instance & test health check
            inst = StorageInstance(
                name="API Local",
                prefix="api-loc",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=1,
            )
            inst.set_credentials({"base_dir": "api_loc"})
            inst.save()

            test_res = self.client.post(f"/api/v1/storage/instances/{inst.storageinstance_id}/test/")
            self.assertEqual(test_res.status_code, 200, test_res.content)
            self.assertTrue(test_res.json()["data"]["healthy"])

            # 3. Upload asset via API, list, detail, download, and delete
            upload_file = SimpleUploadedFile("sample.png", VALID_PNG_BYTES, content_type="image/png")
            up_res = self.client.post(
                "/api/v1/storage/assets/upload/",
                data={
                    "file": upload_file,
                    "entity_type": "travel_spot",
                    "entity_id": "trv_api_1",
                    "instance_id": inst.storageinstance_id,
                },
                format="multipart",
            )
            self.assertEqual(up_res.status_code, 201, up_res.content)
            asset_id = up_res.json()["data"]["storageasset_id"]

            list_res = self.client.get("/api/v1/storage/assets/?entity_type=travel_spot")
            self.assertEqual(list_res.status_code, 200)
            self.assertEqual(len(list_res.json()["data"]["results"]), 1)

            dl_res = self.client.get(f"/api/v1/storage/assets/{asset_id}/download/")
            self.assertEqual(dl_res.status_code, 200)
            self.assertEqual(dl_res.content, VALID_PNG_BYTES)

            del_res = self.client.delete(f"/api/v1/storage/assets/{asset_id}/delete/")
            self.assertEqual(del_res.status_code, 200)
            self.assertFalse(StorageAsset.objects.filter(storageasset_id=asset_id).exists())

            # 4. Global Storage Config GET, overlap rejection, and PUT update
            cfg_get = self.client.get("/api/v1/storage/config/")
            self.assertEqual(cfg_get.status_code, 200)

            cfg_bad = self.client.put(
                "/api/v1/storage/config/",
                data={"allowed_extensions": ["jpg", "exe"], "blocked_extensions": ["exe"]},
                format="json",
            )
            self.assertEqual(cfg_bad.status_code, 400)

            cfg_ok = self.client.put(
                "/api/v1/storage/config/",
                data={
                    "allowed_extensions": ["jpg", "png", "pdf", "mp4"],
                    "blocked_extensions": ["exe", "php", "sh"],
                    "max_global_file_size_mb": 150,
                },
                format="json",
            )
            self.assertEqual(cfg_ok.status_code, 200, cfg_ok.content)
            self.assertEqual(cfg_ok.json()["data"]["max_global_file_size_mb"], 150)

    def test_provider_setup_guides_seeded_and_exposed_via_api(self):
        self.client.force_authenticate(user=self.admin)
        res = self.client.get("/api/v1/storage/providers/")
        self.assertEqual(res.status_code, 200)
        providers = res.json()["data"]
        self.assertGreaterEqual(len(providers), 8)

        by_slug = {p["slug"]: p for p in providers}
        expected_slugs = [
            "google_drive",
            "cloudflare_r2",
            "aws_s3",
            "supabase",
            "cloudinary",
            "vimeo",
            "backblaze_b2",
            "local_disk",
        ]
        for slug in expected_slugs:
            self.assertIn(slug, by_slug)
            guide = by_slug[slug].get("setup_guide", {})
            self.assertTrue(guide.get("free_tier"), f"{slug} missing free_tier")
            self.assertTrue(guide.get("steps"), f"{slug} missing setup steps")
            self.assertIn("step", guide["steps"][0])
            self.assertIn("title", guide["steps"][0])
            self.assertIn("description", guide["steps"][0])

        # Verify Google Drive recommends read_only mode for personal 15 GB Drive
        self.assertEqual(by_slug["google_drive"]["setup_guide"]["recommended_mode"], "read_only")

        # Update a provider's setup_guide via edit endpoint
        gdrive_id = by_slug["google_drive"]["storageprovider_id"]
        updated_guide = dict(by_slug["google_drive"]["setup_guide"])
        updated_guide["notes"] = ["Custom admin note added"]
        edit_res = self.client.put(
            f"/api/v1/storage/providers/{gdrive_id}/edit/",
            data={"setup_guide": updated_guide},
            format="json",
        )
        self.assertEqual(edit_res.status_code, 200, edit_res.content)
        self.assertEqual(
            edit_res.json()["data"]["setup_guide"]["notes"],
            ["Custom admin note added"],
        )

    def test_supabase_url_normalization_sb_secret_headers_and_errors(self):
        from unittest.mock import MagicMock
        from storage.adapters.supabase_storage import SupabaseStorageAdapter

        supabase_provider = StorageProvider.objects.get(slug="supabase")
        rw_mode = StorageMode.objects.get(slug="read_write")

        # 1. User mistakenly enters S3 compatibility endpoint URL + sb_secret_ key
        inst = StorageInstance(
            name="Supabase Spot Assets",
            prefix="supa-spots",
            provider=supabase_provider,
            mode=rw_mode,
            is_public=True,
        )
        inst.set_credentials(
            {
                "supabase_url": "https://iwaomwrnzjjkmvkjbsep.storage.supabase.co/storage/v1/s3",
                "bucket_name": "LifeHub",
                "service_role_key": "sb_secret_test_key_value",
            }
        )
        inst.save()

        adapter = SupabaseStorageAdapter()
        cfg = adapter._get_config(inst)
        self.assertEqual(cfg["supabase_url"], "https://iwaomwrnzjjkmvkjbsep.supabase.co")

        # sb_secret_ keys must only set apikey (no Authorization: Bearer JWT header)
        headers_secret = adapter._headers("sb_secret_test_key_value", "application/json")
        self.assertEqual(headers_secret["apikey"], "sb_secret_test_key_value")
        self.assertNotIn("Authorization", headers_secret)

        # Legacy service_role JWT sets both Authorization and apikey
        headers_jwt = adapter._headers("eyJhbGciOiJIUzI1NiJ9.payload.sig")
        self.assertEqual(headers_jwt["Authorization"], "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig")
        self.assertEqual(headers_jwt["apikey"], "eyJhbGciOiJIUzI1NiJ9.payload.sig")

        with patch("storage.adapters.supabase_storage.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.ok = True
            mock_resp.status_code = 200
            mock_get.return_value = mock_resp

            ok, msg = adapter.test_connection(inst)
            self.assertTrue(ok, msg)
            called_url = mock_get.call_args[0][0]
            self.assertEqual(
                called_url,
                "https://iwaomwrnzjjkmvkjbsep.supabase.co/storage/v1/bucket/LifeHub",
            )

        # 403 diagnostic clarifies S3 / wrong key format
        inst.set_credentials(
            {
                "supabase_url": "https://iwaomwrnzjjkmvkjbsep.supabase.co",
                "bucket_name": "LifeHub",
                "service_role_key": "sb_publishable_wrong_key",
            }
        )
        inst.save()
        with patch("storage.adapters.supabase_storage.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.ok = False
            mock_resp.status_code = 403
            mock_resp.json.return_value = {"message": "Forbidden"}
            mock_get.return_value = mock_resp

            ok, msg = adapter.test_connection(inst)
            self.assertFalse(ok)
            self.assertIn("publishable/anon key", msg)

        # HTTP 400 Invalid Compact JWS (UUID URL Signing Key or S3 key pasted instead of API key)
        inst.set_credentials(
            {
                "supabase_url": "https://iwaomwrnzjjkmvkjbsep.storage.supabase.co/storage/v1/s3",
                "bucket_name": "LifeHub",
                "service_role_key": "a28a1826-9ef9-43c2-aa08-b00b10719c85",
            }
        )
        inst.save()
        with patch("storage.adapters.supabase_storage.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.ok = False
            mock_resp.status_code = 400
            mock_resp.json.return_value = {"message": "Invalid Compact JWS"}
            mock_get.return_value = mock_resp

            ok, msg = adapter.test_connection(inst)
            self.assertFalse(ok)
            self.assertIn("Project Settings -> API Keys", msg)

        # Verify S3StorageAdapter forces path-style addressing for Supabase S3 endpoints
        from storage.adapters.s3_storage import S3StorageAdapter
        s3_provider = StorageProvider.objects.get(slug="aws_s3")
        s3_supa = StorageInstance(
            name="Supabase S3 Mode",
            prefix="supa-s3",
            provider=s3_provider,
            mode=rw_mode,
        )
        s3_supa.set_credentials(
            {
                "endpoint_url": "https://iwaomwrnzjjkmvkjbsep.storage.supabase.co/storage/v1/s3",
                "bucket_name": "LifeHub",
                "region": "ap-northeast-2",
                "access_key": "8a133807fbb620dbd31c1b217a6be705",
                "secret_key": "secret_value",
            }
        )
        s3_client = S3StorageAdapter()._get_client(s3_supa)
        self.assertEqual(s3_client.meta.config.s3.get("addressing_style"), "path")

    def test_batch_folder_upload_with_custom_paths_and_bucket_sync(self):
        from io import BytesIO
        from PIL import Image
        from unittest.mock import MagicMock
        import tempfile

        img_buf = BytesIO()
        Image.new("RGB", (32, 32), color=(40, 140, 220)).save(img_buf, format="JPEG")
        jpeg_bytes = img_buf.getvalue()

        local_provider = StorageProvider.objects.get(slug="local_disk")
        supa_provider = StorageProvider.objects.get(slug="supabase")
        rw_mode = StorageMode.objects.get(slug="read_write")

        with tempfile.TemporaryDirectory() as tmp_dir:
            with self.settings(MEDIA_ROOT=tmp_dir):
                local_inst = StorageInstance(
                    name="Local Manual Uploads",
                    prefix="loc-man",
                    provider=local_provider,
                    mode=rw_mode,
                    priority=1,
                    is_active=True,
                )
                local_inst.set_credentials({"base_dir": "manual_bucket"})
                local_inst.save()

                self.client.force_authenticate(user=self.admin)

                # 1. Batch folder upload with custom target_folder + relative_paths
                upload_res = self.client.post(
                    "/api/v1/storage/assets/upload/",
                    data={
                        "instance_id": local_inst.storageinstance_id,
                        "entity_type": "travel_spot",
                        "entity_id": "trv_batch",
                        "target_folder": "manual_import",
                        "preserve_folders": "true",
                        "files": [
                            SimpleUploadedFile("1.jpg", jpeg_bytes, content_type="image/jpeg"),
                            SimpleUploadedFile("2.jpg", jpeg_bytes, content_type="image/jpeg"),
                        ],
                        "relative_paths": [
                            "spot_folder/spot_images/1.jpg",
                            "spot_folder/spot_images/2.jpg",
                        ],
                    },
                    format="multipart",
                )
                self.assertEqual(upload_res.status_code, 201, upload_res.content)
                self.assertEqual(upload_res.json()["data"]["uploaded_count"], 2)
                keys = {a["remote_file_key"] for a in upload_res.json()["data"]["uploaded"]}
                self.assertEqual(
                    keys,
                    {
                        "manual_import/spot_folder/spot_images/1.jpg",
                        "manual_import/spot_folder/spot_images/2.jpg",
                    },
                )

                # Re-uploading same folder paths upserts cleanly without duplicate StorageAsset rows
                reupload = self.client.post(
                    "/api/v1/storage/assets/upload/",
                    data={
                        "instance_id": local_inst.storageinstance_id,
                        "entity_type": "travel_spot",
                        "entity_id": "trv_batch",
                        "target_folder": "manual_import",
                        "preserve_folders": "true",
                        "files": [SimpleUploadedFile("1.jpg", jpeg_bytes, content_type="image/jpeg")],
                        "relative_paths": ["spot_folder/spot_images/1.jpg"],
                    },
                    format="multipart",
                )
                self.assertEqual(reupload.status_code, 201)
                self.assertEqual(StorageAsset.objects.filter(instance=local_inst, status="ACTIVE").count(), 2)

        # 2. Supabase remote bucket listing + /sync/ endpoint (including recursive subfolders)
        supa_inst = StorageInstance(
            name="Supabase Bucket Sync",
            prefix="supa-sync",
            provider=supa_provider,
            mode=rw_mode,
            is_public=True,
        )
        supa_inst.set_credentials(
            {
                "supabase_url": "https://demo.supabase.co",
                "bucket_name": "LifeHub",
                "service_role_key": "sb_secret_test",
            }
        )
        supa_inst.save()

        def fake_supa_list(url, headers=None, json=None, timeout=30):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            pref = (json or {}).get("prefix", "")
            if pref == "banners":
                resp.json.return_value = [
                    {"id": None, "name": "hero", "metadata": None},
                    {"id": "skip", "name": ".emptyFolderPlaceholder", "metadata": {}},
                    {"id": "f1", "name": "cover.png", "metadata": {"size": 2048, "mimetype": "image/png"}},
                ]
            elif pref == "banners/hero":
                resp.json.return_value = [
                    {"id": "f2", "name": "slide1.jpg", "metadata": {"size": 4096, "mimetype": "image/jpeg"}},
                ]
            else:
                resp.json.return_value = []
            return resp

        with patch("storage.adapters.supabase_storage.requests.post", side_effect=fake_supa_list):
            dry_sync = self.client.post(
                f"/api/v1/storage/instances/{supa_inst.storageinstance_id}/sync/",
                data={"prefix": "banners", "dry_run": True},
                format="json",
            )
            self.assertEqual(dry_sync.status_code, 200, dry_sync.content)
            self.assertEqual(dry_sync.json()["data"]["added_count"], 2)
            self.assertEqual(StorageAsset.objects.filter(instance=supa_inst).count(), 0)

            real_sync = self.client.post(
                f"/api/v1/storage/instances/{supa_inst.storageinstance_id}/sync/",
                data={"prefix": "banners", "entity_type": "portfolio", "entity_id": "prf_1"},
                format="json",
            )
            self.assertEqual(real_sync.status_code, 200, real_sync.content)
            self.assertEqual(real_sync.json()["data"]["added_count"], 2)

            # Second sync skips already tracked objects
            resync = self.client.post(
                f"/api/v1/storage/instances/{supa_inst.storageinstance_id}/sync/",
                data={"prefix": "banners"},
                format="json",
            )
            self.assertEqual(resync.status_code, 200)
            self.assertEqual(resync.json()["data"]["added_count"], 0)
            self.assertEqual(resync.json()["data"]["skipped_count"], 2)

        # 3. Scoped instance batch upload rejects disallowed category with readable message (no raw ErrorDetail)
        supa_inst.category_scope = ["travel_spot"]
        supa_inst.save(update_fields=["category_scope"])
        bad_scope = self.client.post(
            "/api/v1/storage/assets/upload/",
            data={
                "instance_id": supa_inst.storageinstance_id,
                "entity_type": "general",
                "files": [SimpleUploadedFile("test.jpg", jpeg_bytes, content_type="image/jpeg")],
                "relative_paths": ["test.jpg"],
            },
            format="multipart",
        )
        self.assertEqual(bad_scope.status_code, 400)
        self.assertIn("outside allowed category scopes (travel_spot)", bad_scope.json()["message"])
        self.assertNotIn("ErrorDetail", bad_scope.json()["message"])

    def test_runtime_public_base_url_swaps_and_zero_sync_instance_reassign(self):
        from io import BytesIO
        from PIL import Image
        from storage.serializers.storage_crud import StorageAssetSerializer
        from storage.url_helper import sanitize_relative_storage_key, validate_public_base_url

        img_buf = BytesIO()
        Image.new("RGB", (24, 24), color=(10, 180, 90)).save(img_buf, format="JPEG")
        jpeg_bytes = img_buf.getvalue()

        supa_provider = StorageProvider.objects.get(slug="supabase")
        r2_provider = StorageProvider.objects.get(slug="cloudflare_r2")
        rw_mode = StorageMode.objects.get(slug="read_write")

        supa_inst = StorageInstance(
            name="Old Supabase Bucket",
            prefix="supa-old",
            provider=supa_provider,
            mode=rw_mode,
            priority=1,
            is_active=True,
            is_public=True,
        )
        supa_inst.set_credentials(
            {
                "supabase_url": "https://oldproj.supabase.co",
                "bucket_name": "LifeHub",
                "service_role_key": "sb_secret_old",
            }
        )
        supa_inst.save()
        self.assertEqual(
            supa_inst.public_base_url,
            "https://oldproj.supabase.co/storage/v1/object/public/LifeHub",
        )

        # Register asset with ONLY relative folder path (path-based instances keep DB public_url empty)
        with patch(
            "storage.adapters.supabase_storage.SupabaseStorageAdapter.upload",
            return_value=UploadResult(
                remote_key="travelhub/travelspots/spt_10/spot_images/hero.jpg",
                public_url="https://oldproj.supabase.co/storage/v1/object/public/LifeHub/travelhub/travelspots/spt_10/spot_images/hero.jpg",
                file_size_bytes=len(jpeg_bytes),
                mime_type="image/jpeg",
            ),
        ):
            asset = StorageService.upload_entity_asset(
                SimpleUploadedFile("hero.jpg", jpeg_bytes, content_type="image/jpeg"),
                entity_type="travel_spot",
                entity_id="spt_10",
                target_folder="travelhub/travelspots/spt_10/spot_images",
                unique_filename=False,
            )

        self.assertEqual(asset.public_url, "")
        self.assertEqual(
            StorageService.get_file_url(asset),
            "https://oldproj.supabase.co/storage/v1/object/public/LifeHub/travelhub/travelspots/spt_10/spot_images/hero.jpg",
        )

        # 1. Updating Supabase credentials in-place immediately updates runtime URLs (zero re-sync)
        self.client.force_authenticate(user=self.admin)
        edit_res = self.client.put(
            f"/api/v1/storage/instances/{supa_inst.storageinstance_id}/edit/",
            data={
                "credentials": {
                    "supabase_url": "https://newproj.supabase.co",
                    "bucket_name": "LifeHubV2",
                    "service_role_key": "sb_secret_new",
                }
            },
            format="json",
        )
        self.assertEqual(edit_res.status_code, 200, edit_res.content)
        asset = StorageAsset.objects.select_related("instance", "instance__provider", "instance__mode").get(pk=asset.pk)
        self.assertEqual(
            StorageService.get_file_url(asset),
            "https://newproj.supabase.co/storage/v1/object/public/LifeHubV2/travelhub/travelspots/spt_10/spot_images/hero.jpg",
        )
        self.assertEqual(
            StorageAssetSerializer(asset).data["public_url"],
            "https://newproj.supabase.co/storage/v1/object/public/LifeHubV2/travelhub/travelspots/spt_10/spot_images/hero.jpg",
        )

        # 2. Private bucket hides public_base_url from public_url serializer field
        supa_inst.is_public = False
        supa_inst.save(update_fields=["is_public"])
        asset.refresh_from_db()
        self.assertEqual(StorageAssetSerializer(asset).data["public_url"], "")
        supa_inst.is_public = True
        supa_inst.save(update_fields=["is_public"])

        # 3. Reassign assets zero-sync to a new R2 CDN instance
        r2_inst = StorageInstance(
            name="R2 CDN",
            prefix="r2-cdn",
            provider=r2_provider,
            mode=rw_mode,
            priority=2,
            is_active=True,
            is_public=True,
        )
        r2_inst.set_credentials(
            {
                "endpoint_url": "https://acct.r2.cloudflarestorage.com",
                "bucket_name": "lifehub",
                "access_key": "R2AK",
                "secret_key": "R2SK",
                "public_domain": "https://cdn.lifehub.test",
            }
        )
        r2_inst.save()

        reassign_res = self.client.post(
            f"/api/v1/storage/instances/{supa_inst.storageinstance_id}/reassign-assets/",
            data={"target_instance_id": r2_inst.storageinstance_id},
            format="json",
        )
        self.assertEqual(reassign_res.status_code, 200, reassign_res.content)
        self.assertEqual(reassign_res.json()["data"]["reassigned_count"], 1)

        asset = StorageAsset.objects.select_related("instance", "instance__provider", "instance__mode").get(pk=asset.pk)
        self.assertEqual(asset.instance_id, r2_inst.id)
        self.assertEqual(
            StorageService.get_file_url(asset),
            "https://cdn.lifehub.test/travelhub/travelspots/spt_10/spot_images/hero.jpg",
        )

        # 4. Security validation checks
        with self.assertRaises(ValueError):
            validate_public_base_url("javascript:alert(1)")
        with self.assertRaises(ValueError):
            validate_public_base_url("https://cdn.test/../secret")
        with self.assertRaises(ValueError):
            sanitize_relative_storage_key("../../etc/passwd")
        with self.assertRaises(ValueError):
            sanitize_relative_storage_key("https://evil.test/a.jpg")

    def test_priority_failover_with_non_adapter_errors_and_unique_entity_keys(self):
        from io import BytesIO
        from PIL import Image

        img_buf = BytesIO()
        Image.new("RGB", (24, 24), color=(150, 80, 40)).save(img_buf, format="JPEG")
        jpeg_bytes = img_buf.getvalue()

        supa_provider = StorageProvider.objects.get(slug="supabase")
        s3_provider = StorageProvider.objects.get(slug="aws_s3")
        rw_mode = StorageMode.objects.get(slug="read_write")

        # Priority 1: Supabase instance with broken credentials / simulated stream-consuming crash
        p1 = StorageInstance(
            name="Primary Broken Creds",
            prefix="supa-p1-bad",
            provider=supa_provider,
            mode=rw_mode,
            priority=1,
            is_active=True,
            is_public=True,
        )
        p1.set_credentials(
            {
                "supabase_url": "https://broken.supabase.co",
                "bucket_name": "LifeHub",
                "service_role_key": "sb_secret_broken",
            }
        )
        p1.save()

        # Priority 2: Local fallback instance
        local_p2 = StorageInstance(
            name="Secondary Local Fallback",
            prefix="loc-p2-fb",
            provider=self.local_provider,
            mode=rw_mode,
            priority=2,
            is_active=True,
            is_public=True,
        )
        local_p2.set_credentials({"base_dir": "failover_p2"})
        local_p2.save()

        # Priority 3: S3 instance also configured
        p3 = StorageInstance(
            name="Tertiary S3",
            prefix="s3-p3",
            provider=s3_provider,
            mode=rw_mode,
            priority=3,
            is_active=True,
            is_public=True,
        )
        p3.set_credentials({"bucket_name": "b3", "access_key": "ak", "secret_key": "sk", "region": "us-east-1"})
        p3.save()

        def consume_stream_then_fail(file_obj, instance, remote_path, content_type=None):
            file_obj.read()
            file_obj.close()
            raise RuntimeError("Simulated unexpected SDK failure on Priority 1")

        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            with patch(
                "storage.adapters.supabase_storage.SupabaseStorageAdapter.upload",
                side_effect=consume_stream_then_fail,
            ):
                # 1. Failover even when Priority 1 raises non-StorageAdapterError & closes stream
                asset1 = StorageService.upload_entity_asset(
                    SimpleUploadedFile("cropped.jpg", jpeg_bytes, content_type="image/jpeg"),
                    entity_type="travel_spot",
                    entity_id="spt_fo_1",
                    target_folder="travelhub/travelspots/spt_fo_1/spot_images",
                    unique_filename=True,
                )
                asset2 = StorageService.upload_entity_asset(
                    SimpleUploadedFile("cropped.jpg", jpeg_bytes, content_type="image/jpeg"),
                    entity_type="travel_spot",
                    entity_id="spt_fo_1",
                    target_folder="travelhub/travelspots/spt_fo_1/spot_images",
                    unique_filename=True,
                )

            self.assertEqual(asset1.instance_id, local_p2.id)
            self.assertEqual(asset2.instance_id, local_p2.id)
            self.assertNotEqual(asset1.storageasset_id, asset2.storageasset_id)
            self.assertNotEqual(asset1.remote_file_key, asset2.remote_file_key)
            self.assertTrue(
                asset1.remote_file_key.startswith("travelhub/travelspots/spt_fo_1/spot_images/cropped_")
            )
            self.assertTrue(asset1.remote_file_key.endswith(".jpg"))
            self.assertEqual(StorageService.download_file_bytes(asset1), jpeg_bytes)
            self.assertEqual(StorageService.download_file_bytes(asset2), jpeg_bytes)

            # 2. If Priority 2 also raises OSError, automatically fails over to Priority 3!
            with (
                patch(
                    "storage.adapters.supabase_storage.SupabaseStorageAdapter.upload",
                    side_effect=ValueError("Decryption or config error on P1"),
                ),
                patch(
                    "storage.adapters.local_storage.LocalDiskStorageAdapter.upload",
                    side_effect=OSError("Simulated disk full on P2"),
                ),
                patch(
                    "storage.adapters.s3_storage.S3StorageAdapter.upload",
                    return_value=UploadResult(
                        remote_key="travelhub/travelspots/spt_fo_1/spot_images/cropped_s3.jpg",
                        public_url="https://b3.s3.amazonaws.com/cropped_s3.jpg",
                        file_size_bytes=len(jpeg_bytes),
                        mime_type="image/jpeg",
                    ),
                ),
            ):
                asset3 = StorageService.upload_entity_asset(
                    SimpleUploadedFile("cropped.jpg", jpeg_bytes, content_type="image/jpeg"),
                    entity_type="travel_spot",
                    entity_id="spt_fo_1",
                    target_folder="travelhub/travelspots/spt_fo_1/spot_images",
                    unique_filename=True,
                )
            self.assertEqual(asset3.instance_id, p3.id)

    def test_universal_five_storage_helper_functions(self):
        from io import BytesIO
        from PIL import Image
        from storage.helpers import copy_file, delete_file, move_file, read_file, upload_file

        img_buf = BytesIO()
        Image.new("RGB", (32, 32), color=(90, 140, 210)).save(img_buf, format="JPEG")
        jpeg_bytes = img_buf.getvalue()

        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            inst_p1 = StorageInstance(
                name="Primary Local CDN",
                prefix="loc-p1",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=1,
                is_active=True,
                is_public=True,
            )
            inst_p1.set_credentials({"base_dir": "helpers_p1", "public_base_url": "https://cdn1.lifehub.test"})
            inst_p1.save()

            inst_p2 = StorageInstance(
                name="Secondary Local Archive",
                prefix="loc-p2",
                provider=self.local_provider,
                mode=self.rw_mode,
                priority=2,
                is_active=True,
                is_public=True,
            )
            inst_p2.set_credentials({"base_dir": "helpers_p2", "public_base_url": "https://cdn2.lifehub.test"})
            inst_p2.save()

            # 1. upload_file decides Priority 1 automatically and returns <prefix>/<path>
            stored_path = upload_file(
                file=SimpleUploadedFile("raw_blob.jpg", jpeg_bytes, content_type="image/jpeg"),
                upload_path="travelhub/travelspots/trv_99/spot_images",
                file_name="hero_view.jpg",
                entity_type="travel_spot",
                entity_id="trv_99",
                uploaded_by=self.admin,
            )
            self.assertIsNotNone(stored_path)
            self.assertTrue(stored_path.startswith("loc-p1/travelhub/travelspots/trv_99/spot_images/hero_view_"), stored_path)
            self.assertTrue(stored_path.endswith(".jpg"))

            # Exact deterministic filename when unique_filename=False
            avatar_path = upload_file(
                file=SimpleUploadedFile("dp.png", VALID_PNG_BYTES, content_type="image/png"),
                upload_path="account/avatars/usr_7",
                file_name="avatar.png",
                entity_type="user_profile",
                entity_id="usr_7",
                unique_filename=False,
            )
            self.assertEqual(avatar_path, "loc-p1/account/avatars/usr_7/avatar.png")

            # 2. read_file routes by prefix (URL & raw bytes) and respects DISABLED mode / public_base_url changes
            url_1 = read_file(stored_path)
            self.assertEqual(
                url_1,
                f"https://cdn1.lifehub.test/{stored_path[len('loc-p1/'):]}",
            )
            self.assertEqual(read_file(stored_path, as_bytes=True), jpeg_bytes)

            inst_p1.public_base_url = "https://edge1.lifehub.in"
            inst_p1.save(update_fields=["public_base_url", "updated_at"])
            self.assertTrue(read_file(stored_path).startswith("https://edge1.lifehub.in/travelhub/travelspots/trv_99/"))

            inst_p1.mode = self.disabled_mode
            inst_p1.save(update_fields=["mode"])
            self.assertIsNone(read_file(stored_path))
            inst_p1.mode = self.rw_mode
            inst_p1.save(update_fields=["mode"])

            # 3. copy_file copies from Priority 1 prefix into Priority 2 instance prefix cleanly
            copied_path = copy_file(
                stored_path,
                dest_upload_path="portfoliohub/snapshots/snp_5",
                dest_file_name="hero_copy.jpg",
                target_instance_id=inst_p2.storageinstance_id,
                entity_type="portfolio",
                entity_id="snp_5",
            )
            self.assertEqual(copied_path, "loc-p2/portfoliohub/snapshots/snp_5/hero_copy.jpg")
            self.assertEqual(
                read_file(copied_path),
                "https://cdn2.lifehub.test/portfoliohub/snapshots/snp_5/hero_copy.jpg",
            )
            self.assertEqual(read_file(copied_path, as_bytes=True), jpeg_bytes)
            # Original still intact
            self.assertEqual(read_file(stored_path, as_bytes=True), jpeg_bytes)

            # 4. move_file transfers copied_path to Priority 1 archive and deletes source copy
            moved_path = move_file(
                copied_path,
                dest_upload_path="travelhub/archived",
                dest_file_name="hero_moved.jpg",
                entity_type="travel_spot",
                entity_id="trv_99",
            )
            self.assertEqual(moved_path, "loc-p1/travelhub/archived/hero_moved.jpg")
            self.assertEqual(read_file(moved_path, as_bytes=True), jpeg_bytes)
            inst_p2.refresh_from_db()
            self.assertEqual(inst_p2.files_count, 0)
            self.assertFalse(
                StorageAsset.objects.filter(
                    instance=inst_p2,
                    remote_file_key="portfoliohub/snapshots/snp_5/hero_copy.jpg",
                    status="ACTIVE",
                ).exists()
            )

            # 5. delete_file cleans up both remote object and StorageAsset counters
            self.assertTrue(delete_file(stored_path))
            self.assertTrue(delete_file(avatar_path))
            self.assertTrue(delete_file(moved_path))
            inst_p1.refresh_from_db()
            self.assertEqual(inst_p1.files_count, 0)
            self.assertEqual(inst_p1.used_storage_bytes, 0)

            # Path traversal rejected
            with self.assertRaises(ValidationError):
                read_file("loc-p1/../etc/passwd")


