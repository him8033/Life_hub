"""
Business logic for GlobalSystemSetting and dynamic SystemSettingItem CRUD.
"""

import json
import os
import sys
from typing import Any

from django.core.cache import cache
from rest_framework.exceptions import ValidationError

from system_settings.encryption import is_masked_placeholder
from system_settings.models import GlobalSystemSetting, SystemSettingItem

BUCKET_PATH_CACHE_KEY = "system_settings:common_bucket_path"
BUCKET_PATH_CACHE_TTL = 10
BUCKET_ITEM_KEYS = ("common_bucket_path", "bucket_path")


class SystemSettingsService:
    """Service layer for platform-wide configuration and dynamic setting items."""

    @staticmethod
    def clear_bucket_path_cache() -> None:
        cache.delete(BUCKET_PATH_CACHE_KEY)

    @staticmethod
    def get_common_bucket_path(use_cache: bool = True) -> str:
        """
        Resolve the common bucket base URL cleanly from:
        1. GlobalSystemSetting.common_bucket_path
        2. Active SystemSettingItem ('common_bucket_path' or 'bucket_path')
        3. Optional BUCKET_PATH environment variable fallback
        """
        can_cache = use_cache and ("test" not in sys.argv)
        if can_cache:
            cached = cache.get(BUCKET_PATH_CACHE_KEY)
            if cached is not None:
                return cached

        resolved = ""
        try:
            db_val = (
                GlobalSystemSetting.objects.order_by("id")
                .values_list("common_bucket_path", flat=True)
                .first()
            )
            if db_val and str(db_val).strip():
                resolved = str(db_val).strip().rstrip("/")
            else:
                for item_key in BUCKET_ITEM_KEYS:
                    item = SystemSettingItem.objects.filter(
                        key=item_key,
                        is_active=True,
                        is_secret=False,
                    ).first()
                    if item and (item.value or "").strip():
                        resolved = item.value.strip().rstrip("/")
                        break
        except Exception:
            # Allow offline management commands/initial boot before system_settings tables migrate
            resolved = ""

        if not resolved:
            resolved = (os.environ.get("BUCKET_PATH") or "").strip().rstrip("/")

        if can_cache:
            cache.set(BUCKET_PATH_CACHE_KEY, resolved, BUCKET_PATH_CACHE_TTL)

        return resolved

    @staticmethod
    def get_global_config() -> GlobalSystemSetting:
        return GlobalSystemSetting.get_solo()

    @staticmethod
    def update_global_config(validated_data: dict[str, Any], user: Any = None) -> GlobalSystemSetting:
        config = GlobalSystemSetting.get_solo()
        for attr, value in validated_data.items():
            setattr(config, attr, value)
        if user is not None and getattr(user, "is_authenticated", False):
            config.updated_by = user
        config.save()
        return config

    @staticmethod
    def validate_typed_value(value_type: str, value: Any) -> str:
        """Validates and normalizes a setting item value according to its declared value_type."""
        raw = "" if value is None else str(value)
        if value_type == "boolean":
            normalized = raw.strip().lower()
            if normalized not in ("true", "false", "1", "0", "yes", "no"):
                raise ValidationError({"value": ["Boolean settings must be 'true' or 'false'."]})
            return "true" if normalized in ("true", "1", "yes") else "false"
        if value_type == "integer":
            try:
                return str(int(raw.strip()))
            except ValueError as exc:
                raise ValidationError({"value": ["Integer settings must be a valid whole number."]}) from exc
        if value_type == "json":
            if not raw.strip():
                return "{}"
            try:
                parsed = json.loads(raw)
                return json.dumps(parsed)
            except json.JSONDecodeError as exc:
                raise ValidationError({"value": ["JSON settings must contain valid JSON."]}) from exc
        return raw

    @staticmethod
    def create_setting_item(validated_data: dict[str, Any], user: Any = None) -> SystemSettingItem:
        value_type = validated_data.get("value_type", "string")
        normalized_value = SystemSettingsService.validate_typed_value(
            value_type,
            validated_data.get("value", ""),
        )
        item = SystemSettingItem(
            key=validated_data["key"],
            label=validated_data["label"],
            group=validated_data.get("group", "general"),
            value_type=value_type,
            value=normalized_value,
            description=validated_data.get("description", ""),
            is_secret=bool(validated_data.get("is_secret", False)),
            is_active=bool(validated_data.get("is_active", True)),
            updated_by=user if getattr(user, "is_authenticated", False) else None,
        )
        item.save()
        return item

    @staticmethod
    def update_setting_item(
        item: SystemSettingItem,
        validated_data: dict[str, Any],
        user: Any = None,
    ) -> SystemSettingItem:
        target_type = validated_data.get("value_type", item.value_type)
        incoming_is_secret = validated_data.get("is_secret", item.is_secret)

        if "value" in validated_data:
            incoming_value = validated_data["value"]
            if item.is_secret and (is_masked_placeholder(incoming_value) or incoming_value == ""):
                # Preserve existing encrypted value when admin leaves secret placeholder untouched
                existing_raw = item.get_raw_value()
                item.value = existing_raw
            else:
                item.value = SystemSettingsService.validate_typed_value(target_type, incoming_value)
        elif item.is_secret:
            # Re-assign raw value so save() re-encrypts or keeps encrypted cleanly
            item.value = item.get_raw_value()

        for attr in ("key", "label", "group", "value_type", "description", "is_secret", "is_active"):
            if attr in validated_data:
                setattr(item, attr, validated_data[attr])

        item.is_secret = bool(incoming_is_secret)
        if user is not None and getattr(user, "is_authenticated", False):
            item.updated_by = user
        item.save()
        return item
