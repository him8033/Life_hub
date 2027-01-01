# travelhub/serializers/spot_image.py

from pathlib import PurePosixPath
import cloudinary.uploader
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from rest_framework import serializers

from system_settings.services.settings_service import SystemSettingsService
from travelhub.models.spot_image import (
    BUCKET_PATH_TOKENS,
    SpotImage,
    extract_bucket_relative_path,
    is_external_image_ref,
)

_EXTERNAL_IMAGE_URL_VALIDATOR = URLValidator(schemes=["http", "https"])


def _validate_external_image_url(value: str) -> str:
    """Validate manual HTTP(S) URLs or '$bucket_path/<relative-path>' template references."""
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise serializers.ValidationError("Image URL cannot contain spaces.")

    if cleaned.startswith(BUCKET_PATH_TOKENS):
        rel_path = extract_bucket_relative_path(cleaned)
        if not rel_path:
            raise serializers.ValidationError(
                "Use '$bucket_path/<relative-path>' (for example: $bucket_path/travelhub/spots/1.jpg)."
            )
        if ".." in PurePosixPath(rel_path).parts:
            raise serializers.ValidationError("Relative path cannot contain '..' traversal segments.")
        normalized = f"$bucket_path/{rel_path}"
        if len(normalized) > 255:
            raise serializers.ValidationError("Image URL must be 255 characters or fewer.")
        return normalized

    try:
        _EXTERNAL_IMAGE_URL_VALIDATOR(cleaned)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(
            "Enter a valid http(s):// image URL or $bucket_path/<relative-path> reference."
        ) from exc
    if len(cleaned) > 255:
        raise serializers.ValidationError("Image URL must be 255 characters or fewer.")
    return cleaned


class SpotImageSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = SpotImage
        fields = [
            "id",
            "spotimage_id",
            "image",
            "image_url",
            "caption",
            "is_primary",
            "position",
            "is_active",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "spotimage_id",
            "is_primary",
            "position",
            "created_at",
        ]
        extra_kwargs = {
            "image": {"required": False, "allow_null": True},
        }

    def _get_bucket_path(self) -> str:
        if not hasattr(self, "_bucket_path_cache"):
            self._bucket_path_cache = SystemSettingsService.get_common_bucket_path()
        return self._bucket_path_cache

    def get_image_url(self, obj):
        return obj.get_image_url(bucket_path=self._get_bucket_path())

    def to_internal_value(self, data):
        external_url = ""
        raw_image = data.get("image") if hasattr(data, "get") else None
        raw_url = data.get("image_url") if hasattr(data, "get") else None

        if isinstance(raw_url, str) and raw_url.strip():
            external_url = raw_url.strip()
        elif isinstance(raw_image, str) and raw_image.strip():
            external_url = raw_image.strip()

        if external_url:
            clean_data = data.copy() if hasattr(data, "copy") else dict(data)
            if "image" in clean_data and isinstance(clean_data.get("image"), str):
                clean_data.pop("image", None)
            ret = super().to_internal_value(clean_data)
            ret["_external_url"] = external_url
            return ret

        return super().to_internal_value(data)

    def validate(self, attrs):
        uploaded_file = attrs.get("image")
        external_url = attrs.get("_external_url")

        if uploaded_file and external_url:
            raise serializers.ValidationError(
                {"image": "Provide either an uploaded file or an image URL, not both."}
            )
        if not uploaded_file and not external_url:
            raise serializers.ValidationError(
                {"image": "Provide an image file upload or a hardcoded image URL."}
            )
        if external_url:
            try:
                attrs["_external_url"] = _validate_external_image_url(external_url)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({"image_url": exc.detail}) from exc

        return attrs

    def create(self, validated_data):
        request = self.context["request"]
        travelspot = self.context["travelspot"]
        external_url = validated_data.pop("_external_url", None)

        if external_url:
            image_value = external_url
            public_id = ""
        else:
            upload = cloudinary.uploader.upload(
                validated_data["image"],
                folder=f"travelhub/travelspots/{travelspot.travelspot_id}/spot_images",
                resource_type="image",
                transformation=[
                    {"width": 1600, "height": 900, "crop": "fill", "gravity": "auto"},
                    {"quality": "auto"},
                    {"fetch_format": "auto"},
                ],
            )
            image_value = upload["public_id"]
            public_id = upload["public_id"]

        spot_image = SpotImage.objects.create(
            travelspot=travelspot,
            image=image_value,
            public_id=public_id,
            caption=validated_data.get("caption"),
            created_by=request.user,
            updated_by=request.user,
        )

        # Update TravelSpot completion status
        if travelspot.completion_status == "details":
            travelspot.completion_status = "images"
            travelspot.save(update_fields=["completion_status"])

        return spot_image


class SpotImageReplaceSerializer(serializers.Serializer):
    image = serializers.ImageField(required=False)
    image_url = serializers.CharField(required=False, allow_blank=True)
    caption = serializers.CharField(required=False, allow_blank=True)

    def validate_image_url(self, value):
        return _validate_external_image_url(value)

    def validate(self, attrs):
        has_image = "image" in attrs and attrs["image"] is not None
        has_url = bool((attrs.get("image_url") or "").strip())
        has_caption = "caption" in attrs

        if has_image and has_url:
            raise serializers.ValidationError(
                "Provide either an uploaded file or an image URL, not both."
            )
        if not has_image and not has_url and not has_caption:
            raise serializers.ValidationError(
                "Provide at least image, image_url, or caption to update."
            )
        return attrs

    def update(self, instance, validated_data):
        request = self.context["request"]
        old_public_id = (instance.public_id or "").strip()

        if "image" in validated_data and validated_data["image"] is not None:
            travelspot = instance.travelspot
            upload = cloudinary.uploader.upload(
                validated_data["image"],
                folder=f"travelhub/travelspots/{travelspot.travelspot_id}/spot_images",
                resource_type="image",
                transformation=[
                    {"width": 1600, "height": 900, "crop": "fill", "gravity": "auto"},
                    {"quality": "auto"},
                    {"fetch_format": "auto"},
                ],
            )
            instance.image = upload["public_id"]
            instance.public_id = upload["public_id"]
            instance.save(update_fields=["image", "public_id"])

            if old_public_id and not is_external_image_ref(old_public_id):
                cloudinary.uploader.destroy(old_public_id)

        elif validated_data.get("image_url"):
            instance.image = validated_data["image_url"]
            instance.public_id = ""
            instance.save(update_fields=["image", "public_id"])

            if old_public_id and not is_external_image_ref(old_public_id):
                cloudinary.uploader.destroy(old_public_id)

        if "caption" in validated_data:
            instance.caption = validated_data["caption"]

        instance.updated_by = request.user
        instance.save()

        return instance


class SpotImageReorderItemSerializer(serializers.Serializer):
    spotimage_id = serializers.CharField()
    position = serializers.IntegerField(min_value=1)


class SpotImageReorderSerializer(serializers.Serializer):
    order = SpotImageReorderItemSerializer(many=True)

    def validate(self, data):
        positions = [item["position"] for item in data["order"]]

        if len(positions) != len(set(positions)):
            raise serializers.ValidationError(
                "Duplicate positions not allowed")

        # Ensure continuous positions
        if sorted(positions) != list(range(1, len(positions) + 1)):
            raise serializers.ValidationError(
                "Positions must start from 1 and be continuous")

        return data
