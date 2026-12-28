from datetime import timedelta
import uuid

from django.db import transaction
from django.db.models import Count, OuterRef, Exists, ProtectedError, Q
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.exceptions import Conflict
from core.models import AuditLog, PlatformPlan, PlatformSettings
from core.permissions import IsSuperAdmin
from core.utils import user_display_name
from exercises.models import EquipmentType, Exercise, MuscleGroup
from gyms.models import Gym, GymBranch
from memberships.models import GymMembership
from nutrition.models import Food, MealEntry
from progress.models import PersonalRecord
from users.admin_views import get_client_ip, resolve_is_premium
from users.models import Role, User
from users.services import sync_platform_role
from workouts.models import JourneyProgram, ProgramDayExerciseSwap, RoutineExercise, WorkoutExercise, WorkoutSession

GYM_STATUS_TO_CODE = {
    'Active': 'ACTIVE',
    'ACTIVE': 'ACTIVE',
    'Trial': 'TRIAL',
    'TRIAL': 'TRIAL',
    'Past due': 'PAST_DUE',
    'PAST_DUE': 'PAST_DUE',
    'Suspended': 'SUSPENDED',
    'SUSPENDED': 'SUSPENDED',
}
GYM_STATUS_TO_LABEL = {
    'ACTIVE': 'Active',
    'TRIAL': 'Trial',
    'PAST_DUE': 'Past due',
    'SUSPENDED': 'Suspended',
}
GYM_PLAN_TO_CODE = {
    'Starter': 'STARTER',
    'STARTER': 'STARTER',
    'Growth': 'GROWTH',
    'GROWTH': 'GROWTH',
    'Pro': 'PRO',
    'PRO': 'PRO',
}
GYM_PLAN_TO_LABEL = {
    'STARTER': 'Starter',
    'GROWTH': 'Growth',
    'PRO': 'Pro',
}
DEFAULT_PLAN_PRICES = {
    'STARTER': 0,
    'GROWTH': 2999,
    'PRO': 5999,
}


def _plan_price_lookup():
    prices = dict(DEFAULT_PLAN_PRICES)
    for plan in PlatformPlan.objects.all():
        prices[plan.code.upper()] = plan.price_monthly
        prices[plan.name.upper()] = plan.price_monthly
    return prices


def _serialize_gym(gym, plan_prices=None):
    if plan_prices is None:
        plan_prices = _plan_price_lookup()
    all_memberships = list(gym.memberships.all())
    owner_mem = next(
        (m for m in all_memberships if m.role == 'OWNER' and m.status == 'ACTIVE'),
        None,
    ) or next((m for m in all_memberships if m.role == 'OWNER'), None)
    active_members_count = sum(1 for m in all_memberships if m.status == 'ACTIVE')
    trainers_count = sum(1 for m in all_memberships if m.role == 'TRAINER' and m.status == 'ACTIVE')
    branches = list(gym.branches.all())

    plan_code = gym.plan or 'STARTER'
    amount_monthly = gym.monthly_price_inr
    if amount_monthly == 0 and plan_code != 'STARTER':
        amount_monthly = plan_prices.get(plan_code, 0)

    next_renewal_dt = gym.next_renewal or (gym.created_at.date() + timedelta(days=30))

    return {
        'id': str(gym.id),
        'name': gym.name,
        'slug': gym.slug,
        'city': gym.city or '—',
        'ownerName': (user_display_name(owner_mem.user) if owner_mem and owner_mem.user else 'Unassigned'),
        'ownerEmail': (owner_mem.user.email if owner_mem and owner_mem.user else ''),
        'plan': GYM_PLAN_TO_LABEL.get(plan_code, plan_code.title()),
        'planCode': plan_code,
        'membersCount': active_members_count,
        'trainersCount': trainers_count,
        'branchesCount': len(branches),
        'status': GYM_STATUS_TO_LABEL.get(gym.status, 'Active'),
        'statusCode': gym.status,
        'nextRenewal': next_renewal_dt.strftime('%b %d, %Y'),
        'nextRenewalIso': next_renewal_dt.isoformat(),
        'amountMonthly': amount_monthly,
        'billingCycle': gym.billing_cycle or 'Monthly',
        'address': gym.address or '',
        'phone': gym.phone or '',
        'email': gym.email or '',
        'allowOpenJoin': gym.allow_open_join,
        'createdAt': gym.created_at.strftime('%b %d, %Y'),
        'branches': [
            {
                'id': str(b.id),
                'name': b.name,
                'city': b.city,
                'address': b.address,
                'isMain': b.is_main,
                'isActive': b.is_active,
            }
            for b in branches
        ],
    }


