import io
import json
import os
import sqlite3
import tempfile
import zipfile
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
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
