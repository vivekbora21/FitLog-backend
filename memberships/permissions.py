"""Shared gym-scoped and trainer-scoped authorization helpers."""
from rest_framework.exceptions import PermissionDenied
from .models import GymMembership, TrainerClientAssignment


def require_active_gym_owner(user, gym_or_id, message='Only an active gym owner can do this.'):
    gym_id = getattr(gym_or_id, 'id', gym_or_id)
    if not gym_id or not GymMembership.objects.filter(
        user=user, gym_id=gym_id, role='OWNER', status='ACTIVE'
    ).exists():
        raise PermissionDenied(message)


def is_active_gym_staff(user, gym_or_id):
    gym_id = getattr(gym_or_id, 'id', gym_or_id)
    if not gym_id:
        return False
    return GymMembership.objects.filter(
        user=user, gym_id=gym_id, role__in=('OWNER', 'TRAINER'), status='ACTIVE'
    ).exists()


def is_trainer_for_client(requester, client_id, permission_field):
    return TrainerClientAssignment.objects.filter(
        trainer_membership__user=requester,
        trainer_membership__status='ACTIVE',
        client_membership__user_id=client_id,
        client_membership__status='ACTIVE',
        is_active=True,
        **{f'client_membership__{permission_field}': True},
    ).exists()
