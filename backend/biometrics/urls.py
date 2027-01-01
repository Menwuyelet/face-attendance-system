"""URL routes for employee biometric enrollment and consent withdrawal."""

from django.urls import path

from .views import EmployeeBiometricsView

urlpatterns = [
    path('employees/<uuid:pk>/biometrics/', EmployeeBiometricsView.as_view(), name='employee-biometrics'),
]
