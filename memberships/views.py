from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from django.conf import settings
from django.core.mail import send_mail
from django.db import models
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .models import GymMembership, TrainerClientAssignment, GymInvitation, GymJoinRequest
from .permissions import require_active_gym_owner
from .serializers import (
    GymMembershipSerializer, TrainerClientAssignmentSerializer,
    GymInvitationSerializer, GymJoinRequestSerializer,
)
from core.models import AuditLog
from gyms.models import Gym, GymBranch
from notifications.models import Notification
from users.models import Role
from users.services import sync_platform_role


def _require_active_owner(user, gym_id):
    require_active_gym_owner(user, gym_id)


def _resolve_branch(gym, branch_id):
    if not branch_id:
        return None
    branch = get_object_or_404(GymBranch, pk=branch_id)
    if branch.gym_id != gym.id:
        raise ValidationError({'branch': 'Branch does not belong to this gym.'})
    return branch

class GymMembershipViewSet(viewsets.ModelViewSet):
    serializer_class = GymMembershipSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        gym_id = self.request.query_params.get('gym_id')
        user = self.request.user

        if gym_id:
            # Check if user is owner/trainer of this gym
            is_staff = GymMembership.objects.filter(
                user=user,
                gym_id=gym_id,
                role__in=['OWNER', 'TRAINER'],
                status='ACTIVE'
            ).exists()

            if is_staff:
                return GymMembership.objects.filter(gym_id=gym_id).select_related('user', 'gym', 'branch')
            # Members can only view their own membership
            return GymMembership.objects.filter(gym_id=gym_id, user=user).select_related('user', 'gym', 'branch')

        # List all memberships of the authenticated user; for detail operations
        # without an explicit ?gym_id= param, also allow active gym staff
        # (owners/trainers) to resolve memberships in their gyms so
        # PATCH/DELETE /memberships/<id>/ delegates properly to perform_update.
        if self.detail:
            staff_gym_ids = GymMembership.objects.filter(
                user=user, role__in=['OWNER', 'TRAINER'], status='ACTIVE'
            ).values_list('gym_id', flat=True)
            return GymMembership.objects.filter(
                models.Q(user=user) | models.Q(gym_id__in=staff_gym_ids)
            ).select_related('user', 'gym', 'branch', 'membership_plan').distinct()

        return GymMembership.objects.filter(user=user).select_related('user', 'gym', 'branch', 'membership_plan')

    def perform_create(self, serializer):
        raise PermissionDenied('Memberships can only be created by accepting a valid invitation or self-joining a gym.')

    def get_throttles(self):
        # Scope the throttle to just the join action — list/retrieve/suspend/
        # etc. on this viewset should not inherit a 20/hour cap.
        if self.action == 'join':
            self.throttle_scope = 'gym_join'
            return [ScopedRateThrottle()]
        return super().get_throttles()

    @action(detail=False, methods=['post'])
    @transaction.atomic
    def join(self, request):
        """Self-service join. If the gym allows open join this attaches the
        user as an ACTIVE MEMBER immediately (201); otherwise it files a
        GymJoinRequest for an owner to approve (202) instead of creating a
        membership up front."""
        gym_id = request.data.get('gym')
        if not gym_id:
            raise ValidationError({'gym': 'This field is required.'})
        gym = get_object_or_404(Gym, pk=gym_id)
        branch = _resolve_branch(gym, request.data.get('branch'))

        if not gym.allow_open_join:
            existing = GymMembership.objects.filter(gym=gym, user=request.user).first()
            if existing and existing.status == 'ACTIVE':
                raise ValidationError('You are already a member of this gym.')
            join_request, created = GymJoinRequest.objects.select_for_update().get_or_create(
                gym=gym, user=request.user, status='PENDING',
                defaults={'branch': branch}
            )
            if not created:
                raise ValidationError('You already have a pending join request for this gym.')

            AuditLog.objects.create(
                actor=request.user, gym=gym, action='JOIN_REQUEST_SUBMITTED',
                resource_type='GymJoinRequest', resource_id=str(join_request.id),
                details={'email': request.user.email}
            )
            display_name = request.user.get_full_name() or request.user.email
            for owner_id in GymMembership.objects.filter(
                gym=gym, role='OWNER', status='ACTIVE'
            ).values_list('user_id', flat=True):
                Notification.objects.create(
                    recipient_id=owner_id, actor=request.user, gym=gym,
                    verb='JOIN_REQUEST_SUBMITTED',
                    message=f"{display_name} requested to join {gym.name}."
                )
            return Response(GymJoinRequestSerializer(join_request).data, status=status.HTTP_202_ACCEPTED)

        membership, created = GymMembership.objects.select_for_update().get_or_create(
            gym=gym,
            user=request.user,
            defaults={'role': 'MEMBER', 'status': 'ACTIVE', 'branch': branch, 'join_method': 'SELF_JOIN'}
        )

        if not created:
            if membership.status == 'ACTIVE':
                raise ValidationError('You are already a member of this gym.')
            membership.status = 'ACTIVE'
            membership.branch = branch or membership.branch
            membership.join_method = 'SELF_JOIN'
            membership.ended_at = None
            membership.suspended_at = None
            membership.save(update_fields=['status', 'branch', 'join_method', 'ended_at', 'suspended_at'])

        AuditLog.objects.create(
            actor=request.user,
            gym=gym,
            action='MEMBER_SELF_JOINED',
            resource_type='GymMembership',
            resource_id=str(membership.id),
            details={'email': request.user.email}
        )

        owner_ids = GymMembership.objects.filter(
            gym=gym, role='OWNER', status='ACTIVE'
        ).values_list('user_id', flat=True)
        display_name = request.user.get_full_name() or request.user.email
        for owner_id in owner_ids:
            Notification.objects.create(
                recipient_id=owner_id,
                actor=request.user,
                gym=gym,
                verb='MEMBER_SELF_JOINED',
                message=f"{display_name} joined {gym.name} as a member."
            )

        return Response(GymMembershipSerializer(membership).data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        membership = serializer.instance
        user = self.request.user
        is_owner = GymMembership.objects.filter(
            user=user, gym_id=membership.gym_id, role='OWNER', status='ACTIVE'
        ).exists()
        if membership.user_id != user.id and not is_owner:
            raise PermissionDenied('You may only change your own membership settings.')
        if not is_owner:
            # Members can update their own privacy toggles, never owner-managed tags.
            serializer.validated_data.pop('branch', None)
            serializer.validated_data.pop('membership_plan', None)
        serializer.save(updated_by=user)

    def perform_destroy(self, instance):
        """A member leaving their own gym voluntarily. Preserves the row
        (status=REMOVED) instead of deleting it, same as owner-initiated
        removal, so membership history survives."""
        if instance.user_id != self.request.user.id and not GymMembership.objects.filter(
            user=self.request.user, gym_id=instance.gym_id, role='OWNER', status='ACTIVE'
        ).exists():
            raise PermissionDenied('Only the member or gym owner can remove a membership.')
        if instance.role == 'OWNER' and GymMembership.objects.filter(
            gym_id=instance.gym_id, role='OWNER', status='ACTIVE'
        ).exclude(pk=instance.pk).count() == 0:
            raise ValidationError('Cannot remove the last active owner of a gym.')
        affected_user = instance.user
        instance.status = 'REMOVED'
        instance.ended_at = timezone.now()
        instance.updated_by = self.request.user
        instance.save(update_fields=['status', 'ended_at', 'updated_by', 'updated_at'])
        TrainerClientAssignment.objects.filter(
            models.Q(trainer_membership=instance) | models.Q(client_membership=instance),
            is_active=True,
        ).update(is_active=False)
        sync_platform_role(affected_user)
        AuditLog.objects.create(
            actor=self.request.user, gym=instance.gym, action='MEMBER_REMOVED',
            resource_type='GymMembership', resource_id=str(instance.id),
            details={'email': affected_user.email, 'self_initiated': affected_user.id == self.request.user.id}
        )

    def _require_owner_for(self, membership):
        require_active_gym_owner(
            self.request.user,
            membership.gym_id,
            'Only an active gym owner can manage this membership.',
        )

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def suspend(self, request, pk=None):
        membership = get_object_or_404(GymMembership.objects.select_for_update(), pk=pk)
        self._require_owner_for(membership)
        if membership.role == 'OWNER':
            raise ValidationError('The gym owner cannot be suspended.')
        if membership.status != 'ACTIVE':
            raise ValidationError('Only an active membership can be suspended.')
        reason = (request.data.get('reason') or '').strip()
        membership.status = 'SUSPENDED'
        membership.suspended_at = timezone.now()
        membership.updated_by = request.user
        membership.save(update_fields=['status', 'suspended_at', 'updated_by', 'updated_at'])
        TrainerClientAssignment.objects.filter(
            models.Q(trainer_membership=membership) | models.Q(client_membership=membership),
            is_active=True,
        ).update(is_active=False)
        sync_platform_role(membership.user)

        AuditLog.objects.create(
            actor=request.user, gym=membership.gym, action='MEMBER_SUSPENDED',
            resource_type='GymMembership', resource_id=str(membership.id),
            details={'email': membership.user.email, 'reason': reason}
        )
        Notification.objects.create(
            recipient=membership.user, actor=request.user, gym=membership.gym,
            verb='MEMBER_SUSPENDED',
            message=f"Your membership at {membership.gym.name} has been suspended."
        )
        return Response(GymMembershipSerializer(membership).data)

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def reactivate(self, request, pk=None):
        membership = get_object_or_404(GymMembership.objects.select_for_update(), pk=pk)
        self._require_owner_for(membership)
        if membership.status not in ('SUSPENDED', 'REMOVED', 'INACTIVE'):
            raise ValidationError('Only a suspended, removed, or inactive membership can be reactivated.')
        membership.status = 'ACTIVE'
        membership.suspended_at = None
        membership.ended_at = None
        membership.updated_by = request.user
        membership.save(update_fields=['status', 'suspended_at', 'ended_at', 'updated_by', 'updated_at'])

        if membership.role == 'TRAINER':
            affected_user = membership.user
            if not affected_user.role_id or affected_user.role.name == Role.USER:
                affected_user.role, _ = Role.objects.get_or_create(name=Role.TRAINER)
                affected_user.save(update_fields=['role'])

        AuditLog.objects.create(
            actor=request.user, gym=membership.gym, action='MEMBER_REACTIVATED',
            resource_type='GymMembership', resource_id=str(membership.id),
            details={'email': membership.user.email}
        )
        Notification.objects.create(
            recipient=membership.user, actor=request.user, gym=membership.gym,
            verb='MEMBER_REACTIVATED',
            message=f"Your membership at {membership.gym.name} has been reactivated."
        )
        return Response(GymMembershipSerializer(membership).data)

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def remove(self, request, pk=None):
        """Owner/staff-initiated removal — distinct from perform_destroy
        (self-leave) so it can require a reason and notify the member."""
        membership = get_object_or_404(GymMembership.objects.select_for_update(), pk=pk)
        self._require_owner_for(membership)
        if membership.role == 'OWNER' and GymMembership.objects.filter(
            gym_id=membership.gym_id, role='OWNER', status='ACTIVE'
        ).exclude(pk=membership.pk).count() == 0:
            raise ValidationError('Cannot remove the last active owner of a gym.')
        if membership.status == 'REMOVED':
            raise ValidationError('This membership has already been removed.')
        reason = (request.data.get('reason') or '').strip()
        affected_user = membership.user
        membership.status = 'REMOVED'
        membership.ended_at = timezone.now()
        membership.removal_reason = reason
        membership.updated_by = request.user
        membership.save(update_fields=['status', 'ended_at', 'removal_reason', 'updated_by', 'updated_at'])
        TrainerClientAssignment.objects.filter(
            models.Q(trainer_membership=membership) | models.Q(client_membership=membership),
            is_active=True,
        ).update(is_active=False)
        sync_platform_role(membership.user)
        sync_platform_role(affected_user)

        AuditLog.objects.create(
            actor=request.user, gym=membership.gym, action='MEMBER_REMOVED',
            resource_type='GymMembership', resource_id=str(membership.id),
            details={'email': affected_user.email, 'reason': reason, 'self_initiated': False}
        )
        Notification.objects.create(
            recipient=affected_user, actor=request.user, gym=membership.gym,
            verb='MEMBER_REMOVED',
            message=f"You have been removed from {membership.gym.name}."
        )
        return Response(GymMembershipSerializer(membership).data)

class TrainerClientViewSet(viewsets.ModelViewSet):
    serializer_class = TrainerClientAssignmentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        gym_id = self.request.query_params.get('gym_id')
        qs = TrainerClientAssignment.objects.filter(is_active=True).select_related(
            'trainer_membership__user', 'client_membership__user'
        )

        if gym_id:
            qs = qs.filter(trainer_membership__gym_id=gym_id)

        # Trainers see their assigned clients
        # Members see their assigned trainer
        # Gym owners see all assignments in their gym
        if gym_id and GymMembership.objects.filter(user=user, gym_id=gym_id, role='OWNER', status='ACTIVE').exists():
            return qs
        if not gym_id:
            owner_gym_ids = GymMembership.objects.filter(
                user=user, role='OWNER', status='ACTIVE'
            ).values_list('gym_id', flat=True)
            return qs.filter(
                models.Q(trainer_membership__gym_id__in=owner_gym_ids) |
                models.Q(trainer_membership__user=user) |
                models.Q(client_membership__user=user)
            )
        return qs.filter(
            models.Q(trainer_membership__user=user) | models.Q(client_membership__user=user)
        )

    def perform_create(self, serializer):
        assignment_data = serializer.validated_data
        gym_id = assignment_data['trainer_membership'].gym_id
        if not GymMembership.objects.filter(
            user=self.request.user, gym_id=gym_id, role='OWNER', status='ACTIVE'
        ).exists():
            raise PermissionDenied('Only an active gym owner can manage trainer assignments.')
        assignment = serializer.save()
        AuditLog.objects.create(
            actor=self.request.user,
            gym=assignment.trainer_membership.gym,
            action='TRAINER_ASSIGNED',
            resource_type='TrainerClientAssignment',
            resource_id=str(assignment.id),
            details={
                'trainer': assignment.trainer_membership.user.email,
                'client': assignment.client_membership.user.email,
            }
        )

    def _require_owner(self, instance):
        require_active_gym_owner(
            self.request.user,
            instance.trainer_membership.gym_id,
            'Only an active gym owner can manage trainer assignments.',
        )

    def perform_update(self, serializer):
        self._require_owner(serializer.instance)
        serializer.validated_data.pop('trainer_membership', None)
        serializer.validated_data.pop('client_membership', None)
        serializer.save()

    def perform_destroy(self, instance):
        self._require_owner(instance)
        instance.delete()

class GymJoinRequestViewSet(viewsets.ModelViewSet):
    serializer_class = GymJoinRequestSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def get_queryset(self):
        gym_id = self.request.query_params.get('gym_id')
        user = self.request.user

        if gym_id:
            is_staff = GymMembership.objects.filter(
                user=user, gym_id=gym_id, role__in=['OWNER', 'TRAINER'], status='ACTIVE'
            ).exists()
            if is_staff:
                return GymJoinRequest.objects.filter(gym_id=gym_id).select_related('user', 'gym', 'branch')
            return GymJoinRequest.objects.filter(gym_id=gym_id, user=user).select_related('user', 'gym', 'branch')

        # No gym_id: the requester's own join requests across all gyms.
        return GymJoinRequest.objects.filter(user=user).select_related('user', 'gym', 'branch')

    def get_throttles(self):
        if self.action == 'create':
            self.throttle_scope = 'gym_join'
            return [ScopedRateThrottle()]
        return super().get_throttles()

    def perform_create(self, serializer):
        gym = serializer.validated_data['gym']
        user = self.request.user
        if gym.allow_open_join:
            raise ValidationError('This gym allows instant joining — use the join endpoint instead of a join request.')
        if GymMembership.objects.filter(gym=gym, user=user, status='ACTIVE').exists():
            raise ValidationError('You are already a member of this gym.')
        if GymJoinRequest.objects.filter(gym=gym, user=user, status='PENDING').exists():
            raise ValidationError('You already have a pending join request for this gym.')
        join_request = serializer.save(user=user)
        AuditLog.objects.create(
            actor=user, gym=gym, action='JOIN_REQUEST_SUBMITTED',
            resource_type='GymJoinRequest', resource_id=str(join_request.id),
            details={'email': user.email}
        )
        display_name = user.get_full_name() or user.email
        for owner_id in GymMembership.objects.filter(
            gym=gym, role='OWNER', status='ACTIVE'
        ).values_list('user_id', flat=True):
            Notification.objects.create(
                recipient_id=owner_id, actor=user, gym=gym,
                verb='JOIN_REQUEST_SUBMITTED',
                message=f"{display_name} requested to join {gym.name}."
            )

    def perform_destroy(self, instance):
        """Cancel — only the requester, and only while still pending."""
        if instance.user_id != self.request.user.id:
            raise PermissionDenied('Only the requester can cancel this join request.')
        if instance.status != 'PENDING':
            raise ValidationError('Only a pending join request can be cancelled.')
        instance.status = 'CANCELLED'
        instance.reviewed_at = timezone.now()
        instance.save(update_fields=['status', 'reviewed_at', 'updated_at'])
        AuditLog.objects.create(
            actor=self.request.user, gym=instance.gym, action='JOIN_REQUEST_CANCELLED',
            resource_type='GymJoinRequest', resource_id=str(instance.id),
            details={'email': instance.user.email}
        )

    @transaction.atomic
    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        join_request = get_object_or_404(GymJoinRequest.objects.select_for_update(), pk=pk)
        _require_active_owner(request.user, join_request.gym_id)
        if join_request.status != 'PENDING':
            raise ValidationError('Only a pending join request can be approved.')

        membership, created = GymMembership.objects.select_for_update().get_or_create(
            gym=join_request.gym, user=join_request.user,
            defaults={
                'role': 'MEMBER', 'status': 'ACTIVE', 'branch': join_request.branch,
                'join_method': 'JOIN_REQUEST', 'created_by': request.user,
            }
        )
        if not created:
            membership.status = 'ACTIVE'
            membership.branch = join_request.branch or membership.branch
            membership.join_method = 'JOIN_REQUEST'
            membership.ended_at = None
            membership.suspended_at = None
            membership.updated_by = request.user
            membership.save(update_fields=['status', 'branch', 'join_method', 'ended_at', 'suspended_at', 'updated_by', 'updated_at'])

        join_request.status = 'APPROVED'
        join_request.reviewed_by = request.user
        join_request.reviewed_at = timezone.now()
        join_request.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'updated_at'])

        AuditLog.objects.create(
            actor=request.user, gym=join_request.gym, action='JOIN_REQUEST_APPROVED',
            resource_type='GymJoinRequest', resource_id=str(join_request.id),
            details={'email': join_request.user.email}
        )
        Notification.objects.create(
            recipient=join_request.user, actor=request.user, gym=join_request.gym,
            verb='JOIN_REQUEST_APPROVED',
            message=f"Your request to join {join_request.gym.name} was approved."
        )
        return Response(GymMembershipSerializer(membership).data)

    @transaction.atomic
    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        join_request = get_object_or_404(GymJoinRequest.objects.select_for_update(), pk=pk)
        _require_active_owner(request.user, join_request.gym_id)
        if join_request.status != 'PENDING':
            raise ValidationError('Only a pending join request can be rejected.')
        reason = (request.data.get('reason') or '').strip()
        join_request.status = 'REJECTED'
        join_request.reviewed_by = request.user
        join_request.reviewed_at = timezone.now()
        join_request.rejection_reason = reason
        join_request.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'rejection_reason', 'updated_at'])

        AuditLog.objects.create(
            actor=request.user, gym=join_request.gym, action='JOIN_REQUEST_REJECTED',
            resource_type='GymJoinRequest', resource_id=str(join_request.id),
            details={'email': join_request.user.email, 'reason': reason}
        )
        Notification.objects.create(
            recipient=join_request.user, actor=request.user, gym=join_request.gym,
            verb='JOIN_REQUEST_REJECTED',
            message=f"Your request to join {join_request.gym.name} was declined."
        )
        return Response(GymJoinRequestSerializer(join_request).data)

