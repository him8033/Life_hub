from rest_framework import serializers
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

    def get_primary_image(self, obj):
        image = obj.images.filter(
            is_primary=True,
            deleted_at__isnull=True
        ).first()

        if not image:
            return None

        return image.get_image_url() or None
