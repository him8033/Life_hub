"""
Supabase Storage adapter using Supabase Storage REST API v1.
"""

import mimetypes
from collections import deque
from typing import Any
from urllib.parse import quote

import requests

from storage.url_helper import (
    derive_public_base_url,
    join_public_base_url,
    normalize_supabase_url,
)
from .base import BaseStorageAdapter, StorageAdapterError, UploadResult


class SupabaseStorageAdapter(BaseStorageAdapter):
    """Isolated read, write, update, delete, and health checks for Supabase Storage buckets."""

    @staticmethod
    def _normalize_supabase_url(raw_url: str) -> str:
        return normalize_supabase_url(raw_url)

    def _get_config(self, instance: Any) -> dict[str, str]:
        creds = instance.get_credentials()
        supabase_url = self._normalize_supabase_url(creds.get("supabase_url") or "")
        bucket_name = (creds.get("bucket_name") or "").strip()
        service_role_key = (creds.get("service_role_key") or "").strip()
        public_domain = (creds.get("public_domain") or "").strip().rstrip("/")

        if not supabase_url or not bucket_name or not service_role_key:
            raise StorageAdapterError(
                "Missing supabase_url, bucket_name, or service_role_key in Supabase credentials."
            )

        return {
            "supabase_url": supabase_url,
            "bucket_name": bucket_name,
            "service_role_key": service_role_key,
            "public_domain": public_domain,
        }

    @staticmethod
    def _headers(service_role_key: str, content_type: str | None = None) -> dict[str, str]:
        # New opaque Supabase secret keys (sb_secret_...) must NOT be passed as
        # Authorization: Bearer JWTs; Supabase's gateway checks `apikey` directly.
        headers: dict[str, str] = {"apikey": service_role_key}
        if not service_role_key.startswith("sb_secret_"):
            headers["Authorization"] = f"Bearer {service_role_key}"
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    @staticmethod
    def _extract_response_detail(resp: requests.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict):
                return str(body.get("message") or body.get("error") or resp.text)
        except Exception:
            pass
        return (resp.text or f"HTTP {resp.status_code}").strip()

    def _build_public_url(self, cfg: dict[str, str], remote_path: str) -> str:
        base_url = derive_public_base_url("supabase", cfg)
        return join_public_base_url(base_url, remote_path)

    def upload(
        self,
        file_obj: Any,
        instance: Any,
        remote_path: str,
        content_type: str | None = None,
    ) -> UploadResult:
        cfg = self._get_config(instance)
        mime = content_type or getattr(file_obj, "content_type", None) or "application/octet-stream"

        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        data_bytes = file_obj.read()

        clean_path = quote(remote_path.lstrip("/"), safe="/")
        url = f"{cfg['supabase_url']}/storage/v1/object/{cfg['bucket_name']}/{clean_path}"
        headers = self._headers(cfg["service_role_key"], mime)
        headers["x-upsert"] = "true"

        try:
            resp = requests.post(url, headers=headers, data=data_bytes, timeout=60)
            resp.raise_for_status()
        except requests.RequestException as exc:
            detail = getattr(exc.response, "text", str(exc))
            raise StorageAdapterError(f"Supabase upload failed: {detail}") from exc

        return UploadResult(
            remote_key=remote_path.lstrip("/"),
            public_url=self._build_public_url(cfg, remote_path),
            file_size_bytes=len(data_bytes),
            mime_type=mime,
            metadata={"bucket": cfg["bucket_name"]},
        )

    def get_url(self, asset: Any, expires_in: int = 3600) -> str:
        if asset.instance.is_public:
            resolved = asset.instance.resolve_public_url(asset.remote_file_key)
            if resolved:
                return resolved
            try:
                cfg = self._get_config(asset.instance)
                built = self._build_public_url(cfg, asset.remote_file_key)
                if built:
                    return built
            except StorageAdapterError:
                pass
            return asset.public_url

        cfg = self._get_config(asset.instance)
        clean_path = quote(asset.remote_file_key.lstrip("/"), safe="/")
        url = f"{cfg['supabase_url']}/storage/v1/object/sign/{cfg['bucket_name']}/{clean_path}"
        try:
            resp = requests.post(
                url,
                headers=self._headers(cfg["service_role_key"], "application/json"),
                json={"expiresIn": expires_in},
                timeout=30,
            )
            resp.raise_for_status()
            signed_path = resp.json().get("signedURL", "")
            if signed_path.startswith("http"):
                return signed_path
            if signed_path.startswith("/storage/v1"):
                return f"{cfg['supabase_url']}{signed_path}"
            return f"{cfg['supabase_url']}/storage/v1/{signed_path.lstrip('/')}"
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Supabase signed URL generation failed: {exc}") from exc

    def delete(self, asset: Any) -> bool:
        cfg = self._get_config(asset.instance)
        clean_path = quote(asset.remote_file_key.lstrip("/"), safe="/")
        url = f"{cfg['supabase_url']}/storage/v1/object/{cfg['bucket_name']}/{clean_path}"
        try:
            resp = requests.delete(url, headers=self._headers(cfg["service_role_key"]), timeout=30)
            if resp.status_code == 404:
                return True
            resp.raise_for_status()
            return True
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Supabase delete failed: {exc}") from exc

    def download_bytes(self, asset: Any) -> bytes:
        cfg = self._get_config(asset.instance)
        clean_path = quote(asset.remote_file_key.lstrip("/"), safe="/")
        url = f"{cfg['supabase_url']}/storage/v1/object/authenticated/{cfg['bucket_name']}/{clean_path}"
        try:
            resp = requests.get(url, headers=self._headers(cfg["service_role_key"]), timeout=60)
            resp.raise_for_status()
            return resp.content
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Supabase download failed: {exc}") from exc

    def test_connection(self, instance: Any) -> tuple[bool, str]:
        try:
            cfg = self._get_config(instance)
            url = f"{cfg['supabase_url']}/storage/v1/bucket/{quote(cfg['bucket_name'], safe='')}"
            resp = requests.get(url, headers=self._headers(cfg["service_role_key"]), timeout=15)
            if not resp.ok:
                detail = self._extract_response_detail(resp)
                key = cfg["service_role_key"]
                is_invalid_jwt_key = (
                    "invalid compact jws" in detail.lower()
                    or (resp.status_code in (400, 401, 403) and not key.startswith("eyJ") and not key.startswith("sb_secret_"))
                )
                if key.startswith("sb_publishable_") and resp.status_code in (400, 401, 403):
                    return (
                        False,
                        "Supabase connection failed (HTTP "
                        f"{resp.status_code}): A publishable/anon key cannot access Storage admin endpoints. "
                        "Paste your Secret key (sb_secret_...) or Legacy 'service_role' JWT (eyJ...) from Project Settings -> API Keys.",
                    )
                if is_invalid_jwt_key:
                    return (
                        False,
                        "Supabase connection failed (HTTP "
                        f"{resp.status_code}: {detail}). The key entered does not match a Supabase Secret key (sb_secret_...) or Legacy 'service_role' JWT (eyJ...). "
                        "Go to Left Sidebar -> Project Settings -> API Keys (NOT Storage -> Settings URL Signing Keys or S3 Access Keys).",
                    )
                if resp.status_code in (401, 403):
                    return (
                        False,
                        f"Supabase connection failed (HTTP {resp.status_code}: {detail}). "
                        f"Verify the Secret / service_role key and Bucket Name ('{cfg['bucket_name']}') for {cfg['supabase_url']}.",
                    )
                return (
                    False,
                    f"Supabase connection failed (HTTP {resp.status_code}: {detail}). "
                    f"Verify Bucket Name ('{cfg['bucket_name']}' is case-sensitive) at {cfg['supabase_url']}.",
                )
            return True, f"Connected successfully to Supabase bucket '{cfg['bucket_name']}'."
        except Exception as exc:
            return False, f"Supabase connection failed: {exc}"

    def list_files(
        self,
        instance: Any,
        prefix: str = "",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Recursively lists objects in a Supabase Storage bucket via POST /storage/v1/object/list."""
        cfg = self._get_config(instance)
        list_url = f"{cfg['supabase_url']}/storage/v1/object/list/{quote(cfg['bucket_name'], safe='')}"
        headers = self._headers(cfg["service_role_key"], "application/json")

        clean_root = (prefix or "").strip().strip("/")
        queue: deque[str] = deque([clean_root])
        visited_folders: set[str] = set()
        results: list[dict[str, Any]] = []

        while queue and len(results) < limit:
            current_prefix = queue.popleft()
            if current_prefix in visited_folders:
                continue
            visited_folders.add(current_prefix)

            offset = 0
            page_size = 1000
            while len(results) < limit:
                payload = {
                    "prefix": current_prefix,
                    "limit": page_size,
                    "offset": offset,
                    "sortBy": {"column": "name", "order": "asc"},
                }
                try:
                    resp = requests.post(list_url, headers=headers, json=payload, timeout=30)
                    resp.raise_for_status()
                    entries = resp.json() or []
                except requests.RequestException as exc:
                    raise StorageAdapterError(f"Supabase bucket listing failed: {exc}") from exc

                if not entries:
                    break

                for item in entries:
                    name = (item.get("name") or "").strip()
                    if not name or name == ".emptyFolderPlaceholder":
                        continue

                    full_path = f"{current_prefix}/{name}".strip("/") if current_prefix else name
                    if item.get("id") is None:
                        # Subfolder entry
                        queue.append(full_path)
                        continue

                    meta = item.get("metadata") or {}
                    mime = meta.get("mimetype") or mimetypes.guess_type(name)[0] or "application/octet-stream"
                    size = int(meta.get("size") or 0)
                    results.append(
                        {
                            "remote_key": full_path,
                            "file_name": name,
                            "size": size,
                            "mime_type": mime,
                            "public_url": self._build_public_url(cfg, full_path),
                            "metadata": {
                                "bucket": cfg["bucket_name"],
                                "supabase_id": item.get("id"),
                                "updated_at": item.get("updated_at"),
                            },
                        }
                    )
                    if len(results) >= limit:
                        break

                if len(entries) < page_size:
                    break
                offset += page_size

        return results

    def list_subfolders(
        self,
        instance: Any,
        prefix: str = "",
    ) -> list[str]:
        """Fast non-recursive listing of immediate child folder names under `prefix`."""
        cfg = self._get_config(instance)
        list_url = f"{cfg['supabase_url']}/storage/v1/object/list/{quote(cfg['bucket_name'], safe='')}"
        headers = self._headers(cfg["service_role_key"], "application/json")
        clean_prefix = (prefix or "").strip().strip("/")

        folders: list[str] = []
        offset = 0
        page_size = 1000
        while True:
            payload = {
                "prefix": clean_prefix,
                "limit": page_size,
                "offset": offset,
                "sortBy": {"column": "name", "order": "asc"},
            }
            try:
                resp = requests.post(list_url, headers=headers, json=payload, timeout=30)
                resp.raise_for_status()
                entries = resp.json() or []
            except requests.RequestException as exc:
                raise StorageAdapterError(f"Supabase subfolder listing failed: {exc}") from exc

            if not entries:
                break

            for item in entries:
                name = (item.get("name") or "").strip()
                if not name or name == ".emptyFolderPlaceholder":
                    continue
                if item.get("id") is None:
                    folders.append(name)

            if len(entries) < page_size:
                break
            offset += page_size

        return folders
