"""
Business logic for GlobalSystemSetting, dynamic SystemSettingItem CRUD,
public site-bootstrap aggregation, theme validation, and Next.js cache revalidation.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone as dt_timezone
from typing import Any

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from system_settings.constants import (
    ASSET_URL_VARIABLE_KEYS,
    PROJECT_VARIABLE_BY_KEY,
    PROJECT_VARIABLE_DEFINITIONS,
)
from system_settings.encryption import is_masked_placeholder
from system_settings.models import GlobalSystemSetting, SystemSettingItem

BUCKET_PATH_CACHE_KEY = "system_settings:common_bucket_path"
BUCKET_PATH_CACHE_TTL = 10
PUBLIC_BOOTSTRAP_CACHE_KEY = "system_settings:public_bootstrap"
PUBLIC_BOOTSTRAP_CACHE_TTL = 60
BUCKET_ITEM_KEYS = ("common_bucket_path", "bucket_path")

ALLOWED_FONT_KEYS = (
    "assistant",
    "inter",
    "plus_jakarta_sans",
    "poppins",
    "dm_sans",
)

ALLOWED_EDITORIAL_FONT_KEYS = (
    "instrument_serif",
    "playfair_display",
    "lora",
    "assistant",
)

DEFAULT_THEME_CONFIG: dict[str, Any] = {
    "radius": "0.65rem",
    "light": {
        "primary": "#667eea",
        "primary_foreground": "#ffffff",
        "secondary": "#764ba2",
        "secondary_surface": "#f3f4f6",
        "secondary_foreground": "#374151",
        "background": "#f9fafb",
        "foreground": "#1f2937",
        "card": "#ffffff",
        "card_foreground": "#1f2937",
        "border": "#e5e7eb",
        "muted": "#f3f4f6",
        "muted_foreground": "#6b7280",
        "accent": "#f3f4f6",
        "accent_foreground": "#374151",
        "success": "#10b981",
        "warning": "#f59e0b",
        "error": "#dc2626",
        "info": "#0ea5e9",
    },
    "dark": {
        "primary": "#7f9cf5",
        "primary_foreground": "#000000",
        "secondary": "#a78bfa",
        "secondary_surface": "#2e2e2e",
        "secondary_foreground": "#f0f0f0",
        "background": "#000000",
        "foreground": "#ededed",
        "card": "#1a1a1a",
        "card_foreground": "#f0f0f0",
        "border": "#404040",
        "muted": "#2e2e2e",
        "muted_foreground": "#a0a0a0",
        "accent": "#2e2e2e",
        "accent_foreground": "#f0f0f0",
        "success": "#10b981",
        "warning": "#f59e0b",
        "error": "#ef4444",
        "info": "#38bdf8",
    },
}

_CONTRAST_PAIRS: tuple[tuple[str, str, float, str], ...] = (
    ("foreground", "background", 2.5, "Body text on background"),
    ("card_foreground", "card", 2.5, "Card text on card surface"),
    ("primary_foreground", "primary", 2.5, "Primary button text on primary color"),
    ("secondary_foreground", "secondary_surface", 2.5, "Secondary button text on secondary surface"),
    ("accent_foreground", "accent", 2.5, "Hover/accent text on accent surface"),
)

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_CSS_RADIUS_RE = re.compile(r"^\d+(?:\.\d{1,3})?(?:rem|px)$")
_THEME_TOKEN_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
_ANALYTICS_ID_RE = re.compile(r"^(?:G|UA|GTM|AW)-[A-Za-z0-9-]{4,24}$")
_URL_VALIDATOR = URLValidator(schemes=["http", "https"])
_BUCKET_TOKEN = "$bucket_path"
_BUCKET_ALT_TOKEN = "${bucket_path}"


def _extract_bucket_relative_path(raw_value: str) -> str | None:
    trimmed = (raw_value or "").strip()
    if trimmed == _BUCKET_TOKEN or trimmed.startswith(f"{_BUCKET_TOKEN}/"):
        return trimmed[len(_BUCKET_TOKEN):].lstrip("/")
    if trimmed == _BUCKET_ALT_TOKEN or trimmed.startswith(f"{_BUCKET_ALT_TOKEN}/"):
        return trimmed[len(_BUCKET_ALT_TOKEN):].lstrip("/")
    return None


def validate_asset_reference(value: str, field_label: str = "Asset URL") -> str:
    """
    Validates logo/favicon/media references supporting:
    - Empty string (use built-in frontend fallback)
    - Absolute http:// or https:// URLs
    - Root-relative local public asset paths (/assets/images/logo.png)
    - Dynamic $bucket_path/<relative-path> or ${bucket_path}/<relative-path>
    """
    clean = (value or "").strip()
    if not clean:
        return ""
    if len(clean) > 500:
        raise ValidationError(f"{field_label} must be 500 characters or fewer.")
    if any(ch.isspace() for ch in clean):
        raise ValidationError(f"{field_label} cannot contain spaces.")

    rel_path = _extract_bucket_relative_path(clean)
    if rel_path is not None:
        if not rel_path:
            raise ValidationError(
                f"Use '$bucket_path/<relative-path>' for {field_label}."
            )
        if ".." in rel_path.split("/"):
            raise ValidationError(f"{field_label} cannot contain '..' path segments.")
        return f"{_BUCKET_TOKEN}/{rel_path}"

    if clean.startswith("/"):
        if clean.startswith("//") or ".." in clean.split("/"):
            raise ValidationError(f"Enter a valid relative path for {field_label}.")
        return clean

    try:
        _URL_VALIDATOR(clean)
    except DjangoValidationError as exc:
        raise ValidationError(
            f"Enter a valid http(s):// URL, /local/path, or $bucket_path/... reference for {field_label}."
        ) from exc
    return clean


def resolve_asset_url(raw_value: str, bucket_path: str = "") -> str:
    """Resolves $bucket_path references without modifying absolute or local URLs."""
    clean = (raw_value or "").strip()
    if not clean:
        return ""
    rel_path = _extract_bucket_relative_path(clean)
    if rel_path is not None:
        base = (bucket_path or "").strip().rstrip("/")
        if not base or not rel_path:
            return ""
        return f"{base}/{rel_path}"
    return clean


def _expand_short_hex(color: str) -> str:
    c = color.strip().lower()
    if len(c) == 4:
        return f"#{c[1]*2}{c[2]*2}{c[3]*2}"
    return c


def _relative_luminance(hex_color: str) -> float:
    safe = _expand_short_hex(hex_color).lstrip("#")
    channels = []
    for idx in (0, 2, 4):
        srgb = int(safe[idx : idx + 2], 16) / 255.0
        channels.append(srgb / 12.92 if srgb <= 0.03928 else ((srgb + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast_ratio(hex_a: str, hex_b: str) -> float:
    l1 = _relative_luminance(hex_a)
    l2 = _relative_luminance(hex_b)
    lighter, darker = (l1, l2) if l1 >= l2 else (l2, l1)
    return (lighter + 0.05) / (darker + 0.05)


def _best_contrasting_hex(bg_hex: str) -> str:
    return "#0a0a0a" if _contrast_ratio("#0a0a0a", bg_hex) >= _contrast_ratio("#ffffff", bg_hex) else "#ffffff"


def normalize_theme_config(raw_theme: Any, strict: bool = False) -> dict[str, Any]:
    """
    Validates and merges theme tokens against DEFAULT_THEME_CONFIG.
    Allows arbitrary safe token keys inside `light` and `dark` (hex colors only)
    so future color variables can be introduced without schema changes.
    """
    if raw_theme in (None, ""):
        raw_dict: dict[str, Any] = {}
    elif isinstance(raw_theme, str):
        try:
            parsed = json.loads(raw_theme)
        except json.JSONDecodeError as exc:
            raise ValidationError("theme_config must be valid JSON.") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("theme_config must be a JSON object.")
        raw_dict = parsed
    elif isinstance(raw_theme, dict):
        raw_dict = raw_theme
    else:
        raise ValidationError("theme_config must be a JSON object.")

    normalized: dict[str, Any] = {
        "radius": DEFAULT_THEME_CONFIG["radius"],
        "light": dict(DEFAULT_THEME_CONFIG["light"]),
        "dark": dict(DEFAULT_THEME_CONFIG["dark"]),
    }

    if "radius" in raw_dict and raw_dict["radius"] not in (None, ""):
        radius_val = str(raw_dict["radius"]).strip()
        if _CSS_RADIUS_RE.match(radius_val):
            normalized["radius"] = radius_val
        elif strict:
            raise ValidationError(
                f"Invalid border radius '{radius_val}'. Use rem or px (e.g. '0.65rem' or '10px')."
            )

    for mode in ("light", "dark"):
        mode_in = raw_dict.get(mode)
        if mode_in is None:
            continue
        if not isinstance(mode_in, dict):
            if strict:
                raise ValidationError(f"theme_config.{mode} must be an object mapping token names to hex colors.")
            continue
        for key, value in mode_in.items():
            clean_key = str(key).strip().lower()
            if not _THEME_TOKEN_KEY_RE.match(clean_key):
                if strict:
                    raise ValidationError(f"Invalid theme token name '{key}'.")
                continue
            if value in (None, ""):
                continue
            clean_val = str(value).strip()
            if not _HEX_COLOR_RE.match(clean_val):
                if strict:
                    raise ValidationError(
                        f"Invalid hex color '{value}' for theme_config.{mode}.{clean_key}. Use #RGB or #RRGGBB."
                    )
                continue
            normalized[mode][clean_key] = _expand_short_hex(clean_val)

        # Enforce readable contrast for core text/surface pairs so pages never turn invisible
        for fg_key, bg_key, min_ratio, label in _CONTRAST_PAIRS:
            fg = normalized[mode].get(fg_key, "")
            bg = normalized[mode].get(bg_key, "")
            if not fg or not bg or not _HEX_COLOR_RE.match(fg) or not _HEX_COLOR_RE.match(bg):
                continue
            ratio = _contrast_ratio(fg, bg)
            if ratio < min_ratio:
                if strict:
                    suggested = _best_contrasting_hex(bg)
                    raise ValidationError(
                        f"Unreadable contrast ({ratio:.2f}:1) in {mode} mode for {label} ({fg} on {bg}). Use at least {min_ratio}:1 (e.g. {suggested})."
                    )
                normalized[mode][fg_key] = _best_contrasting_hex(bg)

    return normalized


class SystemSettingsService:
    """Service layer for platform-wide configuration, dynamic items, and public SSR bootstrap."""

    @staticmethod
    def clear_bucket_path_cache() -> None:
        cache.delete(BUCKET_PATH_CACHE_KEY)

    @staticmethod
    def clear_public_bootstrap_cache() -> None:
        cache.delete(PUBLIC_BOOTSTRAP_CACHE_KEY)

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
    def _build_home_summary_snapshot() -> tuple[dict[str, Any] | None, str | None]:
        try:
            from public.services.home_summary_service import PublicHomeService

            summary = PublicHomeService.get_home_summary()
            return summary, None
        except Exception as exc:
            return None, str(exc)

    @staticmethod
    def trigger_frontend_revalidation(
        tags: list[str] | None = None,
        mode: str = "immediate",
    ) -> dict[str, Any]:
        """
        Notifies one or more Next.js frontends (comma-separated FRONTEND_REVALIDATE_URL)
        to expire and warm cached site-bootstrap data without failing admin saves.
        """
        raw_urls = (
            getattr(settings, "FRONTEND_REVALIDATE_URL", "")
            or os.environ.get("FRONTEND_REVALIDATE_URL", "")
        ).strip()
        secret = (
            getattr(settings, "FRONTEND_REVALIDATE_SECRET", "")
            or os.environ.get("FRONTEND_REVALIDATE_SECRET", "")
        ).strip()

        urls = [u.strip() for u in raw_urls.split(",") if u.strip()]
        if not urls or not secret:
            return {
                "triggered": False,
                "ok": False,
                "message": "Frontend revalidation webhook is not configured (set FRONTEND_REVALIDATE_URL and FRONTEND_REVALIDATE_SECRET).",
                "targets": [],
            }

        payload = {
            "tags": tags or ["site-bootstrap"],
            "mode": "swr" if mode == "swr" else "immediate",
            "warm": True,
        }
        headers = {
            "Content-Type": "application/json",
            "x-revalidate-secret": secret,
        }

        targets: list[dict[str, Any]] = []
        all_ok = True
        for url in urls:
            try:
                resp = requests.post(url, json=payload, headers=headers, timeout=4)
                ok = 200 <= resp.status_code < 300
                if not ok:
                    all_ok = False
                targets.append(
                    {
                        "url": url,
                        "ok": ok,
                        "status": resp.status_code,
                        "error": None if ok else resp.text[:240],
                    }
                )
            except Exception as exc:
                all_ok = False
                targets.append(
                    {
                        "url": url,
                        "ok": False,
                        "status": None,
                        "error": str(exc),
                    }
                )

        return {
            "triggered": True,
            "ok": all_ok,
            "message": (
                "Frontend cache revalidated."
                if all_ok
                else "Settings saved, but one or more frontend revalidation webhooks failed."
            ),
            "targets": targets,
        }

    @staticmethod
    def refresh_public_snapshot(
        user: Any = None,
        trigger_webhook: bool = True,
        mode: str = "immediate",
    ) -> dict[str, Any]:
        """
        Recomputes and stores public home-summary inside GlobalSystemSetting,
        clears server-side bootstrap caches, and triggers frontend cache revalidation.
        """
        config = GlobalSystemSetting.get_solo()
        fresh_summary, snapshot_error = SystemSettingsService._build_home_summary_snapshot()

        if fresh_summary is not None:
            config.public_home_summary_cache = fresh_summary
            config.public_snapshot_updated_at = timezone.now()
            update_fields = ["public_home_summary_cache", "public_snapshot_updated_at", "updated_at"]
            if user is not None and getattr(user, "is_authenticated", False):
                config.updated_by = user
                update_fields.append("updated_by")
            config.save(update_fields=update_fields)

        SystemSettingsService.clear_bucket_path_cache()
        SystemSettingsService.clear_public_bootstrap_cache()

        bootstrap = SystemSettingsService.get_public_bootstrap(use_cache=False)
        revalidation = (
            SystemSettingsService.trigger_frontend_revalidation(
                tags=["site-bootstrap"],
                mode=mode,
            )
            if trigger_webhook
            else {"triggered": False, "ok": False, "message": "Webhook skipped.", "targets": []}
        )

        return {
            "config": config,
            "public_bootstrap": bootstrap,
            "revalidation": revalidation,
            "snapshot_error": snapshot_error,
        }

    @staticmethod
    def get_public_bootstrap(use_cache: bool = True) -> dict[str, Any]:
        """
        Returns the single allowlisted, non-sensitive payload consumed by Next.js SSR
        (`site`, `theme`, stored `home_summary`, and active `is_public` `public_variables`).
        """
        can_cache = use_cache and ("test" not in sys.argv)
        if can_cache:
            cached = cache.get(PUBLIC_BOOTSTRAP_CACHE_KEY)
            if cached is not None:
                return cached

        config = GlobalSystemSetting.get_solo()
        bucket_path = SystemSettingsService.get_common_bucket_path(use_cache=use_cache)

        home_summary = config.public_home_summary_cache
        snapshot_updated_at = config.public_snapshot_updated_at
        if not isinstance(home_summary, dict) or not home_summary:
            fresh_summary, _ = SystemSettingsService._build_home_summary_snapshot()
            if fresh_summary is not None:
                home_summary = fresh_summary
                snapshot_updated_at = timezone.now()
                config.public_home_summary_cache = fresh_summary
                config.public_snapshot_updated_at = snapshot_updated_at
                config.save(
                    update_fields=[
                        "public_home_summary_cache",
                        "public_snapshot_updated_at",
                        "updated_at",
                    ]
                )
            else:
                home_summary = {
                    "stats": {},
                    "featured_spots": [],
                    "popular_categories": [],
                }

        public_variables: dict[str, Any] = {}
        public_items = SystemSettingItem.objects.filter(
            is_public=True,
            is_active=True,
            is_secret=False,
        ).order_by("key")
        for item in public_items:
            typed_val = item.get_typed_value()
            if item.key in ASSET_URL_VARIABLE_KEYS and isinstance(typed_val, str):
                typed_val = resolve_asset_url(typed_val, bucket_path)
            public_variables[item.key] = typed_val

        theme_config = normalize_theme_config(config.theme_config, strict=False)
        font_key = config.font_key if config.font_key in ALLOWED_FONT_KEYS else "assistant"
        editorial_font_key = (
            config.editorial_font_key
            if config.editorial_font_key in ALLOWED_EDITORIAL_FONT_KEYS
            else "instrument_serif"
        )

        payload: dict[str, Any] = {
            "schema_version": 1,
            "updated_at": config.updated_at.isoformat() if config.updated_at else None,
            "snapshot_updated_at": snapshot_updated_at.isoformat() if snapshot_updated_at else None,
            "site": {
                "name": config.site_name or "Life Hub",
                "tagline": config.site_tagline or "",
                "support_email": config.support_email or "",
                "contact_email": config.contact_email or "",
                "logo_url": resolve_asset_url(config.logo_url, bucket_path),
                "dark_logo_url": resolve_asset_url(config.dark_logo_url, bucket_path),
                "favicon_url": resolve_asset_url(config.favicon_url, bucket_path),
                "maintenance_mode": bool(config.maintenance_mode),
                "maintenance_message": config.maintenance_message or "",
                "allow_new_registrations": bool(config.allow_new_registrations),
                "allow_social_login": bool(config.allow_social_login),
                "common_bucket_path": bucket_path,
            },
            "theme": {
                "font_key": font_key,
                "editorial_font_key": editorial_font_key,
                "radius": theme_config["radius"],
                "light": theme_config["light"],
                "dark": theme_config["dark"],
            },
            "home_summary": home_summary,
            "public_variables": public_variables,
        }

        if can_cache:
            cache.set(PUBLIC_BOOTSTRAP_CACHE_KEY, payload, PUBLIC_BOOTSTRAP_CACHE_TTL)

        return payload

    @staticmethod
    def validate_project_variable_value(key: str, value: Any) -> str:
        """Validates structured Project Variables (SEO, OG, social URLs, contact info)."""
        meta = PROJECT_VARIABLE_BY_KEY.get(key)
        if not meta:
            raise ValidationError({key: [f"Unknown project variable '{key}'."]})

        kind = meta.get("kind", "text")
        label = meta.get("label", key)

        if kind == "boolean":
            if isinstance(value, bool):
                return "true" if value else "false"
            return SystemSettingsService.validate_typed_value("boolean", value)

        if kind == "integer":
            clean_int = "" if value is None else str(value).strip()
            if not clean_int:
                return str(meta.get("default", "0"))
            try:
                num = int(clean_int)
            except (TypeError, ValueError) as exc:
                raise ValidationError({key: [f"{label} must be a whole number."]}) from exc
            min_val = meta.get("min")
            max_val = meta.get("max")
            if min_val is not None and num < min_val:
                raise ValidationError({key: [f"{label} must be at least {min_val}."]})
            if max_val is not None and num > max_val:
                raise ValidationError({key: [f"{label} must be {max_val} or less."]})
            return str(num)

        clean = "" if value is None else str(value).strip()
        if not clean:
            return ""

        if kind == "url":
            if any(ch.isspace() for ch in clean):
                raise ValidationError({key: [f"{label} cannot contain spaces."]})
            try:
                _URL_VALIDATOR(clean)
            except DjangoValidationError as exc:
                raise ValidationError(
                    {key: [f"Enter a valid http:// or https:// URL for {label}."]}
                ) from exc
            return clean.rstrip("/") if key == "canonical_base_url" else clean

        if kind == "asset_url":
            try:
                return validate_asset_reference(clean, label)
            except ValidationError as exc:
                msg = exc.detail[0] if isinstance(exc.detail, list) else str(exc.detail)
                raise ValidationError({key: [str(msg)]}) from exc

        if kind == "enum":
            choices = meta.get("choices", ())
            if clean not in choices:
                raise ValidationError(
                    {key: [f"Invalid value '{clean}' for {label}. Choose from: {', '.join(choices)}."]}
                )
            return clean

        if kind == "hex_color":
            if not _HEX_COLOR_RE.match(clean):
                raise ValidationError({key: [f"Use hex format (#RGB or #RRGGBB) for {label}."]})
            return _expand_short_hex(clean)

        if kind == "analytics_id":
            if not _ANALYTICS_ID_RE.match(clean):
                raise ValidationError(
                    {key: [f"Enter a valid GA4/GTM/UA measurement ID for {label}."]}
                )
            return clean

        if kind == "link_url":
            if any(ch.isspace() for ch in clean):
                raise ValidationError({key: [f"{label} cannot contain spaces."]})
            if clean.startswith("/"):
                if clean.startswith("//") or ".." in clean.split("/"):
                    raise ValidationError({key: [f"Enter a valid relative path for {label}."]})
                return clean
            try:
                _URL_VALIDATOR(clean)
            except DjangoValidationError as exc:
                raise ValidationError(
                    {key: [f"Enter a valid http(s):// URL or /relative/path for {label}."]}
                ) from exc
            return clean

        if kind == "datetime":
            normalized_iso = clean.replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(normalized_iso)
            except ValueError as exc:
                raise ValidationError(
                    {key: [f"Enter a valid ISO-8601 date & time for {label}."]}
                ) from exc
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt_timezone.utc)
            return parsed.astimezone(dt_timezone.utc).isoformat().replace("+00:00", "Z")

        return clean

    @staticmethod
    def get_project_variables_state() -> dict[str, Any]:
        """Returns singleton branding/theme config alongside all structured public project variables."""
        config = GlobalSystemSetting.get_solo()
        existing = {
            item.key: item
            for item in SystemSettingItem.objects.filter(
                key__in=PROJECT_VARIABLE_BY_KEY.keys(),
                is_secret=False,
            )
        }
        variables: dict[str, Any] = {}
        for entry in PROJECT_VARIABLE_DEFINITIONS:
            key = entry["key"]
            item = existing.get(key)
            if item is not None:
                variables[key] = item.get_typed_value()
            else:
                if entry["value_type"] == "boolean":
                    variables[key] = entry["default"].lower() == "true"
                elif entry["value_type"] == "integer":
                    variables[key] = int(entry["default"])
                else:
                    variables[key] = entry["default"]

        return {
            "config": config,
            "variables": variables,
            "definitions": PROJECT_VARIABLE_DEFINITIONS,
            "public_bootstrap": SystemSettingsService.get_public_bootstrap(),
        }

    @staticmethod
    def update_project_variables_and_sync(
        config_fields: dict[str, Any],
        variables_input: dict[str, Any] | None = None,
        user: Any = None,
        trigger_webhook: bool = True,
    ) -> dict[str, Any]:
        """
        Atomically updates GlobalSystemSetting branding/theme fields and bulk-upserts
        all provided Project Variables inside one DB transaction, then refreshes the
        stored home-summary snapshot and triggers Next.js revalidation once after commit.
        """
        actor = user if getattr(user, "is_authenticated", False) else None
        normalized_vars: dict[str, str] = {}
        errors: dict[str, list[str]] = {}

        if variables_input:
            for key, raw_val in variables_input.items():
                if key not in PROJECT_VARIABLE_BY_KEY:
                    continue
                try:
                    normalized_vars[key] = SystemSettingsService.validate_project_variable_value(
                        key, raw_val
                    )
                except ValidationError as exc:
                    if isinstance(exc.detail, dict):
                        for err_k, err_v in exc.detail.items():
                            errors[err_k] = err_v if isinstance(err_v, list) else [str(err_v)]
                    else:
                        errors[key] = [str(exc.detail)]

        if "snackbar_min_width" in normalized_vars or "snackbar_max_width" in normalized_vars:
            existing_min = SystemSettingItem.objects.filter(key="snackbar_min_width", is_secret=False).first()
            existing_max = SystemSettingItem.objects.filter(key="snackbar_max_width", is_secret=False).first()
            eff_min = int(
                normalized_vars.get(
                    "snackbar_min_width",
                    existing_min.get_typed_value() if existing_min else PROJECT_VARIABLE_BY_KEY["snackbar_min_width"]["default"],
                )
            )
            eff_max = int(
                normalized_vars.get(
                    "snackbar_max_width",
                    existing_max.get_typed_value() if existing_max else PROJECT_VARIABLE_BY_KEY["snackbar_max_width"]["default"],
                )
            )
            if eff_min > eff_max:
                errors["snackbar_max_width"] = [
                    "Snackbar Max Width must be greater than or equal to Min Width."
                ]

        # Enforce start_at < end_at across all scheduled notice channels
        for prefix in ("update", "offer", "announcement", "maintenance"):
            start_key = f"{prefix}_start_at"
            end_key = f"{prefix}_end_at"
            if start_key in normalized_vars or end_key in normalized_vars:
                start_item = SystemSettingItem.objects.filter(key=start_key, is_secret=False).first()
                end_item = SystemSettingItem.objects.filter(key=end_key, is_secret=False).first()
                eff_start = normalized_vars.get(
                    start_key, start_item.value if start_item else ""
                )
                eff_end = normalized_vars.get(
                    end_key, end_item.value if end_item else ""
                )
                if eff_start and eff_end:
                    try:
                        s_dt = datetime.fromisoformat(eff_start.replace("Z", "+00:00"))
                        e_dt = datetime.fromisoformat(eff_end.replace("Z", "+00:00"))
                        if e_dt <= s_dt:
                            errors[end_key] = [
                                "End date & time must be after start date & time."
                            ]
                    except ValueError:
                        pass

        if errors:
            raise ValidationError({"variables": errors})

        with transaction.atomic():
            if config_fields:
                config = GlobalSystemSetting.get_solo()
                for attr, value in config_fields.items():
                    setattr(config, attr, value)
                if actor:
                    config.updated_by = actor
                config.save()

            for key, normalized_value in normalized_vars.items():
                meta = PROJECT_VARIABLE_BY_KEY[key]
                item = SystemSettingItem.objects.filter(key=key).first()
                if item is None:
                    item = SystemSettingItem(
                        key=key,
                        label=meta["label"],
                        group=meta["group"],
                        value_type=meta["value_type"],
                        value=normalized_value,
                        description=meta.get("description", ""),
                        is_secret=False,
                        is_public=True,
                        is_active=True,
                        updated_by=actor,
                    )
                else:
                    item.value = normalized_value
                    item.is_secret = False
                    item.is_public = True
                    item.is_active = True
                    if actor:
                        item.updated_by = actor
                item.save()

        # Run snapshot refresh + frontend webhook AFTER DB commit
        sync_result = SystemSettingsService.refresh_public_snapshot(
            user=actor,
            trigger_webhook=trigger_webhook,
            mode="immediate",
        )
        state = SystemSettingsService.get_project_variables_state()
        sync_result["variables"] = state["variables"]
        sync_result["definitions"] = state["definitions"]
        return sync_result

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
    def update_global_config_and_sync(
        validated_data: dict[str, Any],
        user: Any = None,
        trigger_webhook: bool = True,
    ) -> dict[str, Any]:
        """Updates GlobalSystemSetting, refreshes stored public home-summary snapshot, and revalidates Next.js."""
        SystemSettingsService.update_global_config(validated_data, user=user)
        return SystemSettingsService.refresh_public_snapshot(
            user=user,
            trigger_webhook=trigger_webhook,
            mode="immediate",
        )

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
        is_secret = bool(validated_data.get("is_secret", False))
        is_public = False if is_secret else bool(validated_data.get("is_public", False))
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
            is_secret=is_secret,
            is_public=is_public,
            is_active=bool(validated_data.get("is_active", True)),
            updated_by=user if getattr(user, "is_authenticated", False) else None,
        )
        item.save()
        if is_public or item.key in BUCKET_ITEM_KEYS:
            SystemSettingsService.refresh_public_snapshot(user=user, trigger_webhook=True)
        return item

    @staticmethod
    def update_setting_item(
        item: SystemSettingItem,
        validated_data: dict[str, Any],
        user: Any = None,
    ) -> SystemSettingItem:
        was_public_relevant = bool(item.is_public or item.key in BUCKET_ITEM_KEYS)
        target_type = validated_data.get("value_type", item.value_type)
        incoming_is_secret = bool(validated_data.get("is_secret", item.is_secret))

        if "value" in validated_data:
            incoming_value = validated_data["value"]
            if item.is_secret and (is_masked_placeholder(incoming_value) or incoming_value == ""):
                item.value = item.get_raw_value()
            else:
                item.value = SystemSettingsService.validate_typed_value(target_type, incoming_value)
        elif item.is_secret:
            item.value = item.get_raw_value()

        for attr in ("key", "label", "group", "value_type", "description", "is_secret", "is_public", "is_active"):
            if attr in validated_data:
                setattr(item, attr, validated_data[attr])

        item.is_secret = incoming_is_secret
        if item.is_secret:
            item.is_public = False
        if user is not None and getattr(user, "is_authenticated", False):
            item.updated_by = user
        item.save()

        now_public_relevant = bool(item.is_public or item.key in BUCKET_ITEM_KEYS)
        if was_public_relevant or now_public_relevant:
            SystemSettingsService.refresh_public_snapshot(user=user, trigger_webhook=True)
        return item

    @staticmethod
    def delete_setting_item(item: SystemSettingItem, user: Any = None) -> str:
        deleted_key = item.key
        should_sync = bool(item.is_public or item.key in BUCKET_ITEM_KEYS)
        item.delete()
        if should_sync:
            SystemSettingsService.refresh_public_snapshot(user=user, trigger_webhook=True)
        return deleted_key
