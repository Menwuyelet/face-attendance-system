"""URL routes for shifts and employee shift assignments."""

from django.urls import path

from .views import (
    EmployeeShiftAssignmentListCreateView,
    ShiftAssignmentDetailView,
    ShiftDetailView,
    ShiftListCreateView,
    ShiftSessionSettingsView,
)

urlpatterns = [
    path('shifts/', ShiftListCreateView.as_view(), name='shifts-list-create'),
    path('shifts/<uuid:pk>/', ShiftDetailView.as_view(), name='shifts-detail'),
    path('shifts/<uuid:pk>/session-settings/', ShiftSessionSettingsView.as_view(), name='shifts-session-settings'),
    path(
        'employees/<uuid:employee_pk>/shift-assignments/',
        EmployeeShiftAssignmentListCreateView.as_view(),
        name='employee-shift-assignments',
    ),
    path(
        'shift-assignments/<uuid:pk>/',
        ShiftAssignmentDetailView.as_view(),
        name='shift-assignments-detail',
    ),
]
