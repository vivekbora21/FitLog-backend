from datetime import date
from core.query_params import apply_date_range
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction, IntegrityError
from django.utils import timezone
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from .models import WeightEntry, BodyMeasurement, PersonalRecord, DailyLog, ProgressPhoto
from .serializers import WeightEntrySerializer, BodyMeasurementSerializer, PersonalRecordSerializer, DailyLogSerializer, ProgressPhotoSerializer
from .services import compute_measurement_comparison, compute_measurement_summary
from memberships.permissions import is_trainer_for_client


class OwnedProgressViewSetMixin:
    """Enforce read-only trainer access: trainers can view shared client progress
    via ?client_id=, but only the record's owner may modify or delete it."""
    owner_modify_error = 'You can only modify your own progress records.'

    def _require_owner(self, instance):
        if instance.user_id != self.request.user.id:
            raise PermissionDenied(self.owner_modify_error)

    def perform_update(self, serializer):
        self._require_owner(serializer.instance)
        serializer.save()

    def perform_destroy(self, instance):
        self._require_owner(instance)
        instance.delete()


def can_view_progress(requester, client_id, permission_field):
    return is_trainer_for_client(requester, client_id, permission_field)

class WeightEntryViewSet(OwnedProgressViewSetMixin, viewsets.ModelViewSet):
    serializer_class = WeightEntrySerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        client_id = self.request.query_params.get('client_id')
        user = self.request.user
        if client_id and client_id != str(user.id):
            if can_view_progress(user, client_id, 'share_progress_with_trainers'):
                return WeightEntry.objects.filter(user_id=client_id).order_by('-date')
            return WeightEntry.objects.none()
        return apply_date_range(WeightEntry.objects.filter(user=user), self.request, 'date').order_by('-date')

    def perform_create(self, serializer):
        user = self.request.user
        date_val = serializer.validated_data['date']
        # A retried weigh-in write (same user, same date — the one-entry-per-day case an
        # offline queue would hit on reconnect, or a user correcting today's weight by
        # logging again) must not 500 on the unique(user, date) constraint. Upsert instead:
        # the retry's values become the day's entry, same as if the first attempt had
        # simply been edited afterward.
        try:
            with transaction.atomic():
                serializer.save(user=user)
        except IntegrityError:
            existing = WeightEntry.objects.get(user=user, date=date_val)
            for field in ('weight_kg', 'body_fat_pct', 'notes'):
                if field in serializer.validated_data:
                    setattr(existing, field, serializer.validated_data[field])
            existing.save()
            serializer.instance = existing

class BodyMeasurementViewSet(OwnedProgressViewSetMixin, viewsets.ModelViewSet):
    serializer_class = BodyMeasurementSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        client_id = self.request.query_params.get('client_id')
        if client_id and client_id != str(self.request.user.id):
            if can_view_progress(self.request.user, client_id, 'share_body_measurements'):
                return BodyMeasurement.objects.filter(user_id=client_id).order_by('-date')
            return BodyMeasurement.objects.none()
        return apply_date_range(BodyMeasurement.objects.filter(user=self.request.user), self.request, 'date').order_by('-date')

    def perform_create(self, serializer):
        user = self.request.user
        meas_date = serializer.validated_data.get('date')
        existing = BodyMeasurement.objects.filter(user=user, date=meas_date).first()
        if existing:
            for attr, val in serializer.validated_data.items():
                setattr(existing, attr, val)
            existing.save()
            serializer.instance = existing
        else:
            serializer.save(user=user)

    @action(detail=False, methods=['get'], url_path='summary')
    def summary(self, request):
        """
        Computes body measurement KPI summary, ratios, deltas, and symmetry balance on the backend.
        """
        user = request.user
        client_id = request.query_params.get('client_id')
        if client_id and client_id != str(user.id):
            if can_view_progress(user, client_id, 'share_body_measurements'):
                target_user_id = client_id
            else:
                raise PermissionDenied('Not authorized to view measurements.')
        else:
            target_user_id = user.id

        measurements = list(BodyMeasurement.objects.filter(user_id=target_user_id).order_by('date'))
        return Response(compute_measurement_summary(measurements, timezone.localdate()))

    @action(detail=False, methods=['get'], url_path='compare')
    def compare(self, request):
        """
        Compares body measurements between two dates on the backend.
        """
        user = request.user
        client_id = request.query_params.get('client_id')
        if client_id and client_id != str(user.id):
            if can_view_progress(user, client_id, 'share_body_measurements'):
                target_user_id = client_id
            else:
                raise PermissionDenied('Not authorized to view measurements.')
        else:
            target_user_id = user.id

        measurements = list(BodyMeasurement.objects.filter(user_id=target_user_id).order_by('date'))
        return Response(
            compute_measurement_comparison(
                measurements,
                request.query_params.get('date_a'),
                request.query_params.get('date_b'),
            )
        )

