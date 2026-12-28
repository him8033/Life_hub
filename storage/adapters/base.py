"""
Base adapter interface and standardized response structures for all storage providers.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class StorageAdapterError(Exception):
    """Raised when a cloud provider operation fails."""


@dataclass
class UploadResult:
    """Standardized response returned by every storage adapter upon upload."""

    remote_key: str
    public_url: str
    file_size_bytes: int
    mime_type: str
    metadata: dict[str, Any] = field(default_factory=dict)


class BaseStorageAdapter(ABC):
    """Abstract interface implemented by every storage provider file."""

    @abstractmethod
    def upload(
        self,
        file_obj: Any,
        instance: Any,
        remote_path: str,
        content_type: str | None = None,
    ) -> UploadResult:
        """Upload a file to the provider and return a standardized UploadResult."""

    @abstractmethod
    def get_url(self, asset: Any, expires_in: int = 3600) -> str:
        """Return a direct public URL or short-lived signed URL for reading the asset."""

    def update(
        self,
        asset: Any,
        new_file_obj: Any,
        content_type: str | None = None,
    ) -> UploadResult:
        """Replace/overwrite an existing remote asset."""
        return self.upload(
            new_file_obj,
            asset.instance,
            asset.remote_file_key,
            content_type=content_type,
        )

    @abstractmethod
    def delete(self, asset: Any) -> bool:
        """Delete the remote file from the provider."""

    @abstractmethod
    def download_bytes(self, asset: Any) -> bytes:
        """Download raw file bytes from the provider (used for ZIP backups and migrations)."""

    @abstractmethod
    def test_connection(self, instance: Any) -> tuple[bool, str]:
        """Verify credentials and connectivity against the remote provider."""

    def list_files(
        self,
        instance: Any,
        prefix: str = "",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """
        Recursively list manually uploaded files inside the instance (under optional subpath `prefix`).
        Returns list of dicts: {remote_key, file_name, size, mime_type, public_url, metadata}.
        """
        raise StorageAdapterError(
            f"Remote file listing is not supported for provider '{self.__class__.__name__}'."
        )

    def list_subfolders(
        self,
        instance: Any,
        prefix: str = "",
    ) -> list[str]:
        """
        Lists immediate child folder names (depth=1, non-recursive) under `prefix`.
        """
        raise StorageAdapterError(
            f"Subfolder listing is not supported for provider '{self.__class__.__name__}'."
        )
