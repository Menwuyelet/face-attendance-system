from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/v1/', include('accounts.urls')),
    path('api/v1/', include('shifts.urls')),
    path('api/v1/', include('leaves.urls')),
    path('api/v1/', include('attendance.urls')),
    path('api/v1/', include('devices.urls')),
    path('api/v1/', include('biometrics.urls')),
    path('api/v1/', include('audit.urls')),
]
