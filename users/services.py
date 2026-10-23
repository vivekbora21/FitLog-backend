from .models import Role


def sync_platform_role(user):
    """
    Downgrade a user's platform role back to USER if they no longer hold an
    active GymMembership justifying GYM_OWNER/TRAINER. Never promotes (that's
    done explicitly where the qualifying action happens - gym creation,
    trainer invitation acceptance) and never touches SUPER_ADMIN.
    """
    if not user.role_id or user.role.name not in (Role.GYM_OWNER, Role.TRAINER):
        return

    membership_role = 'OWNER' if user.role.name == Role.GYM_OWNER else 'TRAINER'
    still_qualifies = user.memberships.filter(role=membership_role, status='ACTIVE').exists()

    if not still_qualifies:
        user.role, _ = Role.objects.get_or_create(name=Role.USER)
        user.save(update_fields=['role'])
