from datetime import date, timedelta
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.utils import timezone
from rest_framework import viewsets, permissions
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response
from django.utils.text import slugify
from .models import (
    Gym, GymBranch, GymOpeningHours, GymHoliday,
    GymMembershipPlan, GymCheckIn,
)
from .serializers import (
    GymSerializer, GymDirectorySerializer, GymBranchWriteSerializer,
    GymOpeningHoursSerializer, GymHolidaySerializer,
    GymMembershipPlanSerializer, GymCheckInSerializer,
)
from memberships.models import GymMembership, TrainerClientAssignment, GymInvitation, GymJoinRequest
from memberships.permissions import require_active_gym_owner, is_active_gym_staff
from workouts.models import WorkoutSession, AssignedWorkout
from core.models import AuditLog
from users.models import Role
from users.services import sync_platform_role

DEFAULT_HOURS_BY_DAY = {
    'MON': ('06:00', '22:00'), 'TUE': ('06:00', '22:00'), 'WED': ('06:00', '22:00'),
    'THU': ('06:00', '22:00'), 'FRI': ('06:00', '22:00'), 'SAT': ('06:00', '22:00'),
    'SUN': ('06:00', '18:00'),
}


def _require_active_owner(user, gym):
    require_active_gym_owner(user, gym)


class GymViewSet(viewsets.ModelViewSet):
    serializer_class = GymSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # Return gyms where the user has an active membership
        return Gym.objects.filter(
            memberships__user=self.request.user,
            memberships__status='ACTIVE'
        ).distinct().prefetch_related('branches', 'equipment').annotate(
            # distinct=True avoids inflation from the memberships__user/status
            # join already present in the filter() above.
            active_members_count=Count('memberships', filter=Q(memberships__status='ACTIVE'), distinct=True)
        ).order_by('name', 'created_at')

    def perform_create(self, serializer):
        name = serializer.validated_data.get('name')
        slug = slugify(name)
        base_slug = slug
        counter = 1
        while Gym.objects.filter(slug=slug).exists():
            slug = f"{base_slug}-{counter}"
            counter += 1

        gym = serializer.save(slug=slug)

        # Creator automatically becomes ACTIVE OWNER
        GymMembership.objects.create(
            user=self.request.user,
            gym=gym,
            role='OWNER',
            status='ACTIVE'
        )

        AuditLog.objects.create(
            actor=self.request.user,
            gym=gym,
            action='MEMBER_ACCEPTED',
            resource_type='Gym',
            resource_id=str(gym.id),
            details={'message': f"Gym '{gym.name}' created by owner {self.request.user.email}"}
        )

        if not self.request.user.role_id or self.request.user.role.name == Role.USER:
            self.request.user.role, _ = Role.objects.get_or_create(name=Role.GYM_OWNER)
            self.request.user.save(update_fields=['role'])

    @action(detail=False, methods=['get'])
    def directory(self, request):
        """Browse all gyms (not just the caller's own), for self-service joining."""
        search = request.query_params.get('search', '').strip()
        qs = Gym.objects.all()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(city__icontains=search))
        qs = qs.order_by('name').prefetch_related(
            Prefetch('branches', queryset=GymBranch.objects.filter(is_active=True), to_attr='active_branches')
        ).annotate(
            active_members_count=Count('memberships', filter=Q(memberships__status='ACTIVE'), distinct=True)
        )
        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = GymDirectorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = GymDirectorySerializer(qs, many=True)
        return Response(serializer.data)

    def perform_update(self, serializer):
        _require_active_owner(self.request.user, serializer.instance)
        # The slug is an identifier and must not be reassigned by a client.
        serializer.validated_data.pop('slug', None)
        serializer.save()

    def perform_destroy(self, instance):
        _require_active_owner(self.request.user, instance)
        affected_user_ids = list(
            GymMembership.objects.filter(
                gym=instance, role__in=['OWNER', 'TRAINER']
            ).values_list('user_id', flat=True).distinct()
        )
        instance.delete()
        User = get_user_model()
        for affected_user in User.objects.filter(id__in=affected_user_ids).select_related('role'):
            sync_platform_role(affected_user)

    @action(detail=True, methods=['get'], url_path='analytics')
    def analytics(self, request, pk=None):
        gym = self.get_object()
        if not is_active_gym_staff(request.user, gym):
            raise PermissionDenied('Only active gym owners or trainers can view gym analytics.')

        try:
            days = int(request.query_params.get('days', 30))
        except (TypeError, ValueError):
            days = 30
        if days not in (7, 30, 90):
            days = 30

        now = timezone.now()
        today = timezone.localdate()
        period_start = now - timedelta(days=days)

        memberships_qs = GymMembership.objects.filter(gym=gym).select_related('user', 'membership_plan')
        member_rows = memberships_qs.filter(role='MEMBER')
        trainer_rows = memberships_qs.filter(role='TRAINER')

        active_members = member_rows.filter(status='ACTIVE').count()
        suspended_members = member_rows.filter(status='SUSPENDED').count()
        removed_members = member_rows.filter(status='REMOVED').count()
        active_trainers = trainer_rows.filter(status='ACTIVE').count()
        pending_invitations = GymInvitation.objects.filter(gym=gym, status='PENDING').count()
        pending_join_requests = GymJoinRequest.objects.filter(gym=gym, status='PENDING').count()
        new_members_in_period = member_rows.filter(created_at__gte=period_start).count()

        total_checkins_today = GymCheckIn.objects.filter(gym=gym, checked_in_at__date=today).count()
        currently_checked_in = GymCheckIn.objects.filter(
            gym=gym, checked_in_at__date=today, checked_out_at__isnull=True
        ).count()
        checkins_in_period = GymCheckIn.objects.filter(gym=gym, checked_in_at__gte=period_start).count()

        active_member_user_ids = list(member_rows.filter(status='ACTIVE').values_list('user_id', flat=True))
        workouts_completed_in_period = WorkoutSession.objects.filter(
            Q(gym=gym) | Q(user_id__in=active_member_user_ids),
            started_at__gte=period_start,
            completed_at__isnull=False,
        ).distinct().count()

        assigned_in_period = AssignedWorkout.objects.filter(gym=gym, created_at__gte=period_start)
        assigned_total = assigned_in_period.count()
        assigned_completed = assigned_in_period.filter(status='COMPLETED').count()
        assigned_completion_rate = round((assigned_completed / assigned_total) * 100) if assigned_total > 0 else 0

        total_historical_members = active_members + suspended_members + removed_members
        member_retention_rate = round((active_members / total_historical_members) * 100) if total_historical_members > 0 else 100

        # Plan mix & estimated monthly recurring revenue from assigned gym plans
        active_members_with_plans = member_rows.filter(status='ACTIVE', membership_plan__isnull=False)
        estimated_monthly_revenue_inr = sum(
            m.membership_plan.price_inr for m in active_members_with_plans if m.membership_plan
        )
        plans = GymMembershipPlan.objects.filter(gym=gym).annotate(
            active_members_count=Count(
                'memberships',
                filter=Q(memberships__status='ACTIVE', memberships__role='MEMBER'),
                distinct=True,
            )
        ).order_by('price_inr', 'name')

        plan_mix = [
            {
                'plan_id': str(plan.id),
                'plan': plan.name,
                'count': plan.active_members_count,
                'price_inr': plan.price_inr,
                'monthly_revenue_inr': plan.active_members_count * plan.price_inr,
            }
            for plan in plans
        ]
        unassigned_plan_count = member_rows.filter(status='ACTIVE', membership_plan__isnull=True).count()
        if unassigned_plan_count > 0 or not plan_mix:
            plan_mix.append({
                'plan_id': None,
                'plan': 'Unassigned',
                'count': unassigned_plan_count,
                'price_inr': 0,
                'monthly_revenue_inr': 0,
            })

        # Time-bucketed member growth series
        buckets = 7 if days == 7 else (5 if days == 30 else 6)
        step_days = max(1, days // buckets)
        member_growth = []
        created_dates = list(member_rows.values_list('created_at', flat=True))
        for i in range(buckets - 1, -1, -1):
            bucket_end_date = today - timedelta(days=i * step_days)
            cumulative_count = sum(1 for dt in created_dates if timezone.localtime(dt).date() <= bucket_end_date)
            label = bucket_end_date.strftime('%b %d')
            member_growth.append({'month': label, 'members': cumulative_count})

        # 7-day weekly activity (last 7 days by weekday)
        weekly_activity = []
        recent_sessions = list(
            WorkoutSession.objects.filter(
                Q(gym=gym) | Q(user_id__in=active_member_user_ids),
                started_at__date__gte=today - timedelta(days=6),
            ).distinct().values_list('started_at', 'completed_at')
        )
        recent_checkins = list(
            GymCheckIn.objects.filter(
                gym=gym,
                checked_in_at__date__gte=today - timedelta(days=6),
            ).values_list('checked_in_at', flat=True)
        )
        for offset in range(6, -1, -1):
            d = today - timedelta(days=offset)
            day_sessions = [s for s in recent_sessions if timezone.localtime(s[0]).date() == d]
            completed_count = sum(1 for s in day_sessions if s[1] is not None)
            day_checkins = sum(1 for c in recent_checkins if timezone.localtime(c).date() == d)
            weekly_activity.append({
                'day': d.strftime('%a'),
                'date': d.isoformat(),
                'completed': completed_count,
                'scheduled': len(day_sessions),
                'checkins': day_checkins,
            })

        # Real trainer utilization
        active_assignments = TrainerClientAssignment.objects.filter(
            trainer_membership__gym=gym,
            is_active=True,
        ).values('trainer_membership_id').annotate(clients=Count('id'))
        clients_by_trainer = {row['trainer_membership_id']: row['clients'] for row in active_assignments}
        trainer_utilization = []
        for t in trainer_rows.order_by('created_at'):
            u = t.user
            name = u.get_full_name() or u.email
            t_assigned = AssignedWorkout.objects.filter(gym=gym, trainer=u, created_at__gte=period_start)
            t_total = t_assigned.count()
            t_done = t_assigned.filter(status='COMPLETED').count()
            trainer_utilization.append({
                'id': str(t.id),
                'name': name,
                'status': t.status,
                'active_clients': clients_by_trainer.get(t.id, 0),
                'assigned_workouts': t_total,
                'completed_workouts': t_done,
            })

        return Response({
            'days': days,
            'kpi': {
                'active_members': active_members,
                'suspended_members': suspended_members,
                'removed_members': removed_members,
                'total_trainers': trainer_rows.count(),
                'active_trainers': active_trainers,
                'pending_invitations': pending_invitations,
                'pending_join_requests': pending_join_requests,
                'todays_checkins': total_checkins_today,
                'currently_checked_in': currently_checked_in,
                'checkins_in_period': checkins_in_period,
                'new_members_in_period': new_members_in_period,
                'workouts_completed_in_period': workouts_completed_in_period,
                'assigned_completion_rate': assigned_completion_rate,
                'estimated_monthly_revenue_inr': estimated_monthly_revenue_inr,
                'plans_assigned_count': active_members_with_plans.count(),
                'member_retention_rate': member_retention_rate,
            },
            'member_growth': member_growth,
            'membership_status': [
                {'label': 'Active', 'count': active_members},
                {'label': 'Suspended', 'count': suspended_members},
                {'label': 'Removed', 'count': removed_members},
                {'label': 'Pending Requests', 'count': pending_join_requests},
            ],
            'weekly_activity': weekly_activity,
            'plan_mix': plan_mix,
            'trainer_utilization': trainer_utilization,
        })

    @action(detail=True, methods=['get', 'put'], url_path='opening-hours')
    def opening_hours(self, request, pk=None):
        gym = self.get_object()

        if request.method == 'GET':
            existing = {row.day: row for row in gym.opening_hours.all()}
            if len(existing) < len(DEFAULT_HOURS_BY_DAY):
                # Backfill any missing day with a sane default so the UI always
                # gets a full week rather than having to invent one client-side.
                for day, (open_time, close_time) in DEFAULT_HOURS_BY_DAY.items():
                    if day not in existing:
                        existing[day] = GymOpeningHours.objects.create(
                            gym=gym, day=day, is_open=True, open_time=open_time, close_time=close_time,
                        )
            ordered = sorted(existing.values(), key=lambda row: list(DEFAULT_HOURS_BY_DAY).index(row.day))
            return Response(GymOpeningHoursSerializer(ordered, many=True).data)

        # PUT — replace the whole week atomically.
        _require_active_owner(request.user, gym)
        days = request.data if isinstance(request.data, list) else request.data.get('days')
        if not isinstance(days, list) or not days:
            raise ValidationError('Expected a list of 7 day entries.')

        valid_codes = set(DEFAULT_HOURS_BY_DAY)
        seen = set()
        for entry in days:
            day = entry.get('day')
            if day not in valid_codes:
                raise ValidationError(f"Invalid day code: {day}")
            if day in seen:
                raise ValidationError(f"Duplicate day entry: {day}")
            seen.add(day)
            if entry.get('is_open') and entry.get('open_time') and entry.get('close_time'):
                if entry['open_time'] >= entry['close_time']:
                    raise ValidationError(f"{day}: opening time must be earlier than closing time.")

        with transaction.atomic():
            for entry in days:
                GymOpeningHours.objects.update_or_create(
                    gym=gym, day=entry['day'],
                    defaults={
                        'is_open': entry.get('is_open', True),
                        'open_time': entry.get('open_time') or None,
                        'close_time': entry.get('close_time') or None,
                    },
                )

        ordered = sorted(gym.opening_hours.all(), key=lambda row: list(DEFAULT_HOURS_BY_DAY).index(row.day))
        return Response(GymOpeningHoursSerializer(ordered, many=True).data)


class GymBranchViewSet(viewsets.ModelViewSet):
    serializer_class = GymBranchWriteSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = GymBranch.objects.filter(
            gym__memberships__user=self.request.user,
            gym__memberships__status='ACTIVE'
        ).distinct()
        gym_id = self.request.query_params.get('gym_id')
        if gym_id:
            qs = qs.filter(gym_id=gym_id)
        return qs.order_by('-is_main', 'name', 'created_at')

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        _require_active_owner(self.request.user, gym)
        serializer.save()

    def perform_update(self, serializer):
        _require_active_owner(self.request.user, serializer.instance.gym)
        serializer.validated_data.pop('gym', None)
        serializer.save()

    def perform_destroy(self, instance):
        _require_active_owner(self.request.user, instance.gym)
        instance.delete()

    @action(detail=True, methods=['post'], url_path='set-main')
    def set_main(self, request, pk=None):
        branch = self.get_object()
        _require_active_owner(request.user, branch.gym)
        with transaction.atomic():
            GymBranch.objects.filter(gym=branch.gym).exclude(pk=branch.pk).update(is_main=False)
            branch.is_main = True
            branch.save(update_fields=['is_main'])
        return Response(GymBranchWriteSerializer(branch).data)


class GymHolidayViewSet(viewsets.ModelViewSet):
    serializer_class = GymHolidaySerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = GymHoliday.objects.filter(
            gym__memberships__user=self.request.user,
            gym__memberships__status='ACTIVE'
        ).distinct()
        gym_id = self.request.query_params.get('gym_id')
        if gym_id:
            qs = qs.filter(gym_id=gym_id)
        return qs.order_by('date')

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        _require_active_owner(self.request.user, gym)
        serializer.save()

    def perform_update(self, serializer):
        _require_active_owner(self.request.user, serializer.instance.gym)
        serializer.validated_data.pop('gym', None)
        serializer.save()

    def perform_destroy(self, instance):
        _require_active_owner(self.request.user, instance.gym)
        instance.delete()


class GymPlanViewSet(viewsets.ModelViewSet):
    serializer_class = GymMembershipPlanSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = GymMembershipPlan.objects.filter(
            gym__memberships__user=self.request.user,
            gym__memberships__status='ACTIVE',
        ).distinct().annotate(
            active_members_count=Count(
                'memberships',
                filter=Q(memberships__status='ACTIVE', memberships__role='MEMBER'),
                distinct=True,
            )
        ).order_by('price_inr', 'name')
        gym_id = self.request.query_params.get('gym_id')
        if gym_id:
            qs = qs.filter(gym_id=gym_id)
        return qs

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        _require_active_owner(self.request.user, gym)
        plan = serializer.save()
        AuditLog.objects.create(
            actor=self.request.user,
            gym=plan.gym,
            action='PLAN_CREATED',
            resource_type='GymMembershipPlan',
            resource_id=str(plan.id),
            details={'name': plan.name, 'price_inr': plan.price_inr},
        )

    def perform_update(self, serializer):
        _require_active_owner(self.request.user, serializer.instance.gym)
        serializer.validated_data.pop('gym', None)
        serializer.save()

    def perform_destroy(self, instance):
        _require_active_owner(self.request.user, instance.gym)
        instance.delete()


class GymCheckInViewSet(viewsets.ModelViewSet):
    serializer_class = GymCheckInSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        gym_id = self.request.query_params.get('gym_id')
        membership_id = self.request.query_params.get('membership_id')
        date_str = self.request.query_params.get('date')

        staff_gym_ids = GymMembership.objects.filter(
            user=user, role__in=['OWNER', 'TRAINER'], status='ACTIVE'
        ).values_list('gym_id', flat=True)

        qs = GymCheckIn.objects.filter(
            Q(gym_id__in=staff_gym_ids) | Q(membership__user=user)
        ).select_related('membership__user', 'branch', 'recorded_by', 'gym').distinct()

        if gym_id:
            qs = qs.filter(gym_id=gym_id)
        if membership_id:
            qs = qs.filter(membership_id=membership_id)
        if date_str:
            try:
                target_date = date.fromisoformat(date_str)
                qs = qs.filter(checked_in_at__date=target_date)
            except ValueError:
                pass
        return qs.order_by('-checked_in_at')

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        if not is_active_gym_staff(self.request.user, gym):
            raise PermissionDenied('Only active gym owners or trainers can log check-ins.')
        branch = serializer.validated_data.get('branch') or serializer.validated_data['membership'].branch
        serializer.save(recorded_by=self.request.user, branch=branch)

    def perform_destroy(self, instance):
        _require_active_owner(self.request.user, instance.gym)
        instance.delete()

    @action(detail=True, methods=['post'])
    def checkout(self, request, pk=None):
        checkin = get_object_or_404(GymCheckIn, pk=pk)
        if not is_active_gym_staff(request.user, checkin.gym):
            raise PermissionDenied('Only active gym owners or trainers can check out members.')
        if checkin.checked_out_at is None:
            checkin.checked_out_at = timezone.now()
            checkin.save(update_fields=['checked_out_at', 'updated_at'])
        return Response(GymCheckInSerializer(checkin).data)
