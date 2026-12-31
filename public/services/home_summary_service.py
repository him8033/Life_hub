"""
Public Home Service
Aggregates non-sensitive platform-wide summary metrics, featured destinations,
and popular categories for the public landing page.
"""

from django.contrib.auth import get_user_model
from django.db.models import Count, Q, Sum


class PublicHomeService:
    """Service layer for public-facing homepage showcase and catalog stats."""

    @staticmethod
    def get_home_summary():
        """
        Return aggregate platform counts, featured active TravelSpots,
        and top SpotCategories without exposing any user-private data.
        """
        User = get_user_model()

        stats = {
            "total_spots": 0,
            "total_categories": 0,
            "total_states": 0,
            "total_districts": 0,
            "total_pincodes": 0,
            "total_spot_views": 0,
            "total_portfolios": 0,
            "total_resumes": 0,
            "total_snapshots": 0,
            "total_users": User.objects.filter(deleted_at__isnull=True).count(),
        }
        featured_spots = []
        popular_categories = []

        try:
            from travelhub.models import SpotCategory, TravelSpot
            from travelhub.models.spot_image import SpotImage

            active_spots = TravelSpot.objects.filter(
                is_active=True,
                deleted_at__isnull=True,
            )
            spot_agg = active_spots.aggregate(
                total=Count("id"),
                views=Sum("view_count"),
            )
            stats["total_spots"] = spot_agg["total"] or 0
            stats["total_spot_views"] = spot_agg["views"] or 0
            stats["total_categories"] = SpotCategory.objects.filter(
                is_active=True,
                deleted_at__isnull=True,
            ).count()

            top_spots = (
                active_spots.select_related("state", "district")
                .prefetch_related("categories")
                .order_by("-view_count", "id")[:4]
            )

            spot_ids = [s.id for s in top_spots]
            images_by_spot = {}
            if spot_ids:
                from system_settings.services.settings_service import SystemSettingsService
                bucket_path = SystemSettingsService.get_common_bucket_path()
                for img in (
                    SpotImage.objects.filter(
                        travelspot_id__in=spot_ids,
                        is_active=True,
                        deleted_at__isnull=True,
                    )
                    .order_by("-is_primary", "position")
                ):
                    if img.travelspot_id not in images_by_spot:
                        images_by_spot[img.travelspot_id] = {
                            "spotimage_id": img.spotimage_id,
                            "image": img.get_image_url(bucket_path=bucket_path),
                            "caption": img.caption,
                        }

            for spot in top_spots:
                cats = [
                    c.name
                    for c in spot.categories.all()
                    if c.is_active and c.deleted_at is None
                ][:3]
                featured_spots.append(
                    {
                        "travelspot_id": spot.travelspot_id,
                        "name": spot.name,
                        "slug": spot.slug,
                        "short_description": spot.short_description or "",
                        "view_count": spot.view_count,
                        "entry_fee": float(spot.entry_fee) if spot.entry_fee is not None else None,
                        "best_time_to_visit": spot.best_time_to_visit,
                        "state": spot.state.name if spot.state else None,
                        "district": spot.district.name if spot.district else None,
                        "categories": cats,
                        "primary_image": images_by_spot.get(spot.id),
                    }
                )

            top_cats = (
                SpotCategory.objects.filter(is_active=True, deleted_at__isnull=True)
                .annotate(
                    spot_count=Count(
                        "travel_spots",
                        filter=Q(
                            travel_spots__is_active=True,
                            travel_spots__deleted_at__isnull=True,
                        ),
                    )
                )
                .order_by("-spot_count", "name")[:6]
            )
            popular_categories = [
                {
                    "spotcategory_id": cat.spotcategory_id,
                    "name": cat.name,
                    "slug": cat.slug,
                    "spot_count": cat.spot_count or 0,
                }
                for cat in top_cats
            ]
        except Exception:
            pass

        try:
            from locations.models import District, Pincode, State

            stats["total_states"] = State.objects.count()
            stats["total_districts"] = District.objects.count()
            stats["total_pincodes"] = Pincode.objects.count()
        except Exception:
            pass

        try:
            from portfoliohub.models.portfolio_project import PortfolioProject
            from portfoliohub.models.profile_snapshot import ProfileSnapshot
            from portfoliohub.models.resume_project import ResumeProject

            stats["total_portfolios"] = PortfolioProject.objects.count()
            stats["total_resumes"] = ResumeProject.objects.count()
            stats["total_snapshots"] = ProfileSnapshot.objects.count()
        except Exception:
            pass

        return {
            "stats": stats,
            "featured_spots": featured_spots,
            "popular_categories": popular_categories,
        }
