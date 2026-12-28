import re
from rest_framework import serializers
from account.models import EmailTemplate


class EmailTemplateListSerializer(serializers.ModelSerializer):
    """
    Serializer for listing email templates in admin dashboard.
    """
    class Meta:
        model = EmailTemplate
        fields = [
            'emailtemplate_id',
            'name',
            'slug',
            'subject',
            'from_email',
            'variables',
            'required_variables',
            'is_active',
            'created_at',
            'updated_at',
        ]


class EmailTemplateDetailSerializer(serializers.ModelSerializer):
    """
    Serializer for detailed view of an email template.
    """
    class Meta:
        model = EmailTemplate
        fields = [
            'emailtemplate_id',
            'name',
            'slug',
            'subject',
            'body',
            'from_email',
            'cc',
            'bcc',
            'reply_to',
            'description',
            'variables',
            'required_variables',
            'is_active',
            'created_at',
            'updated_at',
        ]


class EmailTemplateCreateSerializer(serializers.ModelSerializer):
    """
    Serializer for creating a new email template.
    """
    class Meta:
        model = EmailTemplate
        fields = [
            'name',
            'slug',
            'subject',
            'body',
            'from_email',
            'cc',
            'bcc',
            'reply_to',
            'description',
            'variables',
            'required_variables',
            'is_active',
        ]

    def validate_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Name is required.")
        return value.strip()

    def validate_slug(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Slug is required.")
        slug = value.strip().lower()
        if EmailTemplate.objects.filter(slug=slug).exists():
            raise serializers.ValidationError("An email template with this slug already exists.")
        return slug

    def validate_subject(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Subject is required.")
        return value.strip()

    def validate_body(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Email body is required.")
        return value

    def validate(self, attrs):
        body = attrs.get('body', '')
        subject = attrs.get('subject', '')
        required_vars = attrs.get('required_variables', []) or []

        combined_text = f"{subject or ''} {body or ''}"
        missing = []
        for req_var in required_vars:
            pattern = rf"\{{\{{\s*{re.escape(req_var)}\s*\}}\}}"
            if not re.search(pattern, combined_text):
                missing.append(f"{{{{{req_var}}}}}")

        if missing:
            raise serializers.ValidationError({
                "body": f"The following required variables must be included in the email subject or body: {', '.join(missing)}."
            })
        return attrs


class EmailTemplateEditSerializer(serializers.ModelSerializer):
    """
    Serializer for editing an existing email template.
    """
    class Meta:
        model = EmailTemplate
        fields = [
            'name',
            'slug',
            'subject',
            'body',
            'from_email',
            'cc',
            'bcc',
            'reply_to',
            'description',
            'variables',
            'required_variables',
            'is_active',
        ]

    def validate_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Name is required.")
        return value.strip()

    def validate_slug(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Slug is required.")
        slug = value.strip().lower()
        query = EmailTemplate.objects.filter(slug=slug)
        if self.instance:
            query = query.exclude(id=self.instance.id)
        if query.exists():
            raise serializers.ValidationError("An email template with this slug already exists.")
        return slug

    def validate_subject(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Subject is required.")
        return value.strip()

    def validate_body(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Email body is required.")
        return value

    def validate(self, attrs):
        body = attrs.get('body', getattr(self.instance, 'body', ''))
        subject = attrs.get('subject', getattr(self.instance, 'subject', ''))
        required_vars = attrs.get(
            'required_variables',
            getattr(self.instance, 'required_variables', [])
        ) or []

        combined_text = f"{subject or ''} {body or ''}"
        missing = []
        for req_var in required_vars:
            pattern = rf"\{{\{{\s*{re.escape(req_var)}\s*\}}\}}"
            if not re.search(pattern, combined_text):
                missing.append(f"{{{{{req_var}}}}}")

        if missing:
            raise serializers.ValidationError({
                "body": f"The following required variables must be included in the email subject or body: {', '.join(missing)}."
            })
        return attrs
        query = EmailTemplate.objects.filter(slug=slug)
        if self.instance:
            query = query.exclude(id=self.instance.id)
        if query.exists():
            raise serializers.ValidationError("An email template with this slug already exists.")
        return slug

    def validate_subject(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Subject is required.")
        return value.strip()

    def validate_body(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Email body is required.")
        return value


class EmailTemplateTestSendSerializer(serializers.Serializer):
    """
    Serializer for testing email template dispatch.
    """
    to_email = serializers.EmailField(required=True)
    variables = serializers.DictField(child=serializers.CharField(), required=False, default=dict)
