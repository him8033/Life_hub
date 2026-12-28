"""
Cloudinary storage adapter.
Always passes explicit instance credentials per call instead of mutating global cloudinary.config().
"""

from typing import Any

import cloudinary.api
import cloudinary.uploader
import requests
from cloudinary.utils import cloudinary_url

from storage.url_helper import resolve_cloudinary_public_url
from .base import BaseStorageAdapter, StorageAdapterError, UploadResult


class CloudinaryStorageAdapter(BaseStorageAdapter):
    """Isolated read, write, update, delete, and health checks for Cloudinary instances."""

    def _get_auth(self, instance: Any) -> dict[str, str]:
        creds = instance.get_credentials()
        cloud_name = (creds.get("cloud_name") or "").strip()
        api_key = (creds.get("api_key") or "").strip()
        api_secret = (creds.get("api_secret") or "").strip()

        if not cloud_name or not api_key or not api_secret:
            raise StorageAdapterError("Missing cloud_name, api_key, or api_secret in Cloudinary credentials.")

        return {
            "cloud_name": cloud_name,
            "api_key": api_key,
            "api_secret": api_secret,
            "folder": (creds.get("folder") or "").strip("/"),
        }

    @staticmethod
    def _strip_extension(path: str) -> str:
        if "." in path.rsplit("/", 1)[-1]:
            return path.rsplit(".", 1)[0]
        return path

    def upload(
        self,
        file_obj: Any,
        instance: Any,
        remote_path: str,
        content_type: str | None = None,
    ) -> UploadResult:
        auth = self._get_auth(instance)
        public_id = self._strip_extension(remote_path.lstrip("/"))
        if auth["folder"] and not public_id.startswith(f"{auth['folder']}/"):
            public_id = f"{auth['folder']}/{public_id}"

        if hasattr(file_obj, "seek"):
            file_obj.seek(0)

        try:
            response = cloudinary.uploader.upload(
                file_obj,
                cloud_name=auth["cloud_name"],
                api_key=auth["api_key"],
                api_secret=auth["api_secret"],
                public_id=public_id,
                resource_type="auto",
                overwrite=True,
                type="upload" if instance.is_public else "authenticated",
            )
        except Exception as exc:
            raise StorageAdapterError(f"Cloudinary upload failed: {exc}") from exc

        resource_type = response.get("resource_type", "image")
        fmt = response.get("format", "")
        mime = content_type or getattr(file_obj, "content_type", None) or (
            f"{resource_type}/{fmt}" if fmt else "application/octet-stream"
        )

        return UploadResult(
            remote_key=response["public_id"],
            public_url=response.get("secure_url") or response.get("url", ""),
            file_size_bytes=int(response.get("bytes") or getattr(file_obj, "size", 0) or 0),
            mime_type=mime,
            metadata={
                "resource_type": resource_type,
                "format": fmt,
                "width": response.get("width"),
                "height": response.get("height"),
                "version": response.get("version"),
                "delivery_type": response.get("type", "upload"),
            },
        )

    def get_url(self, asset: Any, expires_in: int = 3600) -> str:
        if asset.instance.is_public:
            try:
                resolved = resolve_cloudinary_public_url(asset.instance, asset)
                if resolved:
                    return resolved
            except Exception:
                pass
            return asset.public_url

        auth = self._get_auth(asset.instance)
        meta = asset.metadata or {}
        url, _ = cloudinary_url(
            asset.remote_file_key,
            cloud_name=auth["cloud_name"],
            api_key=auth["api_key"],
            api_secret=auth["api_secret"],
            resource_type=meta.get("resource_type", "image"),
            type=meta.get("delivery_type", "authenticated"),
            sign_url=not asset.instance.is_public,
            secure=True,
        )
        return url

    def delete(self, asset: Any) -> bool:
        auth = self._get_auth(asset.instance)
        meta = asset.metadata or {}
        try:
            result = cloudinary.uploader.destroy(
                asset.remote_file_key,
                cloud_name=auth["cloud_name"],
                api_key=auth["api_key"],
                api_secret=auth["api_secret"],
                resource_type=meta.get("resource_type", "image"),
                type=meta.get("delivery_type", "upload"),
                invalidate=True,
            )
            return result.get("result") in ("ok", "not found")
        except Exception as exc:
            raise StorageAdapterError(f"Cloudinary delete failed: {exc}") from exc

    def download_bytes(self, asset: Any) -> bytes:
        download_url = self.get_url(asset)
        try:
            resp = requests.get(download_url, timeout=60)
            resp.raise_for_status()
            return resp.content
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Cloudinary download failed: {exc}") from exc

    def test_connection(self, instance: Any) -> tuple[bool, str]:
        try:
            auth = self._get_auth(instance)
            res = cloudinary.api.ping(
                cloud_name=auth["cloud_name"],
                api_key=auth["api_key"],
                api_secret=auth["api_secret"],
            )
            if res.get("status") == "ok":
                return True, f"Connected successfully to Cloudinary cloud '{auth['cloud_name']}'."
            return False, f"Unexpected Cloudinary ping response: {res}"
        except Exception as exc:
            return False, f"Cloudinary connection failed: {exc}"