class GymInvitationViewSet(viewsets.ModelViewSet):
    serializer_class = GymInvitationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_throttles(self):
        if self.action == 'create':
            self.throttle_scope = 'gym_invite'
            return [ScopedRateThrottle()]
        return super().get_throttles()

    def get_queryset(self):
        gym_id = self.request.query_params.get('gym_id')
        user = self.request.user

        if gym_id:
            # Check owner or trainer
            is_authorized = GymMembership.objects.filter(
                user=user,
                gym_id=gym_id,
                role__in=['OWNER', 'TRAINER'],
                status='ACTIVE'
            ).exists()
            if is_authorized:
                return GymInvitation.objects.filter(gym_id=gym_id).select_related('gym', 'branch', 'invited_by')
        return GymInvitation.objects.none()

    def perform_create(self, serializer):
        gym = serializer.validated_data['gym']
        gym_id = gym.id
        if not GymMembership.objects.filter(
            user=self.request.user, gym_id=gym_id, role='OWNER', status='ACTIVE'
        ).exists():
            raise PermissionDenied('Only an active gym owner can send invitations.')
        email = (serializer.validated_data.get('email') or '').strip()
        if GymMembership.objects.filter(
            gym_id=gym_id, user__email__iexact=email, status='ACTIVE'
        ).exists():
            raise ValidationError({'email': 'This user is already an active member of this gym.'})
        if GymInvitation.objects.filter(
            gym_id=gym_id, email__iexact=email, status='PENDING', expires_at__gt=timezone.now()
        ).exists():
            raise ValidationError({'email': 'A pending invitation has already been sent to this email.'})
        invitation = serializer.save(invited_by=self.request.user)
        # Never persist the bearer token itself in the audit trail — anyone
        # with audit-log read access would otherwise be able to accept the
        # invitation on the recipient's behalf.
        AuditLog.objects.create(
            actor=self.request.user,
            gym=invitation.gym,
            action='MEMBER_INVITED',
            resource_type='GymInvitation',
            resource_id=str(invitation.id),
            details={
                'email': invitation.email,
                'role': invitation.role,
            }
        )

        if settings.FRONTEND_URL:
            accept_url = f'{settings.FRONTEND_URL}/invitations/{invitation.token}/accept'
            send_mail(
                subject=f"You're invited to join {invitation.gym.name} on FitLog",
                message=(
                    f'{self.request.user.get_full_name() or self.request.user.email} invited you to join '
                    f"{invitation.gym.name} on FitLog as a {invitation.role.title()}.\n\n"
                    f'Accept the invitation: {accept_url}\n\n'
                    "This link expires in 7 days. If you weren't expecting this, you can ignore this email."
                ),
                from_email=None,
                recipient_list=[invitation.email],
                fail_silently=True,
            )

    def perform_update(self, serializer):
        invitation = serializer.instance
        if not GymMembership.objects.filter(
            user=self.request.user, gym_id=invitation.gym_id, role='OWNER', status='ACTIVE'
        ).exists():
            raise PermissionDenied('Only an active gym owner can manage invitations.')
        serializer.validated_data.pop('gym', None)
        serializer.save()

    def perform_destroy(self, instance):
        if not GymMembership.objects.filter(
            user=self.request.user, gym_id=instance.gym_id, role='OWNER', status='ACTIVE'
        ).exists():
            raise PermissionDenied('Only an active gym owner can manage invitations.')
        instance.delete()

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def revoke(self, request, pk=None):
        invitation = get_object_or_404(GymInvitation.objects.select_for_update(), pk=pk)
        if not GymMembership.objects.filter(
            user=request.user, gym_id=invitation.gym_id, role='OWNER', status='ACTIVE'
        ).exists():
            raise PermissionDenied('Only an active gym owner can manage invitations.')
        if invitation.status != 'PENDING':
            raise ValidationError('Only a pending invitation can be revoked.')
        invitation.status = 'REVOKED'
        invitation.save(update_fields=['status', 'updated_at'])
        AuditLog.objects.create(
            actor=request.user, gym=invitation.gym, action='INVITATION_REVOKED',
            resource_type='GymInvitation', resource_id=str(invitation.id),
            details={'email': invitation.email}
        )
        return Response(GymInvitationSerializer(invitation).data)

