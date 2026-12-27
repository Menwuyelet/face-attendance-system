from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import AdminUserCreationForm

from .models import Department, Employee, User


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ('name', 'id')
    search_fields = ('name',)


@admin.register(Employee)
class EmployeeAdmin(admin.ModelAdmin):
    list_display = ('name', 'last_name', 'department', 'consent_date', 'deactivated_at')
    list_filter = ('department',)
    search_fields = ('name', 'last_name')


class CustomUserCreationForm(AdminUserCreationForm):
    class Meta(AdminUserCreationForm.Meta):
        model = User
        fields = ('email', 'role', 'employee', 'must_change_password')


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    add_form = CustomUserCreationForm
    ordering = ('email',)
    list_display = ('email', 'role', 'employee', 'archived_at', 'must_change_password', 'is_staff')
    list_filter = ('role', 'must_change_password', 'is_staff', 'is_superuser')
    search_fields = ('email',)
    readonly_fields = ('id', 'last_login')

    fieldsets = (
        (None, {'fields': ('id', 'email', 'password')}),
        ('Account', {'fields': ('role', 'employee', 'archived_at', 'must_change_password')}),
        ('Permissions', {'fields': ('is_staff', 'is_superuser', 'groups', 'user_permissions')}),
        ('Metadata', {'fields': ('last_login',)}),
    )
    add_fieldsets = (
        (
            None,
            {
                'classes': ('wide',),
                'fields': ('email', 'role', 'employee', 'password1', 'password2', 'must_change_password'),
            },
        ),
    )
