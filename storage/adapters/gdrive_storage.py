"""
Google Drive storage adapter authenticated via Google Service Account JSON.
"""

import hashlib
import json
import threading
import time
import uuid
from collections import deque
from typing import Any

import requests
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from .base import BaseStorageAdapter, StorageAdapterError, UploadResult


DRIVE_SCOPE = ["https://www.googleapis.com/auth/drive"]
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
_TOKEN_TTL_SECONDS = 3000  # 50 minutes (Google OAuth access tokens live 60m)
_DRIVE_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
_TOKEN_CACHE_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


class GoogleDriveStorageAdapter(BaseStorageAdapter):
    """Isolated read, write, update, delete, and health checks for Google Drive."""

    @staticmethod
    def _get_session() -> requests.Session:
        session = getattr(_THREAD_LOCAL, "session", None)
        if session is None:
            session = requests.Session()
            _THREAD_LOCAL.session = session
        return session

    def _get_auth_context(self, instance: Any, force_refresh: bool = False) -> tuple[str, str]:
        creds = instance.get_credentials()
        folder_id = (creds.get("folder_id") or "").strip()
        sa_raw = creds.get("service_account_json")

        if not folder_id or not sa_raw:
            raise StorageAdapterError("Missing folder_id or service_account_json in Google Drive credentials.")

        sa_info = json.loads(sa_raw) if isinstance(sa_raw, str) else sa_raw
        cache_key = hashlib.sha256(
            f"{getattr(instance, 'pk', '')}:{sa_info.get('client_email', '')}:{sa_info.get('private_key_id', '')}".encode("utf-8")
        ).hexdigest()

        now = time.monotonic()
        if not force_refresh:
            with _TOKEN_CACHE_LOCK:
                cached = _DRIVE_TOKEN_CACHE.get(cache_key)
                if cached and cached[1] > now:
                    return cached[0], folder_id

        try:
            credentials = service_account.Credentials.from_service_account_info(
                sa_info, scopes=DRIVE_SCOPE
            )
            credentials.refresh(Request(session=self._get_session()))
        except Exception as exc:
            raise StorageAdapterError(f"Google Drive authentication failed: {exc}") from exc

        with _TOKEN_CACHE_LOCK:
            _DRIVE_TOKEN_CACHE[cache_key] = (credentials.token, now + _TOKEN_TTL_SECONDS)

        return credentials.token, folder_id

    def upload(
        self,
        file_obj: Any,
        instance: Any,
        remote_path: str,
        content_type: str | None = None,
    ) -> UploadResult:
        token, folder_id = self._get_auth_context(instance)
        mime = content_type or getattr(file_obj, "content_type", None) or "application/octet-stream"

        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        file_bytes = file_obj.read()

        metadata = {
            "name": remote_path.replace("/", "_"),
            "parents": [folder_id],
        }
        boundary = f"lifehub_{uuid.uuid4().hex}"
        body = (
            f"--{boundary}\r\n"
            f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata)}\r\n"
            f"--{boundary}\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--".encode("utf-8")

        try:
            resp = requests.post(
                f"{DRIVE_UPLOAD_BASE}/files?uploadType=multipart&fields=id,name,size,mimeType,webViewLink,webContentLink",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": f"multipart/related; boundary={boundary}",
                },
                data=body,
                timeout=120,
            )
            resp.raise_for_status()
            drive_file = resp.json()
            file_id = drive_file["id"]

            if instance.is_public:
                requests.post(
                    f"{DRIVE_API_BASE}/files/{file_id}/permissions",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    json={"role": "reader", "type": "anyone"},
                    timeout=30,
                )
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Google Drive upload failed: {exc}") from exc

        public_url = (
            f"https://lh3.googleusercontent.com/d/{file_id}"
            if mime.startswith("image/")
            else (drive_file.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view")
        )

        return UploadResult(
            remote_key=file_id,
            public_url=public_url,
            file_size_bytes=len(file_bytes),
            mime_type=mime,
            metadata={
                "drive_file_id": file_id,
                "webViewLink": drive_file.get("webViewLink"),
                "webContentLink": drive_file.get("webContentLink"),
            },
        )

    def get_url(self, asset: Any, expires_in: int = 3600) -> str:
        return asset.public_url

    def update(
        self,
        asset: Any,
        new_file_obj: Any,
        content_type: str | None = None,
    ) -> UploadResult:
        token, _ = self._get_auth_context(asset.instance)
        mime = content_type or getattr(new_file_obj, "content_type", None) or asset.mime_type

        if hasattr(new_file_obj, "seek"):
            new_file_obj.seek(0)
        file_bytes = new_file_obj.read()

        try:
            resp = requests.patch(
                f"{DRIVE_UPLOAD_BASE}/files/{asset.remote_file_key}?uploadType=media&fields=id,name,size,mimeType,webViewLink",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": mime,
                },
                data=file_bytes,
                timeout=120,
            )
            resp.raise_for_status()
            drive_file = resp.json()
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Google Drive update failed: {exc}") from exc

        return UploadResult(
            remote_key=asset.remote_file_key,
            public_url=asset.public_url,
            file_size_bytes=len(file_bytes),
            mime_type=mime,
            metadata={"drive_file_id": drive_file.get("id")},
        )

    def delete(self, asset: Any) -> bool:
        token, _ = self._get_auth_context(asset.instance)
        try:
            resp = requests.delete(
                f"{DRIVE_API_BASE}/files/{asset.remote_file_key}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            if resp.status_code == 404:
                return True
            resp.raise_for_status()
            return True
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Google Drive delete failed: {exc}") from exc

    def download_bytes(self, asset: Any) -> bytes:
        token, _ = self._get_auth_context(asset.instance)
        session = self._get_session()
        try:
            resp = session.get(
                f"{DRIVE_API_BASE}/files/{asset.remote_file_key}?alt=media&supportsAllDrives=true",
                headers={"Authorization": f"Bearer {token}"},
                timeout=120,
            )
            if resp.status_code == 401:
                token, _ = self._get_auth_context(asset.instance, force_refresh=True)
                resp = session.get(
                    f"{DRIVE_API_BASE}/files/{asset.remote_file_key}?alt=media&supportsAllDrives=true",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=120,
                )
            resp.raise_for_status()
            return resp.content
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Google Drive download failed: {exc}") from exc

    def test_connection(self, instance: Any) -> tuple[bool, str]:
        try:
            token, folder_id = self._get_auth_context(instance, force_refresh=True)
            resp = self._get_session().get(
                f"{DRIVE_API_BASE}/files/{folder_id}?fields=id,name",
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
            )
            resp.raise_for_status()
            folder_name = resp.json().get("name", folder_id)
            return True, f"Connected successfully to Google Drive folder '{folder_name}'."
        except Exception as exc:
            return False, f"Google Drive connection failed: {exc}"

    @staticmethod
    def build_public_url(file_id: str, mime_type: str = "", web_view_link: str = "") -> str:
        """Builds a direct public URL for Google Drive assets."""
        if (mime_type or "").lower().startswith("image/"):
            return f"https://lh3.googleusercontent.com/d/{file_id}"
        return web_view_link or f"https://drive.google.com/file/d/{file_id}/view"

    def get_folder_metadata(self, instance: Any, folder_id: str) -> dict[str, Any]:
        token, _ = self._get_auth_context(instance)
        session = self._get_session()
        try:
            resp = session.get(
                f"{DRIVE_API_BASE}/files/{folder_id}?fields=id,name,mimeType&supportsAllDrives=True",
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
            )
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Failed to read Google Drive folder '{folder_id}': {exc}") from exc

    def list_children(
        self,
        instance: Any,
        parent_folder_id: str,
        item_type: str = "all",
    ) -> list[dict[str, Any]]:
        """
        Lists direct child files and/or folders inside a Google Drive folder with full pagination.
        `item_type`: 'all', 'folder', or 'file'.
        """
        token, _ = self._get_auth_context(instance)
        session = self._get_session()
        safe_parent = parent_folder_id.replace("'", "\\'")
        query_parts = [f"'{safe_parent}' in parents", "trashed = false"]
        if item_type == "folder":
            query_parts.append(f"mimeType = '{DRIVE_FOLDER_MIME}'")
        elif item_type == "file":
            query_parts.append(f"mimeType != '{DRIVE_FOLDER_MIME}'")
        query = " and ".join(query_parts)

        items: list[dict[str, Any]] = []
        page_token: str | None = None

        while True:
            params: dict[str, Any] = {
                "q": query,
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "fields": "nextPageToken, files(id, name, mimeType, size, modifiedTime, webViewLink, webContentLink)",
            }
            if page_token:
                params["pageToken"] = page_token

            try:
                resp = session.get(
                    f"{DRIVE_API_BASE}/files",
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                    timeout=30,
                )
                if resp.status_code == 401:
                    token, _ = self._get_auth_context(instance, force_refresh=True)
                    resp = session.get(
                        f"{DRIVE_API_BASE}/files",
                        headers={"Authorization": f"Bearer {token}"},
                        params=params,
                        timeout=30,
                    )
                resp.raise_for_status()
                payload = resp.json()
            except requests.RequestException as exc:
                raise StorageAdapterError(f"Google Drive listing failed: {exc}") from exc

            for f in payload.get("files", []):
                mime = f.get("mimeType") or ""
                is_folder = mime == DRIVE_FOLDER_MIME
                items.append(
                    {
                        "id": f.get("id"),
                        "name": f.get("name", ""),
                        "mime_type": mime,
                        "size": int(f.get("size") or 0),
                        "modified_time": f.get("modifiedTime"),
                        "web_view_link": f.get("webViewLink") or "",
                        "web_content_link": f.get("webContentLink") or "",
                        "is_folder": is_folder,
                        "public_url": "" if is_folder else self.build_public_url(
                            f.get("id", ""), mime, f.get("webViewLink") or ""
                        ),
                    }
                )

            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        return items

    def resolve_subpath(self, instance: Any, subpath: str) -> str | None:
        """
        Walks a slash-separated folder subpath starting at the instance's configured `folder_id`.
        Also gracefully handles cases where `folder_id` already points directly to an intermediate folder.
        """
        _, root_folder_id = self._get_auth_context(instance)
        segments = [seg.strip() for seg in (subpath or "").split("/") if seg.strip()]
        if not segments:
            return root_folder_id

        current_id = root_folder_id
        for idx, seg in enumerate(segments):
            children = self.list_children(instance, current_id, item_type="folder")
            matched = next((c for c in children if c["name"] == seg), None)
            if not matched:
                matched = next((c for c in children if c["name"].lower() == seg.lower()), None)

            if matched:
                current_id = matched["id"]
                continue

            # Check if root_folder_id itself matches the starting segment (e.g. user shared 'travelhub/' directly)
            if idx == 0:
                root_meta = self.get_folder_metadata(instance, current_id)
                root_name = (root_meta.get("name") or "").strip().lower()
                if root_name == seg.lower():
                    continue
                if root_name == segments[-1].lower():
                    return current_id

            return None

        return current_id

    def download_by_file_id(self, instance: Any, drive_file_id: str) -> bytes:
        token, _ = self._get_auth_context(instance)
        session = self._get_session()
        try:
            resp = session.get(
                f"{DRIVE_API_BASE}/files/{drive_file_id}?alt=media&supportsAllDrives=True",
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
            if resp.status_code == 401:
                token, _ = self._get_auth_context(instance, force_refresh=True)
                resp = session.get(
                    f"{DRIVE_API_BASE}/files/{drive_file_id}?alt=media&supportsAllDrives=True",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=60,
                )
            resp.raise_for_status()
            return resp.content
        except requests.RequestException as exc:
            raise StorageAdapterError(f"Google Drive download failed: {exc}") from exc

    def list_files(
        self,
        instance: Any,
        prefix: str = "",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Recursively lists files under root `folder_id` or optional subpath `prefix`."""
        _, root_folder_id = self._get_auth_context(instance)
        start_folder_id = self.resolve_subpath(instance, prefix) if prefix else root_folder_id
        if not start_folder_id:
            return []

        clean_prefix = (prefix or "").strip().strip("/")
        queue: deque[tuple[str, str]] = deque([(start_folder_id, clean_prefix)])
        results: list[dict[str, Any]] = []

        while queue and len(results) < limit:
            curr_id, curr_path = queue.popleft()
            for item in self.list_children(instance, curr_id, item_type="all"):
                rel_path = f"{curr_path}/{item['name']}".strip("/") if curr_path else item["name"]
                if item.get("is_folder"):
                    queue.append((item["id"], rel_path))
                else:
                    results.append(
                        {
                            "remote_key": item["id"],
                            "file_name": item["name"],
                            "size": item.get("size") or 0,
                            "mime_type": item.get("mime_type") or "application/octet-stream",
                            "public_url": item.get("public_url") or "",
                            "metadata": {
                                "drive_file_id": item["id"],
                                "drive_path": rel_path,
                                "webViewLink": item.get("web_view_link"),
                            },
                        }
                    )
                    if len(results) >= limit:
                        break

        return results
