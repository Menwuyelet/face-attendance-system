"""URL routes for capture device administration."""

from django.urls import path

from .views import DeviceListCreateView, DeviceRevokeView

urlpatterns = [
    path('devices/', DeviceListCreateView.as_view(), name='devices-list-create'),
    path('devices/<uuid:pk>/revoke/', DeviceRevokeView.as_view(), name='devices-revoke'),
]
