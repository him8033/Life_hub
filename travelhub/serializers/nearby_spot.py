from rest_framework import serializers
from system_settings.services.settings_service import SystemSettingsService
from travelhub.models import TravelSpot


class NearbySpotSerializer(serializers.ModelSerializer):
    distance_km = serializers.FloatField()
    primary_image = serializers.SerializerMethodField()

    class Meta:
        model = TravelSpot
        fields = [
            "travelspot_id",
            "name",
            "slug",
            "distance_km",
            "primary_image",
        ]

    def _get_bucket_path(self) -> str:
        if not hasattr(self, "_bucket_path_cache"):
            self._bucket_path_cache = SystemSettingsService.get_common_bucket_path()
        return self._bucket_path_cache

    def get_primary_image(self, obj):
        image = obj.images.filter(
            is_primary=True,
            deleted_at__isnull=True
        ).first()

        if not image:
            return None

        return image.get_image_url(bucket_path=self._get_bucket_path()) or None
