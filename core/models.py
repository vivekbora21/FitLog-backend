import uuid
from django.db import models
from django.conf import settings

class UUIDTimeStampedModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ['-created_at']

class AuditLog(models.Model):
    ACTION_CHOICES = [
        ('WORKOUT_ASSIGNED', 'Workout Assigned'),
        ('WORKOUT_UPDATED', 'Workout Updated'),
        ('WORKOUT_COMPLETED', 'Workout Completed'),
        ('TRAINER_ASSIGNED', 'Trainer Assigned'),
        ('TRAINER_REMOVED', 'Trainer Removed'),
        ('MEMBER_INVITED', 'Member Invited'),
        ('MEMBER_ACCEPTED', 'Member Accepted Invitation'),
        ('MEMBER_SELF_JOINED', 'Member Self-Joined Gym'),
        ('MEMBER_SUSPENDED', 'Member Suspended'),
        ('MEMBER_REACTIVATED', 'Member Reactivated'),
        ('MEMBER_REMOVED', 'Member Removed'),
        ('INVITATION_REVOKED', 'Invitation Revoked'),
        ('INVITATION_DECLINED', 'Invitation Declined'),
        ('JOIN_REQUEST_SUBMITTED', 'Join Request Submitted'),
        ('JOIN_REQUEST_APPROVED', 'Join Request Approved'),
        ('JOIN_REQUEST_REJECTED', 'Join Request Rejected'),
        ('JOIN_REQUEST_CANCELLED', 'Join Request Cancelled'),
        ('FEEDBACK_POSTED', 'Trainer Feedback Posted'),
        ('PROGRESS_SHARED', 'Progress Shared'),
        ('PROGRESS_UNSHARED', 'Progress Unshared'),
        ('USER_UPDATED', 'Edit User Details'),
        ('USER_DEACTIVATED', 'Deactivate User Account'),
        ('USER_REACTIVATED', 'Reactivate User Account'),
        ('USER_ROLE_UPDATED', 'Update Platform Role'),
        ('USER_SESSIONS_REVOKED', 'Revoke User Sessions'),
        ('USER_PASSWORD_RESET_SENT', 'Send Password Reset'),
        ('USER_SUBSCRIPTION_UPDATED', 'Update Personal Subscription'),
        ('MEMBERSHIP_ASSIGNED', 'Assign Gym Membership'),
        ('MEMBERSHIP_UPDATED', 'Update Gym Membership'),
        ('GYM_CREATED', 'Add Gym'),
        ('GYM_UPDATED', 'Update Gym'),
        ('GYM_SUSPENDED', 'Suspend Gym'),
        ('GYM_REACTIVATED', 'Reactivate Gym'),
        ('GYM_DELETED', 'Delete Gym'),
        ('EXERCISE_CREATED', 'Add Exercise'),
        ('EXERCISE_UPDATED', 'Update Exercise'),
        ('EXERCISE_DELETED', 'Delete Exercise'),
        ('FOOD_CREATED', 'Add Meal Template'),
        ('FOOD_UPDATED', 'Update Meal Template'),
        ('FOOD_DELETED', 'Delete Meal Template'),
        ('PLAN_CREATED', 'Add Plan'),
        ('PLAN_UPDATED', 'Update Plan'),
        ('SETTINGS_UPDATED', 'Update Platform Settings'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_actions'
    )
    gym = models.ForeignKey(
        'gyms.Gym',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='audit_logs'
    )
    action = models.CharField(max_length=50, choices=ACTION_CHOICES)
    resource_type = models.CharField(max_length=60)
    resource_id = models.CharField(max_length=60)
    details = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['gym', 'action']),
            models.Index(fields=['actor', 'created_at']),
        ]

    def __str__(self):
        return f"[{self.action}] {self.resource_type}:{self.resource_id} by {self.actor}"


class PlatformPlan(UUIDTimeStampedModel):
    """
    SaaS subscription tiers configured by Super Admins for gym tenants.
    """
    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=80, unique=True)
    price_monthly = models.PositiveIntegerField(default=0)
    subtitle = models.CharField(max_length=200, blank=True, default='')
    popular = models.BooleanField(default=False)
    features = models.JSONField(default=list, blank=True)
    unsupported_features = models.JSONField(default=list, blank=True)
    max_members = models.PositiveIntegerField(null=True, blank=True)
    max_branches = models.PositiveIntegerField(null=True, blank=True)
    support_tier = models.CharField(max_length=120, blank=True, default='Email support')
    branding_tier = models.CharField(max_length=120, blank=True, default='FitLog badge')
    custom_integrations = models.BooleanField(default=False)
    display_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['display_order', 'price_monthly', 'name']

    def __str__(self):
        return f"{self.name} (₹{self.price_monthly}/mo)"


class PlatformSettings(UUIDTimeStampedModel):
    """
    Platform-wide configuration singleton managed by Super Admins.
    """
    platform_name = models.CharField(max_length=120, default='FitLog')
    support_email = models.EmailField(default='support@fitlog.app')
    default_currency = models.CharField(max_length=30, default='INR (₹)')
    timezone = models.CharField(max_length=80, default='Asia/Kolkata (GMT+5:30)')
    maintenance_mode = models.BooleanField(default=False)
    allow_registrations = models.BooleanField(default=True)
    enforce_mfa = models.BooleanField(default=True)
    session_timeout_minutes = models.PositiveIntegerField(default=60)
    brand_primary_color = models.CharField(max_length=20, default='#10B981')
    email_from_name = models.CharField(max_length=120, default='FitLog')
    razorpay_webhook_url = models.URLField(max_length=300, blank=True, default='')

    class Meta:
        verbose_name_plural = 'Platform settings'

    def __str__(self):
        return f"PlatformSettings ({self.platform_name})"

    @classmethod
    def get_solo(cls):
        obj = cls.objects.first()
        if obj is None:
            obj = cls.objects.create()
        return obj
