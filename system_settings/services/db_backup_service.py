"""
Database inspection, portable ZIP backup export, target-DB connectivity test,
target-DB restore, and 1-click DB clone engine.

Works natively with PostgreSQL (via high-speed psycopg2 COPY streaming without
requiring pg_dump/pg_restore binaries or superuser privileges) and supports
SQLite transparently for local testing and CI unit tests.
"""

from collections import defaultdict, deque
import csv
import decimal
import hashlib
import html
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import urlparse
import uuid
import zipfile

import dj_database_url
from django.conf import settings as django_settings
from django.core.management import call_command
from django.db import connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from system_settings.db_router import target_db_migration_context
from system_settings.encryption import mask_database_url, split_database_url
from system_settings.models import DatabaseBackupLog, GlobalSystemSetting


NULL_SENTINEL = "\\N"
MANIFEST_FILENAME = "manifest.json"
ALLOWED_POSTGRES_SCHEMES = {"postgres", "postgresql"}


class CleanupTempFileWrapper:
    """
    File wrapper for Django FileResponse that unlinks the temporary archive file
    from disk as soon as the HTTP response finishes streaming or closes.
    """

    def __init__(self, file_path: str):
        self.file_path = file_path
        self._fp = open(file_path, "rb")

    def read(self, size: int = -1) -> bytes:
        return self._fp.read(size)

    def __iter__(self):
        return iter(self._fp)

    def close(self) -> None:
        try:
            self._fp.close()
        finally:
            try:
                if os.path.exists(self.file_path):
                    os.unlink(self.file_path)
            except OSError:
                pass


