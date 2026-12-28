# account/services/user_analytics_service.py

from django.utils import timezone
from django.db.models import Count, Q
from account.models import User, UserSession, LoginHistory, OTP, SocialAccount


class UserAnalyticsService:
    """
    Service for calculating and assembling comprehensive user analytics:
    - User identity, verification & metadata
    - Login activity & success/failure analytics
    - Session tracking (active, expired, revoked)
    - Security overview (OTP attempts, social logins)
    """

    @staticmethod
    def _serialize_session(session: UserSession) -> dict:
        """Serialize a UserSession record with consistent tri-state status fields."""
        is_rev = session.is_revoked() or not session.is_active
        is_exp = session.is_expired()
        return {
            "usersession_id": session.usersession_id,
            "device": session.device or "Desktop",
            "browser": session.browser or "Unknown",
            "operating_system": session.operating_system or "Unknown",
            "ip_address": session.ip_address,
            "user_agent": session.user_agent,
            "status": session.get_status(),
            "is_active": session.is_active,
            "is_revoked": is_rev,
            "is_expired": is_exp,
            "revoked_at": session.revoked_at.isoformat() if session.revoked_at else None,
            "revoked_reason": session.revoked_reason,
            "last_activity_at": session.last_activity_at.isoformat() if session.last_activity_at else None,
            "expires_at": session.expires_at.isoformat() if session.expires_at else None,
            "created_at": session.created_at.isoformat() if session.created_at else None,
        }

    @staticmethod
    def get_user_analytics(user: User) -> dict:
        now = timezone.now()

        # ====================================================
        # 1. USER IDENTITY & METADATA
        # ====================================================
        profile_info = {}
        if hasattr(user, "profile") and user.profile:
            p = user.profile
            profile_image_url = None
            try:
                if p.profile_image:
                    profile_image_url = p.profile_image.url
            except Exception:
                pass

            profile_info = {
                "headline": p.headline or "",
                "bio": p.bio or "",
                "date_of_birth": p.date_of_birth.isoformat() if p.date_of_birth else None,
                "profile_image": profile_image_url,
                "full_address": p.full_address or "",
                "location": {
                    "country": p.country.name if p.country else None,
                    "state": p.state.name if p.state else None,
                    "district": p.district.name if p.district else None,
                    "pincode": p.pincode.pincode if p.pincode else None,
                },
            }

        user_data = {
            "user_id": user.user_id,
            "email": user.email,
            "first_name": user.first_name or "",
            "last_name": user.last_name or "",
            "full_name": user.full_name or f"{user.first_name or ''} {user.last_name or ''}".strip(),
            "phone_number": user.phone_number or "",
            "status": user.status.slug if user.status else "pending",
            "status_name": user.status.name if user.status else "Pending",
            "roles": list(user.roles.values("name", "slug")),
            "email_verified": user.email_verified,
            "email_verified_at": user.email_verified_at.isoformat() if user.email_verified_at else None,
            "phone_verified": user.phone_verified,
            "phone_verified_at": user.phone_verified_at.isoformat() if user.phone_verified_at else None,
            "is_active": user.is_active,
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
            "tc": user.tc,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "updated_at": user.updated_at.isoformat() if user.updated_at else None,
            "last_login": user.last_login.isoformat() if user.last_login else None,
            "last_login_ip": user.last_login_ip,
            "last_seen": user.last_seen.isoformat() if user.last_seen else None,
            "profile": profile_info,
        }

        # ====================================================
        # 2. LOGIN ANALYTICS
        # ====================================================
        login_qs = LoginHistory.objects.filter(user=user)
        total_logins = login_qs.count()
        successful_logins = login_qs.filter(success=True).count()
        failed_logins = login_qs.filter(success=False).count()
        success_rate = round((successful_logins / total_logins) * 100, 1) if total_logins > 0 else 0.0

        # Method breakdown
        method_counts = dict(
            login_qs.values_list("login_method")
            .annotate(c=Count("id"))
            .order_by("-c")
        )

        # Device breakdown
        device_counts = dict(
            login_qs.exclude(device__isnull=True)
            .exclude(device="")
            .values_list("device")
            .annotate(c=Count("id"))
            .order_by("-c")
        )

        # Browser breakdown
        browser_counts = dict(
            login_qs.exclude(browser__isnull=True)
            .exclude(browser="")
            .values_list("browser")
            .annotate(c=Count("id"))
            .order_by("-c")
        )

        # OS breakdown
        os_counts = dict(
            login_qs.exclude(operating_system__isnull=True)
            .exclude(operating_system="")
            .values_list("operating_system")
            .annotate(c=Count("id"))
            .order_by("-c")
        )

        # Recent logins (last 15)
        recent_logins_list = []
        for item in login_qs.order_by("-created_at")[:15]:
            recent_logins_list.append({
                "loginhistory_id": item.loginhistory_id,
                "login_method": item.login_method,
                "success": item.success,
                "ip_address": item.ip_address,
                "device": item.device,
                "browser": item.browser,
                "operating_system": item.operating_system,
                "user_agent": item.user_agent,
                "failure_reason": item.failure_reason,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            })

        login_summary = {
            "total_logins": total_logins,
            "successful_logins": successful_logins,
            "failed_logins": failed_logins,
            "success_rate": success_rate,
            "method_breakdown": method_counts,
            "device_breakdown": device_counts,
            "browser_breakdown": browser_counts,
            "os_breakdown": os_counts,
            "recent_logins": recent_logins_list,
        }

        # ====================================================
        # 3. SESSION ANALYTICS
        # ====================================================
        session_qs = UserSession.objects.filter(user=user)
        total_sessions = session_qs.count()

        # Active sessions: is_active=True, not revoked, and expires_at > now
        active_sessions_qs = session_qs.filter(
            is_active=True,
            revoked_at__isnull=True,
            expires_at__gt=now
        )
        active_sessions_count = active_sessions_qs.count()

        revoked_sessions_count = session_qs.filter(
            Q(is_active=False) | Q(revoked_at__isnull=False)
        ).count()

        expired_sessions_count = session_qs.filter(
            is_active=True,
            expires_at__lte=now,
            revoked_at__isnull=True
        ).count()

        active_sessions_list = [
            UserAnalyticsService._serialize_session(s)
            for s in active_sessions_qs.order_by("-last_activity_at")
        ]

        all_sessions_list = [
            UserAnalyticsService._serialize_session(s)
            for s in session_qs.order_by("-created_at")[:100]
        ]

        session_summary = {
            "total_sessions": total_sessions,
            "active_sessions_count": active_sessions_count,
            "revoked_sessions_count": revoked_sessions_count,
            "expired_sessions_count": expired_sessions_count,
            "active_sessions": active_sessions_list,
            "recent_sessions": all_sessions_list,
            "all_sessions": all_sessions_list,
        }

        # ====================================================
        # 4. SECURITY & VERIFICATION
        # ====================================================
        otp_qs = OTP.objects.filter(user=user)
        total_otps = otp_qs.count()
        used_otps = otp_qs.filter(used_at__isnull=False).count()

        recent_otps_list = []
        for o in otp_qs.select_related("purpose").order_by("-created_at")[:5]:
            recent_otps_list.append({
                "otp_id": o.otp_id,
                "purpose": o.purpose.name if o.purpose else "Unknown",
                "purpose_slug": o.purpose.slug if o.purpose else "",
                "attempts": o.attempts,
                "max_attempts": o.purpose.max_attempts if o.purpose else 3,
                "status": o.get_status(now=now),
                "is_used": o.is_used,
                "used_at": o.used_at.isoformat() if o.used_at else None,
                "created_at": o.created_at.isoformat() if o.created_at else None,
                "expires_at": o.expires_at.isoformat() if o.expires_at else None,
            })

        social_accounts_list = []
        for sa in user.social_accounts.select_related("provider").all():
            linked_dt = getattr(sa, "linked_at", None) or getattr(sa, "created_at", None)
            social_accounts_list.append({
                "socialaccount_id": sa.socialaccount_id,
                "provider": sa.provider.name if sa.provider else "Unknown",
                "provider_slug": sa.provider.slug if sa.provider else "",
                "provider_email": getattr(sa, "provider_email", "") or "",
                "provider_username": getattr(sa, "provider_username", "") or "",
                "avatar_url": getattr(sa, "avatar_url", "") or "",
                "linked_at": linked_dt.isoformat() if linked_dt else None,
                "created_at": linked_dt.isoformat() if linked_dt else None,
            })

        security_summary = {
            "has_usable_password": user.has_usable_password(),
            "total_otps_requested": total_otps,
            "used_otps_count": used_otps,
            "recent_otps": recent_otps_list,
            "social_accounts": social_accounts_list,
        }

        return {
            "user": user_data,
            "login_summary": login_summary,
            "session_summary": session_summary,
            "security_summary": security_summary,
        }
