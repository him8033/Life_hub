"""
Storage routing engine that evaluates StorageInstance flags, database-driven
StorageMode capabilities, allowed file types, category scopes, quotas, and priorities.
"""

from django.db.models import F
from rest_framework.exceptions import ValidationError

from storage.adapters import BaseStorageAdapter, get_adapter
from storage.models import StorageInstance
from storage.services.security_validator import ValidatedFileInfo


def get_adapter_for_instance(instance: StorageInstance) -> BaseStorageAdapter:
    """Resolve the isolated provider adapter for a given StorageInstance."""
    return get_adapter(instance.provider.adapter_code)


def _mime_matches(mime_type: str, patterns: list[str]) -> bool:
    if not patterns:
        return True
    mime_lower = (mime_type or "").lower()
    for pat in patterns:
        p = str(pat).lower().strip()
        if p.endswith("/*"):
            if mime_lower.startswith(p[:-1]):
                return True
        elif mime_lower == p or mime_lower.startswith(p):
            return True
    return False


def instance_supports_file(
    instance: StorageInstance,
    file_info: ValidatedFileInfo,
    entity_type: str | None = None,
) -> tuple[bool, str]:
    """
    Checks whether a specific StorageInstance can accept the given validated file.
    Returns (True, "") if eligible, otherwise (False, reason).
    """
    if not instance.is_active:
        return False, f"Instance '{instance.name}' is inactive."

    if not instance.provider.is_active:
        return False, f"Provider '{instance.provider.name}' is inactive."

    if not instance.mode.is_active or not instance.mode.allow_uploads:
        return False, f"Instance '{instance.name}' is in '{instance.mode.name}' mode (uploads blocked)."

    if file_info.file_size_bytes > instance.max_file_size_bytes:
        return False, f"File exceeds max file size for '{instance.name}'."

    if instance.used_storage_bytes + file_info.file_size_bytes > instance.max_storage_bytes:
        return False, f"Instance '{instance.name}' has insufficient storage quota remaining."

    if instance.category_scope and entity_type:
        allowed_scopes = {str(s).lower().strip() for s in instance.category_scope if str(s).strip()}
        if allowed_scopes and entity_type.lower().strip() not in allowed_scopes:
            allowed_label = ", ".join(str(s).strip() for s in instance.category_scope if str(s).strip())
            return (
                False,
                f"Entity '{entity_type}' is outside allowed category scopes ({allowed_label}) for '{instance.name}'.",
            )

    if instance.allowed_extensions:
        allowed_exts = {str(e).lower().lstrip(".") for e in instance.allowed_extensions}
        if file_info.extension.lower() not in allowed_exts:
            return False, f"Extension '.{file_info.extension}' is not allowed on '{instance.name}'."

    if instance.allowed_mime_types:
        if not _mime_matches(file_info.mime_type, instance.allowed_mime_types):
            return False, f"MIME type '{file_info.mime_type}' is not allowed on '{instance.name}'."

    return True, ""


def get_eligible_instances(
    file_info: ValidatedFileInfo,
    entity_type: str = "general",
) -> list[StorageInstance]:
    """
    Returns an ordered list of eligible StorageInstances sorted by preference priority
    and lowest current storage utilization.
    """
    queryset = (
        StorageInstance.objects.select_related("provider", "mode")
        .filter(
            is_active=True,
            provider__is_active=True,
            mode__is_active=True,
            mode__allow_uploads=True,
            max_file_size_bytes__gte=file_info.file_size_bytes,
            max_storage_bytes__gte=file_info.file_size_bytes,
            used_storage_bytes__lte=F("max_storage_bytes") - file_info.file_size_bytes,
        )
        .order_by("priority", "used_storage_bytes", "id")
    )

    eligible: list[StorageInstance] = []
    for inst in queryset:
        ok, _ = instance_supports_file(inst, file_info, entity_type=entity_type)
        if ok:
            eligible.append(inst)

    return eligible


def decide_target_instance(
    file_info: ValidatedFileInfo,
    entity_type: str = "general",
    instance_id: str | None = None,
) -> StorageInstance:
    """
    Global instance decision helper.
    If instance_id is explicitly provided, validates that instance; otherwise selects
    the highest-priority eligible instance.
    """
    if instance_id:
        instance = (
            StorageInstance.objects.select_related("provider", "mode")
            .filter(storageinstance_id=instance_id)
            .first()
        )
        if not instance:
            raise ValidationError({"instance_id": [f"Storage instance '{instance_id}' not found."]})

        ok, reason = instance_supports_file(instance, file_info, entity_type=entity_type)
        if not ok:
            raise ValidationError({"instance_id": [reason]})
        return instance

    eligible = get_eligible_instances(file_info, entity_type=entity_type)
    if not eligible:
        raise ValidationError(
            {
                "storage": [
                    f"No active writable storage instance found accepting '.{file_info.extension}' "
                    f"({file_info.mime_type}) for category '{entity_type}'."
                ]
            }
        )
    return eligible[0]
