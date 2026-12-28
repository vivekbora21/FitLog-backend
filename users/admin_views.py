import datetime
import secrets

from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from core.exceptions import Conflict
from core.models import AuditLog
from core.permissions import IsSuperAdmin
from core.utils import user_display_name
from gyms.models import Gym
from memberships.models import GymMembership, TrainerClientAssignment
from nutrition.models import MealEntry
from progress.models import PersonalRecord, WeightEntry
from users.models import PasswordResetCode, Role, User
from users.services import sync_platform_role
from users.views import RESET_CODE_TTL, revoke_all_tokens_for_user
from workouts.models import JourneyProgram, Routine, WorkoutSession

PLATFORM_ROLE_LABELS = {
    'SUPER_ADMIN': 'Super Admin',
    'GYM_OWNER': 'Gym Owner',
    'TRAINER': 'Trainer',
}
MEMBERSHIP_ROLE_LABELS = {
    'OWNER': 'Gym Owner',
    'TRAINER': 'Trainer',
    'MEMBER': 'Member',
}
ROLE_INPUT_TO_CODE = {
    'Super Admin': Role.SUPER_ADMIN,
    'SUPER_ADMIN': Role.SUPER_ADMIN,
    'Gym Owner': Role.GYM_OWNER,
    'GYM_OWNER': Role.GYM_OWNER,
    'Trainer': Role.TRAINER,
    'TRAINER': Role.TRAINER,
    'Member': Role.USER,
    'USER': Role.USER,
    'MEMBER': Role.USER,
}


def get_client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


def resolve_user_role_display(user, primary_membership):
    if (user.role and user.role.name == Role.SUPER_ADMIN) or user.is_superuser:
        return 'Super Admin', 'SUPER_ADMIN'
    if user.role and user.role.name in PLATFORM_ROLE_LABELS:
        return PLATFORM_ROLE_LABELS[user.role.name], user.role.name
    if primary_membership:
        return MEMBERSHIP_ROLE_LABELS.get(primary_membership.role, 'Member'), primary_membership.role
    return 'Member', (user.role.name if user.role else 'USER')


def resolve_is_premium(user, primary_membership=None, has_active_program=False):
    if user.personal_premium_override is not None:
        return bool(user.personal_premium_override)
    return bool(
        user.is_super_admin
        or (primary_membership and primary_membership.status == 'ACTIVE')
        or has_active_program
    )