def _serialize_plan(plan):
    return {
        'id': str(plan.id),
        'code': plan.code,
        'name': plan.name,
        'priceMonthly': plan.price_monthly,
        'subtitle': plan.subtitle,
        'popular': plan.popular,
        'features': plan.features or [],
        'unsupportedFeatures': plan.unsupported_features or [],
        'maxMembers': 'Unlimited' if plan.max_members is None else plan.max_members,
        'maxBranches': 'Unlimited' if plan.max_branches is None else plan.max_branches,
        'supportTier': plan.support_tier,
        'brandingTier': plan.branding_tier,
        'customIntegrations': plan.custom_integrations,
    }


def _serialize_exercise(ex):
    muscle_name = ex.primary_muscle.name if ex.primary_muscle_id else 'General'
    muscle_slug = ex.primary_muscle.slug if ex.primary_muscle_id else ''
    category = 'Cardio' if muscle_slug == 'cardio' else 'Strength'
    return {
        'id': str(ex.id),
        'name': ex.name,
        'slug': ex.slug,
        'category': category,
        'muscleGroup': muscle_name,
        'primaryMuscleId': str(ex.primary_muscle_id),
        'primaryMuscleSlug': muscle_slug,
        'equipment': ex.equipment.name if ex.equipment_id else 'Other',
        'equipmentId': str(ex.equipment_id),
        'instructions': ex.instructions or '',
        'videoUrl': ex.video_url or '',
        'metValue': ex.met_value,
        'status': 'Active',
    }


def _serialize_food(food):
    return {
        'id': str(food.id),
        'name': food.name,
        'servingLabel': food.serving_label,
        'servingGrams': food.serving_grams,
        'calories': food.calories,
        'proteinG': food.protein_g,
        'carbsG': food.carbs_g,
        'fatG': food.fat_g,
        'status': 'Active',
    }


def _serialize_audit_log(al):
    detail_val = al.details
    if isinstance(detail_val, dict):
        msg = detail_val.get('message') or ', '.join(f'{k}: {v}' for k, v in detail_val.items())
    else:
        msg = str(detail_val)
    return {
        'id': str(al.id),
        'timestamp': al.created_at.strftime('%b %d, %Y %H:%M'),
        'createdAtIso': al.created_at.isoformat(),
        'adminName': user_display_name(al.actor) if al.actor else 'System',
        'adminEmail': al.actor.email if al.actor else '—',
        'action': al.get_action_display() if hasattr(al, 'get_action_display') else al.action,
        'actionCode': al.action,
        'details': msg or al.action,
        'ipAddress': al.ip_address or '—',
        'resourceType': al.resource_type,
        'resourceId': al.resource_id,
        'gymName': al.gym.name if al.gym else None,
        'rawPayload': detail_val if isinstance(detail_val, dict) else {'raw': msg},
    }


def _serialize_settings(s):
    return {
        'platformName': s.platform_name,
        'supportEmail': s.support_email,
        'defaultCurrency': s.default_currency,
        'timezone': s.timezone,
        'maintenanceMode': s.maintenance_mode,
        'allowRegistrations': s.allow_registrations,
        'enforceMFA': s.enforce_mfa,
        'sessionTimeoutMinutes': s.session_timeout_minutes,
        'brandPrimaryColor': s.brand_primary_color,
        'emailFromName': s.email_from_name,
        'razorpayWebhookUrl': s.razorpay_webhook_url,
    }


def _unique_gym_slug(name):
    base_slug = slugify(name)[:140] or 'gym'
    slug = base_slug
    counter = 1
    while Gym.objects.filter(slug=slug).exists():
        slug = f'{base_slug}-{counter}'
        counter += 1
    return slug


def _unique_global_exercise_slug(name, exclude_pk=None):
    base_slug = slugify(name)[:140] or 'exercise'
    slug = base_slug
    counter = 1
    qs = Exercise.objects.filter(gym__isnull=True)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    while qs.filter(slug=slug).exists():
        slug = f'{base_slug}-{counter}'
        counter += 1
    return slug


