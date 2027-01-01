"""
Public Site Bootstrap View
GET /api/v1/public/site-bootstrap/
"""

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from life_hub.renderers import UserRenderer
from system_settings.services.settings_service import SystemSettingsService


class PublicSiteBootstrapView(APIView):
    """
    Single allowlisted public bootstrap endpoint consumed by Next.js SSR cache.
    Returns branding, theme tokens, stored home-summary snapshot, and active
    non-secret `is_public=True` SystemSettingItem variables.
    """

    renderer_classes = [UserRenderer]
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            data = SystemSettingsService.get_public_bootstrap()
            return Response(
                {
                    "message": "Public site bootstrap retrieved successfully.",
                    "data": data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response(
                {"non_field_errors": [f"Failed to load public site bootstrap: {str(exc)}"]},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
