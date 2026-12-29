"""URL routes for shifts, employee shift assignments, and manager substitutions."""

from django.urls import path

from .views import (
    EmployeeShiftAssignmentListCreateView,
    ShiftAssignmentDetailView,
    ShiftDetailView,
    ShiftListCreateView,
    ShiftSessionSettingsView,
    ShiftSubstitutionDetailView,
    ShiftSubstitutionListCreateView,
)

urlpatterns = [
    path('shifts/', ShiftListCreateView.as_view(), name='shifts-list-create'),
    path('shifts/<uuid:pk>/', ShiftDetailView.as_view(), name='shifts-detail'),
    path('shifts/<uuid:pk>/session-settings/', ShiftSessionSettingsView.as_view(), name='shifts-session-settings'),
    path(
        'shifts/<uuid:shift_pk>/substitutions/',
        ShiftSubstitutionListCreateView.as_view(),
        name='shift-substitutions-list-create',
    ),
    path(
        'substitutions/<uuid:pk>/',
        ShiftSubstitutionDetailView.as_view(),
        name='substitutions-detail',
    ),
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
