from django.urls import path

from .views import (
    ChangePasswordView,
    DepartmentDetailView,
    DepartmentListCreateView,
    EmployeeDeactivateView,
    EmployeeDetailView,
    EmployeeListCreateView,
    LoginView,
    LogoutView,
    MeView,
    RefreshView,
    UserArchiveView,
    UserListCreateView,
    UserResetPasswordView,
    UserUnarchiveView,
)

urlpatterns = [
    path('auth/login/', LoginView.as_view(), name='auth-login'),
    path('auth/refresh/', RefreshView.as_view(), name='auth-refresh'),
    path('auth/logout/', LogoutView.as_view(), name='auth-logout'),
    path('auth/change-password/', ChangePasswordView.as_view(), name='auth-change-password'),
    path('me/', MeView.as_view(), name='me'),
    path('users/', UserListCreateView.as_view(), name='users-list-create'),
    path('users/<uuid:pk>/archive/', UserArchiveView.as_view(), name='users-archive'),
    path('users/<uuid:pk>/unarchive/', UserUnarchiveView.as_view(), name='users-unarchive'),
    path('users/<uuid:pk>/reset-password/', UserResetPasswordView.as_view(), name='users-reset-password'),
    path('departments/', DepartmentListCreateView.as_view(), name='departments-list-create'),
    path('departments/<uuid:pk>/', DepartmentDetailView.as_view(), name='departments-detail'),
    path('employees/', EmployeeListCreateView.as_view(), name='employees-list-create'),
    path('employees/<uuid:pk>/', EmployeeDetailView.as_view(), name='employees-detail'),
    path('employees/<uuid:pk>/deactivate/', EmployeeDeactivateView.as_view(), name='employees-deactivate'),
]
