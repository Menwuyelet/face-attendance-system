"""URL routes for sessions, manual entries, session review, and attendance records."""

from django.urls import path

from .views import (
    AttendanceCSVReportView,
    RecordDetailView,
    RecordListView,
    SessionApproveView,
    SessionCloseView,
    SessionDetailView,
    SessionListCreateView,
    SessionManualEntryView,
    SessionOpenView,
    ScanSubmitView,
)

urlpatterns = [
    path('sessions/', SessionListCreateView.as_view(), name='sessions-list-create'),
    path('sessions/<uuid:pk>/', SessionDetailView.as_view(), name='sessions-detail'),
    path('sessions/<uuid:pk>/open/', SessionOpenView.as_view(), name='sessions-open'),
    path('sessions/<uuid:pk>/close/', SessionCloseView.as_view(), name='sessions-close'),
    path('sessions/<uuid:pk>/approve/', SessionApproveView.as_view(), name='sessions-approve'),
    path('sessions/<uuid:pk>/manual-entries/', SessionManualEntryView.as_view(), name='sessions-manual-entries'),
    path('records/', RecordListView.as_view(), name='records-list'),
    path('records/<uuid:pk>/', RecordDetailView.as_view(), name='records-detail'),
    path('scans/', ScanSubmitView.as_view(), name='scans-submit'),
    path('reports/attendance.csv', AttendanceCSVReportView.as_view(), name='reports-attendance-csv'),
]
