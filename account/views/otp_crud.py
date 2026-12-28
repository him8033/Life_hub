from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.models import OTP

from account.serializers.otp_crud import (
    OTPListSerializer,
    OTPDetailSerializer,
)

from account.renderers import UserRenderer

from account.pagination import UserAdminPagination


# ============================================================
# PERMISSION HELPER
# ============================================================


def check_permission(
    user,
    permission_slug,
):
    """
    Check whether the user has the requested permission.
    """

    try:
        module, action = permission_slug.split(
            ".",
            1,
        )
    except ValueError:

        return Response(
            {
                "non_field_errors": [
                    "Invalid permission format."
                ]
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    from account.services.permission_service import PermissionService

    has_permission = (
        PermissionService.check_module_permission(
            user,
            module,
            action,
        )
    )

    if not has_permission:

        return Response(
            {
                "non_field_errors": [
                    "You do not have permission to perform this action."
                ]
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    return None


# ============================================================
# OTP LIST
# ============================================================


class OTPListView(APIView):
    """
    Admin API for listing OTP records.

    Supports:
    - Search by user email, purpose
    - Filter by used status, purpose
    - Ordering
    - Pagination
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    pagination_class = UserAdminPagination

    def get(self, request):
        # ----------------------------------------------------
        # Permission
        # ----------------------------------------------------

        permission_error = check_permission(
            request.user,
            "otp.list",
        )

        if permission_error:
            return permission_error

        # ----------------------------------------------------
        # Base queryset
        # ----------------------------------------------------

        otps = OTP.objects.select_related('user', 'purpose').all()

        # ----------------------------------------------------
        # Search
        # ----------------------------------------------------

        search = request.query_params.get("search", "")
        if search:
            otps = otps.filter(
                Q(user__email__icontains=search) |
                Q(purpose__name__icontains=search) |
                Q(purpose__slug__icontains=search) |
                Q(requested_ip__icontains=search)
            )

        # ----------------------------------------------------
        # Filter by OTP status (supports new `status` and legacy `is_used`)
        # ----------------------------------------------------

        status_param = request.query_params.get("status")
        is_used = request.query_params.get("is_used")
        now = timezone.now()

        resolved_status = None
        if status_param and status_param.strip():
            resolved_status = status_param.strip().lower()
        elif is_used and is_used.strip():
            resolved_status = {"true": "used", "false": "pending"}.get(is_used.strip().lower())

        status_filters = {
            "used": Q(used_at__isnull=False),
            "failed": Q(used_at__isnull=True) & (
                Q(attempts__gte=F("purpose__max_attempts"))
                | Q(is_used=True, attempts__gt=0, expires_at__gt=now)
            ),
            "expired": Q(used_at__isnull=True, attempts__lt=F("purpose__max_attempts"), expires_at__lte=now),
            "invalidated": Q(used_at__isnull=True, is_used=True, attempts=0, expires_at__gt=now),
            "pending": Q(used_at__isnull=True, is_used=False, attempts__lt=F("purpose__max_attempts"), expires_at__gt=now),
        }
        if resolved_status in status_filters:
            otps = otps.filter(status_filters[resolved_status])

        # ----------------------------------------------------
        # Filter by purpose
        # ----------------------------------------------------

        purpose = request.query_params.get("purpose")
        if purpose and purpose.strip():
            otps = otps.filter(purpose__slug=purpose.strip())

        # ----------------------------------------------------
        # Ordering
        # ----------------------------------------------------

        ordering = request.query_params.get("ordering", "-created_at")
        otps = otps.order_by(ordering)

        # ----------------------------------------------------
        # Pagination
        # ----------------------------------------------------

        paginator = self.pagination_class()
        page = paginator.paginate_queryset(otps, request)

        if page is not None:
            serializer = OTPListSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = OTPListSerializer(otps, many=True)
        return Response(
            {
                "data": serializer.data,
                "message": "OTP records retrieved successfully"
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# OTP DETAIL
# ============================================================


class OTPDetailView(APIView):
    """
    Admin API for retrieving OTP details.
    """

    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request, otp_id):
        # ----------------------------------------------------
        # Permission
        # ----------------------------------------------------

        permission_error = check_permission(
            request.user,
            "otp.view",
        )

        if permission_error:
            return permission_error

        # ----------------------------------------------------
        # Get OTP
        # ----------------------------------------------------

        otp = get_object_or_404(
            OTP.objects.select_related('user', 'purpose'),
            otp_id=otp_id
        )

        # ----------------------------------------------------
        # Return response
        # ----------------------------------------------------

        serializer = OTPDetailSerializer(otp)

        return Response(
            {
                "data": serializer.data,
                "message": "OTP retrieved successfully"
            },
            status=status.HTTP_200_OK,
        )