class AdminOverviewView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        range_param = request.query_params.get('range', '30d')
        days_map = {'7d': 7, '30d': 30, '90d': 90, '1y': 365}
        days = days_map.get(range_param, 30)
        now = timezone.now()
        since = now - timedelta(days=days)

        plan_prices = _plan_price_lookup()
        gyms = list(Gym.objects.prefetch_related('memberships').all())
        active_gyms = [g for g in gyms if g.status == 'ACTIVE']
        trial_gyms = [g for g in gyms if g.status == 'TRIAL']
        suspended_gyms = [g for g in gyms if g.status == 'SUSPENDED']

        mrr = 0
        plan_counts = {'Starter': 0, 'Growth': 0, 'Pro': 0}
        for g in gyms:
            label = GYM_PLAN_TO_LABEL.get(g.plan, 'Starter')
            plan_counts[label] = plan_counts.get(label, 0) + 1
            if g.status == 'ACTIVE':
                price = g.monthly_price_inr
                if price == 0 and g.plan != 'STARTER':
                    price = plan_prices.get(g.plan, 0)
                mrr += price

        active_program_exists = JourneyProgram.objects.filter(user=OuterRef('pk'), active=True)
        users_qs = (
            User.objects.all()
            .select_related('role')
            .prefetch_related('memberships')
            .annotate(has_active_program=Exists(active_program_exists))
        )
        total_users = 0
        active_users = 0
        premium_users = 0
        new_users_in_range = 0
        for u in users_qs:
            total_users += 1
            if u.is_active:
                active_users += 1
            if u.date_joined >= since:
                new_users_in_range += 1
            mems = list(u.memberships.all())
            primary_mem = next((m for m in mems if m.status == 'ACTIVE'), None) or (mems[0] if mems else None)
            if resolve_is_premium(u, primary_mem, bool(u.has_active_program)):
                premium_users += 1

        new_gyms_in_range = sum(1 for g in gyms if g.created_at >= since)
        workouts_in_range = WorkoutSession.objects.filter(started_at__gte=since).count()
        total_workouts = WorkoutSession.objects.count()
        total_meals = MealEntry.objects.count()
        total_exercises = Exercise.objects.filter(gym__isnull=True, created_by__isnull=True).count()
        total_foods = Food.objects.filter(owner__isnull=True).count()

        # Build bucketed growth series (7 points across selected range)
        buckets = 7
        step_days = max(1, days // buckets)
        series = []
        for idx in range(buckets):
            bucket_end = now - timedelta(days=(buckets - 1 - idx) * step_days)
            bucket_start = bucket_end - timedelta(days=step_days)
            u_count = User.objects.filter(date_joined__lte=bucket_end).count()
            g_count = Gym.objects.filter(created_at__lte=bucket_end).count()
            w_count = WorkoutSession.objects.filter(started_at__gt=bucket_start, started_at__lte=bucket_end).count()
            series.append({
                'label': bucket_end.strftime('%b %d'),
                'users': u_count,
                'gyms': g_count,
                'workouts': w_count,
            })

        recent_logs = AuditLog.objects.select_related('actor', 'gym').order_by('-created_at')[:8]

        return Response({
            'range': range_param,
            'kpis': {
                'mrr': mrr,
                'arr': mrr * 12,
                'activeGyms': len(active_gyms),
                'totalGyms': len(gyms),
                'trialGyms': len(trial_gyms),
                'suspendedGyms': len(suspended_gyms),
                'totalUsers': total_users,
                'activeUsers': active_users,
                'premiumUsers': premium_users,
                'freeUsers': max(0, total_users - premium_users),
                'newUsersInRange': new_users_in_range,
                'newGymsInRange': new_gyms_in_range,
                'workoutsInRange': workouts_in_range,
                'totalWorkouts': total_workouts,
                'totalMeals': total_meals,
                'totalExercises': total_exercises,
                'totalFoods': total_foods,
            },
            'planDistribution': [
                {'name': 'Starter', 'count': plan_counts.get('Starter', 0), 'color': '#0284C7'},
                {'name': 'Growth', 'count': plan_counts.get('Growth', 0), 'color': '#10B981'},
                {'name': 'Pro', 'count': plan_counts.get('Pro', 0), 'color': '#7C3AED'},
            ],
            'growthSeries': series,
            'recentActivity': [_serialize_audit_log(al) for al in recent_logs],
        })


class AdminGymListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        plan_prices = _plan_price_lookup()
        gyms = Gym.objects.prefetch_related('memberships__user', 'branches').order_by('-created_at')
        return Response([_serialize_gym(g, plan_prices) for g in gyms])

    @transaction.atomic
    def post(self, request):
        name = str(request.data.get('name', '')).strip()
        if not name:
            raise ValidationError({'name': 'Gym name is required.'})

        city = str(request.data.get('city', '')).strip()
        address = str(request.data.get('address', '')).strip()
        phone = str(request.data.get('phone', '')).strip()
        email = str(request.data.get('email', '')).strip()
        owner_email = str(request.data.get('ownerEmail', '')).strip().lower()

        plan_input = str(request.data.get('plan', 'Starter')).strip()
        plan_code = GYM_PLAN_TO_CODE.get(plan_input, 'STARTER')
        status_input = str(request.data.get('status', 'Active')).strip()
        status_code = GYM_STATUS_TO_CODE.get(status_input, 'ACTIVE')

        plan_prices = _plan_price_lookup()
        amount_monthly = request.data.get('amountMonthly')
        if amount_monthly is None:
            amount_monthly = plan_prices.get(plan_code, 0)

        owner_user = None
        if owner_email:
            owner_user = User.objects.filter(email__iexact=owner_email).first()
            if not owner_user:
                raise ValidationError({'ownerEmail': f'No user account found with email "{owner_email}".'})

        gym = Gym.objects.create(
            name=name,
            slug=_unique_gym_slug(name),
            city=city,
            address=address,
            phone=phone,
            email=email or owner_email,
            status=status_code,
            plan=plan_code,
            monthly_price_inr=int(amount_monthly or 0),
            billing_cycle=str(request.data.get('billingCycle') or 'Monthly'),
            next_renewal=timezone.localdate() + timedelta(days=30),
        )

        if address or city:
            GymBranch.objects.create(
                gym=gym,
                name='Main Branch',
                address=address or city,
                city=city,
                phone=phone,
                email=email or owner_email,
                is_main=True,
                is_active=True,
            )

        if owner_user:
            GymMembership.objects.create(
                user=owner_user,
                gym=gym,
                role='OWNER',
                status='ACTIVE',
                join_method='ADMIN_ASSIGNMENT',
                created_by=request.user,
                updated_by=request.user,
            )
            if not owner_user.is_super_admin and (not owner_user.role_id or owner_user.role.name == Role.USER):
                owner_user.role, _ = Role.objects.get_or_create(name=Role.GYM_OWNER)
                owner_user.save(update_fields=['role'])

        AuditLog.objects.create(
            actor=request.user,
            gym=gym,
            resource_type='Gym',
            resource_id=str(gym.id),
            action='GYM_CREATED',
            details={'message': f"Created gym '{gym.name}' ({GYM_PLAN_TO_LABEL.get(plan_code, plan_code)})"},
            ip_address=get_client_ip(request),
        )

        gym = Gym.objects.prefetch_related('memberships__user', 'branches').get(pk=gym.pk)
        return Response(_serialize_gym(gym, plan_prices), status=status.HTTP_201_CREATED)


class AdminGymDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def _get_gym(self, pk):
        try:
            return Gym.objects.prefetch_related('memberships__user', 'branches').get(pk=pk)
        except (Gym.DoesNotExist, ValueError):
            raise NotFound('Gym not found.')

    def get(self, request, pk):
        gym = self._get_gym(pk)
        return Response(_serialize_gym(gym))

    @transaction.atomic
    def patch(self, request, pk):
        gym = self._get_gym(pk)
        plan_prices = _plan_price_lookup()
        updated_fields = []
        action_code = 'GYM_UPDATED'

        for req_key, model_field in (
            ('name', 'name'),
            ('city', 'city'),
            ('address', 'address'),
            ('phone', 'phone'),
            ('email', 'email'),
            ('billingCycle', 'billing_cycle'),
        ):
            if req_key in request.data and request.data[req_key] is not None:
                val = str(request.data[req_key]).strip()
                if model_field == 'name' and not val:
                    raise ValidationError({'name': 'Gym name cannot be empty.'})
                if getattr(gym, model_field) != val:
                    setattr(gym, model_field, val)
                    updated_fields.append(model_field)

        if 'status' in request.data and request.data['status']:
            new_status = GYM_STATUS_TO_CODE.get(str(request.data['status']).strip())
            if not new_status:
                raise ValidationError({'status': 'Invalid gym status.'})
            if new_status != gym.status:
                gym.status = new_status
                updated_fields.append('status')
                if new_status == 'SUSPENDED':
                    action_code = 'GYM_SUSPENDED'
                elif new_status == 'ACTIVE':
                    action_code = 'GYM_REACTIVATED'

        if 'plan' in request.data and request.data['plan']:
            new_plan = GYM_PLAN_TO_CODE.get(str(request.data['plan']).strip())
            if not new_plan:
                raise ValidationError({'plan': 'Invalid gym plan.'})
            if new_plan != gym.plan:
                gym.plan = new_plan
                updated_fields.append('plan')
                if 'amountMonthly' not in request.data:
                    gym.monthly_price_inr = plan_prices.get(new_plan, 0)
                    updated_fields.append('monthly_price_inr')

        if 'amountMonthly' in request.data and request.data['amountMonthly'] is not None:
            gym.monthly_price_inr = max(0, int(request.data['amountMonthly']))
            updated_fields.append('monthly_price_inr')

        if updated_fields:
            gym.save(update_fields=list(dict.fromkeys(updated_fields)))
            reason = request.data.get('reason')
            msg = f"{gym.name}: {reason}" if reason else f"Updated {gym.name} ({', '.join(updated_fields)})"
            AuditLog.objects.create(
                actor=request.user,
                gym=gym,
                resource_type='Gym',
                resource_id=str(gym.id),
                action=action_code,
                details={'message': msg},
                ip_address=get_client_ip(request),
            )

        gym = self._get_gym(gym.pk)
        return Response(_serialize_gym(gym, plan_prices))

    @transaction.atomic
    def delete(self, request, pk):
        gym = self._get_gym(pk)
        gym_name = gym.name
        gym_id_str = str(gym.id)
        affected_users = list(
            User.objects.filter(
                memberships__gym=gym,
                memberships__role__in=['OWNER', 'TRAINER'],
            ).distinct()
        )
        AuditLog.objects.create(
            actor=request.user,
            gym=None,
            resource_type='Gym',
            resource_id=gym_id_str,
            action='GYM_DELETED',
            details={'message': f"Deleted gym '{gym_name}'"},
            ip_address=get_client_ip(request),
        )
        gym.delete()
        for affected in affected_users:
            sync_platform_role(affected)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminPlanListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        plans = PlatformPlan.objects.filter(is_active=True).order_by('display_order', 'price_monthly')
        return Response([_serialize_plan(p) for p in plans])

    def post(self, request):
        name = str(request.data.get('name', '')).strip()
        if not name:
            raise ValidationError({'name': 'Plan name is required.'})
        code = slugify(name).replace('-', '_') or f'plan_{PlatformPlan.objects.count() + 1}'
        if PlatformPlan.objects.filter(Q(name__iexact=name) | Q(code__iexact=code)).exists():
            raise Conflict(f'A plan named "{name}" already exists.')

        def _parse_limit(val):
            if val in (None, '', 'Unlimited', 'unlimited'):
                return None
            return max(1, int(val))

        plan = PlatformPlan.objects.create(
            code=code,
            name=name,
            price_monthly=max(0, int(request.data.get('priceMonthly', 0) or 0)),
            subtitle=str(request.data.get('subtitle', '')).strip(),
            popular=bool(request.data.get('popular', False)),
            features=list(request.data.get('features') or []),
            unsupported_features=list(request.data.get('unsupportedFeatures') or []),
            max_members=_parse_limit(request.data.get('maxMembers')),
            max_branches=_parse_limit(request.data.get('maxBranches', 1)),
            support_tier=str(request.data.get('supportTier') or 'Standard support'),
            branding_tier=str(request.data.get('brandingTier') or 'FitLog badge'),
            custom_integrations=bool(request.data.get('customIntegrations', False)),
            display_order=PlatformPlan.objects.count() + 1,
        )
        AuditLog.objects.create(
            actor=request.user,
            resource_type='PlatformPlan',
            resource_id=str(plan.id),
            action='PLAN_CREATED',
            details={'message': f"Created plan '{plan.name}' (₹{plan.price_monthly}/mo)"},
            ip_address=get_client_ip(request),
        )
        return Response(_serialize_plan(plan), status=status.HTTP_201_CREATED)


class AdminPlanDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def patch(self, request, pk):
        try:
            plan = PlatformPlan.objects.get(pk=pk)
        except (PlatformPlan.DoesNotExist, ValueError):
            raise NotFound('Plan not found.')

        if 'name' in request.data and str(request.data['name']).strip():
            plan.name = str(request.data['name']).strip()
        if 'subtitle' in request.data:
            plan.subtitle = str(request.data['subtitle'] or '').strip()
        if 'priceMonthly' in request.data and request.data['priceMonthly'] is not None:
            plan.price_monthly = max(0, int(request.data['priceMonthly']))
        if 'popular' in request.data:
            plan.popular = bool(request.data['popular'])
        if 'features' in request.data and isinstance(request.data['features'], list):
            plan.features = request.data['features']
        if 'unsupportedFeatures' in request.data and isinstance(request.data['unsupportedFeatures'], list):
            plan.unsupported_features = request.data['unsupportedFeatures']
        if 'maxMembers' in request.data:
            val = request.data['maxMembers']
            plan.max_members = None if val in (None, '', 'Unlimited', 'unlimited') else max(1, int(val))
        if 'maxBranches' in request.data:
            val = request.data['maxBranches']
            plan.max_branches = None if val in (None, '', 'Unlimited', 'unlimited') else max(1, int(val))
        if 'supportTier' in request.data:
            plan.support_tier = str(request.data['supportTier'] or '').strip()
        if 'brandingTier' in request.data:
            plan.branding_tier = str(request.data['brandingTier'] or '').strip()
        if 'customIntegrations' in request.data:
            plan.custom_integrations = bool(request.data['customIntegrations'])
        plan.save()

        AuditLog.objects.create(
            actor=request.user,
            resource_type='PlatformPlan',
            resource_id=str(plan.id),
            action='PLAN_UPDATED',
            details={'message': f"Updated '{plan.name}' plan (₹{plan.price_monthly}/mo)"},
            ip_address=get_client_ip(request),
        )
        return Response(_serialize_plan(plan))


class AdminExerciseListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        exercises = (
            Exercise.objects.filter(gym__isnull=True, created_by__isnull=True)
            .select_related('primary_muscle', 'equipment')
            .order_by('name')
        )
        return Response([_serialize_exercise(ex) for ex in exercises])

    def _resolve_muscle(self, value):
        if not value:
            return None
        val = str(value).strip()
        try:
            parsed_uuid = uuid.UUID(val)
            match = MuscleGroup.objects.filter(id=parsed_uuid).first()
            if match:
                return match
        except ValueError:
            pass
        return MuscleGroup.objects.filter(Q(slug__iexact=val) | Q(name__iexact=val)).first()

    def _resolve_equipment(self, value):
        if not value:
            return None
        val = str(value).strip()
        try:
            parsed_uuid = uuid.UUID(val)
            match = EquipmentType.objects.filter(id=parsed_uuid).first()
            if match:
                return match
        except ValueError:
            pass
        return EquipmentType.objects.filter(Q(slug__iexact=val) | Q(name__iexact=val)).first()

    def post(self, request):
        name = str(request.data.get('name', '')).strip()
        if not name:
            raise ValidationError({'name': 'Exercise name is required.'})

        muscle = self._resolve_muscle(request.data.get('primaryMuscleId') or request.data.get('muscleGroup'))
        if not muscle:
            raise ValidationError({'muscleGroup': 'Please select a valid muscle group.'})

        equipment = self._resolve_equipment(request.data.get('equipmentId') or request.data.get('equipment'))
        if not equipment:
            raise ValidationError({'equipment': 'Please select a valid equipment type.'})

        met_val = request.data.get('metValue')
        ex = Exercise.objects.create(
            name=name,
            slug=_unique_global_exercise_slug(name),
            gym=None,
            created_by=None,
            primary_muscle=muscle,
            equipment=equipment,
            instructions=str(request.data.get('instructions', '')).strip(),
            video_url=str(request.data.get('videoUrl') or '').strip() or None,
            met_value=float(met_val) if met_val not in (None, '') else None,
        )
        AuditLog.objects.create(
            actor=request.user,
            resource_type='Exercise',
            resource_id=str(ex.id),
            action='EXERCISE_CREATED',
            details={'message': f"Added global exercise '{ex.name}' ({muscle.name})"},
            ip_address=get_client_ip(request),
        )
        return Response(_serialize_exercise(ex), status=status.HTTP_201_CREATED)


class AdminExerciseDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def _get_exercise(self, pk):
        try:
            return Exercise.objects.select_related('primary_muscle', 'equipment').get(
                pk=pk, gym__isnull=True, created_by__isnull=True
            )
        except (Exercise.DoesNotExist, ValueError):
            raise NotFound('Global exercise not found.')

    def patch(self, request, pk):
        ex = self._get_exercise(pk)
        helper = AdminExerciseListCreateView()
        if 'name' in request.data:
            name = str(request.data['name']).strip()
            if not name:
                raise ValidationError({'name': 'Exercise name cannot be empty.'})
            ex.name = name
        if request.data.get('primaryMuscleId') or request.data.get('muscleGroup'):
            muscle = helper._resolve_muscle(request.data.get('primaryMuscleId') or request.data.get('muscleGroup'))
            if not muscle:
                raise ValidationError({'muscleGroup': 'Invalid muscle group.'})
            ex.primary_muscle = muscle
        if request.data.get('equipmentId') or request.data.get('equipment'):
            equipment = helper._resolve_equipment(request.data.get('equipmentId') or request.data.get('equipment'))
            if not equipment:
                raise ValidationError({'equipment': 'Invalid equipment type.'})
            ex.equipment = equipment
        if 'instructions' in request.data:
            ex.instructions = str(request.data['instructions'] or '').strip()
        if 'videoUrl' in request.data:
            ex.video_url = str(request.data['videoUrl'] or '').strip() or None
        if 'metValue' in request.data:
            mv = request.data['metValue']
            ex.met_value = float(mv) if mv not in (None, '') else None
        ex.save()

        AuditLog.objects.create(
            actor=request.user,
            resource_type='Exercise',
            resource_id=str(ex.id),
            action='EXERCISE_UPDATED',
            details={'message': f"Updated global exercise '{ex.name}'"},
            ip_address=get_client_ip(request),
        )
        return Response(_serialize_exercise(ex))

    def delete(self, request, pk):
        ex = self._get_exercise(pk)
        if (
            WorkoutExercise.objects.filter(exercise=ex).exists()
            or RoutineExercise.objects.filter(exercise=ex).exists()
            or PersonalRecord.objects.filter(exercise=ex).exists()
            or ProgramDayExerciseSwap.objects.filter(replacement_exercise=ex).exists()
        ):
            raise Conflict('This exercise is referenced by existing workout logs, routines, or PRs and cannot be deleted.')
        ex_name = ex.name
        ex_id = str(ex.id)
        try:
            ex.delete()
        except ProtectedError:
            raise Conflict('This exercise is referenced by existing workout logs or routines and cannot be deleted.')
        AuditLog.objects.create(
            actor=request.user,
            resource_type='Exercise',
            resource_id=ex_id,
            action='EXERCISE_DELETED',
            details={'message': f"Deleted global exercise '{ex_name}'"},
            ip_address=get_client_ip(request),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminFoodListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        foods = Food.objects.filter(owner__isnull=True).order_by('name')
        return Response([_serialize_food(f) for f in foods])

    def post(self, request):
        name = str(request.data.get('name', '')).strip()
        if not name:
            raise ValidationError({'name': 'Food name is required.'})
        food = Food.objects.create(
            owner=None,
            name=name,
            serving_label=str(request.data.get('servingLabel') or '1 serving').strip(),
            serving_grams=int(request.data['servingGrams']) if request.data.get('servingGrams') not in (None, '') else None,
            calories=max(0, int(request.data.get('calories', 0) or 0)),
            protein_g=max(0.0, float(request.data.get('proteinG', 0) or 0)),
            carbs_g=max(0.0, float(request.data.get('carbsG', 0) or 0)),
            fat_g=max(0.0, float(request.data.get('fatG', 0) or 0)),
        )
        AuditLog.objects.create(
            actor=request.user,
            resource_type='Food',
            resource_id=str(food.id),
            action='FOOD_CREATED',
            details={'message': f"Added global food '{food.name}' ({food.calories} kcal)"},
            ip_address=get_client_ip(request),
        )
        return Response(_serialize_food(food), status=status.HTTP_201_CREATED)


class AdminFoodDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def _get_food(self, pk):
        try:
            return Food.objects.get(pk=pk, owner__isnull=True)
        except (Food.DoesNotExist, ValueError):
            raise NotFound('Global food item not found.')

    def patch(self, request, pk):
        food = self._get_food(pk)
        if 'name' in request.data:
            name = str(request.data['name']).strip()
            if not name:
                raise ValidationError({'name': 'Food name cannot be empty.'})
            food.name = name
        if 'servingLabel' in request.data:
            food.serving_label = str(request.data['servingLabel'] or '1 serving').strip()
        if 'servingGrams' in request.data:
            sg = request.data['servingGrams']
            food.serving_grams = int(sg) if sg not in (None, '') else None
        if 'calories' in request.data and request.data['calories'] is not None:
            food.calories = max(0, int(request.data['calories']))
        if 'proteinG' in request.data and request.data['proteinG'] is not None:
            food.protein_g = max(0.0, float(request.data['proteinG']))
        if 'carbsG' in request.data and request.data['carbsG'] is not None:
            food.carbs_g = max(0.0, float(request.data['carbsG']))
        if 'fatG' in request.data and request.data['fatG'] is not None:
            food.fat_g = max(0.0, float(request.data['fatG']))
        food.save()

        AuditLog.objects.create(
            actor=request.user,
            resource_type='Food',
            resource_id=str(food.id),
            action='FOOD_UPDATED',
            details={'message': f"Updated global food '{food.name}'"},
            ip_address=get_client_ip(request),
        )
        return Response(_serialize_food(food))

    def delete(self, request, pk):
        food = self._get_food(pk)
        if MealEntry.objects.filter(food=food).exists():
            raise Conflict('This food is referenced by logged meals and cannot be deleted.')
        food_name = food.name
        food_id = str(food.id)
        try:
            food.delete()
        except ProtectedError:
            raise Conflict('This food is referenced by logged meals and cannot be deleted.')
        AuditLog.objects.create(
            actor=request.user,
            resource_type='Food',
            resource_id=food_id,
            action='FOOD_DELETED',
            details={'message': f"Deleted global food '{food_name}'"},
            ip_address=get_client_ip(request),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminAuditLogListView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        qs = AuditLog.objects.select_related('actor', 'gym').order_by('-created_at')
        action_filter = request.query_params.get('action', '').strip()
        if action_filter:
            qs = qs.filter(action=action_filter)
        days_param = request.query_params.get('days')
        if days_param and days_param.isdigit():
            qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=int(days_param)))
        logs = qs[:200]
        return Response([_serialize_audit_log(al) for al in logs])


class AdminSettingsView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        settings_obj = PlatformSettings.get_solo()
        return Response(_serialize_settings(settings_obj))

    def patch(self, request):
        settings_obj = PlatformSettings.get_solo()
        updated = []
        mapping = {
            'platformName': ('platform_name', str),
            'supportEmail': ('support_email', str),
            'defaultCurrency': ('default_currency', str),
            'timezone': ('timezone', str),
            'maintenanceMode': ('maintenance_mode', bool),
            'allowRegistrations': ('allow_registrations', bool),
            'enforceMFA': ('enforce_mfa', bool),
            'sessionTimeoutMinutes': ('session_timeout_minutes', int),
            'brandPrimaryColor': ('brand_primary_color', str),
            'emailFromName': ('email_from_name', str),
            'razorpayWebhookUrl': ('razorpay_webhook_url', str),
        }
        for key, (field, caster) in mapping.items():
            if key in request.data and request.data[key] is not None:
                val = caster(request.data[key])
                if field == 'session_timeout_minutes':
                    val = max(5, min(1440, val))
                elif isinstance(val, str):
                    val = val.strip()
                if getattr(settings_obj, field) != val:
                    setattr(settings_obj, field, val)
                    updated.append(field)

        if updated:
            settings_obj.save(update_fields=updated + ['updated_at'])
            AuditLog.objects.create(
                actor=request.user,
                resource_type='PlatformSettings',
                resource_id=str(settings_obj.id),
                action='SETTINGS_UPDATED',
                details={'message': f"Updated platform settings: {', '.join(updated)}"},
                ip_address=get_client_ip(request),
            )
        return Response(_serialize_settings(settings_obj))