def build_user_detail_payload(target_user):
    all_memberships = list(target_user.memberships.select_related('gym').all())
    primary_membership = next((m for m in all_memberships if m.status == 'ACTIVE'), None) or (
        all_memberships[0] if all_memberships else None
    )
    platform_role, db_role = resolve_user_role_display(target_user, primary_membership)

    role_label_map = {'OWNER': 'Gym Owner', 'TRAINER': 'Trainer / Coach', 'MEMBER': 'Gym Member'}
    status_label_map = {
        'ACTIVE': 'Active',
        'INACTIVE': 'Inactive',
        'SUSPENDED': 'Suspended',
        'PENDING': 'Pending',
        'REMOVED': 'Removed',
    }
    memberships_data = [
        {
            'id': str(m.id),
            'gymId': str(m.gym.id),
            'gymName': m.gym.name,
            'gymCity': m.gym.city or 'Main Location',
            'gymAddress': m.gym.address or '',
            'gymPhone': m.gym.phone or '',
            'gymEmail': m.gym.email or '',
            'role': role_label_map.get(m.role, m.role),
            'roleCode': m.role,
            'status': status_label_map.get(m.status, m.status),
            'statusCode': m.status,
            'joinedDate': m.created_at.strftime('%b %d, %Y'),
            'privacy': {
                'shareWorkouts': m.share_workouts_with_trainers,
                'shareProgress': m.share_progress_with_trainers,
                'shareNutrition': m.share_nutrition_with_trainers,
                'shareMeasurements': m.share_body_measurements,
            },
        }
        for m in all_memberships
    ]

    profile_obj = getattr(target_user, 'profile', None)
    has_profile = profile_obj is not None

    goal_display_map = {
        'STRENGTH': 'Strength & Power',
        'HYPERTROPHY': 'Muscle Hypertrophy',
        'FAT_LOSS': 'Fat Loss & Conditioning',
        'ENDURANCE': 'Endurance & Cardio',
        'GENERAL_FITNESS': 'General Health & Fitness',
    }
    activity_display_map = {
        'SEDENTARY': 'Sedentary',
        'LIGHT': 'Light (1–3 sessions / week)',
        'MODERATE': 'Moderate (3–5 sessions / week)',
        'HIGH': 'High (6–7 sessions / week)',
        'ATHLETE': 'Athlete (physical job)',
    }
    diet_display_map = {
        'VEG': 'Vegetarian',
        'EGG': 'Eggetarian',
        'NON_VEG': 'Non-Vegetarian',
    }

    workout_count = WorkoutSession.objects.filter(user=target_user).count()
    routine_count = Routine.objects.filter(user=target_user).count()
    pr_count = PersonalRecord.objects.filter(user=target_user).count()
    latest_weight_entry = WeightEntry.objects.filter(user=target_user).order_by('-date').first()
    active_program = (
        JourneyProgram.objects.filter(user=target_user, active=True).first()
        or JourneyProgram.objects.filter(user=target_user).order_by('-created_at').first()
    )

    activity_dates = [target_user.date_joined]
    if target_user.last_login:
        activity_dates.append(target_user.last_login)

    latest_token = OutstandingToken.objects.filter(user=target_user).order_by('-created_at').first()
    if latest_token:
        activity_dates.append(latest_token.created_at)

    latest_workout = WorkoutSession.objects.filter(user=target_user).order_by('-started_at').first()
    if latest_workout and latest_workout.started_at:
        activity_dates.append(latest_workout.started_at)

    latest_meal = MealEntry.objects.filter(nutrition_day__user=target_user).order_by('-created_at').first()
    if latest_meal and latest_meal.created_at:
        activity_dates.append(latest_meal.created_at)

    if latest_weight_entry and latest_weight_entry.created_at:
        activity_dates.append(latest_weight_entry.created_at)

    latest_active_dt = max(activity_dates)
    last_active = latest_active_dt.strftime('%b %d, %Y, %I:%M %p')
    date_joined_formatted = target_user.date_joined.strftime('%b %d, %Y')
    date_joined_time = target_user.date_joined.strftime('%b %d, %Y, %I:%M %p')

    timeline_events = []
    for w in WorkoutSession.objects.filter(user=target_user).order_by('-started_at')[:4]:
        mins = round((w.duration_seconds or 0) / 60)
        mins_str = f" ({mins} mins)" if mins > 0 else ""
        timeline_events.append({
            'id': f'workout-{w.id}',
            'dt': w.started_at or w.created_at,
            'title': f"Completed workout: {w.title}{mins_str}",
            'timestamp': (w.started_at or w.created_at).strftime('%b %d, %Y, %I:%M %p'),
            'category': 'Workouts',
            'type': 'workout_completed',
        })

    for m in MealEntry.objects.filter(nutrition_day__user=target_user).order_by('-created_at')[:3]:
        cal_str = f" ({round(m.calories)} kcal)" if m.calories else ""
        meal_name = m.name or (f"{m.meal_type.title()} Meal" if hasattr(m, 'meal_type') else 'Meal')
        timeline_events.append({
            'id': f'meal-{m.id}',
            'dt': m.created_at,
            'title': f"Logged nutrition: {meal_name.title()}{cal_str}",
            'timestamp': m.created_at.strftime('%b %d, %Y, %I:%M %p'),
            'category': 'Nutrition',
            'type': 'meal_logged',
        })

    for we in WeightEntry.objects.filter(user=target_user).order_by('-created_at')[:2]:
        timeline_events.append({
            'id': f'weight-{we.id}',
            'dt': we.created_at,
            'title': f"Logged body weight: {we.weight_kg} kg",
            'timestamp': we.created_at.strftime('%b %d, %Y, %I:%M %p'),
            'category': 'Progress',
            'type': 'weight_logged',
        })

    for pr in PersonalRecord.objects.filter(user=target_user).select_related('exercise').order_by('-achieved_at')[:2]:
        ex_name = pr.exercise.name if pr.exercise else 'Exercise'
        dt = pr.achieved_at if pr.achieved_at else pr.created_at
        if isinstance(dt, datetime.date) and not isinstance(dt, datetime.datetime):
            dt = timezone.make_aware(datetime.datetime.combine(dt, datetime.time(9, 0)))
        timeline_events.append({
            'id': f'pr-{pr.id}',
            'dt': dt,
            'title': f"PR: {ex_name} ({pr.max_weight_kg} kg × {pr.reps} reps)",
            'timestamp': dt.strftime('%b %d, %Y, %I:%M %p'),
            'category': 'Progress',
            'type': 'pr_achieved',
        })

    timeline_events.append({
        'id': f'acct-{target_user.id}',
        'dt': target_user.date_joined,
        'title': 'Account established on platform',
        'timestamp': date_joined_time,
        'category': 'Account',
        'type': 'account_created',
    })

    if profile_obj and profile_obj.updated_at and (profile_obj.updated_at - profile_obj.created_at).total_seconds() > 300:
        timeline_events.append({
            'id': f'prof-{profile_obj.id}',
            'dt': profile_obj.updated_at,
            'title': 'Profile information & fitness goals updated',
            'timestamp': profile_obj.updated_at.strftime('%b %d, %Y, %I:%M %p'),
            'category': 'Account',
            'type': 'profile_updated',
        })

    timeline_events.sort(key=lambda x: x['dt'], reverse=True)
    recent_activity = [
        {
            'id': ev['id'],
            'title': ev['title'],
            'timestamp': ev['timestamp'],
            'category': ev['category'],
            'type': ev['type'],
        }
        for ev in timeline_events[:8]
    ]

    blacklisted_token_ids = set(BlacklistedToken.objects.values_list('token_id', flat=True))
    all_tokens = OutstandingToken.objects.filter(user=target_user).order_by('-created_at')[:10]
    sign_in_history = []
    active_sessions_count = 0
    now_dt = timezone.now()

    for t in all_tokens:
        is_valid = (t.id not in blacklisted_token_ids) and (t.expires_at > now_dt)
        if is_valid:
            active_sessions_count += 1
        sign_in_history.append({
            'id': f'token-{t.id}',
            'timestamp': t.created_at.strftime('%b %d, %Y, %I:%M %p'),
            'event': 'API / Client Authentication Token',
            'device': 'FitLog Client',
            'ipAddress': '—',
            'location': '—',
            'status': 'Active Session' if is_valid else 'Expired / Logged Out',
            'isValid': is_valid,
        })

    has_active_program = bool(active_program and active_program.active)
    is_premium = resolve_is_premium(target_user, primary_membership, has_active_program)

    plan_name = 'Not subscribed'
    tier = 'Free'
    billing_cycle = '—'
    renewal_date = '—'
    invoices = []

    if target_user.personal_premium_override is True:
        plan_name = 'Personal Pro'
        tier = 'Pro'
        billing_cycle = 'Admin Granted'
    elif target_user.personal_premium_override is False:
        plan_name = 'Not subscribed'
        tier = 'Free'
        billing_cycle = 'Cancelled'
    elif active_program and active_program.active:
        plan_name = active_program.name
        tier = active_program.mode.title()
        billing_cycle = f"{active_program.duration_days}-Day Program"
        if active_program.effective_end_date:
            renewal_date = active_program.effective_end_date.strftime('%b %d, %Y')
        elif active_program.start_date:
            renewal_date = (active_program.start_date + datetime.timedelta(days=active_program.duration_days)).strftime('%b %d, %Y')
    elif primary_membership and primary_membership.status == 'ACTIVE':
        plan_name = f"{primary_membership.gym.name} Membership"
        tier = primary_membership.get_role_display()
        billing_cycle = 'Gym Membership'
    elif target_user.is_super_admin:
        plan_name = 'Platform Admin'
        tier = 'Admin'

    membership_ids = [str(m.id) for m in all_memberships]
    db_audit_logs = AuditLog.objects.filter(
        Q(resource_type='User', resource_id=str(target_user.id))
        | Q(resource_type='GymMembership', resource_id__in=membership_ids)
        | Q(actor=target_user)
        | Q(details__icontains=target_user.email)
    ).select_related('actor').order_by('-created_at')[:30]

    audit_history = []
    for al in db_audit_logs:
        detail_val = al.details
        msg = detail_val.get('message', str(detail_val)) if isinstance(detail_val, dict) else str(detail_val)
        audit_history.append({
            'id': str(al.id),
            'timestamp': al.created_at.strftime('%b %d, %Y, %I:%M %p'),
            'adminName': user_display_name(al.actor) if al.actor else 'System',
            'adminEmail': al.actor.email if al.actor else '—',
            'action': al.get_action_display() if hasattr(al, 'get_action_display') else al.action,
            'details': msg,
            'ipAddress': al.ip_address or '—',
        })

    return {
        'id': str(target_user.id),
        'name': user_display_name(target_user) or target_user.email.split('@')[0],
        'firstName': target_user.first_name,
        'lastName': target_user.last_name,
        'email': target_user.email,
        'phone': target_user.phone if target_user.phone else '— Not provided',
        'status': 'Active' if target_user.is_active else 'Inactive',
        'platformRole': platform_role,
        'dbRole': db_role,
        'createdAt': date_joined_formatted,
        'createdAtTime': date_joined_time,
        'lastActive': last_active,
        'avatarUrl': target_user.avatar_url or '',
        'isAuthorizedPlatformAdmin': True,
        'profileMetrics': {
            'hasProfile': has_profile,
            'dateOfBirth': profile_obj.date_of_birth.strftime('%b %d, %Y') if (profile_obj and profile_obj.date_of_birth) else None,
            'heightCm': profile_obj.height_cm if (profile_obj and profile_obj.height_cm) else None,
            'weightKg': (latest_weight_entry.weight_kg if latest_weight_entry else (profile_obj.weight_kg if profile_obj else None)),
            'sex': profile_obj.get_sex_display() if (profile_obj and profile_obj.sex) else (profile_obj.sex if profile_obj else None),
            'activityLevel': activity_display_map.get(profile_obj.activity_level, profile_obj.activity_level) if (profile_obj and profile_obj.activity_level) else None,
            'fitnessGoal': goal_display_map.get(profile_obj.fitness_goal, profile_obj.fitness_goal) if (profile_obj and profile_obj.fitness_goal) else None,
            'dietPreference': diet_display_map.get(profile_obj.diet_preference, profile_obj.diet_preference) if (profile_obj and profile_obj.diet_preference) else None,
            'unitPreference': profile_obj.unit_preference if profile_obj else 'METRIC',
            'timezone': profile_obj.timezone if profile_obj else 'UTC',
            'bio': profile_obj.bio if profile_obj else '',
            'workoutCount': workout_count,
            'routineCount': routine_count,
            'prCount': pr_count,
            'activeProgramName': active_program.name if active_program else None,
        },
        'subscription': {
            'isPremium': is_premium,
            'plan': plan_name,
            'tier': tier,
            'status': 'Active' if is_premium else 'Inactive',
            'nextRenewal': renewal_date,
            'billingCycle': billing_cycle,
            'paymentMethod': None,
            'invoices': invoices,
        },
        'memberships': memberships_data,
        'recentActivity': recent_activity,
        'security': {
            'twoFactorEnabled': False,
            'passwordUpdated': (profile_obj.updated_at.strftime('%b %d, %Y, %I:%M %p') if (profile_obj and profile_obj.updated_at) else date_joined_time),
            'activeSessions': active_sessions_count,
            'signInLogs': sign_in_history,
            'restrictedNotice': None,
        },
        'auditHistory': audit_history,
    }


