import datetime
from django.db.models import Q
from django.utils import timezone
from rest_framework import permissions
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from core.models import AuditLog
from core.permissions import IsSuperAdmin
from core.utils import user_display_name
from memberships.models import GymMembership
from nutrition.models import MealEntry
from progress.models import PersonalRecord, WeightEntry
from users.models import Role, User
from users.services import sync_platform_role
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


def resolve_user_role_display(user, primary_membership):
    if (user.role and user.role.name == Role.SUPER_ADMIN) or user.is_superuser:
        return 'Super Admin', 'SUPER_ADMIN'
    if user.role and user.role.name in PLATFORM_ROLE_LABELS:
        return PLATFORM_ROLE_LABELS[user.role.name], user.role.name
    if primary_membership:
        return MEMBERSHIP_ROLE_LABELS.get(primary_membership.role, 'Member'), primary_membership.role
    return 'Member', (user.role.name if user.role else 'USER')


class AdminUserListView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        users_qs = User.objects.all().prefetch_related('memberships__gym', 'role').order_by('-date_joined')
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
                'isPremium': bool(u.is_superuser or (membership and membership.status == 'ACTIVE')),
                'status': 'Active' if u.is_active else 'Inactive',
                'joinedDate': u.date_joined.strftime('%b %d, %Y'),
                'avatarUrl': u.avatar_url or '',
                'phone': u.phone or '',
            })
        return Response(data)


class AdminUserDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request, pk):
        try:
            target_user = User.objects.select_related('role', 'profile').prefetch_related('memberships__gym').get(pk=pk)
        except (User.DoesNotExist, ValueError):
            raise NotFound('User not found')

        all_memberships = list(target_user.memberships.all())
        primary_membership = next((m for m in all_memberships if m.status == 'ACTIVE'), None) or (
            all_memberships[0] if all_memberships else None
        )
        platform_role, db_role = resolve_user_role_display(target_user, primary_membership)

        role_label_map = {'OWNER': 'Gym Owner', 'TRAINER': 'Trainer / Coach', 'MEMBER': 'Gym Member'}
        status_label_map = {'ACTIVE': 'Active', 'INACTIVE': 'Inactive', 'SUSPENDED': 'Suspended'}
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
                'ipAddress': None,
                'location': None,
                'status': 'Active Session' if is_valid else 'Expired / Logged Out',
                'isValid': is_valid,
            })

        is_premium = bool(
            target_user.is_superuser
            or (primary_membership and primary_membership.status == 'ACTIVE')
            or (active_program and active_program.active)
        )

        plan_name = 'Not subscribed'
        tier = 'Free'
        billing_cycle = '—'
        renewal_date = '—'
        invoices = []

        if active_program:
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
        elif target_user.is_superuser:
            plan_name = 'Platform Admin'
            tier = 'Admin'

        db_audit_logs = AuditLog.objects.filter(
            Q(resource_type='User', resource_id=str(target_user.id))
            | Q(actor=target_user)
            | Q(details__icontains=target_user.email)
        ).select_related('actor').order_by('-created_at')[:25]

        audit_history = []
        for al in db_audit_logs:
            detail_val = al.details
            msg = detail_val.get('message', str(detail_val)) if isinstance(detail_val, dict) else str(detail_val)
            audit_history.append({
                'id': str(al.id),
                'timestamp': al.created_at.strftime('%b %d, %Y, %I:%M %p'),
                'adminName': al.actor.get_full_name() if al.actor else 'Super Admin',
                'adminEmail': al.actor.email if al.actor else 'admin@fitlog.app',
                'action': al.get_action_display() if hasattr(al, 'get_action_display') else al.action,
                'details': msg,
                'ipAddress': al.ip_address,
            })

        return Response({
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
        })

    def patch(self, request, pk):
        try:
            target_user = User.objects.get(pk=pk)
        except (User.DoesNotExist, ValueError):
            raise NotFound('User not found')

        actor = request.user if request.user.is_authenticated else None

        new_status = request.data.get('status')
        if new_status:
            was_active = target_user.is_active
            if new_status == 'Active':
                target_user.is_active = True
            elif new_status in ('Inactive', 'Suspended'):
                target_user.is_active = False
            target_user.save(update_fields=['is_active'])

            action_name = 'Reactivate user' if target_user.is_active else 'Deactivate user account'
            reason = request.data.get('reason', f'Status updated to {new_status} by Super Admin')
            AuditLog.objects.create(
                actor=actor,
                resource_type='User',
                resource_id=str(target_user.id),
                action=action_name[:50],
                details={'message': f"{target_user.email}: {reason}", 'previous_active': was_active, 'new_active': target_user.is_active},
                ip_address=request.META.get('REMOTE_ADDR'),
            )

        first_name = request.data.get('firstName')
        last_name = request.data.get('lastName')
        new_email = request.data.get('email')
        new_phone = request.data.get('phone')
        updated_fields = []
        if first_name is not None and first_name != target_user.first_name:
            target_user.first_name = first_name
            updated_fields.append('first_name')
        if last_name is not None and last_name != target_user.last_name:
            target_user.last_name = last_name
            updated_fields.append('last_name')
        if new_email and new_email != target_user.email:
            target_user.email = new_email
            target_user.username = new_email
            updated_fields.extend(['email', 'username'])
        if new_phone is not None and new_phone != target_user.phone:
            target_user.phone = new_phone
            updated_fields.append('phone')

        if updated_fields:
            target_user.save(update_fields=updated_fields)
            AuditLog.objects.create(
                actor=actor,
                resource_type='User',
                resource_id=str(target_user.id),
                action='Edit user details',
                details={'message': f"Updated {', '.join(updated_fields)} for {target_user.email}"},
                ip_address=request.META.get('REMOTE_ADDR'),
            )

        membership_id = request.data.get('membershipId')
        membership_status = request.data.get('membershipStatus')
        membership_role = request.data.get('membershipRole')
        if membership_id:
            try:
                mem = GymMembership.objects.get(id=membership_id, user=target_user)
                mem_updates = []
                if membership_status and membership_status != mem.status:
                    mem.status = membership_status
                    mem_updates.append(f'status={membership_status}')
                if membership_role and membership_role != mem.role:
                    mem.role = membership_role
                    mem_updates.append(f'role={membership_role}')
                if mem_updates:
                    mem.save()
                    action_label = 'MEMBER_SUSPENDED' if membership_status == 'SUSPENDED' else 'Update gym membership'
                    AuditLog.objects.create(
                        actor=actor,
                        gym=mem.gym,
                        resource_type='GymMembership',
                        resource_id=str(mem.id),
                        action=action_label[:50],
                        details={'message': f"Membership at {mem.gym.name} updated: {', '.join(mem_updates)}"},
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
                    sync_platform_role(target_user)
            except GymMembership.DoesNotExist:
                raise NotFound('Gym membership not found for user.')

        role_label = request.data.get('role')
        if role_label:
            label_to_code = {'Member': Role.USER, 'Trainer': Role.TRAINER, 'Gym Owner': Role.GYM_OWNER}
            new_role_code = label_to_code.get(role_label)
            if new_role_code:
                previous_role = target_user.role.name if target_user.role else Role.USER
                if new_role_code != previous_role:
                    target_user.role, _ = Role.objects.get_or_create(name=new_role_code)
                    target_user.save(update_fields=['role'])
                    AuditLog.objects.create(
                        actor=actor,
                        resource_type='User',
                        resource_id=str(target_user.id),
                        action='Update platform role',
                        details={'message': f"Platform role for {target_user.email} changed from {previous_role} to {new_role_code}"},
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )

        return Response({
            'success': True,
            'id': str(target_user.id),
            'status': 'Active' if target_user.is_active else 'Inactive',
            'name': user_display_name(target_user) or target_user.email.split('@')[0],
            'email': target_user.email,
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
