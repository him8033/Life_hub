from django.urls import path

from public.views.home_summary import PublicHomeSummaryView
from public.views.site_bootstrap import PublicSiteBootstrapView

urlpatterns = [
    path("home-summary/", PublicHomeSummaryView.as_view(), name="public-home-summary"),
    path("site-bootstrap/", PublicSiteBootstrapView.as_view(), name="public-site-bootstrap"),
]