def _get_target_user_or_404(pk):
    try:
        return User.objects.select_related('role', 'profile').prefetch_related('memberships__gym').get(pk=pk)
    except (User.DoesNotExist, ValueError):
        raise NotFound('User not found')


class AdminUserListView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        active_program_exists = JourneyProgram.objects.filter(user=OuterRef('pk'), active=True)
        users_qs = (
            User.objects.all()
            .select_related('role')
            .prefetch_related('memberships__gym')
            .annotate(has_active_program=Exists(active_program_exists))
            .order_by('-date_joined')
        )
        data = []
        for u in users_qs:
            all_memberships = list(u.memberships.all())
            membership = next((m for m in all_memberships if m.status == 'ACTIVE'), None) or (
                all_memberships[0] if all_memberships else None
            )
            role, db_role = resolve_user_role_display(u, membership)
            data.append({
                'id': str(u.id),
                'name': user_display_name(u) or u.email.split('@')[0],
                'email': u.email,
                'role': role,
                'dbRole': db_role,
                'gymName': membership.gym.name if membership else 'Independent',
                'gymId': str(membership.gym.id) if membership else None,
                'isPremium': resolve_is_premium(u, membership, bool(u.has_active_program)),
                'status': 'Active' if u.is_active else 'Inactive',
                'joinedDate': u.date_joined.strftime('%b %d, %Y'),
                'avatarUrl': u.avatar_url or '',
                'phone': u.phone or '',
            })
        return Response(data)


class AdminUserDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request, pk):
        target_user = _get_target_user_or_404(pk)
        return Response(build_user_detail_payload(target_user))

    @transaction.atomic
    def patch(self, request, pk):
        target_user = _get_target_user_or_404(pk)
        actor = request.user
        ip_addr = get_client_ip(request)

        new_status = request.data.get('status')
        if new_status:
            if new_status not in ('Active', 'Inactive', 'Suspended'):
                raise ValidationError({'status': 'Invalid status value.'})
            if target_user.id == actor.id and new_status in ('Inactive', 'Suspended'):
                raise ValidationError('You cannot deactivate your own Super Admin account.')
            was_active = target_user.is_active
            target_user.is_active = new_status == 'Active'
            if target_user.is_active != was_active:
                target_user.save(update_fields=['is_active'])
                if not target_user.is_active:
                    revoke_all_tokens_for_user(target_user)

                action_code = 'USER_REACTIVATED' if target_user.is_active else 'USER_DEACTIVATED'
                reason = request.data.get('reason') or f'Status updated to {new_status} by Super Admin'
                AuditLog.objects.create(
                    actor=actor,
                    resource_type='User',
                    resource_id=str(target_user.id),
                    action=action_code,
                    details={
                        'message': f"{target_user.email}: {reason}",
                        'previous_active': was_active,
                        'new_active': target_user.is_active,
                    },
                    ip_address=ip_addr,
                )

        first_name = request.data.get('firstName')
        last_name = request.data.get('lastName')
        new_email = request.data.get('email')
        new_phone = request.data.get('phone')
        updated_fields = []

        if first_name is not None:
            cleaned_first = str(first_name).strip()
            if not cleaned_first:
                raise ValidationError({'firstName': 'First name cannot be empty.'})
            if cleaned_first != target_user.first_name:
                target_user.first_name = cleaned_first
                updated_fields.append('first_name')

        if last_name is not None:
            cleaned_last = str(last_name).strip()
            if cleaned_last != target_user.last_name:
                target_user.last_name = cleaned_last
                updated_fields.append('last_name')

        if new_email is not None:
            cleaned_email = str(new_email).strip().lower()
            try:
                validate_email(cleaned_email)
            except DjangoValidationError:
                raise ValidationError({'email': 'Please enter a valid email address.'})
            if cleaned_email != target_user.email.lower():
                if User.objects.filter(email__iexact=cleaned_email).exclude(pk=target_user.pk).exists():
                    raise ValidationError({'email': 'An account with this email address already exists.'})
                target_user.email = cleaned_email
                updated_fields.append('email')
                candidate_username = cleaned_email[:150]
                if not User.objects.filter(username=candidate_username).exclude(pk=target_user.pk).exists():
                    target_user.username = candidate_username
                    updated_fields.append('username')

        if new_phone is not None:
            cleaned_phone = str(new_phone).strip()
            if cleaned_phone != target_user.phone:
                target_user.phone = cleaned_phone
                updated_fields.append('phone')

        if updated_fields:
            target_user.save(update_fields=updated_fields)
            AuditLog.objects.create(
                actor=actor,
                resource_type='User',
                resource_id=str(target_user.id),
                action='USER_UPDATED',
                details={'message': f"Updated {', '.join(updated_fields)} for {target_user.email}"},
                ip_address=ip_addr,
            )

        if 'isPremium' in request.data:
            new_premium = bool(request.data.get('isPremium'))
            if target_user.personal_premium_override != new_premium:
                target_user.personal_premium_override = new_premium
                target_user.save(update_fields=['personal_premium_override'])
                AuditLog.objects.create(
                    actor=actor,
                    resource_type='User',
                    resource_id=str(target_user.id),
                    action='USER_SUBSCRIPTION_UPDATED',
                    details={
                        'message': (
                            f"Personal Pro granted to {target_user.email}"
                            if new_premium
                            else f"Personal Pro cancelled for {target_user.email}"
                        ),
                        'is_premium': new_premium,
                    },
                    ip_address=ip_addr,
                )

        membership_id = request.data.get('membershipId')
        membership_status = request.data.get('membershipStatus')
        membership_role = request.data.get('membershipRole')
        if membership_id:
            try:
                mem = GymMembership.objects.select_related('gym').get(id=membership_id, user=target_user)
            except (GymMembership.DoesNotExist, ValueError):
                raise NotFound('Gym membership not found for user.')

            mem_updates = []
            update_fields = []
            if membership_status and membership_status != mem.status:
                if membership_status not in ('ACTIVE', 'SUSPENDED', 'INACTIVE', 'REMOVED'):
                    raise ValidationError({'membershipStatus': 'Invalid membership status.'})
                mem.status = membership_status
                update_fields.append('status')
                mem_updates.append(f'status={membership_status}')
                if membership_status == 'SUSPENDED':
                    mem.suspended_at = timezone.now()
                    update_fields.append('suspended_at')
                elif membership_status == 'ACTIVE':
                    mem.suspended_at = None
                    mem.ended_at = None
                    update_fields.extend(['suspended_at', 'ended_at'])
            if membership_role and membership_role != mem.role:
                if membership_role not in ('OWNER', 'TRAINER', 'MEMBER'):
                    raise ValidationError({'membershipRole': 'Invalid membership role.'})
                mem.role = membership_role
                update_fields.append('role')
                mem_updates.append(f'role={membership_role}')

            if update_fields:
                if mem.role == 'OWNER' and mem.status == 'ACTIVE':
                    other_owner = GymMembership.objects.filter(
                        gym=mem.gym, role='OWNER', status='ACTIVE'
                    ).exclude(pk=mem.pk).exists()
                    if other_owner:
                        raise Conflict('This gym already has an active owner.')
                mem.updated_by = actor
                update_fields.append('updated_by')
                mem.save(update_fields=update_fields)
                if mem.status == 'SUSPENDED':
                    TrainerClientAssignment.objects.filter(
                        Q(trainer_membership=mem) | Q(client_membership=mem),
                        is_active=True,
                    ).update(is_active=False)

                action_label = (
                    'MEMBER_SUSPENDED'
                    if membership_status == 'SUSPENDED'
                    else ('MEMBER_REACTIVATED' if membership_status == 'ACTIVE' else 'MEMBERSHIP_UPDATED')
                )
                AuditLog.objects.create(
                    actor=actor,
                    gym=mem.gym,
                    resource_type='GymMembership',
                    resource_id=str(mem.id),
                    action=action_label,
                    details={'message': f"Membership at {mem.gym.name} updated: {', '.join(mem_updates)}"},
                    ip_address=ip_addr,
                )
                sync_platform_role(target_user)

        role_input = request.data.get('role')
        if role_input:
            new_role_code = ROLE_INPUT_TO_CODE.get(str(role_input).strip())
            if not new_role_code:
                raise ValidationError({'role': f'Invalid platform role "{role_input}".'})
            if target_user.id == actor.id and new_role_code != Role.SUPER_ADMIN:
                raise ValidationError('You cannot remove your own Super Admin role.')

            previous_role = 'SUPER_ADMIN' if target_user.is_super_admin else (
                target_user.role.name if target_user.role else Role.USER
            )
            if new_role_code != previous_role:
                target_user.role, _ = Role.objects.get_or_create(name=new_role_code)
                role_update_fields = ['role']
                if new_role_code != Role.SUPER_ADMIN and target_user.is_superuser:
                    target_user.is_superuser = False
                    role_update_fields.append('is_superuser')
                target_user.save(update_fields=role_update_fields)
                AuditLog.objects.create(
                    actor=actor,
                    resource_type='User',
                    resource_id=str(target_user.id),
                    action='USER_ROLE_UPDATED',
                    details={'message': f"Platform role for {target_user.email} changed from {previous_role} to {new_role_code}"},
                    ip_address=ip_addr,
                )

        refreshed = _get_target_user_or_404(target_user.pk)
        return Response(build_user_detail_payload(refreshed))


