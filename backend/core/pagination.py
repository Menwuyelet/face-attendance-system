"""Shared DRF pagination classes for list API endpoints."""

from rest_framework.pagination import PageNumberPagination


class StandardPageNumberPagination(PageNumberPagination):
    """Page-number pagination defaulting to 50 items per page, capped at 100."""

    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 100