class _HashingStreamProxy:
    """
    Accepts bytes, memoryview, or str from psycopg2 copy_expert / TextIOWrapper,
    writes UTF-8 bytes to the underlying ZIP entry stream, and tracks SHA-256.
    """

    def __init__(self, raw_stream: Any):
        self._stream = raw_stream
        self._hasher = hashlib.sha256()
        self.byte_count = 0
        self.closed = False

    def readable(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def write(self, data: bytes | bytearray | memoryview | str) -> int:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self._hasher.update(raw)
        self.byte_count += len(raw)
        self._stream.write(raw)
        return len(raw)

    def flush(self) -> None:
        if hasattr(self._stream, "flush"):
            self._stream.flush()

    @property
    def sha256_hex(self) -> str:
        return self._hasher.hexdigest()


class _BinaryCopyReader:
    """
    Adapts ZipExtFile so psycopg2 copy_expert receives raw UTF-8 bytes cleanly
    and optionally reports streamed byte counts to a live progress callback.
    """

    def __init__(
        self,
        raw_stream: Any,
        on_bytes_read: Callable[[int], None] | None = None,
    ):
        self._stream = raw_stream
        self._on_bytes_read = on_bytes_read
        self.closed = False

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        if chunk and self._on_bytes_read is not None:
            self._on_bytes_read(len(chunk))
        return chunk

    def readline(self, size: int = -1) -> bytes:
        line = self._stream.readline(size)
        if line and self._on_bytes_read is not None:
            self._on_bytes_read(len(line))
        return line


class RestoreProgressTracker:
    """
    Throttled progress writer persisting live restore/clone telemetry into
    DatabaseBackupLog.details["progress"] on the active 'default' DB.
    """

    def __init__(
        self,
        log_pk: int,
        base_details: dict[str, Any] | None = None,
        *,
        tables_total: int = 0,
        rows_total: int = 0,
        bytes_total: int = 0,
        restore_start_pct: int = 30,
        restore_end_pct: int = 95,
        start_mono: float | None = None,
    ):
        self.log_pk = log_pk
        self.base_details = dict(base_details or {})
        self.start_mono = start_mono if start_mono is not None else time.monotonic()
        self.restore_start_mono: float | None = None
        self.last_flush_mono = 0.0
        self.restore_start_pct = restore_start_pct
        self.restore_end_pct = restore_end_pct

        self.state: dict[str, Any] = {
            "phase": "validating",
            "phase_label": "Validating backup & target connection",
            "percent": 2,
            "schema_tables_total": tables_total,
            "schema_tables_done": 0,
            "schema_tables_remaining": tables_total,
            "current_schema_table": "",
            "tables_total": tables_total,
            "tables_done": 0,
            "rows_total": rows_total,
            "rows_restored": 0,
            "current_table": "",
            "current_table_bytes_done": 0,
            "current_table_bytes_total": 0,
            "bytes_total": bytes_total,
            "bytes_done": 0,
            "speed_bytes_per_sec": 0,
            "eta_seconds": None,
            "elapsed_ms": 0,
            "message": "Preparing operation...",
        }

    def set_phase(
        self,
        phase: str,
        phase_label: str,
        percent: int,
        message: str = "",
        *,
        force: bool = True,
        min_interval: float = 0.6,
        **extra: Any,
    ) -> None:
        self.state["phase"] = phase
        self.state["phase_label"] = phase_label
        self.state["percent"] = max(0, min(100, int(percent)))
        if message:
            self.state["message"] = message
        for k, v in extra.items():
            self.state[k] = v
        if phase == "restoring" and self.restore_start_mono is None:
            self.restore_start_mono = time.monotonic()
        self._flush(force=force, min_interval=min_interval)

    def start_table(self, table_name: str, table_bytes_total: int) -> None:
        if self.restore_start_mono is None:
            self.restore_start_mono = time.monotonic()
        self.state["phase"] = "restoring"
        self.state["phase_label"] = "Restoring database tables"
        self.state["current_table"] = table_name
        self.state["current_table_bytes_done"] = 0
        self.state["current_table_bytes_total"] = int(table_bytes_total or 0)
        done = self.state["tables_done"]
        total = max(1, self.state["tables_total"])
        self.state["message"] = f"Restoring {table_name} ({done + 1}/{total})..."
        self._flush(force=False, min_interval=0.5)

    def add_bytes(self, delta_bytes: int) -> None:
        if delta_bytes <= 0:
            return
        self.state["current_table_bytes_done"] += delta_bytes
        self.state["bytes_done"] += delta_bytes
        self._recompute_transfer_metrics()
        self._flush(force=False, min_interval=1.2)

    def finish_table(self, rows_imported: int, table_bytes_total: int) -> None:
        self.state["tables_done"] += 1
        self.state["rows_restored"] += int(rows_imported or 0)
        if table_bytes_total > self.state["current_table_bytes_done"]:
            diff = table_bytes_total - self.state["current_table_bytes_done"]
            self.state["current_table_bytes_done"] = table_bytes_total
            self.state["bytes_done"] += diff
        self._recompute_transfer_metrics()
        is_last = self.state["tables_done"] >= self.state["tables_total"]
        self._flush(force=is_last, min_interval=0.6)

    def _recompute_transfer_metrics(self) -> None:
        bytes_total = int(self.state.get("bytes_total") or 0)
        bytes_done = int(self.state.get("bytes_done") or 0)
        if bytes_total > 0:
            ratio = min(1.0, bytes_done / bytes_total)
            span = self.restore_end_pct - self.restore_start_pct
            self.state["percent"] = int(self.restore_start_pct + ratio * span)
        elif self.state["tables_total"] > 0:
            ratio = min(1.0, self.state["tables_done"] / self.state["tables_total"])
            span = self.restore_end_pct - self.restore_start_pct
            self.state["percent"] = int(self.restore_start_pct + ratio * span)

        elapsed_transfer = max(
            0.2,
            time.monotonic() - (self.restore_start_mono or self.start_mono),
        )
        speed = int(bytes_done / elapsed_transfer) if bytes_done > 0 else 0
        self.state["speed_bytes_per_sec"] = speed
        if speed > 0 and bytes_total > bytes_done and elapsed_transfer >= 1.5:
            self.state["eta_seconds"] = int((bytes_total - bytes_done) / speed)
        else:
            self.state["eta_seconds"] = None

    def _flush(self, *, force: bool = False, min_interval: float = 1.0) -> None:
        now = time.monotonic()
        if not force and (now - self.last_flush_mono) < min_interval:
            return
        self.last_flush_mono = now
        self.state["elapsed_ms"] = int((now - self.start_mono) * 1000)
        DatabaseBackupLog.objects.filter(pk=self.log_pk).update(
            total_tables=self.state.get("tables_done", 0),
            total_rows=self.state.get("rows_restored", 0),
            details={**self.base_details, "progress": dict(self.state)},
            updated_at=timezone.now(),
        )


def _compute_file_sha256(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fp:
        while chunk := fp.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _format_db_display(settings_dict: dict[str, Any]) -> str:
    engine = str(settings_dict.get("ENGINE", ""))
    name = str(settings_dict.get("NAME", "") or "")
    if "sqlite" in engine:
        return f"sqlite://{os.path.basename(name) or 'memory'}"
    host = str(settings_dict.get("HOST", "") or "localhost")
    port = str(settings_dict.get("PORT", "") or "5432")
    return f"postgresql://{host}:{port}/{name}"


def _db_identity_tuple(settings_dict: dict[str, Any]) -> tuple[str, ...]:
    engine = str(settings_dict.get("ENGINE", ""))
    if "sqlite" in engine:
        return ("sqlite", os.path.abspath(str(settings_dict.get("NAME", ""))))
    return (
        "postgresql",
        str(settings_dict.get("HOST", "") or "localhost").lower(),
        str(settings_dict.get("PORT", "") or "5432"),
        str(settings_dict.get("NAME", "")),
    )


def _normalize_django_db_config(config: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(config)
    normalized.setdefault("ATOMIC_REQUESTS", False)
    normalized.setdefault("AUTOCOMMIT", True)
    normalized.setdefault("CONN_MAX_AGE", 0)
    normalized.setdefault("CONN_HEALTH_CHECKS", False)
    normalized.setdefault("OPTIONS", {})
    normalized.setdefault("TIME_ZONE", None)
    for key in ("NAME", "USER", "PASSWORD", "HOST", "PORT"):
        normalized.setdefault(key, "")
    test_cfg = normalized.setdefault("TEST", {})
    for key, default in (
        ("CHARSET", None),
        ("COLLATION", None),
        ("MIGRATE", True),
        ("MIRROR", None),
        ("NAME", None),
    ):
        test_cfg.setdefault(key, default)
    return normalized


class DatabaseBackupService:
    """
    Core engine for database inspection, full backup ZIP export, target DB
    validation, portable ZIP restore, and 1-click DB-to-DB cloning.
    """

    @staticmethod
    def _format_human_bytes(num_bytes: int | None) -> str:
        size = float(max(0, int(num_bytes or 0)))
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024.0 or unit == "TB":
                return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024.0
        return "0 B"

    @staticmethod
    def _format_human_duration(duration_ms: int | None) -> str:
        if duration_ms is None:
            return "—"
        ms = max(0, int(duration_ms))
        if ms < 1000:
            return f"{ms}ms"
        total_sec = ms / 1000.0
        if total_sec < 60:
            return f"{total_sec:.1f}s"
        mins, rem_sec = divmod(round(total_sec), 60)
        if mins < 60:
            return f"{mins}m {rem_sec}s ({total_sec:.1f}s)"
        hrs, rem_mins = divmod(mins, 60)
        return f"{hrs}h {rem_mins}m {rem_sec}s"

    @staticmethod
    def _dispatch_backup_notification_by_pk(log_pk: int) -> None:
        """
        Sends a backup/restore/clone completion or failure notification email when
        GlobalSystemSetting.backup_notify_email is configured. Never raises.
        """
        logger = logging.getLogger(__name__)
        try:
            global_cfg = GlobalSystemSetting.get_solo()
            recipient = (getattr(global_cfg, "backup_notify_email", "") or "").strip()
            if not recipient:
                return

            log_record = (
                DatabaseBackupLog.objects.select_related("created_by")
                .filter(pk=log_pk)
                .first()
            )
            if log_record is None:
                return

            from account.services.email_service import EmailService

            details = dict(log_record.details or {})
            duration_ms = details.get("duration_ms")
            if duration_ms is None and isinstance(details.get("progress"), dict):
                duration_ms = details["progress"].get("elapsed_ms")
            duration_display = DatabaseBackupService._format_human_duration(duration_ms)
            size_display = DatabaseBackupService._format_human_bytes(log_record.file_size_bytes)
            app_name = (getattr(global_cfg, "site_name", "") or "Life Hub").strip() or "Life Hub"

            fmt_map = {
                "ZIP_COPY": "CSV Archive (.zip)",
                "SQL_DUMP": "SQL Dump (.sql)",
                "PG_DUMP": "PostgreSQL Custom Dump",
            }
            fmt_label = fmt_map.get(log_record.backup_format, log_record.backup_format)
            op_label = log_record.operation_type
            executed_by = (
                log_record.created_by.email if log_record.created_by else "CLI / System"
            )

            context = {
                "app_name": html.escape(app_name),
                "to_email": html.escape(recipient),
                "dbbackup_id": html.escape(log_record.dbbackup_id),
                "operation_type": html.escape(op_label),
                "backup_format": html.escape(fmt_label),
                "status": html.escape(log_record.status),
                "file_name": html.escape(log_record.file_name or "—"),
                "file_size_display": html.escape(size_display),
                "total_tables": int(log_record.total_tables or 0),
                "total_rows": f"{int(log_record.total_rows or 0):,}",
                "duration_display": html.escape(duration_display),
                "source_db": html.escape(log_record.source_db_display or "Active DB"),
                "target_db": html.escape(log_record.target_db_display or "N/A"),
                "executed_by": html.escape(executed_by),
                "checksum": html.escape(log_record.checksum_sha256 or "—"),
                "error_message": html.escape(log_record.error_message or "None"),
            }

            default_subject = (
                f"[{app_name}] DB {op_label} {log_record.status} ({duration_display})"
            )
            default_body = (
                f"<h2>Database {context['operation_type']} {context['status']}</h2>"
                f"<p><strong>Job ID:</strong> {context['dbbackup_id']}<br>"
                f"<strong>Format:</strong> {context['backup_format']}<br>"
                f"<strong>File:</strong> {context['file_name']} ({context['file_size_display']})<br>"
                f"<strong>Tables / Rows:</strong> {context['total_tables']} table(s) • {context['total_rows']} row(s)<br>"
                f"<strong>Duration:</strong> {context['duration_display']}<br>"
                f"<strong>Source:</strong> {context['source_db']}<br>"
                f"<strong>Target:</strong> {context['target_db']}<br>"
                f"<strong>Executed By:</strong> {context['executed_by']}<br>"
                f"<strong>Notes / Error:</strong> {context['error_message']}</p>"
            )

            sent = EmailService.send_templated_email(
                slug="database_backup_notification",
                to_email=recipient,
                context=context,
                default_subject=default_subject,
                default_body=default_body,
            )

            details["notification"] = {
                "to": recipient,
                "sent": bool(sent),
                "checked_at": timezone.now().isoformat(),
            }
            DatabaseBackupLog.objects.filter(pk=log_pk).update(details=details)
            if not sent:
                logger.warning(
                    "Backup notification email failed for %s to %s",
                    log_record.dbbackup_id,
                    recipient,
                )
        except Exception as exc:
            logger.warning("Backup notification dispatch error for pk=%s: %s", log_pk, exc)

    @staticmethod
    def _trigger_backup_notification(log_pk: int, *, allow_async: bool = True) -> None:
        backend = (getattr(django_settings, "EMAIL_BACKEND", "") or "").lower()
        if allow_async and "smtp" in backend:
            def _worker() -> None:
                try:
                    DatabaseBackupService._dispatch_backup_notification_by_pk(log_pk)
                finally:
                    connections.close_all()

            threading.Thread(target=_worker, daemon=True).start()
            return

        DatabaseBackupService._dispatch_backup_notification_by_pk(log_pk)

    @staticmethod
    def parse_target_db_url(
        target_db_url: str,
        *,
        allow_sqlite_for_test: bool = False,
        field_name: str = "target_db_url",
    ) -> dict[str, Any]:
        raw_url = (target_db_url or "").strip()
        if not raw_url:
            raise ValidationError({field_name: ["Target database connection URL is required."]})

        scheme, username, password, host_path_query = split_database_url(raw_url)

        if scheme == "sqlite" and allow_sqlite_for_test:
            return _normalize_django_db_config(
                {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": host_path_query or ":memory:",
                }
            )

        if scheme not in ALLOWED_POSTGRES_SCHEMES:
            raise ValidationError(
                {
                    field_name: [
                        "Only PostgreSQL connection URLs (postgres:// or postgresql://) are supported."
                    ]
                }
            )

        if re.match(r"^\[YOUR[-_A-Z]*PASSWORD\]$", password.strip(), re.IGNORECASE):
            raise ValidationError(
                {
                    field_name: [
                        f"Replace '{password}' with your actual PostgreSQL password (without square brackets)."
                    ]
                }
            )

        sanitized_host_url = f"{scheme}://{host_path_query}"
        try:
            parsed = urlparse(sanitized_host_url)
        except ValueError as exc:
            raise ValidationError({field_name: [f"Invalid database URL: {exc}"]}) from exc

        if not parsed.hostname or not parsed.path.lstrip("/"):
            raise ValidationError(
                {
                    field_name: [
                        "Invalid PostgreSQL URL. Expected format: postgresql://user:password@host:5432/dbname"
                    ]
                }
            )

        try:
            config = dj_database_url.parse(sanitized_host_url, conn_max_age=0)
        except Exception as exc:
            raise ValidationError({field_name: [f"Invalid database URL: {exc}"]}) from exc

        if username:
            config["USER"] = username
        if password:
            config["PASSWORD"] = password

        options = dict(config.get("OPTIONS") or {})
        options.setdefault("connect_timeout", 15)
        options.setdefault("sslmode", "prefer")
        config["OPTIONS"] = options
        normalized = _normalize_django_db_config(config)

        default_id = _db_identity_tuple(connections["default"].settings_dict)
        target_id = _db_identity_tuple(normalized)
        if default_id == target_id:
            raise ValidationError(
                {
                    field_name: [
                        "Target database must be different from the currently active primary database."
                    ]
                }
            )

        return normalized

    @staticmethod
    def _open_temp_connection(db_config: dict[str, Any]) -> tuple[str, Any]:
        alias = f"tmp_db_{uuid.uuid4().hex[:10]}"
        normalized = _normalize_django_db_config(db_config)
        connections.databases[alias] = normalized
        # Ensure ConnectionHandler.settings cache also contains the temporary alias
        _ = connections.settings
        connections.settings[alias] = normalized
        return alias, connections[alias]

    @staticmethod
    def _close_temp_connection(alias: str) -> None:
        try:
            if alias in connections:
                connections[alias].close()
        except Exception:
            pass
        try:
            del connections[alias]
        except Exception:
            pass
        connections.databases.pop(alias, None)
        if "settings" in connections.__dict__:
            connections.__dict__["settings"].pop(alias, None)

    @staticmethod
    def _get_table_fk_edges(conn: Any, tables: list[str]) -> list[tuple[str, str]]:
        """
        Returns (parent_table, child_table) dependency edges so topological sort
        always places referenced parent tables before referencing child tables.
        """
        table_set = set(tables)
        edges: list[tuple[str, str]] = []

        with conn.cursor() as cur:
            if conn.vendor == "postgresql":
                cur.execute(
                    """
                    SELECT DISTINCT
                        ref_cls.relname AS parent_table,
                        src_cls.relname AS child_table
                    FROM pg_constraint con
                    JOIN pg_class src_cls ON src_cls.oid = con.conrelid
                    JOIN pg_namespace src_ns ON src_ns.oid = src_cls.relnamespace
                    JOIN pg_class ref_cls ON ref_cls.oid = con.confrelid
                    WHERE con.contype = 'f'
                      AND src_ns.nspname = current_schema()
                    """
                )
                for parent_table, child_table in cur.fetchall():
                    if (
                        parent_table in table_set
                        and child_table in table_set
                        and parent_table != child_table
                    ):
                        edges.append((parent_table, child_table))
            elif conn.vendor == "sqlite":
                for child_table in tables:
                    quoted = conn.ops.quote_name(child_table)
                    cur.execute(f"PRAGMA foreign_key_list({quoted})")
                    for row in cur.fetchall():
                        parent_table = row[2]
                        if parent_table in table_set and parent_table != child_table:
                            edges.append((parent_table, child_table))
            else:
                for child_table in tables:
                    relations = conn.introspection.get_relations(cur, child_table)
                    for rel in relations.values():
                        parent_table = rel[1]
                        if parent_table in table_set and parent_table != child_table:
                            edges.append((parent_table, child_table))

        return edges

    @staticmethod
    def _get_topological_tables(conn: Any) -> list[str]:
        with conn.cursor() as cur:
            tables = sorted(conn.introspection.table_names(cur))

        if not tables:
            return []

        edges = DatabaseBackupService._get_table_fk_edges(conn, tables)
        children_map: dict[str, set[str]] = defaultdict(set)
        indegree: dict[str, int] = {t: 0 for t in tables}

        for parent, child in edges:
            if child not in children_map[parent]:
                children_map[parent].add(child)
                indegree[child] += 1

        queue = deque(sorted(t for t, deg in indegree.items() if deg == 0))
        ordered: list[str] = []

        while queue:
            node = queue.popleft()
            ordered.append(node)
            for child in sorted(children_map.get(node, ())):
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)

        if len(ordered) < len(tables):
            remaining = [t for t in tables if t not in set(ordered)]
            ordered.extend(sorted(remaining))

        return ordered

    @staticmethod
    def get_database_overview(alias: str = "default") -> dict[str, Any]:
        conn = connections[alias]
        settings_dict = conn.settings_dict
        ordered_tables = DatabaseBackupService._get_topological_tables(conn)

        table_stats: list[dict[str, Any]] = []
        total_rows = 0
        db_size_bytes = 0
        version_str = "Unknown"

        with conn.cursor() as cur:
            if conn.vendor == "postgresql":
                cur.execute("SELECT version(), pg_database_size(current_database())")
                row = cur.fetchone()
                version_str = str(row[0]).split(",")[0] if row and row[0] else "PostgreSQL"
                db_size_bytes = int(row[1] or 0) if row else 0
            elif conn.vendor == "sqlite":
                cur.execute("SELECT sqlite_version()")
                row = cur.fetchone()
                version_str = f"SQLite {row[0]}" if row and row[0] else "SQLite"
                db_name = str(settings_dict.get("NAME", ""))
                if db_name and db_name != ":memory:" and os.path.exists(db_name):
                    db_size_bytes = os.path.getsize(db_name)

            pg_sizes: dict[str, int] = {}
            if conn.vendor == "postgresql":
                cur.execute(
                    """
                    SELECT c.relname, pg_total_relation_size(c.oid)
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema() AND c.relkind = 'r'
                    """
                )
                pg_sizes = {r[0]: int(r[1] or 0) for r in cur.fetchall()}

            for table_name in ordered_tables:
                q_table = conn.ops.quote_name(table_name)
                cur.execute(f"SELECT COUNT(*) FROM {q_table}")
                count = int(cur.fetchone()[0] or 0)
                total_rows += count
                table_stats.append(
                    {
                        "table_name": table_name,
                        "row_count": count,
                        "size_bytes": pg_sizes.get(table_name, 0),
                    }
                )

        last_export = (
            DatabaseBackupLog.objects.filter(
                operation_type__in=["EXPORT", "CLONE", "CLI_EXPORT"],
                status="COMPLETED",
            )
            .order_by("-created_at")
            .first()
        )
        global_config = GlobalSystemSetting.get_solo()

        return {
            "engine": "PostgreSQL" if conn.vendor == "postgresql" else conn.vendor.title(),
            "version": version_str,
            "database_display": _format_db_display(settings_dict),
            "database_name": str(settings_dict.get("NAME", "")),
            "host": str(settings_dict.get("HOST", "") or ("local" if conn.vendor == "sqlite" else "localhost")),
            "port": str(settings_dict.get("PORT", "") or ""),
            "database_size_bytes": db_size_bytes,
            "total_tables": len(table_stats),
            "total_rows": total_rows,
            "pg_dump_available": bool(shutil.which("pg_dump")),
            "status_poll_interval_seconds": int(
                getattr(global_config, "backup_status_poll_interval_seconds", 10) or 10
            ),
            "tables": sorted(table_stats, key=lambda item: (-item["row_count"], item["table_name"])),
            "last_backup": (
                {
                    "dbbackup_id": last_export.dbbackup_id,
                    "operation_type": last_export.operation_type,
                    "file_name": last_export.file_name,
                    "file_size_bytes": last_export.file_size_bytes,
                    "total_rows": last_export.total_rows,
                    "created_at": last_export.created_at.isoformat(),
                }
                if last_export
                else None
            ),
        }

    @staticmethod
    def _format_target_connection_error(
        exc: Exception,
        target_db_url: str,
        db_config: dict[str, Any],
    ) -> ValidationError:
        err_text = str(exc)
        lower_err = err_text.lower()
        hints: list[str] = []
        host = str(db_config.get("HOST") or "")
        password = str(db_config.get("PASSWORD") or "")
        if password.startswith("[") and password.endswith("]") and (
            "password" in lower_err or "authentication" in lower_err
        ):
            hints.append(
                "Remove the surrounding '[' and ']' brackets around your password if copied from a template."
            )
        if host.startswith("db.") and host.endswith(".supabase.co") and any(
            k in lower_err for k in ("translate", "unreachable", "timed out", "network", "name or service")
        ):
            hints.append(
                "Supabase direct db.*.supabase.co hosts can be IPv6-only; try the Supabase Session Pooler connection string (*.pooler.supabase.com:5432) instead."
            )
        hint_suffix = f" Hint: {' '.join(hints)}" if hints else ""
        return ValidationError(
            {
                "target_db_url": [
                    f"Could not connect to target database ({mask_database_url(target_db_url)}): {err_text}{hint_suffix}"
                ]
            }
        )

    @staticmethod
    def test_target_connection(
        target_db_url: str,
        *,
        allow_sqlite_for_test: bool = False,
    ) -> dict[str, Any]:
        db_config = DatabaseBackupService.parse_target_db_url(
            target_db_url,
            allow_sqlite_for_test=allow_sqlite_for_test,
        )
        alias, target_conn = DatabaseBackupService._open_temp_connection(db_config)
        try:
            with target_conn.cursor() as cur:
                if target_conn.vendor == "postgresql":
                    cur.execute("SELECT version(), current_database()")
                    ver, dbname = cur.fetchone()
                    version_str = str(ver).split(",")[0] if ver else "PostgreSQL"
                    db_label = str(dbname or db_config.get("NAME"))
                else:
                    cur.execute("SELECT sqlite_version()")
                    ver = cur.fetchone()[0]
                    version_str = f"SQLite {ver}"
                    db_label = str(db_config.get("NAME"))

                existing_tables = target_conn.introspection.table_names(cur)

            return {
                "reachable": True,
                "engine": "PostgreSQL" if target_conn.vendor == "postgresql" else target_conn.vendor.title(),
                "version": version_str,
                "database_name": db_label,
                "masked_url": mask_database_url(target_db_url)
                if not allow_sqlite_for_test
                else _format_db_display(db_config),
                "existing_tables_count": len(existing_tables),
                "is_empty": len(existing_tables) == 0,
            }
        except ValidationError:
            raise
        except Exception as exc:
            raise DatabaseBackupService._format_target_connection_error(
                exc, target_db_url, db_config
            ) from exc
        finally:
            DatabaseBackupService._close_temp_connection(alias)

    @staticmethod
    def _export_table_to_zip(
        conn: Any,
        zf: zipfile.ZipFile,
        table_name: str,
        archive_path: str,
    ) -> dict[str, Any]:
        with conn.cursor() as cur:
            desc = conn.introspection.get_table_description(cur, table_name)
            columns = [col.name for col in desc]
            quoted_table = conn.ops.quote_name(table_name)
            quoted_cols = ", ".join(conn.ops.quote_name(col) for col in columns)

            cur.execute(f"SELECT COUNT(*) FROM {quoted_table}")
            row_count = int(cur.fetchone()[0] or 0)

            with zf.open(archive_path, "w") as entry_stream:
                proxy = _HashingStreamProxy(entry_stream)

                if conn.vendor == "postgresql":
                    sql = (
                        f"COPY (SELECT {quoted_cols} FROM {quoted_table}) "
                        f"TO STDOUT WITH (FORMAT CSV, HEADER true, NULL '{NULL_SENTINEL}')"
                    )
                    cur.copy_expert(sql, proxy)
                    proxy.flush()
                else:
                    text_wrapper = io.TextIOWrapper(proxy, encoding="utf-8", newline="")
                    writer = csv.writer(text_wrapper)
                    writer.writerow(columns)
                    cur.execute(f"SELECT {quoted_cols} FROM {quoted_table}")
                    while batch := cur.fetchmany(1000):
                        for row in batch:
                            writer.writerow(
                                [
                                    NULL_SENTINEL
                                    if val is None
                                    else (
                                        int(val)
                                        if isinstance(val, bool)
                                        else (
                                            val.hex()
                                            if isinstance(val, (bytes, bytearray, memoryview))
                                            else val
                                        )
                                    )
                                    for val in row
                                ]
                            )
                    text_wrapper.flush()
                    text_wrapper.detach()

        return {
            "table_name": table_name,
            "columns": columns,
            "row_count": row_count,
            "archive_path": archive_path,
            "csv_bytes": proxy.byte_count,
            "sha256": proxy.sha256_hex,
            "skipped_data": False,
        }

    @staticmethod
    def _resolve_export_options(
        *,
        exclude_sessions: bool | None = None,
        excluded_tables: list[str] | None = None,
        extension: str = ".zip",
    ) -> tuple[set[str], str]:
        global_cfg = GlobalSystemSetting.get_solo()

        if exclude_sessions is None:
            exclude_sessions = bool(global_cfg.exclude_sessions_by_default)

        omit_tables = set(global_cfg.excluded_tables or [])
        if excluded_tables:
            omit_tables.update(excluded_tables)
        if exclude_sessions:
            omit_tables.add("django_session")
        # Always retain django_migrations so target DB migration history stays consistent
        omit_tables.discard("django_migrations")

        prefix = (global_cfg.backup_filename_prefix or "lifehub_db").strip() or "lifehub_db"
        timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        ext = extension if extension.startswith(".") else f".{extension}"
        return omit_tables, f"{prefix}_backup_{timestamp}{ext}"

    @staticmethod
    def _format_sql_literal(raw_cur: Any, vendor: str, value: Any) -> str:
        if value is None:
            return "NULL"
        if vendor == "postgresql" and hasattr(raw_cur, "mogrify"):
            if isinstance(value, (bytearray, memoryview)):
                value = bytes(value)
            elif isinstance(value, dict):
                value = json.dumps(value)
            return raw_cur.mogrify("%s", [value]).decode("utf-8")

        if isinstance(value, bool):
            return "1" if value else "0"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, (float, decimal.Decimal)):
            text = str(value)
            if text.lower() in ("nan", "inf", "-inf", "infinity", "-infinity"):
                return f"'{text}'"
            return text
        if isinstance(value, (bytes, bytearray, memoryview)):
            return "X'" + bytes(value).hex() + "'"
        if isinstance(value, (dict, list)):
            value = json.dumps(value)
        return "'" + str(value).replace("'", "''") + "'"

    @staticmethod
    def _collect_schema_ddl(conn: Any) -> tuple[list[str], list[str]]:
        project_state = MigrationLoader(None, ignore_no_migrations=True).project_state()
        raw_models = [
            m
            for m in project_state.apps.get_models(include_auto_created=False)
            if m._meta.managed and not m._meta.proxy
        ]
        ordered_models = DatabaseBackupService._sort_models_topologically(raw_models)
        editor = conn.schema_editor(collect_sql=True, atomic=False)
        if conn.vendor == "sqlite":
            # SQLiteSchemaEditor.__enter__ invokes disable_constraint_checking() even when collect_sql=True,
            # which raises NotSupportedError inside atomic test blocks; collect DDL without toggling pragmas.
            editor.deferred_sql = []
            editor.create_model(MigrationRecorder(conn).Migration)
            for model in ordered_models:
                editor.create_model(model)
            for sql in editor.deferred_sql:
                editor.execute(sql, None)
            collected = list(editor.collected_sql)
        else:
            with editor:
                editor.create_model(MigrationRecorder(conn).Migration)
                for model in ordered_models:
                    editor.create_model(model)
                collected = list(editor.collected_sql)

        create_table_sqls: list[str] = []
        post_data_sqls: list[str] = []
        for stmt in collected:
            clean_stmt = stmt.strip()
            if not clean_stmt:
                continue
            if clean_stmt.upper().startswith("CREATE TABLE"):
                create_table_sqls.append(clean_stmt)
            else:
                post_data_sqls.append(clean_stmt)
        return create_table_sqls, post_data_sqls

    @staticmethod
    def create_backup_sql_file(
        *,
        created_by: Any = None,
        exclude_sessions: bool | None = None,
        excluded_tables: list[str] | None = None,
        operation_type: str = "EXPORT",
        record_log: bool = True,
        on_table_exported: Callable[[int, int, str, int], None] | None = None,
    ) -> tuple[str, str, DatabaseBackupLog | None]:
        """
        Exports all active database schema DDL, FK-ordered table rows (batched multi-row
        INSERTs), constraints/indexes, and sequence resets into a portable `.sql` file.

        Returns (temp_sql_path, backup_filename, log_record).
        """
        start_ts = time.monotonic()
        omit_tables, backup_filename = DatabaseBackupService._resolve_export_options(
            exclude_sessions=exclude_sessions,
            excluded_tables=excluded_tables,
            extension=".sql",
        )

        conn = connections["default"]
        source_display = _format_db_display(conn.settings_dict)

        tmp = tempfile.NamedTemporaryFile(suffix=".sql", delete=False)
        tmp_path = tmp.name
        tmp.close()

        try:
            ordered_tables = DatabaseBackupService._get_topological_tables(conn)
            create_table_sqls, post_data_sqls = DatabaseBackupService._collect_schema_ddl(conn)
            total_rows = 0

            with open(tmp_path, "w", encoding="utf-8", newline="\n") as fp:
                fp.write("-- Life Hub Portable SQL Database Backup\n")
                fp.write("-- LIFEHUB_SQL_BACKUP_V1\n")
                fp.write(
                    f"-- Generated: {timezone.now().isoformat()} | "
                    f"Engine: {conn.vendor} | Source: {source_display}\n"
                )
                fp.write(
                    f"-- Excluded Tables: {', '.join(sorted(omit_tables)) or 'None'}\n\n"
                )
                fp.write("BEGIN;\n")
                if conn.vendor == "postgresql":
                    fp.write("SET CONSTRAINTS ALL DEFERRED;\n")

                fp.write("\n-- >>> SECTION: CREATE_TABLES\n")
                for ddl in create_table_sqls:
                    fp.write(f"{ddl}\n")

                fp.write("\n-- >>> SECTION: DATA\n")
                total_ordered = len(ordered_tables)
                with conn.cursor() as cur:
                    raw_cur = getattr(cur, "cursor", cur)
                    for idx, table_name in enumerate(ordered_tables, start=1):
                        if table_name in omit_tables:
                            fp.write(f"-- TABLE_DATA: {table_name} 0 SKIPPED\n")
                            if on_table_exported is not None:
                                on_table_exported(idx, total_ordered, table_name, 0)
                            continue

                        desc = conn.introspection.get_table_description(cur, table_name)
                        columns = [col.name for col in desc]
                        q_table = conn.ops.quote_name(table_name)
                        q_cols = ", ".join(conn.ops.quote_name(c) for c in columns)

                        cur.execute(f"SELECT COUNT(*) FROM {q_table}")
                        table_rows = int(cur.fetchone()[0] or 0)
                        total_rows += table_rows
                        fp.write(f"\n-- TABLE_DATA: {table_name} {table_rows}\n")

                        if table_rows > 0 and columns:
                            insert_prefix = f"INSERT INTO {q_table} ({q_cols}) VALUES\n"
                            cur.execute(f"SELECT {q_cols} FROM {q_table}")
                            while batch := cur.fetchmany(100):
                                value_tuples = []
                                for row in batch:
                                    formatted = ", ".join(
                                        DatabaseBackupService._format_sql_literal(
                                            raw_cur, conn.vendor, val
                                        )
                                        for val in row
                                    )
                                    value_tuples.append(f"({formatted})")
                                fp.write(insert_prefix + ",\n".join(value_tuples) + ";\n")

                        if on_table_exported is not None:
                            on_table_exported(idx, total_ordered, table_name, table_rows)

                fp.write("\n-- >>> SECTION: CONSTRAINTS_AND_INDEXES\n")
                for ddl in post_data_sqls:
                    fp.write(f"{ddl}\n")

                if conn.vendor == "postgresql":
                    fp.write("\n-- >>> SECTION: SEQUENCES\n")
                    with conn.cursor() as cur:
                        for table_name in ordered_tables:
                            desc = conn.introspection.get_table_description(cur, table_name)
                            q_table = conn.ops.quote_name(table_name)
                            for col in desc:
                                cur.execute(
                                    "SELECT pg_get_serial_sequence(%s, %s)",
                                    [table_name, col.name],
                                )
                                seq_row = cur.fetchone()
                                seq_name = seq_row[0] if seq_row else None
                                if seq_name:
                                    q_col = conn.ops.quote_name(col.name)
                                    seq_lit = "'" + seq_name.replace("'", "''") + "'"
                                    fp.write(
                                        f"SELECT setval({seq_lit}, "
                                        f"COALESCE((SELECT MAX({q_col}) FROM {q_table}), 1), "
                                        f"(SELECT MAX({q_col}) IS NOT NULL FROM {q_table}));\n"
                                    )

                fp.write("\nCOMMIT;\n")

            sql_size = os.path.getsize(tmp_path)
            sql_sha256 = _compute_file_sha256(tmp_path)
            duration_ms = int((time.monotonic() - start_ts) * 1000)

            log_record = None
            if record_log:
                log_record = DatabaseBackupLog.objects.create(
                    operation_type=operation_type,
                    backup_format="SQL_DUMP",
                    file_name=backup_filename,
                    file_size_bytes=sql_size,
                    total_tables=len(ordered_tables),
                    total_rows=total_rows,
                    checksum_sha256=sql_sha256,
                    source_db_display=source_display,
                    target_db_display="",
                    status="COMPLETED",
                    details={
                        "duration_ms": duration_ms,
                        "excluded_tables": sorted(omit_tables),
                        "db_engine": conn.vendor,
                    },
                    created_by=created_by if getattr(created_by, "is_authenticated", False) else None,
                )
                DatabaseBackupService._trigger_backup_notification(log_record.pk, allow_async=True)

            return tmp_path, backup_filename, log_record
        except Exception as exc:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            if record_log:
                fail_duration_ms = int((time.monotonic() - start_ts) * 1000)
                fail_log = DatabaseBackupLog.objects.create(
                    operation_type=operation_type,
                    backup_format="SQL_DUMP",
                    file_name=backup_filename,
                    source_db_display=source_display,
                    status="FAILED",
                    details={"duration_ms": fail_duration_ms},
                    error_message=str(exc),
                    created_by=created_by if getattr(created_by, "is_authenticated", False) else None,
                )
                DatabaseBackupService._trigger_backup_notification(fail_log.pk, allow_async=True)
            raise

    @staticmethod
    def create_backup_zip_file(
        *,
        created_by: Any = None,
        exclude_sessions: bool | None = None,
        excluded_tables: list[str] | None = None,
        operation_type: str = "EXPORT",
        record_log: bool = True,
        on_table_exported: Callable[[int, int, str, int], None] | None = None,
    ) -> tuple[str, str, DatabaseBackupLog | None]:
        """
        Exports all active database tables in FK topological order into a streamed
        ZIP archive with manifest.json and per-table SHA-256 checksums.

        Returns (temp_zip_path, backup_filename, log_record).
        Caller is responsible for unlinking temp_zip_path (e.g. via CleanupTempFileWrapper).
        """
        start_ts = time.monotonic()
        omit_tables, backup_filename = DatabaseBackupService._resolve_export_options(
            exclude_sessions=exclude_sessions,
            excluded_tables=excluded_tables,
            extension=".zip",
        )

        conn = connections["default"]
        source_display = _format_db_display(conn.settings_dict)

        tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tmp_path = tmp.name
        tmp.close()

        try:
            ordered_tables = DatabaseBackupService._get_topological_tables(conn)
            manifest_tables: list[dict[str, Any]] = []
            total_rows = 0

            applied_migrations: list[list[str]] = []
            if "django_migrations" in ordered_tables:
                with conn.cursor() as cur:
                    cur.execute("SELECT app, name FROM django_migrations ORDER BY app, id")
                    applied_migrations = [[str(r[0]), str(r[1])] for r in cur.fetchall()]

            with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                total_ordered = len(ordered_tables)
                for idx, table_name in enumerate(ordered_tables, start=1):
                    if table_name in omit_tables:
                        with conn.cursor() as cur:
                            desc = conn.introspection.get_table_description(cur, table_name)
                            cols = [col.name for col in desc]
                        manifest_tables.append(
                            {
                                "table_name": table_name,
                                "columns": cols,
                                "row_count": 0,
                                "archive_path": None,
                                "csv_bytes": 0,
                                "sha256": None,
                                "skipped_data": True,
                            }
                        )
                        if on_table_exported is not None:
                            on_table_exported(idx, total_ordered, table_name, 0)
                        continue

                    archive_path = f"tables/{table_name}.csv"
                    meta = DatabaseBackupService._export_table_to_zip(
                        conn=conn,
                        zf=zf,
                        table_name=table_name,
                        archive_path=archive_path,
                    )
                    total_rows += meta["row_count"]
                    manifest_tables.append(meta)
                    if on_table_exported is not None:
                        on_table_exported(idx, total_ordered, table_name, meta["row_count"])

                manifest = {
                    "schema_version": "1.0",
                    "backup_format": "ZIP_COPY",
                    "db_engine": conn.vendor,
                    "source_db_display": source_display,
                    "created_at": timezone.now().isoformat(),
                    "excluded_tables": sorted(omit_tables),
                    "total_tables": len(manifest_tables),
                    "total_rows": total_rows,
                    "django_migrations": applied_migrations,
                    "tables": manifest_tables,
                }
                zf.writestr(MANIFEST_FILENAME, json.dumps(manifest, indent=2))

            zip_size = os.path.getsize(tmp_path)
            zip_sha256 = _compute_file_sha256(tmp_path)
            duration_ms = int((time.monotonic() - start_ts) * 1000)

            log_record = None
            if record_log:
                log_record = DatabaseBackupLog.objects.create(
                    operation_type=operation_type,
                    backup_format="ZIP_COPY",
                    file_name=backup_filename,
                    file_size_bytes=zip_size,
                    total_tables=len(manifest_tables),
                    total_rows=total_rows,
                    checksum_sha256=zip_sha256,
                    source_db_display=source_display,
                    target_db_display="",
                    status="COMPLETED",
                    details={
                        "duration_ms": duration_ms,
                        "excluded_tables": sorted(omit_tables),
                        "db_engine": conn.vendor,
                    },
                    created_by=created_by if getattr(created_by, "is_authenticated", False) else None,
                )
                DatabaseBackupService._trigger_backup_notification(log_record.pk, allow_async=True)

            return tmp_path, backup_filename, log_record
        except Exception as exc:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            if record_log:
                fail_duration_ms = int((time.monotonic() - start_ts) * 1000)
                fail_log = DatabaseBackupLog.objects.create(
                    operation_type=operation_type,
                    backup_format="ZIP_COPY",
                    file_name=backup_filename,
                    source_db_display=source_display,
                    status="FAILED",
                    details={"duration_ms": fail_duration_ms},
                    error_message=str(exc),
                    created_by=created_by if getattr(created_by, "is_authenticated", False) else None,
                )
                DatabaseBackupService._trigger_backup_notification(fail_log.pk, allow_async=True)
            raise

    @staticmethod
    def _validate_backup_zip(zf: zipfile.ZipFile) -> dict[str, Any]:
        names = set(zf.namelist())
        if MANIFEST_FILENAME not in names:
            raise ValidationError({"file": [f"Invalid database backup archive: missing {MANIFEST_FILENAME}."]})

        try:
            manifest = json.loads(zf.read(MANIFEST_FILENAME).decode("utf-8"))
        except Exception as exc:
            raise ValidationError({"file": [f"Corrupted {MANIFEST_FILENAME} inside backup archive."]}) from exc

        tables = manifest.get("tables")
        if not isinstance(tables, list) or not tables:
            raise ValidationError({"file": ["Backup manifest contains no table definitions."]})

        for item in tables:
            if item.get("skipped_data"):
                continue
            arch_path = item.get("archive_path")
            expected_sha = item.get("sha256")
            if not arch_path or arch_path not in names:
                raise ValidationError(
                    {"file": [f"Missing table payload '{arch_path}' in backup archive."]}
                )
            if expected_sha:
                hasher = hashlib.sha256()
                with zf.open(arch_path, "r") as entry_fp:
                    while chunk := entry_fp.read(65536):
                        hasher.update(chunk)
                if hasher.hexdigest() != expected_sha:
                    raise ValidationError(
                        {
                            "file": [
                                f"Checksum mismatch for '{item.get('table_name')}'. Backup archive may be corrupted."
                            ]
                        }
                    )

        return manifest

    @staticmethod
    def _truncate_target_tables(target_conn: Any, tables: list[str]) -> None:
        if not tables:
            return
        with target_conn.cursor() as cur:
            if target_conn.vendor == "postgresql":
                quoted = ", ".join(target_conn.ops.quote_name(t) for t in tables)
                cur.execute(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE")
            elif target_conn.vendor == "sqlite":
                cur.execute("PRAGMA foreign_keys = OFF")
                for table in tables:
                    cur.execute(f"DELETE FROM {target_conn.ops.quote_name(table)}")
                try:
                    cur.execute("DELETE FROM sqlite_sequence")
                except Exception:
                    pass
                cur.execute("PRAGMA foreign_keys = ON")
            else:
                for table in reversed(tables):
                    cur.execute(f"DELETE FROM {target_conn.ops.quote_name(table)}")

    @staticmethod
    def _reset_postgres_sequences(target_conn: Any, tables: list[str]) -> None:
        if target_conn.vendor != "postgresql":
            return
        with target_conn.cursor() as cur:
            for table_name in tables:
                desc = target_conn.introspection.get_table_description(cur, table_name)
                q_table = target_conn.ops.quote_name(table_name)
                for col in desc:
                    cur.execute(
                        "SELECT pg_get_serial_sequence(%s, %s)",
                        [table_name, col.name],
                    )
                    seq_row = cur.fetchone()
                    seq_name = seq_row[0] if seq_row else None
                    if seq_name:
                        q_col = target_conn.ops.quote_name(col.name)
                        cur.execute(
                            f"""
                            SELECT setval(
                                %s,
                                COALESCE((SELECT MAX({q_col}) FROM {q_table}), 1),
                                (SELECT MAX({q_col}) IS NOT NULL FROM {q_table})
                            )
                            """,
                            [seq_name],
                        )

    @staticmethod
    def _import_table_from_zip(
        target_conn: Any,
        zf: zipfile.ZipFile,
        table_meta: dict[str, Any],
        tracker: RestoreProgressTracker | None = None,
    ) -> int:
        table_name = table_meta["table_name"]
        archive_path = table_meta.get("archive_path")
        expected_rows = int(table_meta.get("row_count") or 0)
        table_bytes_total = 0
        if archive_path:
            try:
                table_bytes_total = int(zf.getinfo(archive_path).file_size or 0)
            except KeyError:
                table_bytes_total = 0

        if tracker is not None:
            tracker.start_table(table_name, table_bytes_total)

        if table_meta.get("skipped_data") or not archive_path or expected_rows == 0:
            if tracker is not None:
                tracker.finish_table(0, table_bytes_total)
            return 0

        with target_conn.cursor() as cur:
            target_desc = target_conn.introspection.get_table_description(cur, table_name)
            valid_target_cols = {col.name for col in target_desc}

        with zf.open(archive_path, "r") as peek_raw:
            peek_text = io.TextIOWrapper(peek_raw, encoding="utf-8", newline="")
            reader = csv.reader(peek_text)
            header_cols = next(reader, None)
            peek_text.detach()

        if not header_cols:
            if tracker is not None:
                tracker.finish_table(0, table_bytes_total)
            return 0

        unknown_cols = [c for c in header_cols if c not in valid_target_cols]
        if unknown_cols:
            raise ValidationError(
                {
                    "file": [
                        f"Schema mismatch in table '{table_name}': unknown columns {', '.join(unknown_cols)}."
                    ]
                }
            )

        q_table = target_conn.ops.quote_name(table_name)
        quoted_cols = ", ".join(target_conn.ops.quote_name(c) for c in header_cols)

        if target_conn.vendor == "postgresql":
            with target_conn.cursor() as cur:
                with zf.open(archive_path, "r") as raw_stream:
                    copy_sql = (
                        f"COPY {q_table} ({quoted_cols}) FROM STDIN "
                        f"WITH (FORMAT CSV, HEADER true, NULL '{NULL_SENTINEL}')"
                    )
                    cur.copy_expert(
                        copy_sql,
                        _BinaryCopyReader(
                            raw_stream,
                            on_bytes_read=tracker.add_bytes if tracker is not None else None,
                        ),
                    )
        else:
            placeholders = ", ".join(["%s"] * len(header_cols))
            insert_sql = f"INSERT INTO {q_table} ({quoted_cols}) VALUES ({placeholders})"
            with target_conn.cursor() as cur:
                col_types: dict[str, str] = {}
                if target_conn.vendor == "sqlite":
                    cur.execute(f"PRAGMA table_info({q_table})")
                    col_types = {str(r[1]): str(r[2] or "").upper() for r in cur.fetchall()}

                def _coerce_sqlite_cell(col_name: str, cell: str) -> Any:
                    if cell == NULL_SENTINEL:
                        return None
                    dtype = col_types.get(col_name, "")
                    if "BOOL" in dtype:
                        if cell in ("True", "true", "1"):
                            return 1
                        if cell in ("False", "false", "0"):
                            return 0
                    if "INT" in dtype:
                        try:
                            return int(cell)
                        except ValueError:
                            if cell in ("True", "true"):
                                return 1
                            if cell in ("False", "false"):
                                return 0
                    if any(k in dtype for k in ("REAL", "FLOAT", "DOUBLE")):
                        try:
                            return float(cell)
                        except ValueError:
                            pass
                    return cell

                with zf.open(archive_path, "r") as raw_stream:
                    text_stream = io.TextIOWrapper(raw_stream, encoding="utf-8", newline="")
                    reader = csv.reader(text_stream)
                    next(reader, None)  # skip header
                    batch: list[list[Any]] = []
                    approx_per_row = max(1, table_bytes_total // max(1, expected_rows))
                    for row in reader:
                        parsed_row = [
                            _coerce_sqlite_cell(col_name, cell)
                            for col_name, cell in zip(header_cols, row)
                        ]
                        batch.append(parsed_row)
                        if len(batch) >= 500:
                            cur.executemany(insert_sql, batch)
                            if tracker is not None:
                                tracker.add_bytes(len(batch) * approx_per_row)
                            batch.clear()
                    if batch:
                        cur.executemany(insert_sql, batch)
                        if tracker is not None:
                            tracker.add_bytes(len(batch) * approx_per_row)
                    text_stream.detach()

        with target_conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM {q_table}")
            imported = int(cur.fetchone()[0] or 0)
        if tracker is not None:
            tracker.finish_table(imported, table_bytes_total)
        return imported

    @staticmethod
    def _import_tables_in_transaction(
        target_conn: Any,
        alias: str,
        zf: zipfile.ZipFile,
        target_ordered_tables: list[str],
        manifest_by_table: dict[str, dict[str, Any]],
        tracker: RestoreProgressTracker | None = None,
    ) -> tuple[int, int, list[dict[str, Any]], list[dict[str, Any]]]:
        restored_tables = 0
        restored_rows = 0
        mismatches: list[dict[str, Any]] = []
        table_results: list[dict[str, Any]] = []

        if tracker is not None:
            tracker.set_phase(
                "restoring",
                "Restoring database tables",
                tracker.restore_start_pct,
                "Streaming backup tables to target database...",
            )

        with transaction.atomic(using=alias):
            if target_conn.vendor == "postgresql":
                with target_conn.cursor() as cur:
                    cur.execute("SET CONSTRAINTS ALL DEFERRED")

            for table_name in target_ordered_tables:
                meta = manifest_by_table.get(table_name)
                if not meta:
                    continue
                imported_count = DatabaseBackupService._import_table_from_zip(
                    target_conn,
                    zf,
                    meta,
                    tracker=tracker,
                )
                expected_count = int(meta.get("row_count") or 0)
                restored_tables += 1
                restored_rows += imported_count
                if not meta.get("skipped_data") and imported_count != expected_count:
                    mismatches.append(
                        {
                            "table_name": table_name,
                            "expected": expected_count,
                            "actual": imported_count,
                        }
                    )
                table_results.append(
                    {
                        "table_name": table_name,
                        "rows_restored": imported_count,
                        "skipped_data": bool(meta.get("skipped_data")),
                    }
                )

            if tracker is not None:
                tracker.set_phase(
                    "sequences",
                    "Resetting PostgreSQL sequences",
                    97,
                    "Synchronizing primary key sequences...",
                )
            DatabaseBackupService._reset_postgres_sequences(
                target_conn,
                target_ordered_tables,
            )

        return restored_tables, restored_rows, mismatches, table_results

    @staticmethod
    def _sort_models_topologically(models: list[Any]) -> list[Any]:
        by_table = {m._meta.db_table: m for m in models}
        tables = sorted(by_table.keys())
        children_map: dict[str, set[str]] = defaultdict(set)
        indegree: dict[str, int] = {t: 0 for t in tables}

        for table_name in tables:
            model = by_table[table_name]
            for field in model._meta.concrete_fields:
                remote = getattr(field, "remote_field", None)
                rel_model = getattr(remote, "model", None) if remote else None
                if rel_model is not None and not isinstance(rel_model, str):
                    parent_table = rel_model._meta.db_table
                    if parent_table in by_table and parent_table != table_name:
                        if table_name not in children_map[parent_table]:
                            children_map[parent_table].add(table_name)
                            indegree[table_name] += 1

        queue = deque(sorted(t for t, deg in indegree.items() if deg == 0))
        ordered: list[Any] = []
        while queue:
            node = queue.popleft()
            ordered.append(by_table[node])
            for child in sorted(children_map.get(node, ())):
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)

        if len(ordered) < len(tables):
            seen = {m._meta.db_table for m in ordered}
            for t in tables:
                if t not in seen:
                    ordered.append(by_table[t])
        return ordered

    @staticmethod
    def _migrate_target_schema_with_progress(
        *,
        target_conn: Any,
        alias: str,
        truncate_existing: bool,
        expected_tables_total: int,
        tracker: RestoreProgressTracker | None = None,
    ) -> None:
        mig_start_pct = max(5, (tracker.restore_start_pct - 24) if tracker else 6)
        mig_end_pct = max(mig_start_pct + 5, (tracker.restore_start_pct - 2) if tracker else 28)

        with target_conn.cursor() as cur:
            existing_tables = set(target_conn.introspection.table_names(cur))

        # Fast path on empty target DB when truncating before import:
        # creates every table one-by-one from the migration project state with live counts,
        # skipping redundant RunPython seed inserts & post_migrate rows that TRUNCATE clears anyway.
        if len(existing_tables) == 0 and truncate_existing:
            project_state = MigrationLoader(None, ignore_no_migrations=True).project_state()
            raw_models = [
                m
                for m in project_state.apps.get_models(include_auto_created=False)
                if m._meta.managed and not m._meta.proxy
            ]
            ordered_models = DatabaseBackupService._sort_models_topologically(raw_models)
            auto_m2m_counts = {
                m._meta.db_table: sum(
                    1
                    for f in m._meta.local_many_to_many
                    if getattr(getattr(f, "remote_field", None), "through", None)
                    and f.remote_field.through._meta.auto_created
                )
                for m in ordered_models
            }
            total_schema_tables = 1 + len(ordered_models) + sum(auto_m2m_counts.values())

            if tracker is not None:
                tracker.set_phase(
                    "migrating",
                    "Migrating database tables",
                    mig_start_pct,
                    f"Total tables: {total_schema_tables} • Migrated: 0 • Remaining: {total_schema_tables}",
                    force=True,
                    schema_tables_total=total_schema_tables,
                    schema_tables_done=0,
                    schema_tables_remaining=total_schema_tables,
                    current_schema_table="django_migrations",
                )

            MigrationRecorder(target_conn).ensure_schema()
            done = 1
            remaining = max(0, total_schema_tables - done)
            if tracker is not None:
                pct = mig_start_pct + int((done / total_schema_tables) * (mig_end_pct - mig_start_pct))
                tracker.set_phase(
                    "migrating",
                    "Migrating database tables",
                    pct,
                    f"Migrating django_migrations ({done}/{total_schema_tables} • {remaining} remaining)...",
                    force=False,
                    min_interval=0.5,
                    schema_tables_total=total_schema_tables,
                    schema_tables_done=done,
                    schema_tables_remaining=remaining,
                    current_schema_table="django_migrations",
                )

            with target_conn.schema_editor() as editor:
                for model in ordered_models:
                    table_name = model._meta.db_table
                    editor.create_model(model)
                    done += 1 + auto_m2m_counts.get(table_name, 0)
                    remaining = max(0, total_schema_tables - done)
                    pct = mig_start_pct + int(
                        (done / total_schema_tables) * (mig_end_pct - mig_start_pct)
                    )
                    if tracker is not None:
                        tracker.set_phase(
                            "migrating",
                            "Migrating database tables",
                            pct,
                            f"Migrating {table_name} ({done}/{total_schema_tables} • {remaining} remaining)...",
                            force=(done == total_schema_tables),
                            min_interval=0.5,
                            schema_tables_total=total_schema_tables,
                            schema_tables_done=done,
                            schema_tables_remaining=remaining,
                            current_schema_table=table_name,
                        )

                if tracker is not None and getattr(editor, "deferred_sql", None):
                    tracker.set_phase(
                        "migrating",
                        "Finalizing indexes & foreign keys",
                        mig_end_pct,
                        f"Applying {len(editor.deferred_sql)} constraint/index statements across {total_schema_tables} tables...",
                        force=True,
                        schema_tables_total=total_schema_tables,
                        schema_tables_done=total_schema_tables,
                        schema_tables_remaining=0,
                        current_schema_table="",
                    )
            return

        # Incremental MigrationExecutor path when target DB already contains tables or truncate=False
        def _run_incremental_executor() -> None:
            executor = MigrationExecutor(target_conn)
            targets = executor.loader.graph.leaf_nodes()
            plan = executor.migration_plan(targets)
            total_migs = len(plan)
            total_schema_tables = max(expected_tables_total, len(existing_tables), 1)
            mig_state = {"applied": 0}

            if tracker is not None:
                done_tbls = len(existing_tables)
                rem_tbls = max(0, total_schema_tables - done_tbls)
                tracker.set_phase(
                    "migrating",
                    "Migrating database tables",
                    mig_start_pct,
                    f"Total tables: {total_schema_tables} • Migrated: {done_tbls} • Remaining: {rem_tbls}",
                    force=True,
                    schema_tables_total=total_schema_tables,
                    schema_tables_done=done_tbls,
                    schema_tables_remaining=rem_tbls,
                    current_schema_table="",
                )

            def _progress_cb(action: str, migration: Any = None, fake: bool = False) -> None:
                if tracker is None:
                    return
                if action == "apply_start" and migration is not None:
                    mig_label = f"{migration.app_label}.{migration.name}"
                    tracker.set_phase(
                        "migrating",
                        "Migrating database tables",
                        tracker.state.get("percent", mig_start_pct),
                        f"Applying migration {mig_label}...",
                        force=False,
                        min_interval=0.7,
                        current_schema_table=mig_label,
                    )
                elif action == "apply_success" and migration is not None:
                    mig_state["applied"] += 1
                    with target_conn.cursor() as cur:
                        done_tbls = len(target_conn.introspection.table_names(cur))
                    total_tbls = max(total_schema_tables, done_tbls)
                    rem_tbls = max(0, total_tbls - done_tbls)
                    ratio = mig_state["applied"] / max(1, total_migs)
                    pct = mig_start_pct + int(ratio * (mig_end_pct - mig_start_pct))
                    tracker.set_phase(
                        "migrating",
                        "Migrating database tables",
                        pct,
                        f"Migrated {done_tbls}/{total_tbls} tables ({rem_tbls} remaining) • {migration.app_label}.{migration.name}",
                        force=(mig_state["applied"] >= total_migs),
                        min_interval=0.6,
                        schema_tables_total=total_tbls,
                        schema_tables_done=done_tbls,
                        schema_tables_remaining=rem_tbls,
                        current_schema_table=f"{migration.app_label}.{migration.name}",
                    )

            executor.progress_callback = _progress_cb
            if plan:
                executor.migrate(targets, plan=plan)

            with target_conn.cursor() as cur:
                final_tbls = len(target_conn.introspection.table_names(cur))
            if tracker is not None:
                tracker.set_phase(
                    "migrating",
                    "Migrating database tables",
                    mig_end_pct,
                    f"Schema ready: {final_tbls} tables migrated (0 remaining).",
                    force=True,
                    schema_tables_total=max(total_schema_tables, final_tbls),
                    schema_tables_done=final_tbls,
                    schema_tables_remaining=0,
                    current_schema_table="",
                )

        if alias == "default":
            _run_incremental_executor()
        else:
            with target_db_migration_context(alias):
                _run_incremental_executor()

        if not truncate_existing:
            # Ensure ContentTypes / Permissions exist when appending without truncating
            if alias == "default":
                call_command("migrate", database=alias, interactive=False, verbosity=0)
            else:
                with target_db_migration_context(alias):
                    call_command("migrate", database=alias, interactive=False, verbosity=0)

    @staticmethod
    def _restore_zip_onto_connection(
        *,
        target_conn: Any,
        alias: str,
        zf: zipfile.ZipFile,
        manifest: dict[str, Any],
        run_migrations: bool,
        truncate_existing: bool,
        tracker: RestoreProgressTracker | None = None,
    ) -> tuple[int, int, list[dict[str, Any]], list[dict[str, Any]]]:
        manifest_by_table = {item["table_name"]: item for item in manifest["tables"]}

        with target_conn.cursor() as cur:
            cur.execute("SELECT 1")

        if run_migrations:
            DatabaseBackupService._migrate_target_schema_with_progress(
                target_conn=target_conn,
                alias=alias,
                truncate_existing=truncate_existing,
                expected_tables_total=len(manifest_by_table),
                tracker=tracker,
            )

        target_ordered_tables = DatabaseBackupService._get_topological_tables(target_conn)
        target_table_set = set(target_ordered_tables)

        missing_tables = [t for t in manifest_by_table.keys() if t not in target_table_set]
        if missing_tables and run_migrations:
            if alias == "default":
                call_command("migrate", "--run-syncdb", database=alias, interactive=False, verbosity=0)
            else:
                with target_db_migration_context(alias):
                    call_command("migrate", "--run-syncdb", database=alias, interactive=False, verbosity=0)
            target_ordered_tables = DatabaseBackupService._get_topological_tables(target_conn)
            target_table_set = set(target_ordered_tables)
            missing_tables = [t for t in manifest_by_table.keys() if t not in target_table_set]

        if missing_tables:
            raise ValidationError(
                {
                    "target_db_url": [
                        "Target database is missing required tables: "
                        + ", ".join(missing_tables[:10])
                        + ". Keep 'Run migrations first' enabled for empty databases."
                    ]
                }
            )

        if truncate_existing:
            if tracker is not None:
                trunc_pct = max(10, tracker.restore_start_pct - 1)
                tracker.set_phase(
                    "truncating",
                    "Clearing seeded target rows",
                    trunc_pct,
                    "Preparing clean target tables before import...",
                )
            tables_to_truncate = [
                t
                for t in target_ordered_tables
                if t != "django_migrations" or t in manifest_by_table
            ]
            DatabaseBackupService._truncate_target_tables(
                target_conn,
                tables_to_truncate,
            )

        if target_conn.vendor == "sqlite":
            with target_conn.cursor() as cur:
                cur.execute("PRAGMA foreign_keys = OFF")
            try:
                return DatabaseBackupService._import_tables_in_transaction(
                    target_conn,
                    alias,
                    zf,
                    target_ordered_tables,
                    manifest_by_table,
                    tracker=tracker,
                )
            finally:
                with target_conn.cursor() as cur:
                    cur.execute("PRAGMA foreign_keys = ON")

        return DatabaseBackupService._import_tables_in_transaction(
            target_conn,
            alias,
            zf,
            target_ordered_tables,
            manifest_by_table,
            tracker=tracker,
        )

    @staticmethod
    def _stage_upload_to_temp_file(file_obj: Any, suffix: str = ".bin") -> tuple[str, int, str]:
        tmp_upload = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        tmp_upload_path = tmp_upload.name
        try:
            if hasattr(file_obj, "seek"):
                file_obj.seek(0)
            if hasattr(file_obj, "chunks"):
                for chunk in file_obj.chunks():
                    tmp_upload.write(chunk)
            else:
                while chunk := file_obj.read(65536):
                    tmp_upload.write(chunk)
            tmp_upload.close()
            return tmp_upload_path, os.path.getsize(tmp_upload_path), _compute_file_sha256(tmp_upload_path)
        except Exception:
            try:
                tmp_upload.close()
            except Exception:
                pass
            if os.path.exists(tmp_upload_path):
                os.unlink(tmp_upload_path)
            raise

    @staticmethod
    def _iter_sql_statements_from_file(
        sql_path: str,
    ) -> Iterator[tuple[str, int, str, str]]:
        """
        Incrementally lexes a UTF-8 SQL dump file into executable statements while
        tracking `-- >>> SECTION:` and `-- TABLE_DATA:` metadata comments and
        handling `'...'`, `E'...'`, `"..."`, `$$...$$`, `--`, and nested `/* ... */`.
        """
        state = "normal"
        is_e_string = False
        escape_next = False
        block_depth = 0
        dollar_tag = ""
        buf: list[str] = []
        bytes_read = 0
        current_section = ""
        current_table = ""

        dollar_re = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)?\$")
        section_re = re.compile(r"^--\s*>>>\s*SECTION:\s*([A-Z0-9_]+)")
        table_re = re.compile(r"^--\s*TABLE_DATA:\s*([a-zA-Z0-9_]+)")

        with open(sql_path, "r", encoding="utf-8", errors="strict") as fp:
            for line in fp:
                bytes_read += len(line.encode("utf-8"))
                n = len(line)
                i = 0
                while i < n:
                    ch = line[i]
                    if state == "normal":
                        if ch == "-" and i + 1 < n and line[i + 1] == "-":
                            comment_text = line[i:].strip()
                            sec_m = section_re.match(comment_text)
                            if sec_m:
                                current_section = sec_m.group(1)
                            tbl_m = table_re.match(comment_text)
                            if tbl_m:
                                current_table = tbl_m.group(1)
                            if buf and not buf[-1].endswith("\n"):
                                buf.append("\n")
                            break
                        if ch == "/" and i + 1 < n and line[i + 1] == "*":
                            state = "block_comment"
                            block_depth = 1
                            i += 2
                            continue
                        if ch == "'":
                            prev_ch = buf[-1][-1] if (buf and buf[-1]) else ""
                            before_prev = (
                                buf[-1][-2]
                                if (buf and len(buf[-1]) >= 2)
                                else ""
                            )
                            is_e_string = prev_ch in ("e", "E") and not (
                                before_prev.isalnum() or before_prev == "_"
                            )
                            escape_next = False
                            state = "single_quote"
                            buf.append(ch)
                            i += 1
                            continue
                        if ch == '"':
                            state = "double_quote"
                            buf.append(ch)
                            i += 1
                            continue
                        if ch == "$":
                            dm = dollar_re.match(line[i:])
                            if dm:
                                dollar_tag = dm.group(0)
                                state = "dollar_quote"
                                buf.append(dollar_tag)
                                i += len(dollar_tag)
                                continue
                        if ch == "\\" and not "".join(buf).strip():
                            raise ValidationError(
                                {
                                    "file": [
                                        "Unsupported psql backslash meta-command in SQL file. "
                                        "Export via Life Hub (.sql/.zip) or pg_dump with --inserts without meta-commands."
                                    ]
                                }
                            )
                        if ch == ";":
                            stmt = "".join(buf).strip()
                            buf.clear()
                            if stmt:
                                yield stmt, bytes_read, current_section, current_table
                            i += 1
                            continue
                        buf.append(ch)
                        i += 1
                    elif state == "single_quote":
                        buf.append(ch)
                        if is_e_string:
                            if escape_next:
                                escape_next = False
                            elif ch == "\\":
                                escape_next = True
                            elif ch == "'":
                                if i + 1 < n and line[i + 1] == "'":
                                    buf.append("'")
                                    i += 2
                                    continue
                                state = "normal"
                                is_e_string = False
                        elif ch == "'":
                            if i + 1 < n and line[i + 1] == "'":
                                buf.append("'")
                                i += 2
                                continue
                            state = "normal"
                        i += 1
                    elif state == "double_quote":
                        buf.append(ch)
                        if ch == '"':
                            if i + 1 < n and line[i + 1] == '"':
                                buf.append('"')
                                i += 2
                                continue
                            state = "normal"
                        i += 1
                    elif state == "block_comment":
                        if ch == "/" and i + 1 < n and line[i + 1] == "*":
                            block_depth += 1
                            i += 2
                        elif ch == "*" and i + 1 < n and line[i + 1] == "/":
                            block_depth -= 1
                            i += 2
                            if block_depth <= 0:
                                state = "normal"
                                if buf and not buf[-1].endswith(" "):
                                    buf.append(" ")
                        else:
                            i += 1
                    elif state == "dollar_quote":
                        if line.startswith(dollar_tag, i):
                            buf.append(dollar_tag)
                            i += len(dollar_tag)
                            dollar_tag = ""
                            state = "normal"
                        else:
                            buf.append(ch)
                            i += 1

        trailing = "".join(buf).strip()
        if trailing:
            yield trailing, bytes_read, current_section, current_table

    @staticmethod
    def _extract_sql_statement_target(stmt: str) -> tuple[str, str | None]:
        """
        Classifies a SQL statement (`CREATE_TABLE`, `DROP_TABLE`, `ALTER_TABLE`,
        `CREATE_INDEX`, `INSERT`, `SEQUENCE`, `TX_CONTROL`, `OTHER`) and extracts
        the referenced table name if applicable.
        """
        normalized = " ".join(stmt.strip().split())
        upper = normalized.upper()
        if upper in (
            "BEGIN",
            "BEGIN TRANSACTION",
            "START TRANSACTION",
            "COMMIT",
            "COMMIT TRANSACTION",
            "END",
            "END TRANSACTION",
            "SET CONSTRAINTS ALL DEFERRED",
        ):
            return "TX_CONTROL", None

        ident = r'(?:(?:"[^"]+"|[a-zA-Z0-9_]+)\.)?(?:"([^"]+)"|([a-zA-Z0-9_]+))'
        for kind, pattern in (
            ("CREATE_TABLE", rf"^CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{ident}"),
            ("DROP_TABLE", rf"^DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?{ident}"),
            ("ALTER_TABLE", rf"^ALTER\s+TABLE\s+(?:ONLY\s+)?{ident}"),
            (
                "CREATE_INDEX",
                rf"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:(?:\"[^\"]+\"|[a-zA-Z0-9_]+)\s+)?ON\s+(?:ONLY\s+)?{ident}",
            ),
            ("INSERT", rf"^INSERT\s+INTO\s+{ident}"),
        ):
            match = re.match(pattern, normalized, re.IGNORECASE)
            if match:
                return kind, (match.group(1) or match.group(2))

        if upper.startswith("SELECT SETVAL"):
            return "SEQUENCE", None
        return "OTHER", None

    @staticmethod
    def _inspect_sql_backup_file(sql_path: str) -> dict[str, Any]:
        source_display = ""
        expected_table_rows: dict[str, int] = {}
        create_tables: list[str] = []
        insert_tables: list[str] = []
        seen_create: set[str] = set()
        seen_insert: set[str] = set()
        stmt_count = 0

        table_meta_re = re.compile(r"^--\s*TABLE_DATA:\s*([a-zA-Z0-9_]+)\s+(\d+)")
        source_re = re.compile(r"^--\s*Generated:.*\|\s*Source:\s*(.+)$")

        try:
            with open(sql_path, "r", encoding="utf-8", errors="strict") as fp:
                for line in fp:
                    stripped = line.strip()
                    if stripped.startswith("--"):
                        tm = table_meta_re.match(stripped)
                        if tm:
                            expected_table_rows[tm.group(1)] = int(tm.group(2))
                        sm = source_re.match(stripped)
                        if sm and not source_display:
                            source_display = sm.group(1).strip()

            for stmt, _offset, _sec, _tbl in DatabaseBackupService._iter_sql_statements_from_file(sql_path):
                stmt_count += 1
                kind, tbl_name = DatabaseBackupService._extract_sql_statement_target(stmt)
                if kind == "CREATE_TABLE" and tbl_name and tbl_name not in seen_create:
                    seen_create.add(tbl_name)
                    create_tables.append(tbl_name)
                elif kind == "INSERT" and tbl_name and tbl_name not in seen_insert:
                    seen_insert.add(tbl_name)
                    insert_tables.append(tbl_name)
        except UnicodeDecodeError as exc:
            raise ValidationError(
                {"file": ["Uploaded .sql file must be valid UTF-8 SQL text or a Life Hub .zip backup."]}
            ) from exc

        if stmt_count == 0 or (not create_tables and not insert_tables and not expected_table_rows):
            raise ValidationError(
                {"file": ["SQL file contains no valid CREATE TABLE or INSERT statements."]}
            )

        all_tables = list(dict.fromkeys([*expected_table_rows.keys(), *create_tables, *insert_tables]))
        return {
            "source_db_display": source_display,
            "statement_count": stmt_count,
            "tables": all_tables,
            "expected_table_rows": expected_table_rows,
            "has_ddl": len(create_tables) > 0,
            "tables_total": len(all_tables),
            "rows_total": sum(expected_table_rows.values()),
            "bytes_total": os.path.getsize(sql_path),
        }

    @staticmethod
    def _restore_sql_onto_connection(
        *,
        target_conn: Any,
        alias: str,
        sql_path: str,
        sql_meta: dict[str, Any],
        run_migrations: bool,
        truncate_existing: bool,
        tracker: RestoreProgressTracker | None = None,
    ) -> tuple[int, int, list[dict[str, Any]], list[dict[str, Any]]]:
        with target_conn.cursor() as cur:
            cur.execute("SELECT 1")
            existing_tables = set(target_conn.introspection.table_names(cur))

        if len(existing_tables) == 0 and not sql_meta["has_ddl"]:
            if not run_migrations:
                raise ValidationError(
                    {
                        "target_db_url": [
                            "Target database is empty and the uploaded SQL file has no CREATE TABLE DDL. Enable 'Run migrations first' or upload a full SQL/ZIP backup."
                        ]
                    }
                )
            DatabaseBackupService._migrate_target_schema_with_progress(
                target_conn=target_conn,
                alias=alias,
                truncate_existing=truncate_existing,
                expected_tables_total=max(1, sql_meta["tables_total"]),
                tracker=tracker,
            )
            with target_conn.cursor() as cur:
                existing_tables = set(target_conn.introspection.table_names(cur))

        if truncate_existing and existing_tables:
            if tracker is not None:
                tracker.set_phase(
                    "truncating",
                    "Clearing seeded target rows",
                    max(10, tracker.restore_start_pct - 1),
                    "Clearing existing target rows before SQL import...",
                )
            ordered_existing = DatabaseBackupService._get_topological_tables(target_conn)
            sql_table_set = set(sql_meta["tables"])
            tables_to_truncate = [
                t for t in ordered_existing if t != "django_migrations" or t in sql_table_set
            ]
            DatabaseBackupService._truncate_target_tables(target_conn, tables_to_truncate)

        preexisting_tables = set(existing_tables)
        dropped_tables: set[str] = set()
        expected_table_rows: dict[str, int] = sql_meta["expected_table_rows"]
        tables_seen_for_data: list[str] = []
        seen_data_set: set[str] = set()
        has_sequence_sql = False
        bytes_total = max(1, int(sql_meta["bytes_total"] or 1))
        create_tables_expected = max(1, sum(1 for _ in sql_meta["tables"]))
        ddl_created = 0

        def _execute_sql_body() -> None:
            nonlocal has_sequence_sql, ddl_created
            if tracker is not None:
                tracker.restore_start_mono = tracker.restore_start_mono or time.monotonic()

            last_table = ""
            with target_conn.cursor() as cur:
                if target_conn.vendor == "postgresql":
                    cur.execute("SET CONSTRAINTS ALL DEFERRED")

                for stmt, byte_offset, section_name, meta_table in DatabaseBackupService._iter_sql_statements_from_file(
                    sql_path
                ):
                    kind, stmt_table = DatabaseBackupService._extract_sql_statement_target(stmt)
                    if kind == "TX_CONTROL":
                        continue

                    target_table = stmt_table or meta_table or ""
                    if kind == "DROP_TABLE" and target_table:
                        dropped_tables.add(target_table)
                    elif kind in ("CREATE_TABLE", "ALTER_TABLE", "CREATE_INDEX"):
                        if (
                            target_table
                            and target_table in preexisting_tables
                            and target_table not in dropped_tables
                        ):
                            continue

                    # Ignore trailing ::type casts unsupported in SQLite test DBs
                    exec_stmt = stmt
                    if target_conn.vendor == "sqlite" and kind in ("INSERT", "OTHER"):
                        exec_stmt = re.sub(
                            r"::(?:timestamptz|uuid|bytea|jsonb|json|date|time|numeric)\b",
                            "",
                            stmt,
                        )
                        exec_stmt = exec_stmt.replace("'\\x", "X'").replace("::bytea", "")

                    cur.execute(exec_stmt)

                    if kind == "CREATE_TABLE" and tracker is not None:
                        ddl_created += 1
                        rem = max(0, create_tables_expected - ddl_created)
                        tracker.set_phase(
                            "migrating",
                            "Creating tables from SQL script",
                            min(tracker.restore_start_pct - 2, 6 + int((ddl_created / create_tables_expected) * 20)),
                            f"Created {target_table or 'table'} ({ddl_created}/{create_tables_expected})...",
                            force=False,
                            min_interval=0.4,
                            schema_tables_total=create_tables_expected,
                            schema_tables_done=min(ddl_created, create_tables_expected),
                            schema_tables_remaining=rem,
                            current_schema_table=target_table,
                        )
                    elif kind == "INSERT":
                        if target_table and target_table not in seen_data_set:
                            seen_data_set.add(target_table)
                            tables_seen_for_data.append(target_table)
                            if tracker is not None and last_table and last_table != target_table:
                                tracker.state["tables_done"] = len(seen_data_set) - 1
                        last_table = target_table or last_table
                        if tracker is not None:
                            ratio = min(1.0, byte_offset / bytes_total)
                            pct = tracker.restore_start_pct + int(
                                ratio * (tracker.restore_end_pct - tracker.restore_start_pct)
                            )
                            tracker.state["bytes_done"] = byte_offset
                            tracker.state["current_table"] = last_table
                            tracker.state["tables_done"] = max(0, len(seen_data_set) - 1)
                            elapsed_restore = max(0.001, time.monotonic() - (tracker.restore_start_mono or tracker.start_mono))
                            speed = byte_offset / elapsed_restore
                            tracker.state["speed_bytes_per_sec"] = int(speed)
                            tracker.state["eta_seconds"] = (
                                int(max(0.0, (bytes_total - byte_offset) / speed))
                                if speed > 1
                                else None
                            )
                            tracker.set_phase(
                                "restoring",
                                "Executing SQL restore statements",
                                min(tracker.restore_end_pct, pct),
                                f"Restoring {last_table or 'SQL data'} ({len(seen_data_set)} table(s))...",
                                force=False,
                                min_interval=0.5,
                            )
                    elif kind == "SEQUENCE" or section_name == "SEQUENCES":
                        has_sequence_sql = True
                        if tracker is not None:
                            tracker.set_phase(
                                "sequences",
                                "Resetting PostgreSQL sequences",
                                97,
                                "Synchronizing primary key sequences...",
                                force=False,
                                min_interval=0.5,
                            )

                if not has_sequence_sql and target_conn.vendor == "postgresql":
                    all_target_tables = DatabaseBackupService._get_topological_tables(target_conn)
                    DatabaseBackupService._reset_postgres_sequences(target_conn, all_target_tables)

        if target_conn.vendor == "sqlite":
            with target_conn.cursor() as cur:
                cur.execute("PRAGMA foreign_keys = OFF")
            try:
                with transaction.atomic(using=alias):
                    _execute_sql_body()
            finally:
                with target_conn.cursor() as cur:
                    cur.execute("PRAGMA foreign_keys = ON")
        else:
            with transaction.atomic(using=alias):
                _execute_sql_body()

        verify_tables = list(dict.fromkeys([*expected_table_rows.keys(), *tables_seen_for_data]))
        if not verify_tables:
            verify_tables = DatabaseBackupService._get_topological_tables(target_conn)

        restored_tables = len(verify_tables)
        restored_rows = 0
        mismatches: list[dict[str, Any]] = []
        table_results: list[dict[str, Any]] = []
        with target_conn.cursor() as cur:
            for tbl in verify_tables:
                q_tbl = target_conn.ops.quote_name(tbl)
                cur.execute(f"SELECT COUNT(*) FROM {q_tbl}")
                actual_count = int(cur.fetchone()[0] or 0)
                restored_rows += actual_count
                if tbl in expected_table_rows and actual_count != expected_table_rows[tbl]:
                    mismatches.append(
                        {
                            "table_name": tbl,
                            "expected": expected_table_rows[tbl],
                            "actual": actual_count,
                        }
                    )
                table_results.append(
                    {
                        "table_name": tbl,
                        "rows_restored": actual_count,
                        "skipped_data": False,
                    }
                )

        return restored_tables, restored_rows, mismatches, table_results

    @staticmethod
    def _compute_manifest_totals(zf: zipfile.ZipFile, manifest: dict[str, Any]) -> tuple[int, int, int]:
        tables = manifest.get("tables") or []
        tables_total = len(tables)
        rows_total = 0
        bytes_total = 0
        for item in tables:
            if item.get("skipped_data"):
                continue
            rows_total += int(item.get("row_count") or 0)
            arch_path = item.get("archive_path")
            if arch_path:
                try:
                    bytes_total += int(zf.getinfo(arch_path).file_size or 0)
                except KeyError:
                    pass
        return tables_total, rows_total, bytes_total

    @staticmethod
    def _verify_target_reachable(
        db_config: dict[str, Any],
        target_db_url: str,
    ) -> None:
        alias, target_conn = DatabaseBackupService._open_temp_connection(db_config)
        try:
            with target_conn.cursor() as cur:
                cur.execute("SELECT 1")
        except Exception as exc:
            raise DatabaseBackupService._format_target_connection_error(
                exc, target_db_url, db_config
            ) from exc
        finally:
            DatabaseBackupService._close_temp_connection(alias)

    @staticmethod
    def _run_restore_worker(
        *,
        log_pk: int,
        dbbackup_id: str,
        operation_type: str,
        tmp_upload_path: str,
        backup_format: str = "ZIP_COPY",
        db_config: dict[str, Any],
        target_display: str,
        run_migrations: bool,
        truncate_existing: bool,
        tables_total: int,
        rows_total: int,
        bytes_total: int,
        close_connections: bool,
        restore_start_pct: int = 30,
        start_mono: float | None = None,
    ) -> dict[str, Any] | None:
        start_ts = start_mono if start_mono is not None else time.monotonic()
        base_details = {
            "run_migrations": run_migrations,
            "truncate_existing": truncate_existing,
        }
        tracker = RestoreProgressTracker(
            log_pk,
            base_details,
            tables_total=tables_total,
            rows_total=rows_total,
            bytes_total=bytes_total,
            restore_start_pct=restore_start_pct,
            restore_end_pct=95,
            start_mono=start_ts,
        )
        alias = ""
        try:
            is_sql_backup = backup_format == "SQL_DUMP"
            if is_sql_backup:
                sql_meta = DatabaseBackupService._inspect_sql_backup_file(tmp_upload_path)
                alias, target_conn = DatabaseBackupService._open_temp_connection(db_config)
                restored_tables, restored_rows, mismatches, table_results = (
                    DatabaseBackupService._restore_sql_onto_connection(
                        target_conn=target_conn,
                        alias=alias,
                        sql_path=tmp_upload_path,
                        sql_meta=sql_meta,
                        run_migrations=run_migrations,
                        truncate_existing=truncate_existing,
                        tracker=tracker,
                    )
                )
            else:
                with zipfile.ZipFile(tmp_upload_path, "r") as zf:
                    manifest = json.loads(zf.read(MANIFEST_FILENAME).decode("utf-8"))
                    alias, target_conn = DatabaseBackupService._open_temp_connection(db_config)
                    restored_tables, restored_rows, mismatches, table_results = (
                        DatabaseBackupService._restore_zip_onto_connection(
                            target_conn=target_conn,
                            alias=alias,
                            zf=zf,
                            manifest=manifest,
                            run_migrations=run_migrations,
                            truncate_existing=truncate_existing,
                            tracker=tracker,
                        )
                    )

            duration_ms = int((time.monotonic() - start_ts) * 1000)
            tracker.state.update(
                {
                    "phase": "completed",
                    "phase_label": "Restore completed",
                    "percent": 100,
                    "tables_done": restored_tables,
                    "rows_restored": restored_rows,
                    "current_table": "",
                    "eta_seconds": 0,
                    "elapsed_ms": duration_ms,
                    "message": (
                        f"Completed {restored_tables} table(s) and "
                        f"{restored_rows:,} row(s) in {duration_ms / 1000:.1f}s."
                    ),
                }
            )
            final_details = {
                **base_details,
                "duration_ms": duration_ms,
                "mismatches": mismatches,
                "progress": dict(tracker.state),
            }
            DatabaseBackupLog.objects.filter(pk=log_pk).update(
                total_tables=restored_tables,
                total_rows=restored_rows,
                status="COMPLETED",
                details=final_details,
                updated_at=timezone.now(),
            )
            DatabaseBackupService._trigger_backup_notification(log_pk, allow_async=False)
            return {
                "dbbackup_id": dbbackup_id,
                "operation_type": operation_type,
                "target_db_display": target_display,
                "restored_tables": restored_tables,
                "restored_rows": restored_rows,
                "duration_ms": duration_ms,
                "mismatches": mismatches,
                "table_results": table_results,
            }
        except Exception as exc:
            duration_ms = int((time.monotonic() - start_ts) * 1000)
            tracker.state.update(
                {
                    "phase": "failed",
                    "phase_label": "Operation failed",
                    "eta_seconds": None,
                    "elapsed_ms": duration_ms,
                    "message": str(exc),
                }
            )
            DatabaseBackupLog.objects.filter(pk=log_pk).update(
                status="FAILED",
                error_message=str(exc),
                details={
                    **base_details,
                    "duration_ms": duration_ms,
                    "progress": dict(tracker.state),
                },
                updated_at=timezone.now(),
            )
            DatabaseBackupService._trigger_backup_notification(log_pk, allow_async=False)
            if not close_connections:
                raise
            return None
        finally:
            if alias:
                DatabaseBackupService._close_temp_connection(alias)
            if tmp_upload_path and os.path.exists(tmp_upload_path):
                try:
                    os.unlink(tmp_upload_path)
                except OSError:
                    pass
            if close_connections:
                connections.close_all()

    @staticmethod
    def _run_clone_worker(
        *,
        log_pk: int,
        dbbackup_id: str,
        db_config: dict[str, Any],
        target_display: str,
        exclude_sessions: bool | None,
        run_migrations: bool,
        truncate_existing: bool,
        close_connections: bool,
    ) -> dict[str, Any] | None:
        start_ts = time.monotonic()
        base_details = {
            "run_migrations": run_migrations,
            "truncate_existing": truncate_existing,
            "exclude_sessions": exclude_sessions,
        }
        tracker = RestoreProgressTracker(
            log_pk,
            base_details,
            restore_start_pct=46,
            restore_end_pct=95,
            start_mono=start_ts,
        )
        tmp_path = ""
        try:
            tracker.set_phase(
                "exporting",
                "Exporting active database",
                3,
                "Preparing export snapshot from active database...",
            )

            def _on_export_table(idx: int, total: int, tbl: str, rows: int) -> None:
                pct = 3 + int((idx / max(1, total)) * 19)
                tracker.state["tables_total"] = total
                tracker.state["schema_tables_total"] = total
                tracker.set_phase(
                    "exporting",
                    "Exporting active database",
                    pct,
                    f"Exported {tbl} ({idx}/{total}, {rows:,} rows)...",
                    force=(idx == total),
                    min_interval=0.5,
                )

            tmp_path, backup_filename, _ = DatabaseBackupService.create_backup_zip_file(
                exclude_sessions=exclude_sessions,
                operation_type="CLONE",
                record_log=False,
                on_table_exported=_on_export_table,
            )
            zip_size = os.path.getsize(tmp_path)
            zip_sha256 = _compute_file_sha256(tmp_path)
            with zipfile.ZipFile(tmp_path, "r") as zf:
                manifest = DatabaseBackupService._validate_backup_zip(zf)
                tables_total, rows_total, bytes_total = DatabaseBackupService._compute_manifest_totals(
                    zf, manifest
                )

            DatabaseBackupLog.objects.filter(pk=log_pk).update(
                file_name=backup_filename,
                file_size_bytes=zip_size,
                checksum_sha256=zip_sha256,
                updated_at=timezone.now(),
            )
            return DatabaseBackupService._run_restore_worker(
                log_pk=log_pk,
                dbbackup_id=dbbackup_id,
                operation_type="CLONE",
                tmp_upload_path=tmp_path,
                backup_format="ZIP_COPY",
                db_config=db_config,
                target_display=target_display,
                run_migrations=run_migrations,
                truncate_existing=truncate_existing,
                tables_total=tables_total,
                rows_total=rows_total,
                bytes_total=bytes_total,
                close_connections=close_connections,
                restore_start_pct=46,
                start_mono=start_ts,
            )
        except Exception as exc:
            duration_ms = int((time.monotonic() - start_ts) * 1000)
            tracker.state.update(
                {
                    "phase": "failed",
                    "phase_label": "Clone failed",
                    "elapsed_ms": duration_ms,
                    "message": str(exc),
                }
            )
            DatabaseBackupLog.objects.filter(pk=log_pk).update(
                status="FAILED",
                error_message=str(exc),
                details={
                    **base_details,
                    "duration_ms": duration_ms,
                    "progress": dict(tracker.state),
                },
                updated_at=timezone.now(),
            )
            DatabaseBackupService._trigger_backup_notification(log_pk, allow_async=False)
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            if not close_connections:
                raise
            return None
        finally:
            if close_connections:
                connections.close_all()

    @staticmethod
    def start_async_restore_job(
        *,
        zip_file_obj: Any,
        target_db_url: str,
        run_migrations: bool = True,
        truncate_existing: bool = True,
        executed_by: Any = None,
        operation_type: str = "RESTORE",
        backup_filename: str | None = None,
        allow_sqlite_for_test: bool = False,
        run_in_background: bool = True,
    ) -> tuple[DatabaseBackupLog, dict[str, Any] | None]:
        """
        Synchronously validates the ZIP archive and target DB connectivity, creates a
        PENDING DatabaseBackupLog record, and launches the restore worker either in a
        daemon background thread (default) or inline (for synchronous tests).
        """
        db_config = DatabaseBackupService.parse_target_db_url(
            target_db_url,
            allow_sqlite_for_test=allow_sqlite_for_test,
        )
        target_display = (
            _format_db_display(db_config)
            if allow_sqlite_for_test
            else mask_database_url(target_db_url)
        )
        source_display = _format_db_display(connections["default"].settings_dict)
        uploaded_name = (
            backup_filename
            or getattr(zip_file_obj, "name", "database_backup.zip")
            or "database_backup.zip"
        )
        uploaded_name = os.path.basename(str(uploaded_name))[:255]

        tmp_upload_path = ""
        try:
            is_sql_hint = uploaded_name.lower().endswith(".sql")
            tmp_upload_path, file_size, file_sha256 = DatabaseBackupService._stage_upload_to_temp_file(
                zip_file_obj,
                suffix=".sql" if is_sql_hint else ".zip",
            )
            if zipfile.is_zipfile(tmp_upload_path):
                backup_format = "ZIP_COPY"
                try:
                    with zipfile.ZipFile(tmp_upload_path, "r") as zf:
                        manifest = DatabaseBackupService._validate_backup_zip(zf)
                        tables_total, rows_total, bytes_total = DatabaseBackupService._compute_manifest_totals(
                            zf, manifest
                        )
                        meta_source_display = manifest.get("source_db_display") or source_display
                except zipfile.BadZipFile as exc:
                    raise ValidationError({"file": ["Invalid ZIP archive uploaded."]}) from exc
            elif is_sql_hint:
                backup_format = "SQL_DUMP"
                sql_meta = DatabaseBackupService._inspect_sql_backup_file(tmp_upload_path)
                tables_total = sql_meta["tables_total"]
                rows_total = sql_meta["rows_total"]
                bytes_total = sql_meta["bytes_total"]
                meta_source_display = sql_meta.get("source_db_display") or source_display
            else:
                raise ValidationError(
                    {
                        "file": [
                            "Invalid backup file format. Upload a Life Hub CSV ZIP (.zip) or SQL dump (.sql) file."
                        ]
                    }
                )

            DatabaseBackupService._verify_target_reachable(db_config, target_db_url)

            initial_progress = {
                "phase": "validating",
                "phase_label": "Validated backup & target connection",
                "percent": 5,
                "schema_tables_total": tables_total,
                "schema_tables_done": 0,
                "schema_tables_remaining": tables_total,
                "current_schema_table": "",
                "tables_total": tables_total,
                "tables_done": 0,
                "rows_total": rows_total,
                "rows_restored": 0,
                "current_table": "",
                "current_table_bytes_done": 0,
                "current_table_bytes_total": 0,
                "bytes_total": bytes_total,
                "bytes_done": 0,
                "speed_bytes_per_sec": 0,
                "eta_seconds": None,
                "elapsed_ms": 0,
                "message": "Queued restore job...",
            }
            log_record = DatabaseBackupLog.objects.create(
                operation_type=operation_type,
                backup_format=backup_format,
                file_name=uploaded_name,
                file_size_bytes=file_size,
                total_tables=0,
                total_rows=0,
                checksum_sha256=file_sha256,
                source_db_display=meta_source_display,
                target_db_display=target_display,
                status="PENDING",
                details={
                    "run_migrations": run_migrations,
                    "truncate_existing": truncate_existing,
                    "progress": initial_progress,
                },
                created_by=executed_by
                if getattr(executed_by, "is_authenticated", False)
                else None,
            )

            worker_kwargs = {
                "log_pk": log_record.pk,
                "dbbackup_id": log_record.dbbackup_id,
                "operation_type": operation_type,
                "tmp_upload_path": tmp_upload_path,
                "backup_format": backup_format,
                "db_config": db_config,
                "target_display": target_display,
                "run_migrations": run_migrations,
                "truncate_existing": truncate_existing,
                "tables_total": tables_total,
                "rows_total": rows_total,
                "bytes_total": bytes_total,
                "close_connections": run_in_background,
            }
            if run_in_background:
                thread = threading.Thread(
                    target=DatabaseBackupService._run_restore_worker,
                    kwargs=worker_kwargs,
                    daemon=True,
                )
                thread.start()
                return log_record, None

            result = DatabaseBackupService._run_restore_worker(**worker_kwargs)
            log_record.refresh_from_db()
            return log_record, result
        except ValidationError:
            if tmp_upload_path and os.path.exists(tmp_upload_path):
                try:
                    os.unlink(tmp_upload_path)
                except OSError:
                    pass
            raise
        except Exception as exc:
            if tmp_upload_path and os.path.exists(tmp_upload_path):
                try:
                    os.unlink(tmp_upload_path)
                except OSError:
                    pass
            raise ValidationError({"target_db_url": [f"Database restore failed: {exc}"]}) from exc

    @staticmethod
    def start_async_clone_job(
        *,
        target_db_url: str,
        exclude_sessions: bool | None = None,
        run_migrations: bool = True,
        truncate_existing: bool = True,
        executed_by: Any = None,
        allow_sqlite_for_test: bool = False,
        run_in_background: bool = True,
    ) -> tuple[DatabaseBackupLog, dict[str, Any] | None]:
        """
        Synchronously verifies target DB connectivity, creates a PENDING clone log, and
        launches export + restore either in a background daemon thread or inline.
        """
        db_config = DatabaseBackupService.parse_target_db_url(
            target_db_url,
            allow_sqlite_for_test=allow_sqlite_for_test,
        )
        DatabaseBackupService._verify_target_reachable(db_config, target_db_url)

        target_display = (
            _format_db_display(db_config)
            if allow_sqlite_for_test
            else mask_database_url(target_db_url)
        )
        source_display = _format_db_display(connections["default"].settings_dict)
        global_cfg = GlobalSystemSetting.get_solo()
        prefix = (global_cfg.backup_filename_prefix or "lifehub_db").strip() or "lifehub_db"
        stamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        clone_name = f"{prefix}_clone_{stamp}.zip"

        tables_count = len(DatabaseBackupService._get_topological_tables(connections["default"]))
        log_record = DatabaseBackupLog.objects.create(
            operation_type="CLONE",
            backup_format="ZIP_COPY",
            file_name=clone_name,
            total_tables=0,
            total_rows=0,
            source_db_display=source_display,
            target_db_display=target_display,
            status="PENDING",
            details={
                "run_migrations": run_migrations,
                "truncate_existing": truncate_existing,
                "exclude_sessions": exclude_sessions,
                "progress": {
                    "phase": "exporting",
                    "phase_label": "Exporting active database",
                    "percent": 2,
                    "schema_tables_total": tables_count,
                    "schema_tables_done": 0,
                    "schema_tables_remaining": tables_count,
                    "current_schema_table": "",
                    "tables_total": tables_count,
                    "tables_done": 0,
                    "rows_total": 0,
                    "rows_restored": 0,
                    "current_table": "",
                    "current_table_bytes_done": 0,
                    "current_table_bytes_total": 0,
                    "bytes_total": 0,
                    "bytes_done": 0,
                    "speed_bytes_per_sec": 0,
                    "eta_seconds": None,
                    "elapsed_ms": 0,
                    "message": "Starting database clone...",
                },
            },
            created_by=executed_by
            if getattr(executed_by, "is_authenticated", False)
            else None,
        )

        worker_kwargs = {
            "log_pk": log_record.pk,
            "dbbackup_id": log_record.dbbackup_id,
            "db_config": db_config,
            "target_display": target_display,
            "exclude_sessions": exclude_sessions,
            "run_migrations": run_migrations,
            "truncate_existing": truncate_existing,
            "close_connections": run_in_background,
        }
        if run_in_background:
            thread = threading.Thread(
                target=DatabaseBackupService._run_clone_worker,
                kwargs=worker_kwargs,
                daemon=True,
            )
            thread.start()
            return log_record, None

        result = DatabaseBackupService._run_clone_worker(**worker_kwargs)
        log_record.refresh_from_db()
        return log_record, result

    @staticmethod
    def restore_zip_to_target(
        *,
        zip_file_obj: Any,
        target_db_url: str,
        run_migrations: bool = True,
        truncate_existing: bool = True,
        executed_by: Any = None,
        operation_type: str = "RESTORE",
        backup_filename: str | None = None,
        allow_sqlite_for_test: bool = False,
    ) -> dict[str, Any]:
        """
        Synchronous wrapper used by CLI commands and tests: stages, validates,
        restores onto `target_db_url`, and returns the completion summary dict.
        """
        try:
            _, result = DatabaseBackupService.start_async_restore_job(
                zip_file_obj=zip_file_obj,
                target_db_url=target_db_url,
                run_migrations=run_migrations,
                truncate_existing=truncate_existing,
                executed_by=executed_by,
                operation_type=operation_type,
                backup_filename=backup_filename,
                allow_sqlite_for_test=allow_sqlite_for_test,
                run_in_background=False,
            )
            return result or {}
        except ValidationError:
            raise
        except Exception as exc:
            raise ValidationError({"target_db_url": [f"Database restore failed: {exc}"]}) from exc

    @staticmethod
    def restore_zip_to_default_cli(
        *,
        zip_path: str,
        run_migrations: bool = True,
        truncate_existing: bool = True,
    ) -> dict[str, Any]:
        """
        CLI-only helper that restores a backup ZIP onto the active 'default' database
        (e.g. after updating DATABASE_URL to a new empty Postgres instance).
        """
        if not os.path.exists(zip_path):
            raise ValidationError({"file": [f"Backup file not found: {zip_path}"]})

        start_ts = time.monotonic()
        zip_size = os.path.getsize(zip_path)
        zip_sha256 = _compute_file_sha256(zip_path)
        default_conn = connections["default"]
        target_display = _format_db_display(default_conn.settings_dict)

        if zipfile.is_zipfile(zip_path):
            backup_format = "ZIP_COPY"
            with zipfile.ZipFile(zip_path, "r") as zf:
                manifest = DatabaseBackupService._validate_backup_zip(zf)
                restored_tables, restored_rows, mismatches, table_results = (
                    DatabaseBackupService._restore_zip_onto_connection(
                        target_conn=default_conn,
                        alias="default",
                        zf=zf,
                        manifest=manifest,
                        run_migrations=run_migrations,
                        truncate_existing=truncate_existing,
                    )
                )
            source_db_display = manifest.get("source_db_display") or ""
        elif zip_path.lower().endswith(".sql"):
            backup_format = "SQL_DUMP"
            sql_meta = DatabaseBackupService._inspect_sql_backup_file(zip_path)
            restored_tables, restored_rows, mismatches, table_results = (
                DatabaseBackupService._restore_sql_onto_connection(
                    target_conn=default_conn,
                    alias="default",
                    sql_path=zip_path,
                    sql_meta=sql_meta,
                    run_migrations=run_migrations,
                    truncate_existing=truncate_existing,
                )
            )
            source_db_display = sql_meta.get("source_db_display") or ""
        else:
            raise ValidationError({"file": ["Unsupported backup file. Provide a .zip or .sql file."]})

        duration_ms = int((time.monotonic() - start_ts) * 1000)
        log_record = DatabaseBackupLog.objects.create(
            operation_type="CLI_RESTORE",
            backup_format=backup_format,
            file_name=os.path.basename(zip_path)[:255],
            file_size_bytes=zip_size,
            total_tables=restored_tables,
            total_rows=restored_rows,
            checksum_sha256=zip_sha256,
            source_db_display=source_db_display,
            target_db_display=target_display,
            status="COMPLETED",
            details={
                "duration_ms": duration_ms,
                "run_migrations": run_migrations,
                "truncate_existing": truncate_existing,
                "mismatches": mismatches,
            },
        )
        DatabaseBackupService._trigger_backup_notification(log_record.pk, allow_async=False)
        return {
            "dbbackup_id": log_record.dbbackup_id,
            "operation_type": "CLI_RESTORE",
            "target_db_display": target_display,
            "restored_tables": restored_tables,
            "restored_rows": restored_rows,
            "duration_ms": duration_ms,
            "mismatches": mismatches,
            "table_results": table_results,
        }

    @staticmethod
    def clone_to_target(
        *,
        target_db_url: str,
        exclude_sessions: bool | None = None,
        run_migrations: bool = True,
        truncate_existing: bool = True,
        executed_by: Any = None,
        allow_sqlite_for_test: bool = False,
    ) -> dict[str, Any]:
        """
        Synchronous 1-click clone wrapper used by tests and CLI tooling.
        """
        try:
            _, result = DatabaseBackupService.start_async_clone_job(
                target_db_url=target_db_url,
                exclude_sessions=exclude_sessions,
                run_migrations=run_migrations,
                truncate_existing=truncate_existing,
                executed_by=executed_by,
                allow_sqlite_for_test=allow_sqlite_for_test,
                run_in_background=False,
            )
            return result or {}
        except ValidationError:
            raise
        except Exception as exc:
            raise ValidationError({"target_db_url": [f"Database clone failed: {exc}"]}) from exc