class AdminUserAssignGymView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    @transaction.atomic
    def post(self, request, pk):
        target_user = _get_target_user_or_404(pk)
        gym_id = request.data.get('gymId')
        role = str(request.data.get('role', 'MEMBER')).upper()

        if not gym_id:
            raise ValidationError({'gymId': 'Please select a gym.'})
        if role not in ('OWNER', 'TRAINER', 'MEMBER'):
            raise ValidationError({'role': 'Invalid membership role.'})

        try:
            gym = Gym.objects.get(pk=gym_id)
        except (Gym.DoesNotExist, ValueError):
            raise NotFound('Gym not found.')

        if role == 'OWNER':
            other_owner = GymMembership.objects.filter(
                gym=gym, role='OWNER', status='ACTIVE'
            ).exclude(user=target_user).exists()
            if other_owner:
                raise Conflict('This gym already has an active owner.')

        existing = GymMembership.objects.filter(gym=gym, user=target_user).first()
        if existing:
            if existing.status == 'ACTIVE':
                raise Conflict(f'{target_user.email} already has an active membership at {gym.name}.')
            existing.role = role
            existing.status = 'ACTIVE'
            existing.join_method = 'ADMIN_ASSIGNMENT'
            existing.suspended_at = None
            existing.ended_at = None
            existing.updated_by = request.user
            existing.save()
            membership = existing
        else:
            try:
                membership = GymMembership.objects.create(
                    user=target_user,
                    gym=gym,
                    role=role,
                    status='ACTIVE',
                    join_method='ADMIN_ASSIGNMENT',
                    created_by=request.user,
                    updated_by=request.user,
                )
            except IntegrityError:
                raise Conflict('Could not assign gym membership due to conflicting active owner.')

        if not target_user.is_super_admin and (not target_user.role_id or target_user.role.name == Role.USER):
            if role == 'OWNER':
                target_user.role, _ = Role.objects.get_or_create(name=Role.GYM_OWNER)
                target_user.save(update_fields=['role'])
            elif role == 'TRAINER':
                target_user.role, _ = Role.objects.get_or_create(name=Role.TRAINER)
                target_user.save(update_fields=['role'])

        AuditLog.objects.create(
            actor=request.user,
            gym=gym,
            resource_type='GymMembership',
            resource_id=str(membership.id),
            action='MEMBERSHIP_ASSIGNED',
            details={'message': f"Linked {target_user.email} to {gym.name} as {role}"},
            ip_address=get_client_ip(request),
        )

        refreshed = _get_target_user_or_404(target_user.pk)
        return Response(build_user_detail_payload(refreshed), status=status.HTTP_201_CREATED)


