"""
Dashboard Analytics Views
- GET /api/v1/accounts/dashboard/analytics/ (admin platform-wide analytics)
- GET /api/v1/accounts/dashboard/my-analytics/ (authenticated personal analytics)
"""

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.renderers import UserRenderer
from account.services.dashboard_analytics_service import DashboardAnalyticsService


class DashboardAnalyticsView(APIView):
    """
    Returns aggregated platform-wide analytics for the admin dashboard.
    Accessible to superuser, staff, or users assigned the 'admin' role.
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        is_admin = (
            request.user.is_superuser
            or request.user.is_staff
            or request.user.has_role("admin")
        )
        if not is_admin:
            return Response(
                {
                    "non_field_errors": [
                        "You do not have permission to view dashboard analytics."
                    ]
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            data = DashboardAnalyticsService.get_dashboard_analytics()
            return Response(
                {"message": "Dashboard analytics retrieved successfully.", "data": data},
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response(
                {"non_field_errors": [f"Failed to retrieve analytics: {str(exc)}"]},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class MyDashboardAnalyticsView(APIView):
    """
    Returns personal workspace and security analytics for any authenticated user.
    Strictly scoped to request.user's own records.
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            data = DashboardAnalyticsService.get_user_dashboard_analytics(request.user)
            return Response(
                {
                    "message": "Personal dashboard analytics retrieved successfully.",
                    "data": data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response(
                {"non_field_errors": [f"Failed to retrieve analytics: {str(exc)}"]},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
