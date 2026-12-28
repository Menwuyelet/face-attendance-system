import uuid

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.db.models.functions import Lower


class Department(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150, unique=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(Lower('name'), name='department_name_ci_unique'),
        ]

    def save(self, *args, **kwargs):
        """Strip leading and trailing whitespace from department names before saving."""
        if self.name is not None:
            self.name = self.name.strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class Employee(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    department = models.ForeignKey(
        Department,
        on_delete=models.PROTECT,
        related_name='employees',
    )
    consent_date = models.DateField(null=True, blank=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['name', 'last_name']

    @property
    def is_active(self) -> bool:
        return self.deactivated_at is None

    def __str__(self) -> str:
        return f'{self.name} {self.last_name}'


class UserManager(BaseUserManager):
    use_in_migrations = True

    def get_by_natural_key(self, username: str):
        return self.get(**{self.model.USERNAME_FIELD: username.strip().lower()})

    def _create_user(self, email: str, password: str | None, role: str, **extra_fields):
        if not email:
            raise ValueError('Email is required.')
        if role not in User.Role.values:
            raise ValueError(f'Invalid role: {role!r}. Expected one of {User.Role.values}.')

        normalized_email = self.normalize_email(email).strip().lower()
        user = self.model(email=normalized_email, role=role, **extra_fields)
        if password is not None:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_user(self, email: str, password: str | None = None, role: str | None = None, **extra_fields):
        if role is None:
            raise ValueError('Role is required.')
        extra_fields.setdefault('is_staff', False)
        extra_fields.setdefault('is_superuser', False)
        extra_fields.setdefault('must_change_password', True)
        return self._create_user(email, password, role, **extra_fields)

    def create_superuser(self, email: str, password: str | None = None, **extra_fields):
        if not password:
            raise ValueError('Superuser must have a password.')
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('must_change_password', False)
        role = extra_fields.pop('role', User.Role.SYSTEM_ADMIN)

        if extra_fields.get('is_staff') is not True:
            raise ValueError('Superuser must have is_staff=True.')
        if extra_fields.get('is_superuser') is not True:
            raise ValueError('Superuser must have is_superuser=True.')

        return self._create_user(email, password, role, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    class Role(models.TextChoices):
        SYSTEM_ADMIN = 'system_admin', 'System admin'
        HR = 'hr', 'HR'
        SHIFT_MANAGER = 'shift_manager', 'Shift manager'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    employee = models.OneToOneField(
        Employee,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='user',
    )
    role = models.CharField(max_length=20, choices=Role.choices)
    archived_at = models.DateTimeField(null=True, blank=True)
    must_change_password = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)

    objects = UserManager()

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    class Meta:
        ordering = ['email']
        constraints = [
            models.UniqueConstraint(Lower('email'), name='user_email_ci_unique'),
            models.CheckConstraint(
                condition=models.Q(role__in=['system_admin', 'hr', 'shift_manager']),
                name='user_role_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.email is not None:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    @property
    def is_active(self) -> bool:
        return self.archived_at is None

    def __str__(self) -> str:
        return self.email
