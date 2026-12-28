"""
Public Home Summary View
GET /api/v1/public/home-summary/
"""

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from life_hub.renderers import UserRenderer
from public.services.home_summary_service import PublicHomeService


class PublicHomeSummaryView(APIView):
    """
    Public endpoint returning non-sensitive platform counts, featured spots,
    and popular categories for the root landing page.
    """

    renderer_classes = [UserRenderer]
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            data = PublicHomeService.get_home_summary()
            return Response(
                {
                    "message": "Public home summary retrieved successfully.",
                    "data": data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response(
                {"non_field_errors": [f"Failed to load public summary: {str(exc)}"]},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
