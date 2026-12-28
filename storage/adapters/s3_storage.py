"""
S3-compatible storage adapter.
Supports AWS S3, Cloudflare R2, Backblaze B2, MinIO, Wasabi, and S3-compatible gateways.
"""

import mimetypes
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from storage.url_helper import derive_public_base_url, join_public_base_url
from .base import BaseStorageAdapter, StorageAdapterError, UploadResult


class S3StorageAdapter(BaseStorageAdapter):
    """Isolated read, write, update, delete, and health checks for S3-compatible providers."""

    def _get_client(self, instance: Any):
        creds = instance.get_credentials()
        access_key = creds.get("access_key")
        secret_key = creds.get("secret_key")
        bucket_name = creds.get("bucket_name")

        if not access_key or not secret_key or not bucket_name:
            raise StorageAdapterError("Missing S3 access_key, secret_key, or bucket_name in instance credentials.")

        endpoint_url = (creds.get("endpoint_url") or "").strip() or None
        region = (creds.get("region") or "").strip() or "auto"

        config_kwargs: dict[str, Any] = {"signature_version": "s3v4"}
        if endpoint_url and (
            "supabase.co" in endpoint_url.lower()
            or "/storage/v1/s3" in endpoint_url.lower()
        ):
            config_kwargs["s3"] = {"addressing_style": "path"}

        return boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(**config_kwargs),
        )

    def _build_public_url(self, creds: dict[str, Any], remote_path: str) -> str:
        base_url = derive_public_base_url("s3", creds)
        return join_public_base_url(base_url, remote_path)

    def upload(
        self,
        file_obj: Any,
        instance: Any,
        remote_path: str,
        content_type: str | None = None,
    ) -> UploadResult:
        creds = instance.get_credentials()
        client = self._get_client(instance)
        bucket = creds["bucket_name"].strip()
        mime = content_type or getattr(file_obj, "content_type", None) or "application/octet-stream"

        if hasattr(file_obj, "seek"):
            file_obj.seek(0)

        file_size = getattr(file_obj, "size", None)
        if file_size is None and hasattr(file_obj, "read"):
            raw = file_obj.read()
            file_size = len(raw)
            file_obj.seek(0)

        try:
            extra_args = {"ContentType": mime}
            client.upload_fileobj(file_obj, bucket, remote_path, ExtraArgs=extra_args)
        except (ClientError, BotoCoreError) as exc:
            raise StorageAdapterError(f"S3 upload failed: {exc}") from exc

        return UploadResult(
            remote_key=remote_path,
            public_url=self._build_public_url(creds, remote_path),
            file_size_bytes=int(file_size or 0),
            mime_type=mime,
            metadata={"bucket": bucket},
        )

    def get_url(self, asset: Any, expires_in: int = 3600) -> str:
        if asset.instance.is_public:
            resolved = asset.instance.resolve_public_url(asset.remote_file_key)
            if resolved:
                return resolved
            try:
                creds = asset.instance.get_credentials()
                built = self._build_public_url(creds, asset.remote_file_key)
                if built:
                    return built
            except Exception:
                pass
            return asset.public_url

        creds = asset.instance.get_credentials()
        client = self._get_client(asset.instance)
        try:
            return client.generate_presigned_url(
                "get_object",
                Params={"Bucket": creds["bucket_name"].strip(), "Key": asset.remote_file_key},
                ExpiresIn=expires_in,
            )
        except (ClientError, BotoCoreError) as exc:
            raise StorageAdapterError(f"Failed to generate S3 signed URL: {exc}") from exc

    def delete(self, asset: Any) -> bool:
        creds = asset.instance.get_credentials()
        client = self._get_client(asset.instance)
        try:
            client.delete_object(Bucket=creds["bucket_name"].strip(), Key=asset.remote_file_key)
            return True
        except (ClientError, BotoCoreError) as exc:
            raise StorageAdapterError(f"S3 delete failed: {exc}") from exc

    def download_bytes(self, asset: Any) -> bytes:
        creds = asset.instance.get_credentials()
        client = self._get_client(asset.instance)
        try:
            response = client.get_object(Bucket=creds["bucket_name"].strip(), Key=asset.remote_file_key)
            return response["Body"].read()
        except (ClientError, BotoCoreError) as exc:
            raise StorageAdapterError(f"S3 download failed: {exc}") from exc

    def test_connection(self, instance: Any) -> tuple[bool, str]:
        try:
            creds = instance.get_credentials()
            client = self._get_client(instance)
            bucket = creds["bucket_name"].strip()
            client.head_bucket(Bucket=bucket)
            return True, f"Connected successfully to S3 bucket '{bucket}'."
        except Exception as exc:
            return False, f"S3 connection failed: {exc}"

    def list_files(
        self,
        instance: Any,
        prefix: str = "",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Lists objects in an S3-compatible bucket via list_objects_v2 pagination."""
        creds = instance.get_credentials()
        client = self._get_client(instance)
        bucket = creds["bucket_name"].strip()
        clean_prefix = (prefix or "").strip().lstrip("/")

        results: list[dict[str, Any]] = []
        try:
            paginator = client.get_paginator("list_objects_v2")
            paginate_kwargs: dict[str, Any] = {"Bucket": bucket}
            if clean_prefix:
                paginate_kwargs["Prefix"] = clean_prefix

            for page in paginator.paginate(**paginate_kwargs):
                for obj in page.get("Contents", []):
                    key = obj.get("Key", "")
                    if not key or key.endswith("/"):
                        continue
                    file_name = key.rsplit("/", 1)[-1]
                    mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
                    results.append(
                        {
                            "remote_key": key,
                            "file_name": file_name,
                            "size": int(obj.get("Size") or 0),
                            "mime_type": mime,
                            "public_url": self._build_public_url(creds, key),
                            "metadata": {"bucket": bucket, "etag": (obj.get("ETag") or "").strip('"')},
                        }
                    )
                    if len(results) >= limit:
                        return results
        except (ClientError, BotoCoreError) as exc:
            raise StorageAdapterError(f"S3 bucket listing failed: {exc}") from exc

        return results

    def list_subfolders(
        self,
        instance: Any,
        prefix: str = "",
    ) -> list[str]:
        """Fast non-recursive listing of immediate child folder names using S3 Delimiter='/'."""
        creds = instance.get_credentials()
        client = self._get_client(instance)
        bucket = creds["bucket_name"].strip()
        clean_prefix = (prefix or "").strip().strip("/")
        s3_prefix = f"{clean_prefix}/" if clean_prefix else ""

        folders: list[str] = []
        try:
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket, Prefix=s3_prefix, Delimiter="/"):
                for cp in page.get("CommonPrefixes", []):
                    full = (cp.get("Prefix") or "").rstrip("/")
                    if s3_prefix and full.startswith(s3_prefix):
                        name = full[len(s3_prefix) :].strip("/")
                    else:
                        name = full.rsplit("/", 1)[-1]
                    if name:
                        folders.append(name)
        except (ClientError, BotoCoreError) as exc:
            raise StorageAdapterError(f"S3 subfolder listing failed: {exc}") from exc

        return folders
