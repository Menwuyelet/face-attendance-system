"""URL routes for leave management."""

from django.urls import path

from .views import LeaveDetailView, LeaveListCreateView

urlpatterns = [
    path('leaves/', LeaveListCreateView.as_view(), name='leaves-list-create'),
    path('leaves/<uuid:pk>/', LeaveDetailView.as_view(), name='leaves-detail'),
]
