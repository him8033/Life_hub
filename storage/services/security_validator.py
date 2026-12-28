"""
Multi-layer file security validation engine.
Protects against malicious extensions, double-extension spoofing, oversized uploads,
and disguised executables via magic-byte header inspection.
"""

import hashlib
import mimetypes
import os
import re
from dataclasses import dataclass
from typing import Any

import puremagic
from rest_framework.exceptions import ValidationError

from storage.models.global_config import GlobalStorageConfig


DANGEROUS_BINARY_MIMES = frozenset(
    {
        "application/x-dosexec",
        "application/x-msdownload",
        "application/vnd.microsoft.portable-executable",
        "application/x-executable",
        "application/x-elf",
        "application/x-sharedlib",
        "application/x-mach-binary",
        "application/x-msi",
        "application/x-sh",
        "application/x-shellscript",
        "text/x-shellscript",
        "text/x-php",
        "application/x-php",
        "text/html",
        "application/xhtml+xml",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "application/x-python-code",
        "text/x-python",
        "application/java-archive",
    }
)

DANGEROUS_MAGIC_EXTS = frozenset(
    {"exe", "dll", "sys", "drv", "com", "scr", "msi", "elf", "sh", "php", "bat", "cmd", "ps1", "vbs"}
)

OFFICE_ZIP_EXTENSIONS = frozenset({"docx", "xlsx", "pptx"})
IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "webp", "gif", "bmp", "tiff", "avif"})
VIDEO_EXTENSIONS = frozenset({"mp4", "mov", "webm", "avi", "mkv", "m4v"})
_EXTENSIONLESS_BLOB_NAMES = frozenset({"blob", "file", "image", "upload", "undefined"})
_IMAGE_MIME_TO_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    "image/avif": "avif",
}


@dataclass
class ValidatedFileInfo:
    original_name: str
    safe_name: str
    extension: str
    mime_type: str
    file_size_bytes: int
    sha256_hash: str


def sanitize_filename(raw_name: str) -> str:
    """Strips directory components and unsafe characters from uploaded filename."""
    base = os.path.basename((raw_name or "").replace("\\", "/")).strip()
    base = base.replace("\x00", "")
    if not base:
        raise ValidationError({"file": ["Invalid or empty filename."]})
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return cleaned[:200]


def _compute_sha256_and_size(file_obj: Any) -> tuple[str, int]:
    if hasattr(file_obj, "seek"):
        file_obj.seek(0)
    hasher = hashlib.sha256()
    total_bytes = 0
    while True:
        chunk = file_obj.read(65536)
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        hasher.update(chunk)
        total_bytes += len(chunk)
    if hasattr(file_obj, "seek"):
        file_obj.seek(0)
    return hasher.hexdigest(), total_bytes


def _inspect_magic(head_bytes: bytes) -> tuple[str | None, list[Any]]:
    if not head_bytes:
        return None, []
    matches: list[Any] = []
    try:
        matches = puremagic.magic_string(head_bytes) or []
    except Exception:
        matches = []

    for m in matches:
        mime = (getattr(m, "mime_type", "") or "").lower().strip()
        if mime and mime != "application/octet-stream":
            return mime, matches

    for m in matches:
        mime = (getattr(m, "mime_type", "") or "").lower().strip()
        if mime:
            return mime, matches

    return None, matches


def _matches_mime_prefix(mime_type: str, allowed_prefixes: list[str]) -> bool:
    if not allowed_prefixes:
        return True
    mime_lower = mime_type.lower()
    for prefix in allowed_prefixes:
        p = str(prefix).lower().strip()
        if p.endswith("/*"):
            p = p[:-1]
        if mime_lower == p or mime_lower.startswith(p):
            return True
    return False


def _read_head_bytes(file_obj: Any, length: int = 4096) -> bytes:
    if hasattr(file_obj, "seek"):
        file_obj.seek(0)
    head_bytes = file_obj.read(length)
    if hasattr(file_obj, "seek"):
        file_obj.seek(0)
    if isinstance(head_bytes, str):
        return head_bytes.encode("utf-8")
    return head_bytes


def _guard_executable_signatures(head_bytes: bytes, ext: str | None = None) -> None:
    if head_bytes.startswith(b"MZ") or head_bytes.startswith(b"\x7fELF") or head_bytes[:4] in {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
    }:
        raise ValidationError({"file": ["Security block: executable binary header detected."]})

    if head_bytes.startswith(b"#!") and ext != "txt":
        raise ValidationError({"file": ["Security block: executable shell/script header detected."]})

    head_sample = head_bytes[:512].lstrip().lower()
    if ext not in {"html", "htm", "php"} and (
        head_sample.startswith(b"<?php")
        or head_sample.startswith(b"<!doctype html")
        or head_sample.startswith(b"<script")
    ):
        raise ValidationError(
            {"file": ["Security block: embedded script or HTML signature detected inside file."]}
        )