class AdminUserRevokeSessionsView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def post(self, request, pk):
        target_user = _get_target_user_or_404(pk)
        active_count = (
            OutstandingToken.objects.filter(user=target_user, expires_at__gt=timezone.now())
            .exclude(blacklistedtoken__isnull=False)
            .count()
        )
        revoke_all_tokens_for_user(target_user)
        AuditLog.objects.create(
            actor=request.user,
            resource_type='User',
            resource_id=str(target_user.id),
            action='USER_SESSIONS_REVOKED',
            details={'message': f"Revoked {active_count} active session(s) for {target_user.email}"},
            ip_address=get_client_ip(request),
        )
        refreshed = _get_target_user_or_404(target_user.pk)
        return Response({
            'revokedCount': active_count,
            'message': f"All active sessions terminated for {target_user.email}.",
            'user': build_user_detail_payload(refreshed),
        })


class AdminUserSendPasswordResetView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def post(self, request, pk):
        target_user = _get_target_user_or_404(pk)
        if not target_user.is_active:
            raise ValidationError('Cannot send password reset for an inactive user account.')
        now = timezone.now()
        code = f'{secrets.randbelow(1_000_000):06d}'
        target_user.password_reset_codes.filter(used=False).update(used=True)
        PasswordResetCode.objects.create(
            user=target_user,
            code_hash=make_password(code),
            expires_at=now + RESET_CODE_TTL,
        )
        send_mail(
            subject='Your FitLog password reset code',
            message=(
                f'Your FitLog reset code is {code}.\n\n'
                'It expires in 15 minutes. An administrator initiated this password reset for your account.'
            ),
            from_email=None,
            recipient_list=[target_user.email],
            fail_silently=True,
        )
        AuditLog.objects.create(
            actor=request.user,
            resource_type='User',
            resource_id=str(target_user.id),
            action='USER_PASSWORD_RESET_SENT',
            details={'message': f"Password reset code dispatched to {target_user.email}"},
            ip_address=get_client_ip(request),
        )
        refreshed = _get_target_user_or_404(target_user.pk)
        return Response({
            'message': f"Password reset instructions sent to {target_user.email}.",
            'user': build_user_detail_payload(refreshed),
        })


class AdminRoleListView(APIView):
    """Returns the 4 platform-wide roles (users_role table)."""
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        return Response([
            {'label': 'Super Admin', 'value': 'Super Admin', 'code': 'SUPER_ADMIN', 'source': 'users_role'},
            {'label': 'Gym Owner', 'value': 'Gym Owner', 'code': 'GYM_OWNER', 'source': 'users_role'},
            {'label': 'Trainer', 'value': 'Trainer', 'code': 'TRAINER', 'source': 'users_role'},
            {'label': 'Member', 'value': 'Member', 'code': 'USER', 'source': 'users_role'},
        ])
