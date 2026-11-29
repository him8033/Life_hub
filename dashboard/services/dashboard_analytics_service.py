"""
Dashboard Analytics Service
Aggregates platform-wide analytics data for the admin dashboard and
personal workspace analytics for standard authenticated users across
account, travelhub, and portfoliohub modules.
"""

from datetime import timedelta

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from account.models import LoginHistory, SocialAccount, User, UserSession
from account.models.otp import OTP


class DashboardAnalyticsService:
    """
    Provides aggregated analytics for the admin dashboard and user overview.
    All queries use ORM annotations, select_related, or single aggregates.
    """

    @staticmethod
    def _build_continuous_dates(start_date, num_days):
        """Return an ordered list of consecutive date objects."""
        return [start_date + timedelta(days=offset) for offset in range(num_days)]

    @staticmethod
    def _get_modules_summary(user=None):
        """
        Collect high-level module stats from TravelHub & PortfolioHub.
        When `user` is supplied, scopes portfolio/travel counts to that user.
        """
        summary = {
            "travelhub": {
                "total_spots": 0,
                "active_spots": 0,
                "total_views": 0,
            },
            "portfoliohub": {
                "total_snapshots": 0,
                "total_resumes": 0,
                "total_portfolios": 0,
                "public_portfolios": 0,
                "total_portfolio_views": 0,
            },
        }

        try:
            from travelhub.models import TravelSpot

            spots_qs = TravelSpot.objects.filter(deleted_at__isnull=True)
            if user is not None:
                spots_qs = spots_qs.filter(created_by=user)

            spot_agg = spots_qs.aggregate(
                total=Count("id"),
                active=Count("id", filter=Q(is_active=True)),
                views=Sum("view_count"),
            )
            summary["travelhub"] = {
                "total_spots": spot_agg["total"] or 0,
                "active_spots": spot_agg["active"] or 0,
                "total_views": spot_agg["views"] or 0,
            }
        except Exception:
            pass

        try:
            from portfoliohub.models import (
                PortfolioProject,
                ProfileSnapshot,
                ResumeProject,
            )

            snapshots_qs = ProfileSnapshot.objects.all()
            resumes_qs = ResumeProject.objects.all()
            portfolios_qs = PortfolioProject.objects.all()

            if user is not None:
                snapshots_qs = snapshots_qs.filter(user=user)
                resumes_qs = resumes_qs.filter(user=user)
                portfolios_qs = portfolios_qs.filter(user=user)

            portfolio_agg = portfolios_qs.aggregate(
                total=Count("id"),
                public=Count("id", filter=Q(is_public=True)),
                views=Sum("view_count"),
            )
            summary["portfoliohub"] = {
                "total_snapshots": snapshots_qs.count(),
                "total_resumes": resumes_qs.count(),
                "total_portfolios": portfolio_agg["total"] or 0,
                "public_portfolios": portfolio_agg["public"] or 0,
                "total_portfolio_views": portfolio_agg["views"] or 0,
            }
        except Exception:
            pass

        return summary

    @staticmethod
    def get_dashboard_analytics():
        """Aggregate platform-wide analytics across users, auth, sessions, OTPs & hubs."""
        now = timezone.now()
        today = now.date()
        week_ago = today - timedelta(days=6)         # last 7 days incl. today
        thirty_days_start = today - timedelta(days=29)  # 30-day window incl. today
        fourteen_days_start = today - timedelta(days=13)  # 14-day window incl. today

        # ── Overview KPIs ──────────────────────────────────────────────────────
        active_users_qs = User.objects.filter(deleted_at__isnull=True)
        user_agg = active_users_qs.aggregate(
            total_users=Count("id"),
            active_users=Count("id", filter=Q(is_active=True)),
            verified_users=Count("id", filter=Q(email_verified=True)),
            new_today=Count("id", filter=Q(created_at__date=today)),
            new_week=Count("id", filter=Q(created_at__date__gte=week_ago)),
            new_month=Count("id", filter=Q(created_at__date__gte=thirty_days_start)),
        )

        session_agg = UserSession.objects.aggregate(
            total_sessions=Count("id"),
            active_sessions=Count(
                "id",
                filter=Q(is_active=True, revoked_at__isnull=True, expires_at__gt=now),
            ),
            expired_sessions=Count(
                "id",
                filter=Q(is_active=True, revoked_at__isnull=True, expires_at__lte=now),
            ),
            revoked_sessions=Count(
                "id",
                filter=Q(is_active=False) | Q(revoked_at__isnull=False),
            ),
        )

        login_agg = LoginHistory.objects.aggregate(
            total_logins=Count("id"),
            total_success=Count("id", filter=Q(success=True)),
            logins_today=Count("id", filter=Q(created_at__date=today)),
            failed_today=Count("id", filter=Q(created_at__date=today, success=False)),
        )
        total_logins = login_agg["total_logins"] or 0
        total_success = login_agg["total_success"] or 0
        overall_success_rate = (
            round((total_success / total_logins) * 100, 1) if total_logins > 0 else 0.0
        )
        logins_today = login_agg["logins_today"] or 0
        failed_today = login_agg["failed_today"] or 0
        success_today = logins_today - failed_today
        social_accounts_count = SocialAccount.objects.count()

        # ── User Growth (continuous 30 days) ───────────────────────────────────
        user_growth_qs = (
            active_users_qs.filter(created_at__date__gte=thirty_days_start)
            .annotate(date=TruncDate("created_at"))
            .values("date")
            .annotate(count=Count("id"))
            .order_by("date")
        )
        growth_by_date = {row["date"]: row["count"] for row in user_growth_qs}
        user_growth = [
            {"date": str(d), "count": growth_by_date.get(d, 0)}
            for d in DashboardAnalyticsService._build_continuous_dates(thirty_days_start, 30)
        ]

        # ── Login Activity (continuous 14 days) ────────────────────────────────
        login_activity_qs = (
            LoginHistory.objects.filter(created_at__date__gte=fourteen_days_start)
            .annotate(date=TruncDate("created_at"))
            .values("date")
            .annotate(
                success_count=Count("id", filter=Q(success=True)),
                failed_count=Count("id", filter=Q(success=False)),
            )
            .order_by("date")
        )
        activity_by_date = {row["date"]: row for row in login_activity_qs}
        login_activity = [
            {
                "date": str(d),
                "success": activity_by_date.get(d, {}).get("success_count", 0),
                "failed": activity_by_date.get(d, {}).get("failed_count", 0),
            }
            for d in DashboardAnalyticsService._build_continuous_dates(fourteen_days_start, 14)
        ]

        # ── Login Method Breakdown ─────────────────────────────────────────────
        method_qs = (
            LoginHistory.objects.values("login_method")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        login_methods = {
            (row["login_method"] or "unknown"): row["count"] for row in method_qs
        }

        # ── OTP Status Breakdown ───────────────────────────────────────────────
        otp_qs = OTP.objects.select_related("purpose").only(
            "id",
            "used_at",
            "attempts",
            "is_used",
            "expires_at",
            "purpose_id",
            "purpose__max_attempts",
        )
        otp_counts = {
            "used": 0,
            "failed": 0,
            "expired": 0,
            "invalidated": 0,
            "pending": 0,
        }
        for otp in otp_qs:
            status_key = otp.get_status(now=now)
            otp_counts[status_key] = otp_counts.get(status_key, 0) + 1

        # ── Session Status Breakdown ───────────────────────────────────────────
        session_breakdown = {
            "active": session_agg["active_sessions"] or 0,
            "expired": session_agg["expired_sessions"] or 0,
            "revoked": session_agg["revoked_sessions"] or 0,
        }

        # ── Top Users by Successful Logins ─────────────────────────────────────
        top_users_qs = (
            LoginHistory.objects.filter(user__isnull=False, success=True)
            .values("user__user_id", "user__email", "user__first_name", "user__last_name")
            .annotate(login_count=Count("id"))
            .order_by("-login_count")[:5]
        )
        top_users = [
            {
                "user_id": row["user__user_id"],
                "email": row["user__email"],
                "name": f"{row['user__first_name'] or ''} {row['user__last_name'] or ''}".strip(),
                "login_count": row["login_count"],
            }
            for row in top_users_qs
        ]

        # ── Recent Login Activity Feed (latest 8) ──────────────────────────────
        recent_logins_qs = LoginHistory.objects.select_related("user").order_by("-created_at")[:8]
        recent_logins = [
            {
                "loginhistory_id": lh.loginhistory_id,
                "user_email": lh.user.email if lh.user else "Unknown",
                "login_method": lh.login_method,
                "success": lh.success,
                "device": lh.device or "unknown",
                "browser": lh.browser or "unknown",
                "operating_system": lh.operating_system or "unknown",
                "ip_address": lh.ip_address or "—",
                "failure_reason": lh.failure_reason,
                "created_at": lh.created_at.isoformat() if lh.created_at else None,
            }
            for lh in recent_logins_qs
        ]

        # ── Device, Browser & OS Breakdown ─────────────────────────────────────
        device_qs = (
            LoginHistory.objects.values("device")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        device_breakdown = {
            (row["device"] or "unknown"): row["count"] for row in device_qs
        }

        browser_qs = (
            LoginHistory.objects.values("browser")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        browser_breakdown = {
            (row["browser"] or "unknown"): row["count"] for row in browser_qs
        }

        os_qs = (
            LoginHistory.objects.values("operating_system")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        os_breakdown = {
            (row["operating_system"] or "unknown"): row["count"] for row in os_qs
        }

        modules_summary = DashboardAnalyticsService._get_modules_summary()

        return {
            "overview": {
                "total_users": user_agg["total_users"] or 0,
                "active_users": user_agg["active_users"] or 0,
                "verified_users": user_agg["verified_users"] or 0,
                "new_users_today": user_agg["new_today"] or 0,
                "new_users_this_week": user_agg["new_week"] or 0,
                "new_users_this_month": user_agg["new_month"] or 0,
                "total_sessions": session_agg["total_sessions"] or 0,
                "active_sessions": session_agg["active_sessions"] or 0,
                "total_logins_today": logins_today,
                "success_logins_today": success_today,
                "failed_logins_today": failed_today,
                "total_logins": total_logins,
                "overall_success_rate": overall_success_rate,
                "social_accounts_count": social_accounts_count,
            },
            "user_growth": user_growth,
            "login_activity": login_activity,
            "login_methods_breakdown": login_methods,
            "otp_status_breakdown": otp_counts,
            "session_status_breakdown": session_breakdown,
            "top_users_by_logins": top_users,
            "recent_logins": recent_logins,
            "device_breakdown": device_breakdown,
            "browser_breakdown": browser_breakdown,
            "os_breakdown": os_breakdown,
            "modules_summary": modules_summary,
        }

    @staticmethod
    def get_user_dashboard_analytics(user: User):
        """Aggregate personal workspace & account activity metrics for the logged-in user."""
        now = timezone.now()
        today = now.date()
        fourteen_days_start = today - timedelta(days=13)

        session_agg = UserSession.objects.filter(user=user).aggregate(
            total_sessions=Count("id"),
            active_sessions=Count(
                "id",
                filter=Q(is_active=True, revoked_at__isnull=True, expires_at__gt=now),
            ),
            expired_sessions=Count(
                "id",
                filter=Q(is_active=True, revoked_at__isnull=True, expires_at__lte=now),
            ),
            revoked_sessions=Count(
                "id",
                filter=Q(is_active=False) | Q(revoked_at__isnull=False),
            ),
        )

        login_qs = LoginHistory.objects.filter(user=user)
        login_agg = login_qs.aggregate(
            total_logins=Count("id"),
            successful_logins=Count("id", filter=Q(success=True)),
            failed_logins=Count("id", filter=Q(success=False)),
        )
        total_logins = login_agg["total_logins"] or 0
        successful_logins = login_agg["successful_logins"] or 0
        success_rate = (
            round((successful_logins / total_logins) * 100, 1) if total_logins > 0 else 0.0
        )

        activity_qs = (
            login_qs.filter(created_at__date__gte=fourteen_days_start)
            .annotate(date=TruncDate("created_at"))
            .values("date")
            .annotate(
                success_count=Count("id", filter=Q(success=True)),
                failed_count=Count("id", filter=Q(success=False)),
            )
            .order_by("date")
        )
        activity_by_date = {row["date"]: row for row in activity_qs}
        login_activity = [
            {
                "date": str(d),
                "success": activity_by_date.get(d, {}).get("success_count", 0),
                "failed": activity_by_date.get(d, {}).get("failed_count", 0),
            }
            for d in DashboardAnalyticsService._build_continuous_dates(fourteen_days_start, 14)
        ]

        recent_logins_qs = login_qs.order_by("-created_at")[:6]
        recent_logins = [
            {
                "loginhistory_id": lh.loginhistory_id,
                "login_method": lh.login_method,
                "success": lh.success,
                "device": lh.device or "unknown",
                "browser": lh.browser or "unknown",
                "ip_address": lh.ip_address or "—",
                "created_at": lh.created_at.isoformat() if lh.created_at else None,
            }
            for lh in recent_logins_qs
        ]

        social_providers = list(
            SocialAccount.objects.filter(user=user)
            .select_related("provider")
            .values_list("provider__name", flat=True)
        )

        return {
            "overview": {
                "full_name": user.full_name or user.email,
                "email": user.email,
                "email_verified": user.email_verified,
                "phone_verified": user.phone_verified,
                "active_sessions": session_agg["active_sessions"] or 0,
                "total_sessions": session_agg["total_sessions"] or 0,
                "total_logins": total_logins,
                "success_rate": success_rate,
                "linked_social_count": len(social_providers),
                "linked_providers": social_providers,
            },
            "session_status_breakdown": {
                "active": session_agg["active_sessions"] or 0,
                "expired": session_agg["expired_sessions"] or 0,
                "revoked": session_agg["revoked_sessions"] or 0,
            },
            "login_activity": login_activity,
            "recent_logins": recent_logins,
            "modules_summary": DashboardAnalyticsService._get_modules_summary(user=user),
        }
