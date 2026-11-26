from django.db.models import Q
from django.shortcuts import get_object_or_404

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.models import EmailTemplate
from account.serializers.email_template_crud import (
    EmailTemplateCreateSerializer,
    EmailTemplateEditSerializer,
    EmailTemplateListSerializer,
    EmailTemplateDetailSerializer,
    EmailTemplateTestSendSerializer,
)
from account.renderers import UserRenderer
from account.pagination import UserAdminPagination
from account.services.email_service import EmailService


# ============================================================
# PERMISSION HELPER
# ============================================================


def check_permission(user, permission_slug):
    """
    Check whether the user has the requested permission.
    Superusers automatically bypass permission checks.
    """
    if getattr(user, 'is_superuser', False):
        return None

    from account.services.permission_service import PermissionService

    # 1. Direct permission slug match
    if PermissionService.user_has_permission(user, permission_slug):
        return None

    # 2. Module + action match
    try:
        module, action = permission_slug.split(".", 1)
        if PermissionService.check_module_permission(user, module, action):
            return None
    except Exception:
        pass

    return Response(
        {
            "non_field_errors": [
                "You do not have permission to perform this action."
            ]
        },
        status=status.HTTP_403_FORBIDDEN,
    )


# ============================================================
# EMAIL TEMPLATE CREATE
# ============================================================


class EmailTemplateCreateView(APIView):
    """
    Admin API for creating a new email template.
    """
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        perm_error = check_permission(request.user, "emailtemplate.create")
        if perm_error:
            return perm_error

        serializer = EmailTemplateCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        template = serializer.save()
        return Response(
            {
                "message": "Email template created successfully",
                "data": EmailTemplateDetailSerializer(template).data,
            },
            status=status.HTTP_201_CREATED,
        )


# ============================================================
# EMAIL TEMPLATE LIST
# ============================================================


class EmailTemplateListView(APIView):
    """
    Admin API for listing email templates.
    Supports search, is_active filter, ordering, and pagination.
    """
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]
    pagination_class = UserAdminPagination

    def get(self, request):
        perm_error = check_permission(request.user, "emailtemplate.list")
        if perm_error:
            return perm_error

        templates = EmailTemplate.objects.all()

        # Search
        search = request.query_params.get("search", "").strip()
        if search:
            templates = templates.filter(
                Q(name__icontains=search) |
                Q(slug__icontains=search) |
                Q(subject__icontains=search) |
                Q(description__icontains=search)
            )

        # Filter by is_active
        is_active = request.query_params.get("is_active")
        if is_active is not None and str(is_active).strip():
            is_active_val = str(is_active).strip().lower()
            if is_active_val in ["true", "1"]:
                templates = templates.filter(is_active=True)
            elif is_active_val in ["false", "0"]:
                templates = templates.filter(is_active=False)

        # Ordering
        ordering = request.query_params.get("ordering", "name")
        if ordering:
            templates = templates.order_by(ordering)

        # Pagination
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(templates, request)

        if page is not None:
            serializer = EmailTemplateListSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = EmailTemplateListSerializer(templates, many=True)
        return Response(
            {
                "data": serializer.data,
                "message": "Email templates retrieved successfully",
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# EMAIL TEMPLATE DETAIL
# ============================================================


class EmailTemplateDetailView(APIView):
    """
    Admin API for retrieving email template details.
    """
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def get(self, request, emailtemplate_id):
        perm_error = check_permission(request.user, "emailtemplate.view")
        if perm_error:
            return perm_error

        template = get_object_or_404(
            EmailTemplate,
            emailtemplate_id=emailtemplate_id,
        )

        serializer = EmailTemplateDetailSerializer(template)
        return Response(
            {
                "data": serializer.data,
                "message": "Email template details retrieved successfully",
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# EMAIL TEMPLATE EDIT
# ============================================================


class EmailTemplateEditView(APIView):
    """
    Admin API for updating an email template.
    """
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def put(self, request, emailtemplate_id):
        perm_error = check_permission(request.user, "emailtemplate.edit")
        if perm_error:
            return perm_error

        template = get_object_or_404(
            EmailTemplate,
            emailtemplate_id=emailtemplate_id,
        )

        serializer = EmailTemplateEditSerializer(
            template,
            data=request.data,
            partial=True,
        )

        if not serializer.is_valid():
            return Response(
                {"errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        updated_template = serializer.save()
        return Response(
            {
                "message": "Email template updated successfully",
                "data": EmailTemplateDetailSerializer(updated_template).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# EMAIL TEMPLATE DELETE
# ============================================================


class EmailTemplateDeleteView(APIView):
    """
    Admin API for deleting an email template.
    """
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def delete(self, request, emailtemplate_id):
        perm_error = check_permission(request.user, "emailtemplate.delete")
        if perm_error:
            return perm_error

        template = get_object_or_404(
            EmailTemplate,
            emailtemplate_id=emailtemplate_id,
        )

        template_name = template.name
        template.delete()

        return Response(
            {
                "message": f"Email template '{template_name}' deleted successfully",
                "data": {"emailtemplate_id": emailtemplate_id},
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# EMAIL TEMPLATE TEST SEND
# ============================================================


class EmailTemplateTestSendView(APIView):
    """
    Admin API for sending a test email using the template with sample or custom variables.
    """
    renderer_classes = [UserRenderer]
    permission_classes = [IsAuthenticated]

    def post(self, request, emailtemplate_id):
        perm_error = check_permission(request.user, "emailtemplate.view")
        if perm_error:
            return perm_error

        template = get_object_or_404(
            EmailTemplate,
            emailtemplate_id=emailtemplate_id,
        )

        serializer = EmailTemplateTestSendSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        to_email = serializer.validated_data["to_email"]
        custom_vars = serializer.validated_data.get("variables", {})

        # Build context with defaults for known template variables
        default_context = {
            "user_name": "Test User",
            "to_email": to_email,
            "otp_code": "123456",
            "expiry_minutes": "10",
            "password": "TemporaryPassword123!",
            "verification_link": "https://example.com/verify?token=sample",
            "reset_link": "https://example.com/reset?token=sample",
            "old_status": "Active",
            "new_status": "Suspended",
            "reason": "Admin test preview",
            "changed_by": request.user.email or "Administrator",
            "changes_html": "<li>Email address updated</li><li>Role changed to User</li>",
            "app_name": "Life Hub",
        }
        default_context.update(custom_vars)

        subject = EmailService.render_template(f"[TEST] {template.subject}", default_context)
        body = EmailService.render_template(template.body, default_context)

        sent = EmailService.send_email(
            subject=subject,
            body=body,
            to_email=to_email,
            from_email=template.from_email or None,
            cc=template.cc or None,
            bcc=template.bcc or None,
            reply_to=template.reply_to or None,
        )

        if sent:
            return Response(
                {
                    "message": f"Test email sent successfully to {to_email}",
                    "data": {
                        "subject": subject,
                        "to_email": to_email,
                    },
                },
                status=status.HTTP_200_OK,
            )
        else:
            return Response(
                {
                    "errors": {
                        "non_field_errors": ["Failed to send test email. Please check email backend settings."]
                    }
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
