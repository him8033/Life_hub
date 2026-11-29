from rest_framework.pagination import CursorPagination
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response


class TravelSpotCursorPagination(CursorPagination):
    page_size = 18
    page_size_query_param = "page_size"
    max_page_size = 54
    ordering = "-created_at"   # required for cursor pagination
    cursor_query_param = "cursor"

    def paginate_queryset(self, queryset, request, view=None):
        self.total_count = queryset.count()
        return super().paginate_queryset(queryset, request, view=view)

    def get_paginated_response(self, data):
        total = getattr(self, "total_count", len(data))
        return Response(
            {
                "next": self.get_next_link(),
                "previous": self.get_previous_link(),
                "total_count": total,
                "count": total,
                "results": data,
            }
        )


class TravelSpotOffsetPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 100


class SpotCategoryOffsetPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 100


class NearBySpotCursorPagination(CursorPagination):
    page_size = 8
    ordering = "-created_at"   # required for cursor pagination
    cursor_query_param = "cursor"
