from django.core.management.base import BaseCommand, CommandError

from system_settings.services import DatabaseBackupService


class Command(BaseCommand):
    help = "Restore a portable database backup (.zip or .sql) onto --target-url or the active default database."

    def add_arguments(self, parser):
        parser.add_argument("zip_path", help="Path to the backup .zip or .sql file.")
        parser.add_argument(
            "--target-url",
            default=None,
            help="Optional target PostgreSQL URL (postgresql://...). When omitted, restores to active default DB.",
        )
        parser.add_argument(
            "--confirm-default",
            action="store_true",
            help="Required safety flag when omitting --target-url to overwrite the active default DB.",
        )
        parser.add_argument(
            "--no-migrations",
            action="store_true",
            help="Skip running Django migrations before importing backup data.",
        )
        parser.add_argument(
            "--no-truncate",
            action="store_true",
            help="Skip truncating existing rows on the target database before import.",
        )

    def handle(self, *args, **options):
        zip_path = options["zip_path"]
        target_url = options.get("target_url")
        run_migrations = not options["no_migrations"]
        truncate_existing = not options["no_truncate"]

        if target_url:
            with open(zip_path, "rb") as fp:
                result = DatabaseBackupService.restore_zip_to_target(
                    zip_file_obj=fp,
                    target_db_url=target_url,
                    run_migrations=run_migrations,
                    truncate_existing=truncate_existing,
                    operation_type="CLI_RESTORE",
                )
        else:
            if not options["confirm_default"]:
                raise CommandError(
                    "Refusing to overwrite the active 'default' database without --confirm-default "
                    "(or pass --target-url postgresql://... to restore onto a new database)."
                )
            result = DatabaseBackupService.restore_zip_to_default_cli(
                zip_path=zip_path,
                run_migrations=run_migrations,
                truncate_existing=truncate_existing,
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Restored {result['restored_tables']} tables ({result['restored_rows']} rows) "
                f"into {result['target_db_display']} in {result['duration_ms']} ms."
            )
        )
        if result.get("mismatches"):
            self.stdout.write(
                self.style.WARNING(f"Row count mismatches detected: {result['mismatches']}")
            )
