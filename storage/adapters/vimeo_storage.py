"""
Vimeo storage adapter for video upload, embed URL retrieval, deletion, and health checks.
Uses Vimeo REST API v3.4 and TUS resumable upload protocol.
"""

from typing import Any

import requests

from .base import BaseStorageAdapter, StorageAdapterError, UploadResult


VIMEO_API_BASE = "https://api.vimeo.com"


class VimeoStorageAdapter(BaseStorageAdapter):
    """Isolated read, write, delete, and health checks for Vimeo video instances."""

    def _get_headers(self, instance: Any) -> dict[str, str]:
        creds = instance.get_credentials()
        access_token = (creds.get("access_token") or "").strip()
        if not access_token:
            raise StorageAdapterError("Missing access_token in Vimeo credentials.")

        return {
            "Authorization": f"bearer {access_token}",
            "Accept": "application/vnd.vimeo.*+json;version=3.4",
            "Content-Type": "application/json",
        }

    def upload(
        self,
        file_obj: Any,
        instance: Any,
        remote_path: str,
        content_type: str | None = None,
    ) -> UploadResult:
        headers = self._get_headers(instance)
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        raw_bytes = file_obj.read()
        file_size = len(raw_bytes)
        mime = content_type or getattr(file_obj, "content_type", None) or "video/mp4"

        create_payload = {
            "upload": {
                "approach": "tus",
                "size": file_size,
            },
            "name": getattr(file_obj, "name", remote_path),
            "description": f"Uploaded via Life Hub ({remote_path})",
        }

        try:
            init_resp = requests.post(
                f"{VIMEO_API_BASE}/me/videos",
                headers=headers,
                json=create_payload,
                timeout=30,
            )
            init_resp.raise_for_status()
            video_data = init_resp.json()
            upload_link = video_data["upload"]["upload_link"]

            patch_resp = requests.patch(
                upload_link,
                headers={
                    "Tus-Resumable": "1.0.0",
                    "Upload-Offset": "0",
                    "Content-Type": "application/offset+octet-stream",
                },
                data=raw_bytes,
                timeout=300,
            )
            patch_resp.raise_for_status()
        except (requests.RequestException, KeyError) as exc:
            raise StorageAdapterError(f"Vimeo video upload failed: {exc}") from exc

        video_uri = video_data.get("uri", "")
        player_embed_url = video_data.get("player_embed_url", "")
        video_link = video_data.get("link", "")

        return UploadResult(
            remote_key=video_uri,
            public_url=player_embed_url or video_link,
            file_size_bytes=file_size,
            mime_type=mime,
            metadata={
                "video_uri": video_uri,
                "player_embed_url": player_embed_url,
                "link": video_link,
            },
        )

    def get_url(self, asset: Any, expires_in: int = 3600) -> str:
        meta = asset.metadata or {}
        return meta.get("player_embed_url") or asset.public_url

    def delete(self, asset: Any) -> bool:
        headers = self._get_headers(asset.instance)
        uri = asset.remote_file_key
        if not uri.startswith("/"):
            uri = f"/videos/{uri}"
        try:
            resp = requests.delete(f"{VIMEO_API_BASE}{uri}", headers=headers, timeout=30)
            if resp.status_code == 404:
                return True
            resp.raise_for_status()
            return True
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Vimeo delete failed: {exc}") from exc

    def download_bytes(self, asset: Any) -> bytes:
        headers = self._get_headers(asset.instance)
        uri = asset.remote_file_key
        if not uri.startswith("/"):
            uri = f"/videos/{uri}"
        try:
            resp = requests.get(f"{VIMEO_API_BASE}{uri}", headers=headers, timeout=30)
            resp.raise_for_status()
            downloads = resp.json().get("download", [])
            if not downloads:
                raise StorageAdapterError(
                    "Vimeo account tier does not expose direct video download links for backup."
                )
            best_link = downloads[0]["link"]
            file_resp = requests.get(best_link, timeout=300)
            file_resp.raise_for_status()
            return file_resp.content
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Vimeo download failed: {exc}") from exc

    def test_connection(self, instance: Any) -> tuple[bool, str]:
        try:
            headers = self._get_headers(instance)
            resp = requests.get(f"{VIMEO_API_BASE}/me", headers=headers, timeout=15)
            resp.raise_for_status()
            name = resp.json().get("name", "Vimeo Account")
            return True, f"Connected successfully to Vimeo ({name})."
        except Exception as exc:
            return False, f"Vimeo connection failed: {exc}"
