from rest_framework import serializers

from account.models import UserSession


class UserSessionListSerializer(serializers.ModelSerializer):
    """
    Serializer for listing user sessions.
    """
    user_email = serializers.CharField(source='user.email', read_only=True)
    user_id = serializers.CharField(source='user.user_id', read_only=True)
    status = serializers.CharField(source='get_status', read_only=True)
    is_expired = serializers.BooleanField(read_only=True)

    class Meta:
        model = UserSession
        fields = [
            'usersession_id',
            'user_email',
            'user_id',
            'device',
            'browser',
            'operating_system',
            'ip_address',
            'user_agent',
            'is_active',
            'status',
            'is_expired',
            'last_activity_at',
            'expires_at',
            'revoked_at',
            'revoked_reason',
            'created_at',
            'updated_at',
        ]


class UserSessionDetailSerializer(UserSessionListSerializer):
    """
    Serializer for user session details.
    """

    class Meta(UserSessionListSerializer.Meta):
        fields = UserSessionListSerializer.Meta.fields + ['session_identifier']


class UserSessionRevokeSerializer(serializers.Serializer):
    """
    Serializer for user session revocation.
    """

    reason = serializers.CharField(required=False, allow_blank=True, max_length=100)
