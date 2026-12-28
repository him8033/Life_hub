"""
Local disk storage adapter for development, staging, and offline local testing.
Enforces strict path traversal protection within the configured root directory.
"""

import mimetypes
from pathlib import Path
from typing import Any

from django.conf import settings

from storage.url_helper import derive_public_base_url, join_public_base_url
from .base import BaseStorageAdapter, StorageAdapterError, UploadResult


class LocalDiskStorageAdapter(BaseStorageAdapter):
    """Isolated read, write, update, delete, and health checks for local disk storage."""

    def _get_root(self, instance: Any) -> Path:
        creds = instance.get_credentials() if instance else {}
        sub_dir = (creds.get("base_dir") or "storage_local").strip().lstrip("/\\")
        media_root = Path(getattr(settings, "MEDIA_ROOT", "") or (Path(settings.BASE_DIR) / "media"))
        root = (media_root / sub_dir).resolve()
        if media_root.resolve() not in root.parents and root != media_root.resolve():
            raise StorageAdapterError("Invalid base_dir configuration for local disk storage.")
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _resolve_target(self, root: Path, remote_path: str) -> Path:
        clean_rel = remote_path.replace("\\", "/").lstrip("/")
        target = (root / clean_rel).resolve()
        if root not in target.parents and target != root:
            raise StorageAdapterError("Unsafe path traversal detected.")
        return target

    def upload(
        self,
        file_obj: Any,
        instance: Any,
        remote_path: str,
        content_type: str | None = None,
    ) -> UploadResult:
        root = self._get_root(instance)
        target = self._resolve_target(root, remote_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        data = file_obj.read()
        target.write_bytes(data)

        creds = instance.get_credentials()
        base_url = derive_public_base_url("local", creds)
        clean_rel = remote_path.replace("\\", "/").lstrip("/")
        mime = content_type or getattr(file_obj, "content_type", None) or "application/octet-stream"

        return UploadResult(
            remote_key=clean_rel,
            public_url=join_public_base_url(base_url, clean_rel),
            file_size_bytes=len(data),
            mime_type=mime,
            metadata={"local_path": str(target)},
        )

    def get_url(self, asset: Any, expires_in: int = 3600) -> str:
        resolved = asset.instance.resolve_public_url(asset.remote_file_key)
        if resolved:
            return resolved
        return asset.public_url

    def delete(self, asset: Any) -> bool:
        root = self._get_root(asset.instance)
        target = self._resolve_target(root, asset.remote_file_key)
        if target.exists() and target.is_file():
            target.unlink()
        return True

    def download_bytes(self, asset: Any) -> bytes:
        root = self._get_root(asset.instance)
        target = self._resolve_target(root, asset.remote_file_key)
        if not target.exists():
            raise StorageAdapterError(f"Local file not found: {asset.remote_file_key}")
        return target.read_bytes()

    def test_connection(self, instance: Any) -> tuple[bool, str]:
        try:
            root = self._get_root(instance)
            return True, f"Local disk storage directory ready at {root}"
        except Exception as exc:
            return False, f"Local disk check failed: {exc}"

    def list_files(
        self,
        instance: Any,
        prefix: str = "",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Recursively lists files stored inside the local disk storage root."""
        root = self._get_root(instance)
        search_root = self._resolve_target(root, prefix) if prefix else root
        if not search_root.exists():
            return []

        creds = instance.get_credentials()
        public_base = (creds.get("public_base_url") or "/media/storage_local").rstrip("/")
        results: list[dict[str, Any]] = []

        for item in sorted(search_root.rglob("*")):
            if not item.is_file() or item.name.startswith("."):
                continue
            rel = item.relative_to(root).as_posix()
            mime = mimetypes.guess_type(item.name)[0] or "application/octet-stream"
            pub_url = (
                f"http://localhost{public_base}/{rel}"
                if public_base.startswith("/")
                else f"{public_base}/{rel}"
            )
            results.append(
                {
                    "remote_key": rel,
                    "file_name": item.name,
                    "size": item.stat().st_size,
                    "mime_type": mime,
                    "public_url": pub_url,
                    "metadata": {"local_path": str(item)},
                }
            )
            if len(results) >= limit:
                break

        return results

    def list_subfolders(
        self,
        instance: Any,
        prefix: str = "",
    ) -> list[str]:
        """Fast non-recursive listing of immediate subdirectories under `prefix`."""
        root = self._get_root(instance)
        search_root = self._resolve_target(root, prefix) if prefix else root
        if not search_root.exists() or not search_root.is_dir():
            return []
        return sorted(item.name for item in search_root.iterdir() if item.is_dir() and not item.name.startswith("."))
