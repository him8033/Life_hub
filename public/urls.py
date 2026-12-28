from django.urls import path

from public.views.home_summary import PublicHomeSummaryView

urlpatterns = [
    path("home-summary/", PublicHomeSummaryView.as_view(), name="public-home-summary"),
]