class PersonalRecordViewSet(OwnedProgressViewSetMixin, viewsets.ModelViewSet):
    serializer_class = PersonalRecordSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        client_id = self.request.query_params.get('client_id')
        user = self.request.user
        if client_id and client_id != str(user.id):
            if can_view_progress(user, client_id, 'share_progress_with_trainers'):
                return PersonalRecord.objects.filter(user_id=client_id).select_related('exercise__primary_muscle').order_by('-estimated_one_rep_max')
            return PersonalRecord.objects.none()
        return PersonalRecord.objects.filter(user=user).select_related('exercise__primary_muscle').order_by('-estimated_one_rep_max')

    def create(self, request, *args, **kwargs):
        exercise_id = request.data.get('exercise')
        try:
            max_weight = float(request.data.get('max_weight_kg', 0))
            reps = int(request.data.get('reps', 1))
            raw_est = request.data.get('estimated_one_rep_max')
            est_1rm = float(raw_est) if raw_est not in (None, '') else 0.0
        except (TypeError, ValueError):
            raise ValidationError('max_weight_kg, reps, and estimated_one_rep_max must be valid numbers.')

        if max_weight < 0 or reps < 1:
            raise ValidationError('max_weight_kg must be non-negative and reps must be at least 1.')

        achieved_at = request.data.get('achieved_at')
        if not achieved_at:
            achieved_at = timezone.localdate()
        elif isinstance(achieved_at, str):
            try:
                achieved_at = date.fromisoformat(achieved_at)
            except ValueError:
                raise ValidationError({'achieved_at': 'Invalid date format (use YYYY-MM-DD).'})

        if not est_1rm and max_weight:
            est_1rm = PersonalRecord.calculate_epley_1rm(max_weight, reps)

        existing = PersonalRecord.objects.filter(user=request.user, exercise_id=exercise_id).first() if exercise_id else None
        if existing:
            if est_1rm >= existing.estimated_one_rep_max:
                existing.max_weight_kg = max_weight
                existing.reps = reps
                existing.estimated_one_rep_max = est_1rm
                existing.achieved_at = achieved_at
                existing.is_manual = True
                existing.save()
            serializer = self.get_serializer(existing)
            return Response(serializer.data, status=status.HTTP_200_OK)

        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        max_weight = serializer.validated_data.get('max_weight_kg', 0)
        reps = serializer.validated_data.get('reps', 1)
        est = serializer.validated_data.get('estimated_one_rep_max')
        if not est and max_weight:
            est = PersonalRecord.calculate_epley_1rm(max_weight, reps)
        serializer.save(user=self.request.user, estimated_one_rep_max=est, is_manual=True)


class DailyLogViewSet(OwnedProgressViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet for logging and retrieving daily steps, sleep, and recovery metrics.
    """
    serializer_class = DailyLogSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        client_id = self.request.query_params.get('client_id')
        user = self.request.user
        qs = DailyLog.objects.none()
        if client_id and client_id != str(user.id):
            if can_view_progress(user, client_id, 'share_progress_with_trainers'):
                qs = DailyLog.objects.filter(user_id=client_id)
        else:
            qs = DailyLog.objects.filter(user=user)

        date_param = self.request.query_params.get('date')
        if date_param:
            try:
                date.fromisoformat(date_param)
            except ValueError:
                raise ValidationError({'date': 'Invalid date format (use YYYY-MM-DD).'})
            qs = qs.filter(date=date_param)

        return apply_date_range(qs, self.request, 'date').order_by('-date')

    def create(self, request, *args, **kwargs):
        date_val = request.data.get('date')
        if date_val:
            existing = DailyLog.objects.filter(user=request.user, date=date_val).first()
            if existing:
                serializer = self.get_serializer(existing, data=request.data, partial=True)
                serializer.is_valid(raise_exception=True)
                self.perform_update(serializer)
                return Response(serializer.data, status=status.HTTP_200_OK)
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class ProgressPhotoViewSet(OwnedProgressViewSetMixin, viewsets.ModelViewSet):
    """
    CRUD for a member's progress photos.
    Supports both file upload (multipart/form-data) and external photo_url.
    GET /progress/photos/?client_id=<id>  — trainers can view non-private photos of consenting clients.
    GET /progress/photos/by_date/         — returns photos bucketed by date.
    """
    owner_modify_error = 'You can only modify your own photos.'
    serializer_class = ProgressPhotoSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        user = self.request.user
        client_id = self.request.query_params.get('client_id')
        if client_id and client_id != str(user.id):
            if can_view_progress(user, client_id, 'share_progress_with_trainers'):
                return ProgressPhoto.objects.filter(user_id=client_id, is_private=False).order_by('-date')
            return ProgressPhoto.objects.none()
        return ProgressPhoto.objects.filter(user=user).order_by('-date', 'angle')

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['get'], url_path='by-date')
    def by_date(self, request):
        """Group photos by date, descending. Each date bucket lists the photos for that day."""
        qs = self.get_queryset()
        from collections import defaultdict
        grouped = defaultdict(list)
        for photo in qs:
            grouped[photo.date.isoformat()].append(photo)
        result = [
            {
                'date': date_str,
                'photos': ProgressPhotoSerializer(photos, many=True, context={'request': request}).data,
            }
            for date_str, photos in sorted(grouped.items(), reverse=True)
        ]
        return Response(result)


class PersonalRecordTrendView(APIView):
    """Returns a per-exercise estimated-1RM progression over time, derived from logged
    sets (PersonalRecord only stores the current best, not its history). Used to power
    a "strength growth" line chart on mobile/web and in the data export PDF."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .records import compute_pr_trend

        exercise_id = request.query_params.get('exercise_id')
        if not exercise_id:
            raise ValidationError('exercise_id is required.')

        client_id = request.query_params.get('client_id')
        user = request.user
        if client_id and client_id != str(user.id):
            if not can_view_progress(user, client_id, 'share_progress_with_trainers'):
                return Response({'exercise_id': exercise_id, 'trend': []})
            try:
                user = type(user).objects.get(id=client_id)
            except (ObjectDoesNotExist, ValueError):
                raise NotFound('Client not found.')

        return Response({'exercise_id': exercise_id, 'trend': compute_pr_trend(user, exercise_id)})
