from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework.exceptions import AuthenticationFailed
from django.utils import timezone
from datetime import timedelta
from django.db.models import Q


class SessionJWTAuthentication(JWTAuthentication):
    """
    JWT Authentication with real-time database session verification.
    Validates that the session associated with the request (via session_id token claim
    or X-Session-ID header) is active and has not been revoked by an administrator.
    """

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None

        user, validated_token = result

        # Extract session_id from JWT claims or request header
        session_id = validated_token.get('session_id') or request.headers.get('X-Session-ID')
        if session_id in ("undefined", "null", ""):
            session_id = None

        if session_id:
            from account.models import UserSession

            session = UserSession.objects.filter(
                Q(usersession_id=session_id) | Q(session_identifier=session_id),
                user=user
            ).first()

            if not session or session.is_revoked() or not session.is_active:
                raise AuthenticationFailed(
                    detail="Session has been revoked by an administrator",
                    code="session_revoked"
                )

            if session.is_expired():
                raise AuthenticationFailed(
                    detail="Session has expired",
                    code="session_expired"
                )

            # Throttled update of last_activity_at (at most once every 2 minutes)
            now = timezone.now()
            if not session.last_activity_at or (now - session.last_activity_at > timedelta(minutes=2)):
                session.last_activity_at = now
                session.save(update_fields=['last_activity_at'])

        return user, validated_token
