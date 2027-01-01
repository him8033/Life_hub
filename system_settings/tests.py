import io
import json
import os
import sqlite3
import tempfile
import zipfile
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from account.models import Role, User, UserRole, UserStatus
from system_settings.encryption import ENCRYPTION_PREFIX
from system_settings.models import DatabaseBackupLog, GlobalSystemSetting, SystemSettingItem
from system_settings.services import DatabaseBackupService


class _AllowTempDbAliases:
    """Test helper allowing dynamically created tmp_db_* aliases alongside 'default'."""

    def __contains__(self, item):
        return item == "default" or str(item).startswith("tmp_db_")

    def __iter__(self):
        return iter(["default"])


class SystemSettingsAndBackupTests(TestCase):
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
            email="sys_admin@example.com",
            password="StrongPassword123!",
            first_name="System",
            last_name="Admin",
            tc=True,
        )
        self.admin.status = self.active_status
        self.admin.save()

        self.regular_user = User.objects.create_user(
            email="sys_user@example.com",
            password="StrongPassword123!",
            first_name="Normal",
            last_name="User",
            tc=True,
        )
        self.regular_user.status = self.active_status
        self.regular_user.save()
        UserRole.objects.get_or_create(user=self.regular_user, role=self.user_role)

    def test_global_system_setting_permissions_and_update(self):
        self.client.force_authenticate(user=self.regular_user)
        res_forbidden = self.client.get("/api/v1/settings/config/")
        self.assertEqual(res_forbidden.status_code, 403)

        self.client.force_authenticate(user=self.admin)
        res_get = self.client.get("/api/v1/settings/config/")
        self.assertEqual(res_get.status_code, 200)
        self.assertEqual(res_get.data["data"]["site_name"], "Life Hub")
        self.assertEqual(res_get.data["data"]["backup_status_poll_interval_seconds"], 10)

        res_bad = self.client.put(
            "/api/v1/settings/config/",
            {"excluded_tables": ["django_migrations"]},
            format="json",
        )
        self.assertEqual(res_bad.status_code, 400)

        for invalid_poll in (2, 301):
            res_bad_poll = self.client.put(
                "/api/v1/settings/config/",
                {"backup_status_poll_interval_seconds": invalid_poll},
                format="json",
            )
            self.assertEqual(res_bad_poll.status_code, 400)

        res_put = self.client.put(
            "/api/v1/settings/config/",
            {
                "site_name": "Life Hub Pro",
                "maintenance_mode": True,
                "backup_filename_prefix": "lifehub_prod",
                "backup_retention_days": 45,
                "excluded_tables": ["django_session"],
                "backup_status_poll_interval_seconds": 30,
            },
            format="json",
        )
        self.assertEqual(res_put.status_code, 200)
        self.assertEqual(res_put.data["data"]["site_name"], "Life Hub Pro")
        self.assertTrue(res_put.data["data"]["maintenance_mode"])
        self.assertEqual(res_put.data["data"]["backup_filename_prefix"], "lifehub_prod")
        self.assertEqual(res_put.data["data"]["backup_status_poll_interval_seconds"], 30)

        res_overview = self.client.get("/api/v1/settings/database/overview/")
        self.assertEqual(res_overview.status_code, 200)
        self.assertEqual(res_overview.data["data"]["status_poll_interval_seconds"], 30)

    def test_dynamic_setting_item_crud_and_secret_masking(self):
        self.client.force_authenticate(user=self.admin)
        res_create = self.client.post(
            "/api/v1/settings/items/create/",
            {
                "key": "external_webhook_secret",
                "label": "Webhook Signing Secret",
                "group": "security",
                "value_type": "string",
                "value": "super_secret_token_9876",
                "description": "HMAC key for outbound webhooks",
                "is_secret": True,
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(res_create.status_code, 201)
        item_id = res_create.data["data"]["settingitem_id"]
        self.assertEqual(res_create.data["data"]["display_value"], "••••9876")

        item = SystemSettingItem.objects.get(settingitem_id=item_id)
        self.assertTrue(item.value.startswith(ENCRYPTION_PREFIX))
        self.assertNotIn("super_secret_token_9876", item.value)
        self.assertEqual(item.get_raw_value(), "super_secret_token_9876")

        # Partial edit sending masked value must preserve original decrypted secret
        res_edit = self.client.put(
            f"/api/v1/settings/items/{item_id}/edit/",
            {"label": "Updated Webhook Secret", "value": "••••9876"},
            format="json",
        )
        self.assertEqual(res_edit.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.get_raw_value(), "super_secret_token_9876")
        self.assertEqual(item.label, "Updated Webhook Secret")

        # Create typed integer setting
        res_int = self.client.post(
            "/api/v1/settings/items/create/",
            {
                "key": "max_upload_mb",
                "label": "Max Upload MB",
                "group": "general",
                "value_type": "integer",
                "value": "25",
            },
            format="json",
        )
        self.assertEqual(res_int.status_code, 201)
        self.assertEqual(res_int.data["data"]["typed_value"], 25)

        res_list = self.client.get("/api/v1/settings/items/?group=security")
        self.assertEqual(res_list.status_code, 200)
        self.assertEqual(res_list.data["data"]["count"], 1)

        res_del = self.client.delete(f"/api/v1/settings/items/{item_id}/delete/")
        self.assertEqual(res_del.status_code, 200)
        self.assertFalse(SystemSettingItem.objects.filter(settingitem_id=item_id).exists())

    def test_database_overview_and_backup_zip_download_api(self):
        self.client.force_authenticate(user=self.admin)

        res_overview = self.client.get("/api/v1/settings/database/overview/")
        self.assertEqual(res_overview.status_code, 200)
        overview = res_overview.data["data"]
        self.assertGreater(overview["total_tables"], 5)
        self.assertGreater(overview["total_rows"], 0)

        res_download = self.client.get("/api/v1/settings/database/backup/download/")
        self.assertEqual(res_download.status_code, 200)
        self.assertEqual(res_download["Content-Type"], "application/zip")
        zip_bytes = b"".join(res_download.streaming_content)
        res_download.close()

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = zf.namelist()
            self.assertIn("manifest.json", names)
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["schema_version"], "1.0")
            table_names = [t["table_name"] for t in manifest["tables"]]
            self.assertIn("account_user", table_names)
            self.assertIn("system_global_setting", table_names)
            self.assertIn("tables/account_user.csv", names)

        log = DatabaseBackupLog.objects.filter(operation_type="EXPORT", status="COMPLETED").first()
        self.assertIsNotNone(log)
        self.assertGreater(log.total_rows, 0)

        res_logs = self.client.get("/api/v1/settings/database/backups/")
        self.assertEqual(res_logs.status_code, 200)
        self.assertGreaterEqual(res_logs.data["data"]["count"], 1)

    def test_target_db_url_validation_rejects_non_postgres_and_invalid(self):
        self.client.force_authenticate(user=self.admin)

        for bad_url in [
            "sqlite:///tmp/test.db",
            "mysql://user:pass@localhost:3306/db",
            "postgresql://user:pass@onlyhost",
            "postgresql://postgres:[YOUR-PASSWORD]@db.example.supabase.co:5432/postgres",
            "postgresql://postgres:[YOUR-DATABASE-PASSWORD]@db.example.supabase.co:5432/postgres",
            "",
        ]:
            res = self.client.post(
                "/api/v1/settings/database/test-target/",
                {"target_db_url": bad_url},
                format="json",
            )
            self.assertEqual(res.status_code, 400)

        # Verify passwords containing brackets, '@', or '#' parse cleanly without Python 3.15 urlsplit ValueError
        parsed_cfg = DatabaseBackupService.parse_target_db_url(
            "postgresql://postgres:p[a]@ss#1@db.zkgvfjyypjvcymimmjqz.supabase.co:5432/postgres?sslmode=require"
        )
        self.assertEqual(parsed_cfg["USER"], "postgres")
        self.assertEqual(parsed_cfg["PASSWORD"], "p[a]@ss#1")
        self.assertEqual(parsed_cfg["HOST"], "db.zkgvfjyypjvcymimmjqz.supabase.co")
        self.assertEqual(parsed_cfg["PORT"], 5432)
        self.assertEqual(parsed_cfg["NAME"], "postgres")
        self.assertEqual(parsed_cfg["OPTIONS"]["sslmode"], "require")

    def test_end_to_end_export_and_restore_to_fresh_target_database(self):
        SystemSettingItem.objects.create(
            key="restore_verify_flag",
            label="Restore Verify Flag",
            group="features",
            value_type="boolean",
            value="true",
        )

        tmp_path, filename, _ = DatabaseBackupService.create_backup_zip_file(
            created_by=self.admin,
            operation_type="EXPORT",
            record_log=True,
        )
        self.addCleanup(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path))

        target_sqlite_path = os.path.join(self.temp_dir.name, "restored_target.sqlite3")
        target_url = f"sqlite:///{target_sqlite_path}"

        with patch.object(type(self), "databases", _AllowTempDbAliases()):
            with open(tmp_path, "rb") as fp:
                result = DatabaseBackupService.restore_zip_to_target(
                    zip_file_obj=fp,
                    target_db_url=target_url,
                    run_migrations=True,
                    truncate_existing=True,
                    executed_by=self.admin,
                    operation_type="RESTORE",
                    backup_filename=filename,
                    allow_sqlite_for_test=True,
                )

        self.assertEqual(result["mismatches"], [])
        self.assertGreater(result["restored_tables"], 5)
        self.assertGreater(result["restored_rows"], 0)

        # Verify restored data directly in the target SQLite DB
        raw_conn = sqlite3.connect(target_sqlite_path)
        try:
            cur = raw_conn.cursor()
            cur.execute("SELECT email, is_superuser FROM account_user WHERE email = ?", ("sys_admin@example.com",))
            user_row = cur.fetchone()
            self.assertIsNotNone(user_row)
            self.assertEqual(user_row[0], "sys_admin@example.com")
            self.assertEqual(user_row[1], 1)

            cur.execute("SELECT value FROM system_setting_item WHERE key = ?", ("restore_verify_flag",))
            setting_row = cur.fetchone()
            self.assertEqual(setting_row, ("true",))
        finally:
            raw_conn.close()

    def test_clone_to_target_and_corrupted_zip_checksum_rejection(self):
        clone_sqlite_path = os.path.join(self.temp_dir.name, "cloned_target.sqlite3")
        with patch.object(type(self), "databases", _AllowTempDbAliases()):
            clone_result = DatabaseBackupService.clone_to_target(
                target_db_url=f"sqlite:///{clone_sqlite_path}",
                run_migrations=True,
                truncate_existing=True,
                executed_by=self.admin,
                allow_sqlite_for_test=True,
            )
        self.assertEqual(clone_result["operation_type"], "CLONE")
        self.assertEqual(clone_result["mismatches"], [])

        # Tamper with a CSV inside the exported ZIP to ensure checksum verification blocks restore
        tmp_path, filename, _ = DatabaseBackupService.create_backup_zip_file(
            created_by=self.admin,
            record_log=False,
        )
        self.addCleanup(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path))

        tampered_buf = io.BytesIO()
        with zipfile.ZipFile(tmp_path, "r") as src_zf, zipfile.ZipFile(tampered_buf, "w") as dst_zf:
            for item in src_zf.infolist():
                payload = src_zf.read(item.filename)
                if item.filename == "tables/system_global_setting.csv":
                    payload += b"\ntampered_row"
                dst_zf.writestr(item, payload)
        tampered_buf.seek(0)
        tampered_file = SimpleUploadedFile(filename, tampered_buf.getvalue(), content_type="application/zip")

        tamper_target_path = os.path.join(self.temp_dir.name, "tamper_target.sqlite3")
        with self.assertRaises(ValidationError):
            DatabaseBackupService.restore_zip_to_target(
                zip_file_obj=tampered_file,
                target_db_url=f"sqlite:///{tamper_target_path}",
                allow_sqlite_for_test=True,
            )

    def test_restore_target_api_validation_and_postgres_copy_sql(self):
        self.client.force_authenticate(user=self.admin)

        res_missing_file = self.client.post(
            "/api/v1/settings/database/backup/restore-target/",
            {"target_db_url": "postgresql://user:pass@db.example.com:5432/newdb"},
            format="multipart",
        )
        self.assertEqual(res_missing_file.status_code, 400)

        # Verify PostgreSQL COPY export SQL quoting path via mocked cursor
        mock_conn = MagicMock()
        mock_conn.vendor = "postgresql"
        mock_conn.ops.quote_name.side_effect = lambda n: f'"{n}"'
        mock_cur = MagicMock()
        col_a = MagicMock()
        col_a.name = "id"
        col_b = MagicMock()
        col_b.name = "name"
        mock_cur.description = [col_a, col_b]
        mock_cur.fetchone.return_value = (3,)
        mock_conn.introspection.get_table_description.return_value = [col_a, col_b]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        def fake_copy_expert(sql, stream):
            stream.write(b"id,name\n1,Alpha\n")

        mock_cur.copy_expert.side_effect = fake_copy_expert

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            meta = DatabaseBackupService._export_table_to_zip(
                mock_conn, zf, "sample_table", "tables/sample_table.csv"
            )
        self.assertEqual(meta["row_count"], 3)
        self.assertIn('COPY (SELECT "id", "name" FROM "sample_table") TO STDOUT', mock_cur.copy_expert.call_args[0][0])

        # Verify sequence reset calls pg_get_serial_sequence + setval
        mock_cur.fetchone.side_effect = [("sample_table_id_seq",), None, (1,)]
        DatabaseBackupService._reset_postgres_sequences(mock_conn, ["sample_table"])
        executed_sql = " ".join(str(c[0][0]) for c in mock_cur.execute.call_args_list)
        self.assertIn("pg_get_serial_sequence", executed_sql)
        self.assertIn("setval", executed_sql)

    def test_async_job_progress_telemetry_and_status_endpoint(self):
        from system_settings.services.db_backup_service import _BinaryCopyReader

        # 1. Verify _BinaryCopyReader reports exact byte chunks
        chunks_read = []
        reader = _BinaryCopyReader(io.BytesIO(b"hello world"), on_bytes_read=chunks_read.append)
        self.assertEqual(reader.read(5), b"hello")
        self.assertEqual(reader.read(), b" world")
        self.assertEqual(sum(chunks_read), 11)

        # 2. Verify inline job populates DatabaseBackupLog.details.progress through completion
        tmp_path, filename, _ = DatabaseBackupService.create_backup_zip_file(
            created_by=self.admin,
            record_log=False,
        )
        self.addCleanup(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path))

        target_sqlite_path = os.path.join(self.temp_dir.name, "progress_target.sqlite3")
        with patch.object(type(self), "databases", _AllowTempDbAliases()):
            with open(tmp_path, "rb") as fp:
                log_record, result = DatabaseBackupService.start_async_restore_job(
                    zip_file_obj=fp,
                    target_db_url=f"sqlite:///{target_sqlite_path}",
                    run_migrations=True,
                    truncate_existing=True,
                    executed_by=self.admin,
                    backup_filename=filename,
                    allow_sqlite_for_test=True,
                    run_in_background=False,
                )

        self.assertEqual(log_record.status, "COMPLETED")
        self.assertIsNotNone(result)
        progress = log_record.details.get("progress")
        self.assertIsNotNone(progress)
        self.assertEqual(progress["phase"], "completed")
        self.assertEqual(progress["percent"], 100)
        self.assertEqual(progress["schema_tables_total"], result["restored_tables"])
        self.assertEqual(progress["schema_tables_done"], result["restored_tables"])
        self.assertEqual(progress["schema_tables_remaining"], 0)
        self.assertEqual(progress["tables_done"], result["restored_tables"])
        self.assertEqual(progress["rows_restored"], result["restored_rows"])

        # Verify re-restoring onto the already-migrated target DB (incremental MigrationExecutor path) also works
        with patch.object(type(self), "databases", _AllowTempDbAliases()):
            with open(tmp_path, "rb") as fp:
                re_log, re_result = DatabaseBackupService.start_async_restore_job(
                    zip_file_obj=fp,
                    target_db_url=f"sqlite:///{target_sqlite_path}",
                    run_migrations=True,
                    truncate_existing=True,
                    executed_by=self.admin,
                    backup_filename=filename,
                    allow_sqlite_for_test=True,
                    run_in_background=False,
                )
        self.assertEqual(re_log.status, "COMPLETED")
        self.assertEqual(re_result["mismatches"], [])
        self.assertEqual(re_log.details["progress"]["schema_tables_remaining"], 0)

        # 3. Verify GET /api/v1/settings/database/backups/<id>/status/
        self.client.force_authenticate(user=self.admin)
        res_status = self.client.get(
            f"/api/v1/settings/database/backups/{log_record.dbbackup_id}/status/"
        )
        self.assertEqual(res_status.status_code, 200)
        self.assertEqual(res_status.data["data"]["dbbackup_id"], log_record.dbbackup_id)
        self.assertEqual(res_status.data["data"]["details"]["progress"]["percent"], 100)

        # 4. Verify RESTORE and CLONE API views return HTTP 202 Accepted when launching jobs
        pending_log = DatabaseBackupLog.objects.create(
            operation_type="CLONE",
            file_name="pending_clone.zip",
            status="PENDING",
            target_db_display="postgresql://db.example.com:5432/newdb",
            details={"progress": {"phase": "exporting", "percent": 2}},
            created_by=self.admin,
        )
        with patch.object(
            DatabaseBackupService,
            "start_async_clone_job",
            return_value=(pending_log, None),
        ):
            res_clone = self.client.post(
                "/api/v1/settings/database/clone-target/",
                {"target_db_url": "postgresql://user:pass@db.example.com:5432/newdb"},
                format="json",
            )
        self.assertEqual(res_clone.status_code, 202)
        self.assertEqual(res_clone.data["data"]["dbbackup_id"], pending_log.dbbackup_id)
        self.assertEqual(res_clone.data["data"]["status"], "PENDING")

    def test_sql_format_download_export_and_restore_end_to_end(self):
        # Include semicolons, quotes, newlines, and SQL comment tokens inside data to test lexer safety
        SystemSettingItem.objects.create(
            key="sql_tricky_text_item",
            label="SQL Lexer Check",
            group="general",
            value_type="string",
            value="<p style='color: red;'>Hello; -- O'Reilly\nLine 2;</p>",
        )

        self.client.force_authenticate(user=self.admin)

        res_bad_fmt = self.client.get("/api/v1/settings/database/backup/download/?file_format=invalid")
        self.assertEqual(res_bad_fmt.status_code, 400)

        res_sql_dl = self.client.get("/api/v1/settings/database/backup/download/?file_format=sql")
        self.assertEqual(res_sql_dl.status_code, 200)
        self.assertIn("sql", res_sql_dl["Content-Type"].lower())
        self.assertEqual(res_sql_dl["X-Backup-Format"], "sql")
        self.assertTrue(res_sql_dl["X-Backup-Filename"].endswith(".sql"))
        sql_bytes = b"".join(res_sql_dl.streaming_content)
        res_sql_dl.close()

        sql_text = sql_bytes.decode("utf-8")
        self.assertIn("LIFEHUB_SQL_BACKUP_V1", sql_text)
        self.assertIn("-- >>> SECTION: CREATE_TABLES", sql_text)
        self.assertIn("INSERT INTO", sql_text)
        self.assertIn("Hello; -- O''Reilly", sql_text)

        sql_log = DatabaseBackupLog.objects.filter(
            operation_type="EXPORT", backup_format="SQL_DUMP", status="COMPLETED"
        ).first()
        self.assertIsNotNone(sql_log)
        self.assertGreater(sql_log.total_rows, 0)

        # Verify async restore works seamlessly onto a fresh empty DB AND an existing DB
        sql_file = SimpleUploadedFile(
            sql_log.file_name,
            sql_bytes,
            content_type="application/sql",
        )
        fresh_sqlite_path = os.path.join(self.temp_dir.name, "sql_restored.sqlite3")
        with patch.object(type(self), "databases", _AllowTempDbAliases()):
            restore_log, restore_res = DatabaseBackupService.start_async_restore_job(
                zip_file_obj=sql_file,
                target_db_url=f"sqlite:///{fresh_sqlite_path}",
                run_migrations=True,
                truncate_existing=True,
                executed_by=self.admin,
                backup_filename=sql_log.file_name,
                allow_sqlite_for_test=True,
                run_in_background=False,
            )
        self.assertEqual(restore_log.status, "COMPLETED")
        self.assertEqual(restore_log.backup_format, "SQL_DUMP")
        self.assertEqual(restore_res["mismatches"], [])
        self.assertGreater(restore_res["restored_rows"], 0)

        raw_conn = sqlite3.connect(fresh_sqlite_path)
        try:
            cur = raw_conn.cursor()
            cur.execute("SELECT value FROM system_setting_item WHERE key = ?", ("sql_tricky_text_item",))
            row = cur.fetchone()
            self.assertEqual(row, ("<p style='color: red;'>Hello; -- O'Reilly\nLine 2;</p>",))
        finally:
            raw_conn.close()

        # Re-restore SQL onto already-populated target DB (skips duplicate DDL after TRUNCATE)
        sql_file.seek(0)
        with patch.object(type(self), "databases", _AllowTempDbAliases()):
            re_log, re_res = DatabaseBackupService.start_async_restore_job(
                zip_file_obj=sql_file,
                target_db_url=f"sqlite:///{fresh_sqlite_path}",
                run_migrations=True,
                truncate_existing=True,
                executed_by=self.admin,
                backup_filename=sql_log.file_name,
                allow_sqlite_for_test=True,
                run_in_background=False,
            )
        self.assertEqual(re_log.status, "COMPLETED")
        self.assertEqual(re_res["mismatches"], [])

        # Reject psql meta-commands cleanly
        bad_sql_file = SimpleUploadedFile(
            "bad.sql",
            b"\\connect otherdb\nCREATE TABLE t(id int);\n",
            content_type="application/sql",
        )
        with self.assertRaises(ValidationError):
            DatabaseBackupService.start_async_restore_job(
                zip_file_obj=bad_sql_file,
                target_db_url=f"sqlite:///{os.path.join(self.temp_dir.name, 'bad_target.sqlite3')}",
                allow_sqlite_for_test=True,
                run_in_background=False,
            )

    def test_backup_notification_emails_and_log_duration_pagination(self):
        mail.outbox.clear()
        self.client.force_authenticate(user=self.admin)

        # Configure backup_notify_email via Settings API
        res_cfg = self.client.put(
            "/api/v1/settings/config/",
            {"backup_notify_email": "notify_admin@example.com"},
            format="json",
        )
        self.assertEqual(res_cfg.status_code, 200)
        self.assertEqual(res_cfg.data["data"]["backup_notify_email"], "notify_admin@example.com")

        # 1. CSV ZIP download triggers notification email & records duration_ms
        res_csv = self.client.get("/api/v1/settings/database/backup/download/?file_format=csv")
        self.assertEqual(res_csv.status_code, 200)
        b"".join(res_csv.streaming_content)
        res_csv.close()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["notify_admin@example.com"])
        self.assertIn("EXPORT", mail.outbox[0].subject)
        self.assertIn("COMPLETED", mail.outbox[0].subject)

        # 2. SQL dump download triggers notification email
        res_sql = self.client.get("/api/v1/settings/database/backup/download/?file_format=sql")
        self.assertEqual(res_sql.status_code, 200)
        b"".join(res_sql.streaming_content)
        res_sql.close()
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("SQL Dump", mail.outbox[1].body)

        # 3. Direct DB Clone sends exactly ONE notification email for CLONE (not a duplicate intermediate EXPORT)
        clone_sqlite_path = os.path.join(self.temp_dir.name, "notify_clone.sqlite3")
        with patch.object(type(self), "databases", _AllowTempDbAliases()):
            clone_res = DatabaseBackupService.clone_to_target(
                target_db_url=f"sqlite:///{clone_sqlite_path}",
                run_migrations=True,
                truncate_existing=True,
                executed_by=self.admin,
                allow_sqlite_for_test=True,
            )
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn("CLONE", mail.outbox[2].subject)
        self.assertIn("COMPLETED", mail.outbox[2].subject)

        # 4. Log serializer exposes duration_ms and backup logs pagination works cleanly
        res_logs_p1 = self.client.get("/api/v1/settings/database/backups/?page=1&page_size=2")
        self.assertEqual(res_logs_p1.status_code, 200)
        self.assertEqual(res_logs_p1.data["data"]["count"], 3)
        self.assertEqual(len(res_logs_p1.data["data"]["results"]), 2)
        first_log = res_logs_p1.data["data"]["results"][0]
        self.assertEqual(first_log["dbbackup_id"], clone_res["dbbackup_id"])
        self.assertIsNotNone(first_log["duration_ms"])
        self.assertTrue(first_log["details"]["notification"]["sent"])

        res_logs_p2 = self.client.get("/api/v1/settings/database/backups/?page=2&page_size=2")
        self.assertEqual(res_logs_p2.status_code, 200)
        self.assertEqual(len(res_logs_p2.data["data"]["results"]), 1)

    def test_common_bucket_path_validation_priority_and_env_fallback(self):
        from system_settings.services import SystemSettingsService

        self.client.force_authenticate(user=self.admin)

        # Reject non-HTTP(S) schemes cleanly
        res_bad = self.client.put(
            "/api/v1/settings/config/",
            {"common_bucket_path": "ftp://invalid-bucket.example.com/root"},
            format="json",
        )
        self.assertEqual(res_bad.status_code, 400)

        # Trailing slashes normalized when storing in GlobalSystemSetting
        res_put = self.client.put(
            "/api/v1/settings/config/",
            {"common_bucket_path": "https://cdn.example.com/LifeHub///"},
            format="json",
        )
        self.assertEqual(res_put.status_code, 200)
        self.assertEqual(res_put.data["data"]["common_bucket_path"], "https://cdn.example.com/LifeHub")
        self.assertEqual(
            SystemSettingsService.get_common_bucket_path(),
            "https://cdn.example.com/LifeHub",
        )

        # Clearing GlobalSystemSetting falls back cleanly to active SystemSettingItem then .env BUCKET_PATH
        self.client.put("/api/v1/settings/config/", {"common_bucket_path": ""}, format="json")
        with patch.dict(os.environ, {"BUCKET_PATH": "https://env-fallback.example.com/bucket/"}):
            self.assertEqual(
                SystemSettingsService.get_common_bucket_path(),
                "https://env-fallback.example.com/bucket",
            )

            res_item = self.client.post(
                "/api/v1/settings/items/create/",
                {
                    "key": "common_bucket_path",
                    "label": "Common Bucket Path Fallback",
                    "group": "general",
                    "value_type": "string",
                    "value": "https://item-fallback.example.com/assets/",
                    "is_secret": False,
                    "is_active": True,
                },
                format="json",
            )
            self.assertEqual(res_item.status_code, 201)
            self.assertEqual(
                SystemSettingsService.get_common_bucket_path(),
                "https://item-fallback.example.com/assets",
            )

    def test_public_site_bootstrap_theme_snapshot_and_revalidation(self):
        from travelhub.models import SpotCategory, TravelSpot

        cat = SpotCategory.objects.create(
            name="Coastal Beach",
            slug="coastal-beach",
            is_active=True,
        )
        spot = TravelSpot.objects.create(
            name="Radhanagar Beach",
            slug="radhanagar-beach",
            short_description="Turquoise beach on Havelock Island",
            view_count=88,
            is_active=True,
        )
        spot.categories.add(cat)

        # Public endpoint works unauthenticated and populates stored home_summary snapshot
        anon_client = APIClient()
        res_boot = anon_client.get("/api/v1/public/site-bootstrap/")
        self.assertEqual(res_boot.status_code, 200)
        boot_data = res_boot.data["data"]
        self.assertEqual(boot_data["schema_version"], 1)
        self.assertEqual(boot_data["home_summary"]["featured_spots"][0]["slug"], "radhanagar-beach")
        self.assertIsNotNone(boot_data["snapshot_updated_at"])

        # Reject unreadable white-on-white contrast & invalid CSS colors & invalid fonts & secret+public combinations
        self.client.force_authenticate(user=self.admin)
        res_bad_contrast = self.client.put(
            "/api/v1/settings/config/",
            {"theme_config": {"light": {"background": "#f9fafb", "foreground": "#ffffff"}}},
            format="json",
        )
        self.assertEqual(res_bad_contrast.status_code, 400)

        res_bad_color = self.client.put(
            "/api/v1/settings/config/",
            {"theme_config": {"light": {"primary": "red;background:url(evil)"}}},
            format="json",
        )
        self.assertEqual(res_bad_color.status_code, 400)

        res_bad_font = self.client.put(
            "/api/v1/settings/config/",
            {"font_key": "comic_sans_evil"},
            format="json",
        )
        self.assertEqual(res_bad_font.status_code, 400)

        res_bad_secret_pub = self.client.post(
            "/api/v1/settings/items/create/",
            {
                "key": "secret_leak_attempt",
                "label": "Leak Attempt",
                "group": "security",
                "value_type": "string",
                "value": "topsecret",
                "is_secret": True,
                "is_public": True,
            },
            format="json",
        )
        self.assertEqual(res_bad_secret_pub.status_code, 400)

        # Add a valid public dynamic variable and verify webhook + bootstrap inclusion
        with patch("system_settings.services.settings_service.requests.post") as mock_post, override_settings(
            FRONTEND_REVALIDATE_URL="http://127.0.0.1:3000/api/revalidate-settings",
            FRONTEND_REVALIDATE_SECRET="test-webhook-secret",
        ):
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = '{"revalidated":true}'
            mock_post.return_value = mock_resp

            res_pub_item = self.client.post(
                "/api/v1/settings/items/create/",
                {
                    "key": "promo_banner_text",
                    "label": "Promo Banner Text",
                    "group": "public",
                    "value_type": "string",
                    "value": "Explore 1,385+ Indian spots",
                    "is_public": True,
                    "is_active": True,
                },
                format="json",
            )
            self.assertEqual(res_pub_item.status_code, 201)
            self.assertTrue(res_pub_item.data["data"]["is_public"])

            # Update branding, theme, and bucket path -> stores fresh home_summary & triggers webhook
            res_update = self.client.put(
                "/api/v1/settings/config/",
                {
                    "site_name": "LifeHub Atlas",
                    "common_bucket_path": "https://cdn.example.com/lifehub",
                    "logo_url": "$bucket_path/branding/logo-light.png",
                    "favicon_url": "$bucket_path/branding/favicon.png",
                    "font_key": "inter",
                    "editorial_font_key": "playfair_display",
                    "theme_config": {
                        "radius": "0.5rem",
                        "light": {"primary": "#0ea5e9", "secondary": "#6366f1"},
                        "dark": {"primary": "#38bdf8", "secondary": "#818cf8"},
                    },
                },
                format="json",
            )
            self.assertEqual(res_update.status_code, 200)
            self.assertTrue(res_update.data["data"]["public_revalidation"]["ok"])
            self.assertGreaterEqual(mock_post.call_count, 2)
            self.assertEqual(
                mock_post.call_args.kwargs["headers"]["x-revalidate-secret"],
                "test-webhook-secret",
            )

            # Create a second spot, then call manual refresh endpoint
            TravelSpot.objects.create(
                name="Hampi Ruins",
                slug="hampi-ruins",
                short_description="Ancient Vijayanagara ruins",
                view_count=150,
                is_active=True,
            )
            res_refresh = self.client.post(
                "/api/v1/settings/public-cache/refresh/",
                {"mode": "immediate"},
                format="json",
            )
            self.assertEqual(res_refresh.status_code, 200)
            refreshed_boot = res_refresh.data["data"]["public_bootstrap"]
            self.assertEqual(
                refreshed_boot["home_summary"]["featured_spots"][0]["slug"],
                "hampi-ruins",
            )
            self.assertEqual(
                refreshed_boot["site"]["logo_url"],
                "https://cdn.example.com/lifehub/branding/logo-light.png",
            )
            self.assertEqual(refreshed_boot["theme"]["font_key"], "inter")
            self.assertEqual(refreshed_boot["theme"]["light"]["primary"], "#0ea5e9")
            self.assertEqual(
                refreshed_boot["public_variables"]["promo_banner_text"],
                "Explore 1,385+ Indian spots",
            )

        # Subsequent anonymous bootstrap call returns updated snapshot & variables with zero auth
        res_boot_after = anon_client.get("/api/v1/public/site-bootstrap/")
        self.assertEqual(res_boot_after.status_code, 200)
        self.assertEqual(res_boot_after.data["data"]["site"]["name"], "LifeHub Atlas")
        self.assertEqual(
            res_boot_after.data["data"]["home_summary"]["featured_spots"][0]["slug"],
            "hampi-ruins",
        )
        self.assertEqual(
            res_boot_after.data["data"]["public_variables"]["promo_banner_text"],
            "Explore 1,385+ Indian spots",
        )

    def test_project_variables_bulk_api_validation_and_og_resolution(self):
        self.client.force_authenticate(user=self.regular_user)
        res_forbidden = self.client.get("/api/v1/settings/project-variables/")
        self.assertEqual(res_forbidden.status_code, 403)

        self.client.force_authenticate(user=self.admin)
        res_get = self.client.get("/api/v1/settings/project-variables/")
        self.assertEqual(res_get.status_code, 200)
        initial_vars = res_get.data["data"]["variables"]
        self.assertIn("meta_title", initial_vars)
        self.assertIn("og_image_url", initial_vars)
        self.assertIn("social_github_url", initial_vars)
        self.assertIn("contact_phone", initial_vars)

        # Reject unsafe social URL scheme and invalid GA id
        res_bad_url = self.client.put(
            "/api/v1/settings/project-variables/",
            {"variables": {"social_github_url": "javascript:alert(1)"}},
            format="json",
        )
        self.assertEqual(res_bad_url.status_code, 400)

        res_bad_ga = self.client.put(
            "/api/v1/settings/project-variables/",
            {"variables": {"google_analytics_id": "invalid id!"}},
            format="json",
        )
        self.assertEqual(res_bad_ga.status_code, 400)

        # Atomic bulk update of branding + SEO/OG + social + contact
        with patch("system_settings.services.settings_service.requests.post") as mock_post, override_settings(
            FRONTEND_REVALIDATE_URL="http://127.0.0.1:3000/api/revalidate-settings",
            FRONTEND_REVALIDATE_SECRET="test-pv-secret",
        ):
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = '{"revalidated":true}'
            mock_post.return_value = mock_resp

            res_put = self.client.put(
                "/api/v1/settings/project-variables/",
                {
                    "site_name": "LifeHub India",
                    "common_bucket_path": "https://cdn.example.com/lifehub",
                    "variables": {
                        "meta_title": "LifeHub India — Travel & Careers",
                        "og_image_url": "$bucket_path/branding/og-cover.jpg",
                        "canonical_base_url": "https://lifehub-teal.vercel.app/",
                        "robots_index": False,
                        "social_github_url": "https://github.com/lifehub-org",
                        "contact_phone": "+91 98111 22334",
                        "copyright_text": "© {year} {site_name} Pvt Ltd",
                        "google_analytics_id": "G-ABC1234567",
                        "theme_color": "#0ea5e9",
                    },
                },
                format="json",
            )
            self.assertEqual(res_put.status_code, 200)
            self.assertTrue(res_put.data["data"]["public_revalidation"]["ok"])
            boot = res_put.data["data"]["public_bootstrap"]
            self.assertEqual(boot["site"]["name"], "LifeHub India")
            self.assertEqual(
                boot["public_variables"]["og_image_url"],
                "https://cdn.example.com/lifehub/branding/og-cover.jpg",
            )
            self.assertEqual(
                boot["public_variables"]["canonical_base_url"],
                "https://lifehub-teal.vercel.app",
            )
            self.assertFalse(boot["public_variables"]["robots_index"])
            self.assertEqual(
                boot["public_variables"]["social_github_url"],
                "https://github.com/lifehub-org",
            )
            self.assertEqual(boot["public_variables"]["theme_color"], "#0ea5e9")

    def test_settings_asset_upload_validation_and_cloudinary_mock(self):
        from PIL import Image

        # Regular user denied
        self.client.force_authenticate(user=self.regular_user)
        buf = io.BytesIO()
        Image.new("RGBA", (64, 64), (102, 126, 234, 255)).save(buf, format="PNG")
        valid_png = SimpleUploadedFile("logo.png", buf.getvalue(), content_type="image/png")
        res_403 = self.client.post(
            "/api/v1/settings/assets/upload/",
            {"asset_type": "logo", "file": valid_png},
            format="multipart",
        )
        self.assertEqual(res_403.status_code, 403)

        self.client.force_authenticate(user=self.admin)

        # Invalid asset_type rejected
        valid_png.seek(0)
        res_bad_type = self.client.post(
            "/api/v1/settings/assets/upload/",
            {"asset_type": "unknown", "file": valid_png},
            format="multipart",
        )
        self.assertEqual(res_bad_type.status_code, 400)

        # Double extension rejected
        bad_double = SimpleUploadedFile("evil.php.png", buf.getvalue(), content_type="image/png")
        res_double = self.client.post(
            "/api/v1/settings/assets/upload/",
            {"asset_type": "logo", "file": bad_double},
            format="multipart",
        )
        self.assertEqual(res_double.status_code, 400)

        # Unsafe SVG rejected
        unsafe_svg = SimpleUploadedFile(
            "bad.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            content_type="image/svg+xml",
        )
        res_svg = self.client.post(
            "/api/v1/settings/assets/upload/",
            {"asset_type": "logo", "file": unsafe_svg},
            format="multipart",
        )
        self.assertEqual(res_svg.status_code, 400)

        # Valid PNG upload succeeds via mocked Cloudinary
        valid_png.seek(0)
        with patch("system_settings.views.settings_views.cloudinary.uploader.upload") as mock_upload:
            mock_upload.return_value = {
                "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/lifehub/branding/logo/logo123.png",
                "public_id": "lifehub/branding/logo/logo123",
                "width": 64,
                "height": 64,
                "format": "png",
            }
            res_ok = self.client.post(
                "/api/v1/settings/assets/upload/",
                {"asset_type": "logo", "file": valid_png},
                format="multipart",
            )
        self.assertEqual(res_ok.status_code, 201)
        self.assertEqual(
            res_ok.data["data"]["url"],
            "https://res.cloudinary.com/demo/image/upload/v1/lifehub/branding/logo/logo123.png",
        )
        self.assertEqual(mock_upload.call_args.kwargs["folder"], "lifehub/branding/logo")

    def test_project_variables_single_call_multipart_upload_and_save(self):
        from PIL import Image

        self.client.force_authenticate(user=self.admin)

        logo_buf = io.BytesIO()
        Image.new("RGBA", (120, 40), (102, 126, 234, 255)).save(logo_buf, format="PNG")
        og_buf = io.BytesIO()
        Image.new("RGB", (120, 63), (16, 185, 129)).save(og_buf, format="JPEG")

        logo_file = SimpleUploadedFile("brand-logo.png", logo_buf.getvalue(), content_type="image/png")
        og_file = SimpleUploadedFile("og-banner.jpg", og_buf.getvalue(), content_type="image/jpeg")

        # Invalid form field (bad contrast) MUST fail before Cloudinary upload runs
        bad_logo = SimpleUploadedFile("brand-logo2.png", logo_buf.getvalue(), content_type="image/png")
        with patch("system_settings.views.settings_views.cloudinary.uploader.upload") as mock_upload:
            res_invalid = self.client.put(
                "/api/v1/settings/project-variables/",
                {
                    "site_name": "Should Not Save",
                    "theme_config": json.dumps(
                        {"light": {"background": "#f9fafb", "foreground": "#ffffff"}}
                    ),
                    "logo_file": bad_logo,
                },
                format="multipart",
            )
            self.assertEqual(res_invalid.status_code, 400)
            mock_upload.assert_not_called()

        # Valid single-call multipart PUT uploads both files and saves config + variables atomically
        with patch("system_settings.views.settings_views.cloudinary.uploader.upload") as mock_upload:
            mock_upload.side_effect = [
                {
                    "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/lifehub/branding/logo/l1.png",
                    "public_id": "lifehub/branding/logo/l1",
                },
                {
                    "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/lifehub/branding/og_image/og1.jpg",
                    "public_id": "lifehub/branding/og_image/og1",
                },
            ]
            res_ok = self.client.put(
                "/api/v1/settings/project-variables/",
                {
                    "site_name": "LifeHub SingleCall",
                    "theme_config": json.dumps(
                        {
                            "radius": "0.5rem",
                            "light": {"primary": "#0ea5e9", "foreground": "#0a0a0a"},
                        }
                    ),
                    "variables": json.dumps({"meta_title": "Single Call SEO"}),
                    "logo_file": logo_file,
                    "og_image_file": og_file,
                },
                format="multipart",
            )

        self.assertEqual(res_ok.status_code, 200)
        self.assertEqual(mock_upload.call_count, 2)
        self.assertEqual(res_ok.data["data"]["config"]["site_name"], "LifeHub SingleCall")
        self.assertEqual(
            res_ok.data["data"]["config"]["logo_url"],
            "https://res.cloudinary.com/demo/image/upload/v1/lifehub/branding/logo/l1.png",
        )
        self.assertEqual(
            res_ok.data["data"]["variables"]["og_image_url"],
            "https://res.cloudinary.com/demo/image/upload/v1/lifehub/branding/og_image/og1.jpg",
        )
        self.assertEqual(res_ok.data["data"]["variables"]["meta_title"], "Single Call SEO")

    def test_notification_snackbar_project_variables(self):
        self.client.force_authenticate(user=self.admin)

        # Out-of-range duration rejected
        res_bad_timer = self.client.put(
            "/api/v1/settings/project-variables/",
            {"variables": {"snackbar_duration_ms": 250}},
            format="json",
        )
        self.assertEqual(res_bad_timer.status_code, 400)

        # Invalid position rejected
        res_bad_pos = self.client.put(
            "/api/v1/settings/project-variables/",
            {"variables": {"snackbar_position": "middle-nowhere"}},
            format="json",
        )
        self.assertEqual(res_bad_pos.status_code, 400)

        # min_width > max_width rejected
        res_bad_width = self.client.put(
            "/api/v1/settings/project-variables/",
            {
                "variables": {
                    "snackbar_min_width": 500,
                    "snackbar_max_width": 380,
                }
            },
            format="json",
        )
        self.assertEqual(res_bad_width.status_code, 400)

        # Invalid color rejected
        res_bad_color = self.client.put(
            "/api/v1/settings/project-variables/",
            {"variables": {"snackbar_success_color": "not-a-color"}},
            format="json",
        )
        self.assertEqual(res_bad_color.status_code, 400)

        # Valid save persists and surfaces typed values in public_bootstrap
        res_ok = self.client.put(
            "/api/v1/settings/project-variables/",
            {
                "variables": {
                    "snackbar_position": "bottom-right",
                    "snackbar_duration_ms": 7000,
                    "snackbar_force_global_duration": True,
                    "snackbar_min_width": 300,
                    "snackbar_max_width": 480,
                    "snackbar_min_height": 68,
                    "snackbar_border_radius": 14,
                    "snackbar_offset_px": 20,
                    "snackbar_show_close_button": False,
                    "snackbar_show_countdown": False,
                    "snackbar_show_progress_bar": True,
                    "snackbar_show_left_strip": True,
                    "snackbar_show_icon": True,
                    "snackbar_pause_on_hover": True,
                    "snackbar_bg_color": "#111827",
                    "snackbar_text_color": "#f9fafb",
                    "snackbar_success_color": "#10b981",
                }
            },
            format="json",
        )
        self.assertEqual(res_ok.status_code, 200)
        pub_vars = res_ok.data["data"]["public_bootstrap"]["public_variables"]
        self.assertEqual(pub_vars["snackbar_position"], "bottom-right")
        self.assertEqual(pub_vars["snackbar_duration_ms"], 7000)
        self.assertTrue(pub_vars["snackbar_force_global_duration"])
        self.assertEqual(pub_vars["snackbar_min_width"], 300)
        self.assertEqual(pub_vars["snackbar_max_width"], 480)
        self.assertEqual(pub_vars["snackbar_min_height"], 68)
        self.assertFalse(pub_vars["snackbar_show_close_button"])
        self.assertFalse(pub_vars["snackbar_show_countdown"])
        self.assertEqual(pub_vars["snackbar_bg_color"], "#111827")
        self.assertEqual(pub_vars["snackbar_text_color"], "#f9fafb")
        self.assertEqual(pub_vars["snackbar_success_color"], "#10b981")

        # GET returns typed integer/boolean defaults & saved values
        res_get = self.client.get("/api/v1/settings/project-variables/")
        self.assertEqual(res_get.status_code, 200)
        self.assertEqual(res_get.data["data"]["variables"]["snackbar_duration_ms"], 7000)
        self.assertFalse(res_get.data["data"]["variables"]["snackbar_show_close_button"])

    def test_scheduled_notices_and_maintenance_variables(self):
        self.client.force_authenticate(user=self.admin)

        # Invalid datetime rejected
        res_bad_dt = self.client.put(
            "/api/v1/settings/project-variables/",
            {"variables": {"maintenance_start_at": "not-a-date"}},
            format="json",
        )
        self.assertEqual(res_bad_dt.status_code, 400)

        # Unsafe CTA link rejected
        res_bad_link = self.client.put(
            "/api/v1/settings/project-variables/",
            {"variables": {"offer_cta_url": "javascript:alert(1)"}},
            format="json",
        )
        self.assertEqual(res_bad_link.status_code, 400)

        # End <= Start rejected for every channel
        for prefix in ("update", "offer", "announcement", "maintenance"):
            res_bad_win = self.client.put(
                "/api/v1/settings/project-variables/",
                {
                    "variables": {
                        f"{prefix}_start_at": "2027-01-03T10:00:00Z",
                        f"{prefix}_end_at": "2027-01-02T10:00:00Z",
                    }
                },
                format="json",
            )
            self.assertEqual(res_bad_win.status_code, 400, f"Expected 400 for {prefix}")

        # Valid save across all 4 channels + GlobalSystemSetting.maintenance_mode/message
        res_ok = self.client.put(
            "/api/v1/settings/project-variables/",
            {
                "maintenance_mode": True,
                "maintenance_message": "Database upgrade in progress.",
                "variables": {
                    "maintenance_title": "Planned Upgrade",
                    "maintenance_display_mode": "full_page",
                    "maintenance_start_at": "2027-01-01T23:40:00Z",
                    "maintenance_end_at": "2027-01-03T18:29:00Z",
                    "maintenance_show_before_start": True,
                    "maintenance_show_timer": False,
                    "maintenance_allow_dashboard_access": True,
                    "update_enabled": True,
                    "update_show_timer": False,
                    "update_title": "New Maps",
                    "update_message": "Faster pincode search is live.",
                    "update_cta_url": "/locations",
                    "update_start_at": "2027-01-02T00:00:00+05:30",
                    "update_end_at": "2027-01-10T00:00:00+05:30",
                    "offer_enabled": True,
                    "offer_code": "NEWYEAR27",
                    "offer_message": "Celebrate 2027 with free resume templates.",
                    "announcement_enabled": True,
                    "announcement_message": "Community travel meetup announced.",
                },
            },
            format="json",
        )
        self.assertEqual(res_ok.status_code, 200)
        boot = res_ok.data["data"]["public_bootstrap"]
        self.assertTrue(boot["site"]["maintenance_mode"])
        self.assertEqual(boot["site"]["maintenance_message"], "Database upgrade in progress.")
        pv = boot["public_variables"]
        self.assertEqual(pv["maintenance_display_mode"], "full_page")
        self.assertEqual(pv["maintenance_start_at"], "2027-01-01T23:40:00Z")
        self.assertEqual(pv["maintenance_end_at"], "2027-01-03T18:29:00Z")
        self.assertEqual(pv["update_start_at"], "2027-01-01T18:30:00Z")
        self.assertEqual(pv["update_cta_url"], "/locations")
        self.assertEqual(pv["offer_code"], "NEWYEAR27")
        self.assertTrue(pv["maintenance_show_before_start"])
        self.assertFalse(pv["maintenance_show_timer"])
        self.assertFalse(pv["update_show_timer"])
        self.assertTrue(
            res_ok.data["data"]["variables"]["offer_show_timer"]
        )
