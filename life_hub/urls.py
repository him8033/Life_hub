"""
URL configuration for life_hub project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/v1/', include('account.urls')),  # <--- Account APIs
    # path('api/v1/', include('travelhub.urls')),  # <--- TravelSpot APIs
    path('api/v1/', include('travelhub.urls.spot_category')),  # <--- SpotCategory APIs
    path('api/v1/', include('travelhub.urls.travel_spot')),  # <--- TravelSpot APIs
    path('api/v1/', include('travelhub.urls.spot_image')),  # <--- SpotImages APIs
    path('api/v1/locations/', include('locations.urls')),  # <--- location APIs

    # Portfolio Routes
    path('api/v1/portfoliohub/', include('portfoliohub.urls')),

    # Public Storefront & Home Routes
    path('api/v1/public/', include('public.urls')),

    # Authenticated Dashboard Analytics Routes
    path('api/v1/dashboard/', include('dashboard.urls')),

    # Multi-Cloud Storage Hub Routes
    path('api/v1/storage/', include('storage.urls')),

    # System Settings & Database Backup Routes
    path('api/v1/settings/', include('system_settings.urls')),
    # path('api/v1/', include('portfoliohub.urls.profile_snapshot')),
    # path('api/v1/', include('portfoliohub.urls.profile_basic_info')),
]
