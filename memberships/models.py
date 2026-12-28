import uuid
from datetime import timedelta
from django.utils import timezone
from django.db import models
from django.conf import settings
from core.models import UUIDTimeStampedModel

class GymMembership(UUIDTimeStampedModel):
    ROLE_CHOICES = [
        ('OWNER', 'Gym Owner'),
        ('TRAINER', 'Trainer / Coach'),
        ('MEMBER', 'Gym Member'),
    ]

    # PENDING only shows up transiently today (a membership row is not created
    # until a join request is approved or an invitation is accepted), but is
    # kept as a real state so a future "pre-provisioned" admin-assignment flow
    # has somewhere to land. REMOVED preserves history (staff-initiated removal
    # and voluntary leave both land here instead of deleting the row) while
    # INACTIVE is kept for backward compatibility with existing data/tests.
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('ACTIVE', 'Active'),
        ('SUSPENDED', 'Suspended'),
        ('INACTIVE', 'Inactive'),
        ('REMOVED', 'Removed'),
    ]

    JOIN_METHOD_CHOICES = [
        ('SELF_JOIN', 'Self Join'),
        ('INVITATION', 'Invitation'),
        ('JOIN_REQUEST', 'Join Request'),
        ('ADMIN_ASSIGNMENT', 'Admin Assignment'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='memberships'
    )
    gym = models.ForeignKey(
        'gyms.Gym',
        on_delete=models.CASCADE,
        related_name='memberships'
    )
    # Optional "home" branch for the member. A gym membership is still one
    # relationship per (gym, user) — branch is a scoping/display attribute,
    # not a second axis of uniqueness, so a member cannot hold simultaneous
    # memberships at two branches of the same gym.
    branch = models.ForeignKey(
        'gyms.GymBranch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='memberships'
    )
    membership_plan = models.ForeignKey(
        'gyms.GymMembershipPlan',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='memberships'
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='MEMBER')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ACTIVE')
    join_method = models.CharField(max_length=20, choices=JOIN_METHOD_CHOICES, default='SELF_JOIN')

    suspended_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    removal_reason = models.TextField(blank=True, default='')

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='memberships_created'
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='memberships_updated'
    )

    # Granular privacy controls for member-owned data
    share_workouts_with_trainers = models.BooleanField(default=True)
    share_progress_with_trainers = models.BooleanField(default=True)
    share_nutrition_with_trainers = models.BooleanField(default=True)
    share_body_measurements = models.BooleanField(default=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            # Ensure only one active OWNER per gym
            models.UniqueConstraint(
                fields=['gym', 'role'],
                condition=models.Q(role='OWNER', status='ACTIVE'),
                name='unique_active_gym_owner'
            ),
            # Single membership per user per gym
            models.UniqueConstraint(
                fields=['gym', 'user'],
                name='unique_user_gym_membership'
            ),
        ]

    def __str__(self):
        return f"{self.user.email} - {self.role} @ {self.gym.name} ({self.status})"

class TrainerClientAssignment(UUIDTimeStampedModel):
    trainer_membership = models.ForeignKey(
        GymMembership,
        on_delete=models.CASCADE,
        related_name='client_assignments'
    )
    client_membership = models.ForeignKey(
        GymMembership,
        on_delete=models.CASCADE,
        related_name='trainer_assignments'
    )
    is_active = models.BooleanField(default=True)
    start_date = models.DateField(auto_now_add=True)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        constraints = [
            # Prevent duplicate active trainer-client relationships
            models.UniqueConstraint(
                fields=['trainer_membership', 'client_membership'],
                condition=models.Q(is_active=True),
                name='unique_active_trainer_client'
            ),
        ]

    def __str__(self):
        return f"Coach {self.trainer_membership.user.get_full_name() or self.trainer_membership.user.email} -> {self.client_membership.user.get_full_name() or self.client_membership.user.email}"

class GymInvitation(UUIDTimeStampedModel):
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('ACCEPTED', 'Accepted'),
        ('DECLINED', 'Declined'),
        ('EXPIRED', 'Expired'),
        ('REVOKED', 'Revoked'),
    ]

    gym = models.ForeignKey(
        'gyms.Gym',
        on_delete=models.CASCADE,
        related_name='invitations'
    )
    branch = models.ForeignKey(
        'gyms.GymBranch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invitations'
    )
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=GymMembership.ROLE_CHOICES, default='MEMBER')
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='sent_invitations'
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')
    expires_at = models.DateTimeField()
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='accepted_invitations'
    )
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # Prevent duplicate pending invitations for same gym/email/role
            models.UniqueConstraint(
                fields=['gym', 'email', 'role'],
                condition=models.Q(status='PENDING'),
                name='unique_pending_invitation'
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(days=7)
        super().save(*args, **kwargs)

    def is_valid(self):
        return self.status == 'PENDING' and self.expires_at > timezone.now()

    def __str__(self):
        return f"Invite {self.email} as {self.role} to {self.gym.name} ({self.status})"


class GymJoinRequest(UUIDTimeStampedModel):
    """
    A member-initiated request to join a gym that requires owner approval
    (Gym.allow_open_join=False). Deliberately a separate entity from
    GymInvitation — invitations are staff-initiated and carry a bearer
    token; join requests are user-initiated and carry no secret, just a
    review decision. Collapsing them into one state machine would hide
    which side started the relationship.
    """
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('REJECTED', 'Rejected'),
        ('CANCELLED', 'Cancelled'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='gym_join_requests'
    )
    gym = models.ForeignKey(
        'gyms.Gym',
        on_delete=models.CASCADE,
        related_name='join_requests'
    )
    branch = models.ForeignKey(
        'gyms.GymBranch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='join_requests'
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_join_requests'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        constraints = [
            # One outstanding request per user/gym at a time.
            models.UniqueConstraint(
                fields=['gym', 'user'],
                condition=models.Q(status='PENDING'),
                name='unique_pending_join_request'
            ),
        ]

    def __str__(self):
        return f"JoinRequest {self.user.email} -> {self.gym.name} ({self.status})"
