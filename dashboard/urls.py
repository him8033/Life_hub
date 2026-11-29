from django.urls import path

from dashboard.views.dashboard_analytics import (
    DashboardAnalyticsView,
    MyDashboardAnalyticsView,
)

urlpatterns = [
    path("analytics/", DashboardAnalyticsView.as_view(), name="dashboard-analytics"),
    path("my-analytics/", MyDashboardAnalyticsView.as_view(), name="my-dashboard-analytics"),
]