def validate_file_safety(
    file_obj: Any,
    instance: Any = None,
    preferred_name: str | None = None,
) -> ValidatedFileInfo:
    """
    Runs the full security validation pipeline against GlobalStorageConfig
    (and optional StorageInstance constraints):
    1. Non-empty & size checks
    2. Filename sanitization & double-extension attack prevention
    3. Blocked & allowed extension enforcement (inferring extension only for verified browser image blobs)
    4. Binary magic-byte inspection via puremagic + executable signature guards
    5. SHA-256 checksum computation
    """
    if not file_obj:
        raise ValidationError({"file": ["No file provided."]})

    config = GlobalStorageConfig.get_settings()
    orig_attr_name = getattr(file_obj, "name", "") or ""
    raw_name = (
        str(preferred_name).strip()
        if preferred_name and "." not in orig_attr_name
        else (orig_attr_name or "upload.bin")
    )
    safe_name = sanitize_filename(raw_name)

    sha256_hash, file_size = _compute_sha256_and_size(file_obj)
    if file_size <= 0:
        raise ValidationError({"file": ["Uploaded file is empty (0 bytes)."]})

    max_global_bytes = int(config.max_global_file_size_mb) * 1024 * 1024
    if file_size > max_global_bytes:
        raise ValidationError(
            {"file": [f"File size exceeds global maximum limit of {config.max_global_file_size_mb} MB."]}
        )

    if instance and file_size > instance.max_file_size_bytes:
        max_inst_mb = round(instance.max_file_size_bytes / (1024 * 1024), 2)
        raise ValidationError(
            {"file": [f"File size exceeds instance '{instance.name}' limit of {max_inst_mb} MB."]}
        )

    head_bytes = _read_head_bytes(file_obj)
    detected_mime, magic_matches = _inspect_magic(head_bytes) if config.enforce_magic_bytes else (None, [])
    client_mime = (getattr(file_obj, "content_type", None) or "").lower().split(";")[0].strip()

    parts = [p.lower() for p in safe_name.split(".") if p]
    if len(parts) < 2:
        if safe_name.lower() in _EXTENSIONLESS_BLOB_NAMES:
            _guard_executable_signatures(head_bytes, ext="")
            candidate_mime = detected_mime if config.enforce_magic_bytes else (detected_mime or client_mime)
            inferred_ext = _IMAGE_MIME_TO_EXT.get((candidate_mime or "").lower())
            if inferred_ext:
                safe_name = f"{safe_name}.{inferred_ext}"
                parts = [p.lower() for p in safe_name.split(".") if p]

        if len(parts) < 2:
            raise ValidationError({"file": ["File must include a valid extension."]})

    ext = parts[-1]
    blocked = {str(e).lower().lstrip(".") for e in (config.blocked_extensions or [])}
    allowed = {str(e).lower().lstrip(".") for e in (config.allowed_extensions or [])}

    if ext in blocked:
        raise ValidationError(
            {"file": [f"Security block: '.{ext}' files are explicitly forbidden."]}
        )

    if config.reject_double_extensions and len(parts) > 2:
        inner_parts = parts[1:-1]
        dangerous_inner = [p for p in inner_parts if p in blocked]
        if dangerous_inner:
            raise ValidationError(
                {
                    "file": [
                        f"Security block: suspicious double extension detected ('.{dangerous_inner[0]}')."
                    ]
                }
            )

    if allowed and ext not in allowed:
        raise ValidationError(
            {"file": [f"File extension '.{ext}' is not permitted by global storage policy."]}
        )

    _guard_executable_signatures(head_bytes, ext=ext)

    guessed_mime = (mimetypes.guess_type(safe_name)[0] or "").lower()

    if config.enforce_magic_bytes:
        # Check all detected puremagic candidates for dangerous types/extensions
        for match in magic_matches:
            m_mime = (getattr(match, "mime_type", "") or "").lower().strip()
            m_ext = (getattr(match, "extension", "") or "").lower().lstrip(".")
            if m_mime in DANGEROUS_BINARY_MIMES or (m_ext in DANGEROUS_MAGIC_EXTS and m_ext not in allowed):
                raise ValidationError(
                    {"file": [f"Security block: dangerous file signature detected ({m_mime or m_ext})."]}
                )

        if detected_mime == "image/svg+xml" and "svg" not in allowed:
            raise ValidationError(
                {"file": ["Security block: SVG files are disallowed unless explicitly whitelisted."]}
            )

        # Require verified magic signatures for well-known binary formats
        if ext in IMAGE_EXTENSIONS:
            if not detected_mime or not detected_mime.startswith("image/"):
                raise ValidationError(
                    {
                        "file": [
                            f"File header mismatch: '.{ext}' file has binary signature '{detected_mime or 'unknown'}'."
                        ]
                    }
                )

        if ext == "pdf":
            if detected_mime != "application/pdf":
                raise ValidationError(
                    {
                        "file": [
                            f"File header mismatch: '.pdf' file has binary signature '{detected_mime or 'unknown'}'."
                        ]
                    }
                )

        if ext in VIDEO_EXTENSIONS:
            if not detected_mime or not (
                detected_mime.startswith("video/") or detected_mime in {"application/mp4", "application/octet-stream"}
            ):
                raise ValidationError(
                    {
                        "file": [
                            f"File header mismatch: '.{ext}' file has binary signature '{detected_mime or 'unknown'}'."
                        ]
                    }
                )

        if detected_mime:
            if ext in OFFICE_ZIP_EXTENSIONS and detected_mime == "application/zip":
                pass
            elif config.allowed_mime_prefixes and not _matches_mime_prefix(
                detected_mime, config.allowed_mime_prefixes
            ):
                raise ValidationError(
                    {"file": [f"MIME type '{detected_mime}' is not allowed by global security policy."]}
                )

    final_mime = (
        detected_mime
        if detected_mime and detected_mime != "application/octet-stream"
        else (guessed_mime or client_mime or "application/octet-stream")
    )

    return ValidatedFileInfo(
        original_name=raw_name,
        safe_name=safe_name,
        extension=ext,
        mime_type=final_mime,
        file_size_bytes=file_size,
        sha256_hash=sha256_hash,
    )
