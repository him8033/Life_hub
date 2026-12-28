from .base import BaseStorageAdapter, StorageAdapterError, UploadResult
from .cloudinary_storage import CloudinaryStorageAdapter
from .gdrive_storage import GoogleDriveStorageAdapter
from .local_storage import LocalDiskStorageAdapter
from .s3_storage import S3StorageAdapter
from .supabase_storage import SupabaseStorageAdapter
from .vimeo_storage import VimeoStorageAdapter

ADAPTER_REGISTRY: dict[str, type[BaseStorageAdapter]] = {
    "s3": S3StorageAdapter,
    "supabase": SupabaseStorageAdapter,
    "cloudinary": CloudinaryStorageAdapter,
    "vimeo": VimeoStorageAdapter,
    "gdrive": GoogleDriveStorageAdapter,
    "local": LocalDiskStorageAdapter,
}


def get_adapter(adapter_code: str) -> BaseStorageAdapter:
    """Resolve and instantiate the adapter class for a provider's adapter_code."""
    adapter_cls = ADAPTER_REGISTRY.get((adapter_code or "").lower().strip())
    if not adapter_cls:
        raise StorageAdapterError(f"Unsupported storage adapter code: '{adapter_code}'")
    return adapter_cls()


__all__ = [
    "ADAPTER_REGISTRY",
    "BaseStorageAdapter",
    "StorageAdapterError",
    "UploadResult",
    "CloudinaryStorageAdapter",
    "GoogleDriveStorageAdapter",
    "LocalDiskStorageAdapter",
    "S3StorageAdapter",
    "SupabaseStorageAdapter",
    "VimeoStorageAdapter",
    "get_adapter",
]
