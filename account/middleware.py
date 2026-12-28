import json
from django.http import JsonResponse
from django.utils import timezone
from datetime import timedelta
from django.db.models import Q
from rest_framework_simplejwt.tokens import AccessToken
from rest_framework_simplejwt.exceptions import TokenError, InvalidToken


class SessionValidationMiddleware:
    """
    Middleware that checks session validity on every incoming API request.
    If the request has an Authorization Bearer token and a session identifier,
    verifies that the session is active and not revoked by an administrator.

    If the session is invalid or revoked, immediately terminates the request
    and returns a 401 Unauthorized response with 'session_revoked' code,
    saving any extra validation API calls from the client.
    """

    PUBLIC_PATHS = [
        "/api/v1/auth/login/",
        "/api/v1/auth/register/",
        "/api/v1/auth/token/refresh/",
        "/api/v1/auth/forgot-password/",
        "/api/v1/auth/reset-password/",
        "/api/v1/auth/verify-otp/",
        "/api/v1/auth/resend-otp/",
        "/api/v1/auth/social/login/",
        "/api/v1/public/",
        "/admin/",
        "/static/",
        "/media/",
    ]

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # 0. Allow OPTIONS requests (CORS preflight) immediately!
        if request.method == "OPTIONS":
            return self.get_response(request)

        path = request.path

        # 1. Skip non-API paths or public endpoints
        if not path.startswith("/api/v1/") or any(path.startswith(p) for p in self.PUBLIC_PATHS):
            return self.get_response(request)

        # 2. Extract Authorization Bearer token
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            # Let DRF handle unauthenticated requests
            return self.get_response(request)

        raw_token = auth_header[7:].strip()
        if not raw_token:
            return self.get_response(request)

        # 3. Decode access token to check validity and session_id claim
        token_payload = None
        try:
            token = AccessToken(raw_token)
            token_payload = token.payload
        except (TokenError, InvalidToken):
            # Token is expired or invalid. Pass to DRF so it returns 'token_not_valid',
            # which allows the frontend to refresh the access token via refresh_token.
            return self.get_response(request)
        except Exception:
            return self.get_response(request)

        # 4. Extract session_id from token claim or header
        session_id = (token_payload.get("session_id") if token_payload else None) or request.headers.get("X-Session-ID")
        if session_id in ("undefined", "null", ""):
            session_id = None

        if session_id:
            from account.models import UserSession

            user_id = token_payload.get("user_id") if token_payload else None
            query = Q(usersession_id=session_id) | Q(session_identifier=session_id)
            if user_id:
                query = query & Q(user_id=user_id)

            session = UserSession.objects.filter(query).first()

            # If session is revoked, inactive, or not found in DB
            if not session or session.is_revoked() or not session.is_active:
                if session and session.is_active:
                    session.revoke("revoked")

                return JsonResponse({
                    "success": False,
                    "statusCode": 401,
                    "message": "Session has been revoked by an administrator",
                    "data": {
                        "is_valid": False,
                        "reason": "revoked"
                    },
                    "errors": {
                        "field_errors": {
                            "code": ["session_revoked"]
                        },
                        "non_field_errors": [
                            "Session has been revoked by an administrator"
                        ]
                    }
                }, status=401)

            # If session is expired
            if session.is_expired():
                session.revoke("expired")
                return JsonResponse({
                    "success": False,
                    "statusCode": 401,
                    "message": "Session has expired",
                    "data": {
                        "is_valid": False,
                        "reason": "expired"
                    },
                    "errors": {
                        "field_errors": {
                            "code": ["session_expired"]
                        },
                        "non_field_errors": [
                            "Session has expired"
                        ]
                    }
                }, status=401)

            # Session is active: throttled last_activity_at update (at most once every 2 mins)
            now = timezone.now()
            if not session.last_activity_at or (now - session.last_activity_at > timedelta(minutes=2)):
                session.last_activity_at = now
                session.save(update_fields=["last_activity_at"])

        return self.get_response(request)
