import os
import shutil

from django.core.management.base import BaseCommand

from system_settings.services import DatabaseBackupService


class Command(BaseCommand):
    help = "Export the full active database into a portable ZIP (CSV + manifest) archive or SQL script."

    def add_arguments(self, parser):
        parser.add_argument(
            "--format",
            choices=["csv", "sql"],
            default="csv",
            help="Export format: 'csv' (ZIP archive with CSV + manifest.json) or 'sql' (portable .sql dump).",
        )
        parser.add_argument(
            "--output",
            "-o",
            default=None,
            help="Destination path for the backup archive/file (file path or directory). Defaults to ./backups/.",
        )
        parser.add_argument(
            "--include-sessions",
            action="store_true",
            help="Include transient django_session rows in the backup.",
        )

    def handle(self, *args, **options):
        exclude_sessions = False if options["include_sessions"] else None
        fmt = options["format"]
        if fmt == "sql":
            tmp_path, filename, log_record = DatabaseBackupService.create_backup_sql_file(
                exclude_sessions=exclude_sessions,
                operation_type="CLI_EXPORT",
                record_log=True,
            )
        else:
            tmp_path, filename, log_record = DatabaseBackupService.create_backup_zip_file(
                exclude_sessions=exclude_sessions,
                operation_type="CLI_EXPORT",
                record_log=True,
            )
        try:
            output_arg = options.get("output")
            if output_arg:
                if os.path.isdir(output_arg) or output_arg.endswith(("/", "\\")):
                    os.makedirs(output_arg, exist_ok=True)
                    dest_path = os.path.join(output_arg, filename)
                else:
                    parent = os.path.dirname(os.path.abspath(output_arg))
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    dest_path = output_arg
            else:
                os.makedirs("backups", exist_ok=True)
                dest_path = os.path.join("backups", filename)

            shutil.move(tmp_path, dest_path)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Database backup saved to {dest_path} "
                    f"({log_record.total_tables} tables, {log_record.total_rows} rows, "
                    f"{log_record.file_size_bytes} bytes, sha256={log_record.checksum_sha256[:12]}...)."
                )
            )
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