class AcceptInvitationView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = 'gym_invite_token'
    throttle_classes = [ScopedRateThrottle]

    @transaction.atomic
    def post(self, request, token):
        invitation = get_object_or_404(
            GymInvitation.objects.select_for_update(), token=token
        )
        if not invitation.is_valid():
            raise ValidationError('Invitation is invalid or has expired.')

        if request.user.email.casefold() != invitation.email.casefold():
            raise PermissionDenied('This invitation was issued to a different email address.')

        # Create or activate membership
        membership, created = GymMembership.objects.get_or_create(
            gym=invitation.gym,
            user=request.user,
            defaults={
                'role': invitation.role, 'status': 'ACTIVE', 'branch': invitation.branch,
                'join_method': 'INVITATION', 'created_by': invitation.invited_by,
            }
        )

        if not created and membership.status != 'ACTIVE':
            membership.status = 'ACTIVE'
            membership.branch = invitation.branch or membership.branch
            membership.join_method = 'INVITATION'
            membership.ended_at = None
            membership.suspended_at = None
            membership.save(update_fields=['status', 'branch', 'join_method', 'ended_at', 'suspended_at'])

        if invitation.role == 'TRAINER' and (not request.user.role_id or request.user.role.name == Role.USER):
            request.user.role, _ = Role.objects.get_or_create(name=Role.TRAINER)
            request.user.save(update_fields=['role'])

        invitation.status = 'ACCEPTED'
        invitation.accepted_by = request.user
        invitation.accepted_at = timezone.now()
        invitation.save()

        AuditLog.objects.create(
            actor=request.user,
            gym=invitation.gym,
            action='MEMBER_ACCEPTED',
            resource_type='GymMembership',
            resource_id=str(membership.id),
            details={'email': request.user.email, 'role': invitation.role}
        )

        Notification.objects.create(
            recipient=invitation.invited_by,
            actor=request.user,
            gym=invitation.gym,
            verb='INVITATION_ACCEPTED',
            message=f"{request.user.get_full_name() or request.user.email} accepted invitation to join as {invitation.role}."
        )

        return Response(GymMembershipSerializer(membership).data, status=status.HTTP_200_OK)


class DeclineInvitationView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_scope = 'gym_invite_token'
    throttle_classes = [ScopedRateThrottle]

    @transaction.atomic
    def post(self, request, token):
        invitation = get_object_or_404(
            GymInvitation.objects.select_for_update(), token=token
        )
        if invitation.status != 'PENDING':
            raise ValidationError('Invitation is invalid or has expired.')
        if request.user.email.casefold() != invitation.email.casefold():
            raise PermissionDenied('This invitation was issued to a different email address.')

        invitation.status = 'DECLINED'
        invitation.save(update_fields=['status', 'updated_at'])

        AuditLog.objects.create(
            actor=request.user, gym=invitation.gym, action='INVITATION_DECLINED',
            resource_type='GymInvitation', resource_id=str(invitation.id),
            details={'email': request.user.email}
        )
        Notification.objects.create(
            recipient=invitation.invited_by, actor=request.user, gym=invitation.gym,
            verb='INVITATION_DECLINED',
            message=f"{request.user.get_full_name() or request.user.email} declined the invitation to join {invitation.gym.name}."
        )
        return Response({'status': 'declined'}, status=status.HTTP_200_OK)
