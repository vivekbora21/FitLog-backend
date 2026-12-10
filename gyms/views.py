from django.db import transaction
from django.db.models import Count, Prefetch, Q
from rest_framework import viewsets, permissions
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from django.utils.text import slugify
from .models import Gym, GymBranch, GymOpeningHours, GymHoliday
from .serializers import GymSerializer, GymDirectorySerializer, GymBranchWriteSerializer, GymOpeningHoursSerializer, GymHolidaySerializer
from memberships.models import GymMembership
from core.models import AuditLog
from users.models import Role
from users.services import sync_platform_role

DEFAULT_HOURS_BY_DAY = {
    'MON': ('06:00', '22:00'), 'TUE': ('06:00', '22:00'), 'WED': ('06:00', '22:00'),
    'THU': ('06:00', '22:00'), 'FRI': ('06:00', '22:00'), 'SAT': ('06:00', '22:00'),
    'SUN': ('06:00', '18:00'),
}


def _require_active_owner(user, gym):
    if not GymMembership.objects.filter(
        user=user, gym=gym, role='OWNER', status='ACTIVE'
    ).exists():
        raise PermissionDenied('Only an active gym owner can do this.')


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
        )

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
        owner = self.request.user
        instance.delete()
        sync_platform_role(owner)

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
        return qs

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        _require_active_owner(self.request.user, gym)
        serializer.save()

    def perform_update(self, serializer):
        _require_active_owner(self.request.user, serializer.instance.gym)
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
        return qs

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        _require_active_owner(self.request.user, gym)
        serializer.save()

    def perform_update(self, serializer):
        _require_active_owner(self.request.user, serializer.instance.gym)
        serializer.save()

    def perform_destroy(self, instance):
        _require_active_owner(self.request.user, instance.gym)
        instance.delete()
