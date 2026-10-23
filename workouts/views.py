import uuid
from core.query_params import apply_date_range
from datetime import date, timedelta
from collections import Counter
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from django.utils import timezone
from django.db import models, transaction
from django.db.models import ProtectedError
from django.db.models import Count, Q
from .models import Routine, RoutineExercise, AssignedWorkout, WorkoutSession, WorkoutExercise, JourneyProgram, ProgramDay, CardioEntry, ProgramDayExerciseSwap
from progress.records import recompute_personal_records
from .serializers import RoutineSerializer, AssignedWorkoutSerializer, WorkoutSessionSerializer, ProgramDaySerializer, CardioEntrySerializer, WorkoutPlanCreateSerializer
from exercises.models import Exercise
from memberships.models import TrainerClientAssignment, GymMembership
from progress.models import WeightEntry, BodyMeasurement, PersonalRecord, DailyLog
from nutrition.models import NutritionDay
from nutrition.targets import TargetTimeline, calculate_recommended_targets, get_or_create_macro_target
from core.models import AuditLog
from notifications.models import Notification
from analytics.pacing import (
    resolve_start_weight,
    resolve_target_weekly_rate,
    resolve_target_weight,
    calculate_journey_pacing,
    DEFAULT_WEEKLY_RATES,
)
from .plan_state import reconcile_plan, build_plan_state

class WorkoutSessionViewSet(viewsets.ModelViewSet):
    serializer_class = WorkoutSessionSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        client_id = self.request.query_params.get('client_id')

        if client_id:
            # Check if requesting user is assigned trainer for this client and client shared workouts
            is_coach = TrainerClientAssignment.objects.filter(
                trainer_membership__user=user,
                client_membership__user_id=client_id,
                is_active=True,
                client_membership__share_workouts_with_trainers=True
            ).exists()
            if is_coach:
                return WorkoutSession.objects.filter(user_id=client_id).prefetch_related(
                    'exercises__sets', 'exercises__exercise'
                )
            return WorkoutSession.objects.none()

        # By default, member sees their own personal sessions
        queryset = WorkoutSession.objects.filter(user=user).prefetch_related(
            'exercises__sets', 'exercises__exercise'
        )
        return apply_date_range(queryset, self.request, 'started_at__date')

    def _require_owner(self, instance):
        # Coaches can read a client's sessions via ?client_id, but only the owner may change them.
        if instance.user_id != self.request.user.id:
            raise PermissionDenied('You can only change your own workouts.')

    def perform_update(self, serializer):
        self._require_owner(serializer.instance)
        serializer.save()

    def perform_destroy(self, instance):
        self._require_owner(instance)
        user = instance.user
        exercise_ids = list(instance.exercises.values_list('exercise_id', flat=True))
        with transaction.atomic():
            program_days = list(ProgramDay.objects.filter(completed_session=instance).select_related('program'))
            instance.delete()
            for pd in program_days:
                pd.status = 'UPCOMING'
                pd.completed_session = None
                pd.save(update_fields=['status', 'completed_session', 'updated_at'])
                if pd.program.active:
                    first_incomplete = pd.program.days.exclude(status='COMPLETED').order_by('day_number').first()
                    if first_incomplete:
                        pd.program.current_day = first_incomplete.day_number
                        pd.program.save(update_fields=['current_day', 'updated_at'])
                    reconcile_plan(pd.program)
            recompute_personal_records(user, exercise_ids)

    @action(detail=False, methods=['get'], url_path='last-performance')
    def last_performance(self, request):
        """
        ?exercises=<id>,<id>[&exclude_session=<id>] -> the sets from the most recent
        session that logged each exercise, so the logger can show "last time".
        """
        def as_uuid(value):
            try:
                return str(uuid.UUID(value))
            except (TypeError, ValueError):
                return None

        ids = [u for u in (as_uuid(i) for i in request.query_params.get('exercises', '').split(',')) if u][:30]
        exclude = as_uuid(request.query_params.get('exclude_session'))
        result = {}
        for exercise_id in ids:
            qs = WorkoutExercise.objects.filter(session__user=request.user, exercise_id=exercise_id)
            if exclude:
                qs = qs.exclude(session_id=exclude)
            latest = qs.select_related('session').prefetch_related('sets').order_by('-session__started_at').first()
            if not latest:
                continue
            result[exercise_id] = {
                'date': latest.session.started_at.date().isoformat(),
                'sets': [
                    {'set_type': s.set_type, 'weight_kg': s.weight_kg, 'reps': s.reps}
                    for s in latest.sets.all() if s.reps > 0
                ],
            }
        return Response(result)

    @action(detail=False, methods=['get'], url_path='recent-exercises')
    def recent_exercises(self, request):
        """Distinct exercises from the user's latest sessions, most recent first."""
        rows = (
            WorkoutExercise.objects
            .filter(session__user=request.user)
            .select_related('exercise__primary_muscle', 'session')
            .order_by('-session__started_at')[:200]
        )
        seen, out = set(), []
        for row in rows:
            if row.exercise_id in seen:
                continue
            seen.add(row.exercise_id)
            out.append({
                'id': str(row.exercise_id),
                'name': row.exercise.name,
                'primary_muscle_name': row.exercise.primary_muscle.name,
                'primary_muscle_slug': row.exercise.primary_muscle.slug,
                'last_date': row.session.started_at.date().isoformat(),
            })
            if len(out) >= 15:
                break
        return Response(out)

    @action(detail=False, methods=['get'], url_path='today')
    def today(self, request):
        program = JourneyProgram.objects.filter(user=request.user, active=True).first()
        if not program:
            return Response({'program': None, 'today': None})
        plan_state = reconcile_plan(program)
        requested_date_str = request.query_params.get('date')
        if requested_date_str:
            try:
                target_date = date.fromisoformat(requested_date_str)
            except ValueError:
                return Response({'detail': 'Invalid date format (use YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            target_date = timezone.localdate()

        is_pre_start = bool(program.start_date and target_date < program.start_date)
        days_until_start = (program.start_date - target_date).days if is_pre_start else 0

        # 1. Did the user complete a workout session on target_date?
        session_on_date = WorkoutSession.objects.filter(
            user=request.user, started_at__date=target_date
        ).order_by('-started_at').first()

        day = None
        if session_on_date:
            day = program.days.filter(completed_session=session_on_date).first()

        # 2. If no linked session and not pre-start, check scheduled or active day
        if not day and not is_pre_start:
            if requested_date_str:
                day = program.days.filter(scheduled_date=target_date).first()
                if not day:
                    day_number = (target_date - program.start_date).days + 1
                    if day_number >= 1:
                        day = program.days.filter(day_number=day_number).first()
            else:
                # On today without a logged workout, show the current active day
                day = program.days.filter(day_number=program.current_day).first()

        upcoming_start_day = None
        if is_pre_start:
            upcoming_start_day = program.days.filter(day_number=1).first()

        if day:
            day = program.days.filter(id=day.id).select_related(
                'program', 'routine', 'completed_session'
            ).prefetch_related(
                'routine__exercises__exercise',
                'routine__exercises__exercise__primary_muscle',
                'completed_session__exercises',
                'completed_session__exercises__exercise',
                'completed_session__exercises__exercise__primary_muscle',
                'completed_session__exercises__sets',
            ).first()

        return Response({
            'program': {
                'id': str(program.id),
                'name': program.name,
                'mode': program.mode,
                'mode_label': dict(JourneyProgram.MODE_CHOICES).get(program.mode, program.mode),
                'start_date': program.start_date.isoformat() if program.start_date else None,
                'original_end_date': program.original_end_date.isoformat() if program.original_end_date else None,
                'effective_end_date': program.effective_end_date.isoformat() if program.effective_end_date else None,
                'current_day': program.current_day,
                'duration_days': program.duration_days,
            },
            'plan_state': plan_state,
            'is_pre_start': is_pre_start,
            'days_until_start': days_until_start,
            'today': ProgramDaySerializer(day, context={'request': request}).data if day else None,
            'upcoming_start_day': ProgramDaySerializer(upcoming_start_day, context={'request': request}).data if upcoming_start_day else None,
        })

    @action(detail=False, methods=['get'], url_path='day-status')
    def day_status(self, request):
        """
        Cheap check for a client holding an unfinished local draft for a given date:
        is that day already considered done server-side, by any route (a real logged
        session, a self-reported 'Completed' day, or a program day marked complete)?
        If so, offering "Resume" on a stale local draft risks a confusing duplicate
        (BUG-09) — the client should offer to discard the draft instead.
        """
        date_str = request.query_params.get('date')
        try:
            requested = date.fromisoformat(date_str) if date_str else timezone.localdate()
        except ValueError:
            return Response({'detail': 'Invalid date format (use YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)

        sessions = WorkoutSession.objects.filter(user=request.user, started_at__date=requested).order_by('started_at')
        session = sessions.first()

        daily_log = DailyLog.objects.filter(user=request.user, date=requested).first()
        self_reported_completed = bool(daily_log and daily_log.day_status == 'COMPLETED')

        program_day_completed = False
        program = JourneyProgram.objects.filter(user=request.user, active=True).first()
        if program:
            # A completed ProgramDay with a real logged session belongs on the date
            # it was actually completed, not a naive start_date + day_number offset
            # — that offset drifts from the truth the moment a day is skipped or
            # logged out of order (same reasoning as the calendar endpoint's
            # program_days_map, which this mirrors so the two never disagree about
            # whether a given date is done).
            session_matched = program.days.filter(
                status='COMPLETED', completed_session__started_at__date=requested
            ).exists()
            if session_matched:
                program_day_completed = True
            elif program.start_date:
                # A day marked COMPLETED with no backing session (e.g. manually
                # marked done) has no session date to anchor to, so this can only
                # fall back to the day-number offset for that one case.
                day_number = (requested - program.start_date).days + 1
                pd = program.days.filter(day_number=day_number, completed_session__isnull=True).first()
                program_day_completed = bool(pd and pd.status == 'COMPLETED')

        return Response({
            'date': requested.isoformat(),
            'has_session': session is not None,
            'session_id': str(session.id) if session else None,
            'self_reported_completed': self_reported_completed,
            'program_day_completed': program_day_completed,
            'is_already_done': session is not None or self_reported_completed or program_day_completed,
        })

    @action(detail=False, methods=['get'], url_path='plan')
    def plan(self, request):
        program = JourneyProgram.objects.filter(user=request.user, active=True).first()
        if not program:
            return Response({'program': None, 'days': []})
        plan_state = reconcile_plan(program)
        days = program.days.select_related('routine', 'completed_session').prefetch_related(
            'routine__exercises__exercise',
            'routine__exercises__exercise__primary_muscle',
            'completed_session__exercises',
            'completed_session__exercises__exercise',
            'completed_session__exercises__exercise__primary_muscle',
            'completed_session__exercises__sets',
        ).order_by('day_number')

        # Which weekdays (1=Mon..7=Sun) are currently configured as training
        # days going forward, so the "edit rest days" picker can show what's
        # already selected. Each day's weekday is fixed at creation (see
        # plan_generator.generate_roadmap), so one full cycle of the still-open
        # days is enough to read off the pattern.
        upcoming_days = [d for d in days if d.status == 'UPCOMING']
        weekdays = sorted({
            (d.scheduled_date or (program.start_date + timedelta(days=d.day_number - 1))).isoweekday()
            for d in upcoming_days[:7] if not d.is_optional
        })

        return Response({
            'program': {
                'id': str(program.id),
                'name': program.name,
                'mode': program.mode,
                'mode_label': dict(JourneyProgram.MODE_CHOICES).get(program.mode, program.mode),
                'start_date': program.start_date,
                'original_end_date': program.original_end_date,
                'effective_end_date': program.effective_end_date,
                'current_day': program.current_day,
                'duration_days': program.duration_days,
                'start_weight_kg': program.start_weight_kg,
                'target_weight_kg': program.target_weight_kg,
                'target_weekly_rate_kg': program.target_weekly_rate_kg,
                'target_cardio_minutes_early': program.target_cardio_minutes_early,
                'target_cardio_minutes_later': program.target_cardio_minutes_later,
                'weekdays': weekdays,
            },
            'plan_state': plan_state,
            'days': ProgramDaySerializer(days, many=True, context={'request': request}).data,
        })

    @action(detail=False, methods=['post'], url_path='extend-plan')
    @transaction.atomic
    def extend_plan(self, request):
        program = JourneyProgram.objects.select_for_update().filter(user=request.user, active=True).first()
        if not program:
            return Response({'error': 'No active plan.'}, status=status.HTTP_404_NOT_FOUND)
        state = reconcile_plan(program)
        missed = list(program.days.select_related('routine').filter(status='MISSED').order_by('scheduled_date', 'day_number'))
        if program.extension_status != 'NONE' or program.plan_status != 'COMPLETED' or not missed:
            return Response({'error': 'This plan is not eligible for extension.', 'plan_state': state}, status=status.HTTP_409_CONFLICT)

        extension_days = len(missed)
        last_day = program.days.order_by('-scheduled_date', '-day_number').first()
        last_date = last_day.scheduled_date if last_day and last_day.scheduled_date else program.effective_end_date
        next_day_number = max(program.duration_days, program.days.order_by('-day_number').first().day_number if program.days.exists() else 0) + 1
        for missed_day in missed:
            ProgramDay.objects.create(
                program=program,
                day_number=next_day_number,
                scheduled_date=last_date + timedelta(days=1),
                routine=missed_day.routine,
                label=f'Make-up: {missed_day.label or missed_day.routine.name}',
                is_optional=False,
                status='UPCOMING',
                workout_payload=missed_day.workout_payload,
                meal_payload=missed_day.meal_payload,
                macro_targets=missed_day.macro_targets,
                expected_weight_kg=missed_day.expected_weight_kg,
            )
            last_date += timedelta(days=1)
            next_day_number += 1
        program.effective_end_date = last_date
        program.extension_days += extension_days
        program.extension_status = 'ACCEPTED'
        program.plan_status = 'ACTIVE'
        program.save(update_fields=['effective_end_date', 'extension_days', 'extension_status', 'plan_status', 'updated_at'])
        return Response({'success': True, 'plan_state': reconcile_plan(program)})

    @action(detail=False, methods=['post'], url_path='decline-plan-extension')
    @transaction.atomic
    def decline_plan_extension(self, request):
        program = JourneyProgram.objects.select_for_update().filter(user=request.user, active=True).first()
        if not program:
            return Response({'error': 'No active plan.'}, status=status.HTTP_404_NOT_FOUND)
        state = reconcile_plan(program)
        if program.plan_status != 'COMPLETED' or program.extension_status != 'NONE':
            return Response({'plan_state': state})
        program.extension_status = 'DECLINED'
        program.save(update_fields=['extension_status', 'updated_at'])
        return Response({'success': True, 'plan_state': build_plan_state(program)})

    @action(detail=False, methods=['post'], url_path='update-program-day')
    def update_program_day(self, request):
        user = request.user
        day_number = request.data.get('day_number')
        new_status = request.data.get('status')
        if not day_number or new_status not in ('COMPLETED', 'MISSED', 'UPCOMING', 'REST'):
            return Response({'error': 'day_number and valid status (COMPLETED, MISSED, UPCOMING, REST) required.'}, status=status.HTTP_400_BAD_REQUEST)
        program = JourneyProgram.objects.filter(user=user, active=True).first()
        if not program:
            return Response({'error': 'No active program.'}, status=status.HTTP_404_NOT_FOUND)
        pd = program.days.filter(day_number=int(day_number)).first()
        if not pd:
            return Response({'error': 'Program day not found.'}, status=status.HTTP_404_NOT_FOUND)
        pd.status = new_status
        pd.save(update_fields=['status', 'updated_at'])
        if new_status in ('COMPLETED', 'MISSED', 'REST') and int(day_number) == program.current_day:
            next_day = program.days.filter(day_number__gt=program.current_day, status='UPCOMING').order_by('day_number').first()
            if next_day:
                program.current_day = next_day.day_number
                program.save(update_fields=['current_day', 'updated_at'])
        elif new_status == 'UPCOMING' and int(day_number) < program.current_day:
            program.current_day = int(day_number)
            program.save(update_fields=['current_day', 'updated_at'])
        return Response({'success': True, 'day_number': day_number, 'status': new_status, 'current_day': program.current_day})

    @action(detail=False, methods=['post'], url_path='swap-exercise')
    def swap_exercise(self, request):
        """
        Replace one exercise on a specific program day with a different one, without
        touching the shared Routine template (which other days may reuse). Sending the
        day's own original exercise_id clears the swap and restores the recommendation.
        """
        user = request.user
        day_number = request.data.get('day_number')
        routine_exercise_id = request.data.get('routine_exercise_id')
        new_exercise_id = request.data.get('exercise_id')
        if not day_number or not routine_exercise_id or not new_exercise_id:
            return Response(
                {'error': 'day_number, routine_exercise_id and exercise_id are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        program = JourneyProgram.objects.filter(user=user, active=True).first()
        if not program:
            return Response({'error': 'No active program.'}, status=status.HTTP_404_NOT_FOUND)

        program_day = program.days.filter(day_number=int(day_number)).select_related('routine').first()
        if not program_day:
            return Response({'error': 'Program day not found.'}, status=status.HTTP_404_NOT_FOUND)

        routine_exercise = RoutineExercise.objects.filter(
            id=routine_exercise_id, routine_id=program_day.routine_id
        ).first()
        if not routine_exercise:
            return Response({'error': "Exercise not found on this day's routine."}, status=status.HTTP_404_NOT_FOUND)

        new_exercise = Exercise.objects.filter(id=new_exercise_id).first()
        if not new_exercise:
            return Response({'error': 'Replacement exercise not found.'}, status=status.HTTP_404_NOT_FOUND)

        if str(new_exercise.id) == str(routine_exercise.exercise_id):
            ProgramDayExerciseSwap.objects.filter(program_day=program_day, routine_exercise=routine_exercise).delete()
        else:
            ProgramDayExerciseSwap.objects.update_or_create(
                program_day=program_day, routine_exercise=routine_exercise,
                defaults={'replacement_exercise': new_exercise}
            )

        day = program.days.filter(day_number=int(day_number)).select_related('routine').prefetch_related(
            'routine__exercises__exercise', 'routine__exercises__exercise__primary_muscle'
        ).first()
        return Response(ProgramDaySerializer(day, context={'request': request}).data)

    @action(detail=False, methods=['post'], url_path='edit-program-day')
    @transaction.atomic
    def edit_program_day(self, request):
        """
        Manually rewrite a specific program day's exercise list (sets, reps, rest,
        RPE, suggested load, notes, plus adding/removing/reordering exercises).
        Writes the override onto this ProgramDay's workout_payload rather than the
        shared Routine template, so other days reusing that same Routine (a weekly
        rotation slot, for example) are left untouched -- same scoping rule as
        swap-exercise above.
        """
        user = request.user
        day_number = request.data.get('day_number')
        exercises_data = request.data.get('exercises')
        if not day_number or not isinstance(exercises_data, list) or not exercises_data:
            return Response(
                {'error': 'day_number and a non-empty exercises list are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        program = JourneyProgram.objects.filter(user=user, active=True).first()
        if not program:
            return Response({'error': 'No active program.'}, status=status.HTTP_404_NOT_FOUND)

        program_day = program.days.filter(day_number=int(day_number)).first()
        if not program_day:
            return Response({'error': 'Program day not found.'}, status=status.HTTP_404_NOT_FOUND)

        exercise_ids = [item.get('exercise_id') for item in exercises_data if item.get('exercise_id')]
        exercise_map = {
            str(ex.id): ex
            for ex in Exercise.objects.filter(id__in=exercise_ids).select_related('primary_muscle')
        }

        payload_exercises = []
        for idx, item in enumerate(exercises_data):
            ex_obj = exercise_map.get(str(item.get('exercise_id')))
            if not ex_obj:
                return Response(
                    {'error': f"Exercise not found: {item.get('exercise_id')}"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            try:
                target_sets = max(1, int(item.get('target_sets') or 3))
                rest_seconds = max(0, int(item.get('rest_seconds') or 90))
            except (TypeError, ValueError):
                return Response({'error': 'target_sets and rest_seconds must be numbers.'}, status=status.HTTP_400_BAD_REQUEST)

            target_rpe = item.get('target_rpe')
            suggested_weight_kg = item.get('suggested_weight_kg')
            try:
                target_rpe = float(target_rpe) if target_rpe not in (None, '') else None
                suggested_weight_kg = float(suggested_weight_kg) if suggested_weight_kg not in (None, '') else None
            except (TypeError, ValueError):
                return Response({'error': 'target_rpe and suggested_weight_kg must be numbers.'}, status=status.HTTP_400_BAD_REQUEST)

            payload_exercises.append({
                'exercise': str(ex_obj.id),
                'exercise_id': str(ex_obj.id),
                'exercise_name': ex_obj.name,
                'primary_muscle': ex_obj.primary_muscle.name if ex_obj.primary_muscle_id else '',
                'order': idx,
                'target_sets': target_sets,
                'target_reps': str(item.get('target_reps') or '8-12')[:20],
                'rest_seconds': rest_seconds,
                'target_rpe': target_rpe,
                'suggested_weight_kg': suggested_weight_kg,
                'focus': str(item.get('focus') or '')[:80],
                'notes': str(item.get('notes') or ''),
            })

        program_day.workout_payload = {'exercises': payload_exercises, 'source': 'manual_edit'}
        program_day.save(update_fields=['workout_payload', 'updated_at'])

        day = program.days.filter(day_number=int(day_number)).select_related('routine').prefetch_related(
            'routine__exercises__exercise', 'routine__exercises__exercise__primary_muscle'
        ).first()
        return Response(ProgramDaySerializer(day, context={'request': request}).data)

    @action(detail=False, methods=['get'], url_path='journey-history')
    def journey_history(self, request):
        programs = JourneyProgram.objects.filter(user=request.user).annotate(
            completed_days=Count('days', filter=Q(days__status='COMPLETED', days__completed_session__isnull=False)),
            missed_days=Count('days', filter=Q(days__status='MISSED')),
        ).order_by('-start_date', '-created_at')

        journeys = [
            {
                'id': str(p.id),
                'name': p.name,
                'mode': p.mode,
                'mode_label': dict(JourneyProgram.MODE_CHOICES).get(p.mode, p.mode),
                'start_date': str(p.start_date),
                'duration_days': p.duration_days,
                'current_day': p.current_day,
                'completed_days': p.completed_days,
                'missed_days': p.missed_days,
                'active': p.active,
                'archived_at': p.archived_at.isoformat() if p.archived_at else None,
                'start_weight_kg': p.start_weight_kg,
                'target_weight_kg': p.target_weight_kg,
            }
            for p in programs
        ]
        return Response({'journeys': journeys})

    @action(detail=False, methods=['get'], url_path='journey/(?P<journey_id>[^/.]+)')
    def journey_detail(self, request, journey_id=None):
        program = JourneyProgram.objects.filter(user=request.user, id=journey_id).select_related('focus_exercise').first()
        if not program:
            return Response({'error': 'Journey not found.'}, status=status.HTTP_404_NOT_FOUND)

        plan_state = reconcile_plan(program)

        days = program.days.select_related('routine', 'completed_session').prefetch_related(
            'routine__exercises__exercise',
            'routine__exercises__exercise__primary_muscle',
            'completed_session__exercises__exercise',
            'completed_session__exercises__exercise__primary_muscle',
            'completed_session__exercises__sets',
        ).order_by('day_number')

        days_data = []
        completed_days = 0
        missed_days = 0
        for d in days:
            entry = ProgramDaySerializer(d).data
            entry['completed_session'] = WorkoutSessionSerializer(d.completed_session).data if d.completed_session else None
            days_data.append(entry)
            if d.status == 'COMPLETED' and d.completed_session_id:
                completed_days += 1
            elif d.status == 'MISSED':
                missed_days += 1

        start_date = program.start_date
        original_end = program.original_end_date or start_date + timedelta(days=program.duration_days - 1)
        end_date = program.effective_end_date or original_end
        today = timezone.localdate()
        range_end = min(end_date, today)

        weight_log = list(
            WeightEntry.objects.filter(user=request.user, date__gte=start_date, date__lte=end_date)
            .order_by('date')
            .values('date', 'weight_kg', 'body_fat_pct', 'notes')
        )
        cardio_log = list(
            CardioEntry.objects.filter(user=request.user, date__gte=start_date, date__lte=end_date)
            .order_by('date')
            .values('id', 'date', 'modality', 'duration_minutes', 'intensity', 'heart_rate', 'target_zone', 'completed')
        )
        measurements_log = list(
            BodyMeasurement.objects.filter(user=request.user, date__gte=start_date, date__lte=end_date)
            .order_by('date')
            .values(
                'date', 'neck_cm', 'shoulders_cm', 'chest_cm', 'waist_cm', 'hips_cm',
                'arms_cm', 'biceps_left_cm', 'biceps_right_cm', 'forearms_cm',
                'thighs_cm', 'thigh_left_cm', 'thigh_right_cm', 'calves_cm', 'calf_left_cm', 'calf_right_cm',
            )
        )

        pacing = calculate_journey_pacing(request.user, program)

        personal_records = [
            {
                'exercise': pr.exercise.name,
                'primary_muscle': pr.exercise.primary_muscle.name if pr.exercise.primary_muscle else None,
                'max_weight_kg': pr.max_weight_kg,
                'reps': pr.reps,
                'estimated_one_rep_max': pr.estimated_one_rep_max,
                'achieved_at': str(pr.achieved_at),
            }
            for pr in PersonalRecord.objects.filter(
                user=request.user, achieved_at__gte=start_date, achieved_at__lte=range_end
            ).select_related('exercise', 'exercise__primary_muscle').order_by('-achieved_at')
        ]

        # All logged sessions in the journey window (including ones not tied to a program day)
        all_sessions = list(
            WorkoutSession.objects.filter(
                user=request.user, started_at__date__gte=start_date, started_at__date__lte=end_date
            ).prefetch_related('exercises__sets', 'exercises__exercise__primary_muscle').order_by('started_at')
        )

        total_volume_kg = round(sum(s.total_volume_kg() for s in all_sessions), 1)
        total_sets = sum(
            1 for s in all_sessions for we in s.exercises.all() for st in we.sets.all() if st.completed
        )
        total_training_minutes = round(sum(s.duration_seconds for s in all_sessions) / 60)
        session_rpes = [s.overall_rpe for s in all_sessions if s.overall_rpe]
        avg_session_rpe = round(sum(session_rpes) / len(session_rpes), 1) if session_rpes else None

        best_session = max(all_sessions, key=lambda s: s.total_volume_kg(), default=None)
        best_session_data = None
        if best_session and best_session.total_volume_kg() > 0:
            best_session_data = {
                'title': best_session.title,
                'date': best_session.started_at.strftime('%Y-%m-%d'),
                'volume_kg': round(best_session.total_volume_kg(), 1),
            }

        muscle_counter = Counter()
        for s in all_sessions:
            for we in s.exercises.all():
                completed_sets = sum(1 for st in we.sets.all() if st.completed)
                if completed_sets and we.exercise.primary_muscle:
                    muscle_counter[we.exercise.primary_muscle.name] += completed_sets
        # No artificial cutoff here — the frontend paginates the full list.
        muscle_breakdown = [
            {'muscle': muscle, 'sets': count}
            for muscle, count in muscle_counter.most_common()
        ]

        volume_trend = [
            {
                'date': s.started_at.strftime('%Y-%m-%d'),
                'label': s.started_at.strftime('%b %d'),
                'title': s.title,
                'volume_kg': round(s.total_volume_kg(), 1),
                'duration_min': round(s.duration_seconds / 60),
            }
            for s in all_sessions
        ]

        # Fall back to the pacing engine's resolved baseline (nearest prior weigh-in, or
        # profile weight) when the program itself was started without a start weight.
        pacing_velocity = pacing.get('velocity') or {}
        start_weight = program.start_weight_kg if program.start_weight_kg else pacing_velocity.get('start_weight')
        current_weight = weight_log[-1]['weight_kg'] if weight_log else start_weight
        weight_change = round(current_weight - start_weight, 2) if (current_weight is not None and start_weight is not None) else None

        waist_readings = [m['waist_cm'] for m in measurements_log if m['waist_cm'] is not None]
        start_waist = waist_readings[0] if waist_readings else None
        current_waist = waist_readings[-1] if waist_readings else None
        waist_change = round(current_waist - start_waist, 1) if (start_waist is not None and current_waist is not None) else None

        # Nutrition adherence across the journey window
        days_in_range = max(0, (range_end - start_date).days + 1)
        nutrition_days = list(
            NutritionDay.objects.filter(user=request.user, date__gte=start_date, date__lte=range_end)
            .prefetch_related('meals')
        )
        # Judge the plan against the targets that applied when it ended, not today's.
        macro_target = TargetTimeline(request.user).on(range_end)
        nutrition_summary = None
        if nutrition_days:
            avg_calories = round(sum(nd.total_calories() for nd in nutrition_days) / len(nutrition_days))
            avg_protein = round(sum(nd.total_protein() for nd in nutrition_days) / len(nutrition_days), 1)
            nutrition_summary = {
                'days_logged': len(nutrition_days),
                'days_in_range': days_in_range,
                'avg_calories': avg_calories,
                'calories_target': macro_target.daily_calories,
                'avg_protein_g': avg_protein,
                'protein_target_g': macro_target.protein_g,
            }

        # Backend calculations for Plan History & Progress telemetry
        start_bf = weight_log[0].get('body_fat_pct') if (weight_log and weight_log[0].get('body_fat_pct')) else None
        current_bf = weight_log[-1].get('body_fat_pct') if (weight_log and weight_log[-1].get('body_fat_pct')) else None
        fat_burned_kg = 0.0
        if start_weight and current_weight:
            if start_bf and current_bf:
                start_fat_mass = start_weight * (start_bf / 100.0)
                curr_fat_mass = current_weight * (current_bf / 100.0)
                diff = start_fat_mass - curr_fat_mass
                if diff > 0:
                    fat_burned_kg = round(diff, 3)
            elif weight_change and weight_change < 0:
                fat_burned_kg = round(abs(weight_change) * 0.85, 3)

        prescribed_count = completed_days + missed_days
        consistency_pct = round((completed_days / max(1, prescribed_count)) * 100) if prescribed_count > 0 else 0
        # Rest days are never prescribed workouts, so the denominator here is the
        # plan's scheduled (non-rest) day count, not every calendar day in range.
        scheduled_workout_count = plan_state['scheduled_workout_count']
        completion_rate_pct = round((completed_days / max(1, scheduled_workout_count)) * 100)

        # Today's nutrition status calculation
        today_nd = NutritionDay.objects.filter(user=request.user, date=today).first()
        today_cal = today_nd.total_calories() if today_nd else 0
        target_cal = macro_target.daily_calories if macro_target else 2000
        today_pct = round((today_cal / max(1, target_cal)) * 100) if today_cal > 0 else 0
        today_meals_cnt = today_nd.meals.count() if (today_nd and today_nd.meals.exists()) else 0
        nutrition_status = {
            'consumed_calories': today_cal,
            'target_calories': target_cal,
            'percentage': today_pct,
            'meals_logged': today_meals_cnt,
            'label': f"{today_pct}% Cal / {today_meals_cnt} meals logged today" if today_meals_cnt > 0 else "No meals logged today",
            'is_on_track': today_cal <= target_cal,
        }

        # Weekly training frequency and volume buckets
        weekly_frequency = []
        for w_idx in range(4):
            w_start = today - timedelta(days=(3 - w_idx) * 7 + today.weekday())
            w_end = w_start + timedelta(days=6)
            w_sessions = [s for s in all_sessions if w_start <= s.started_at.date() <= w_end]
            w_vol = round(sum(s.total_volume_kg() for s in w_sessions), 1)
            w_dur = round(sum(s.duration_seconds for s in w_sessions) / 60)
            w_sets = sum(1 for s in w_sessions for we in s.exercises.all() for st in we.sets.all() if st.completed)
            wk_num = w_start.isocalendar()[1]
            weekly_frequency.append({
                'label': f"Wk {wk_num}",
                'workout_count': len(w_sessions),
                'volume_kg': w_vol,
                'sets_count': w_sets,
                'duration_minutes': w_dur,
            })

        # Aggregated Exercise Performance & Stats Table
        exercise_agg = {}
        for s in all_sessions:
            for we in s.exercises.all():
                ex_name = we.exercise.name
                muscle = we.exercise.primary_muscle.name if we.exercise.primary_muscle else 'Full Body'
                if ex_name not in exercise_agg:
                    exercise_agg[ex_name] = {
                        'exercise': ex_name,
                        'category': muscle,
                        'best_weight_kg': 0.0,
                        'best_reps': 0,
                        'total_volume_kg': 0.0,
                        'estimated_1rm': 0.0,
                        'best_date': s.started_at.strftime('%Y-%m-%d'),
                    }
                for st in we.sets.all():
                    if st.completed:
                        w = float(st.weight_kg)
                        r = st.reps
                        vol = w * r
                        exercise_agg[ex_name]['total_volume_kg'] += vol
                        e1rm = round(w * (1 + r / 30.0), 1) if r > 1 else w
                        if w > exercise_agg[ex_name]['best_weight_kg'] or (w == exercise_agg[ex_name]['best_weight_kg'] and r > exercise_agg[ex_name]['best_reps']):
                            exercise_agg[ex_name]['best_weight_kg'] = w
                            exercise_agg[ex_name]['best_reps'] = r
                            exercise_agg[ex_name]['best_date'] = s.started_at.strftime('%Y-%m-%d')
                        if e1rm > exercise_agg[ex_name]['estimated_1rm']:
                            exercise_agg[ex_name]['estimated_1rm'] = e1rm

        exercise_stats = sorted(
            [
                {
                    **item,
                    'total_volume_kg': round(item['total_volume_kg'], 1),
                }
                for item in exercise_agg.values()
            ],
            key=lambda x: x['total_volume_kg'],
            reverse=True
        )[:15]

        summary = {
            'total_workouts': len(all_sessions),
            'total_volume_kg': total_volume_kg,
            'total_sets': total_sets,
            'total_training_minutes': total_training_minutes,
            'avg_session_rpe': avg_session_rpe,
            'best_session': best_session_data,
            'muscle_breakdown': muscle_breakdown,
            'start_weight_kg': start_weight,
            'current_weight_kg': current_weight,
            'weight_change_kg': weight_change,
            'fat_burned_kg': fat_burned_kg,
            'consistency_pct': consistency_pct,
            'completion_rate_pct': completion_rate_pct,
            'nutrition_status': nutrition_status,
            'weekly_frequency': weekly_frequency,
            'exercise_stats': exercise_stats,
            'start_waist_cm': start_waist,
            'current_waist_cm': current_waist,
            'waist_change_cm': waist_change,
            'total_cardio_minutes': sum(c['duration_minutes'] for c in cardio_log if c['completed']),
            'total_cardio_sessions': len(cardio_log),
        }

        return Response({
            'program': {
                'id': str(program.id),
                'name': program.name,
                'mode': program.mode,
                'mode_label': dict(JourneyProgram.MODE_CHOICES).get(program.mode, program.mode),
                'start_date': str(program.start_date),
                'end_date': str(end_date),
                'duration_days': program.duration_days,
                'current_day': program.current_day,
                # Calendar-based day count/remaining, consistent with start_date/end_date
                # above. current_day is a status-driven pointer (see plan_state.py) and
                # can drift from the calendar, so the UI's "Day X/Y" and "N days left"
                # should be built from these fields, not current_day/duration_days.
                'elapsed_calendar_days': plan_state['elapsed_calendar_days'],
                'remaining_calendar_days': plan_state['remaining_calendar_days'],
                # True count of prescribed (non-rest) workout days in the plan, for use
                # as the denominator of "X / Y sessions" instead of duration_days.
                'scheduled_workout_count': scheduled_workout_count,
                'active': program.active,
                'archived_at': program.archived_at.isoformat() if program.archived_at else None,
                'start_weight_kg': program.start_weight_kg,
                'target_weight_kg': program.target_weight_kg,
                'target_weekly_rate_kg': program.target_weekly_rate_kg,
                'target_cardio_minutes_early': program.target_cardio_minutes_early,
                'target_cardio_minutes_later': program.target_cardio_minutes_later,
                'focus_exercise_name': program.focus_exercise.name if program.focus_exercise else None,
                'target_focus_1rm': program.target_focus_1rm,
                'completed_days': completed_days,
                'missed_days': missed_days,
            },
            'pacing': pacing,
            'summary': summary,
            'personal_records': personal_records,
            'volume_trend': volume_trend,
            'days': days_data,
            'weight_log': weight_log,
            'measurements_log': measurements_log,
            'cardio_log': cardio_log,
            'nutrition_summary': nutrition_summary,
        })

    @action(detail=False, methods=['post'], url_path='start-journey')
    @transaction.atomic
    def start_journey(self, request):
        user = request.user
        data = request.data or {}

        mode = data.get('mode', 'CUT')
        if mode not in dict(JourneyProgram.MODE_CHOICES):
            mode = 'CUT'

        blueprint = data.get('blueprint')

        # Plan length comes from the member: either a day count or a target end date.
        start_date = timezone.localdate()
        raw_end_date = data.get('end_date')
        try:
            if raw_end_date:
                duration_days = (date.fromisoformat(str(raw_end_date)) - start_date).days + 1
            else:
                duration_days = int(data.get('duration_days'))
        except (ValueError, TypeError):
            return Response(
                {'detail': 'Provide duration_days or a valid end_date (YYYY-MM-DD).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        min_days, max_days = JourneyProgram.MIN_DURATION_DAYS, JourneyProgram.MAX_DURATION_DAYS
        if not min_days <= duration_days <= max_days:
            return Response(
                {'detail': f'Plan length must be between {min_days} and {max_days} days (got {duration_days}).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        name = data.get('name')
        if not name:
            if blueprint == 'CUT_60':
                name = '60-Day Recomp & Shred'
            elif blueprint == 'BULK_90':
                name = '90-Day Mass Architecture'
            elif blueprint == 'FOCUS_30':
                name = '30-Day Strength Peak'
            elif blueprint == 'HABIT_21':
                name = '21-Day Habit Lock-in'
            else:
                name = f"{duration_days}-Day {dict(JourneyProgram.MODE_CHOICES).get(mode, 'Fitness')} Journey"

        # 1. Start weight resolution & precedence
        raw_start_w = data.get('start_weight_kg')
        start_weight_kg = resolve_start_weight(user, override_kg=raw_start_w, start_date=start_date)
        if raw_start_w is not None and str(raw_start_w).strip() != '':
            try:
                if float(raw_start_w) > 0:
                    WeightEntry.objects.update_or_create(
                        user=user,
                        date=start_date,
                        defaults={'weight_kg': start_weight_kg}
                    )
            except (ValueError, TypeError):
                pass

        # Target weight & weekly rate
        raw_target_w = data.get('target_weight_kg')
        target_weight_kg = None
        if raw_target_w is not None and str(raw_target_w).strip() != '':
            try:
                val = float(raw_target_w)
                if val > 0:
                    target_weight_kg = round(val, 2)
            except (ValueError, TypeError):
                pass

        target_weekly_rate_kg = resolve_target_weekly_rate(
            mode,
            start_weight_kg=start_weight_kg,
            target_weight_kg=target_weight_kg,
            duration_days=duration_days,
            explicit_rate_kg=data.get('target_weekly_rate_kg'),
        )
        if target_weight_kg is None:
            target_weight_kg = resolve_target_weight(start_weight_kg, target_weekly_rate_kg, duration_days)

        focus_exercise = None
        focus_exercise_id = data.get('focus_exercise_id')
        if focus_exercise_id:
            focus_exercise = Exercise.objects.filter(id=focus_exercise_id).first()

        target_focus_1rm = None
        if data.get('target_focus_1rm'):
            try:
                target_focus_1rm = float(data.get('target_focus_1rm'))
            except (ValueError, TypeError):
                pass

        # 2. Non-destructive archiving of existing active journeys
        JourneyProgram.objects.filter(user=user, active=True).update(
            active=False,
            archived_at=timezone.now()
        )

        # 3. Create the new active JourneyProgram
        new_program = JourneyProgram.objects.create(
            user=user,
            name=name,
            mode=mode,
            start_date=start_date,
            duration_days=duration_days,
            original_end_date=start_date + timedelta(days=duration_days - 1),
            effective_end_date=start_date + timedelta(days=duration_days - 1),
            current_day=1,
            active=True,
            start_weight_kg=start_weight_kg,
            target_weight_kg=target_weight_kg,
            target_weekly_rate_kg=target_weekly_rate_kg,
            focus_exercise=focus_exercise,
            target_focus_1rm=target_focus_1rm,
            target_cardio_minutes_early=60 if mode == 'BULK' else (90 if mode == 'FOCUS' else 120),
            target_cardio_minutes_later=75 if mode == 'BULK' else (105 if mode == 'FOCUS' else 150),
        )

        # 4. Schedule ProgramDay rows: if blueprint is specified or matches mode, generate canonical roadmap
        from plans.models import Blueprint
        from plans.services import plan_generator
        bp_obj = None
        if blueprint:
            bp_slug = str(blueprint).lower().replace('_', '-')
            bp_obj = Blueprint.objects.filter(models.Q(slug=bp_slug) | models.Q(mode__iexact=blueprint)).first()
        if not bp_obj and mode:
            bp_obj = Blueprint.objects.filter(mode=mode).first()

        if bp_obj:
            user_inputs = {
                'mode': bp_obj.mode,
                'duration_days': duration_days,
                'current_weight_kg': start_weight_kg,
                'goal_weight_kg': target_weight_kg,
                'start_date': start_date,
            }
            roadmap = plan_generator.generate_roadmap(blueprint=bp_obj, user_inputs=user_inputs)
            placeholder_routine, _ = Routine.objects.get_or_create(
                user=user,
                name=f"{new_program.name} Plan",
                defaults={'description': 'Auto-generated for a guided plan.'}
            )
            program_days = []
            for day_data in roadmap['days']:
                program_days.append(ProgramDay(
                    program=new_program,
                    day_number=day_data['day_number'],
                    scheduled_date=day_data['date'],
                    routine=placeholder_routine,
                    label=day_data['label'],
                    is_optional=day_data['is_rest'],
                    status='UPCOMING',
                    workout_payload=day_data['workout'],
                    meal_payload=roadmap.get('meal_template'),
                    macro_targets=day_data.get('targets'),
                    expected_weight_kg=day_data.get('expected_weight_kg'),
                ))
            ProgramDay.objects.bulk_create(program_days)
        else:
            user_gym_ids = GymMembership.objects.filter(user=user, status='ACTIVE').values_list('gym_id', flat=True)
            available_routines = list(Routine.objects.filter(
                models.Q(user=user) | models.Q(gym_id__in=user_gym_ids)
            ).order_by('created_at').distinct())

            if not available_routines:
                default_r, _ = Routine.objects.get_or_create(
                    user=user,
                    name='Full Body Foundation',
                    defaults={'description': 'Core strength and full body hypertrophy.'}
                )
                available_routines = [default_r]

            num_routines = len(available_routines)
            program_days = []
            for d in range(1, duration_days + 1):
                r = available_routines[(d - 1) % num_routines]
                is_optional = ((d % 7) == 6)
                is_rest = ((d % 7) == 0)
                label = f"Day {d}: {r.name}"
                if is_rest:
                    label = f"Day {d}: Recovery & Active Rest"

                program_days.append(ProgramDay(
                    program=new_program,
                    day_number=d,
                    scheduled_date=start_date + timedelta(days=d - 1),
                    routine=r,
                    label=label,
                    is_optional=is_optional or is_rest,
                    status='UPCOMING'
                ))

            ProgramDay.objects.bulk_create(program_days)

        # Recalibrate MacroTarget for the new plan mode (BULK vs CUT etc.)
        rec = calculate_recommended_targets(user)
        target = get_or_create_macro_target(user)
        if rec.get('available'):
            for field in ('daily_calories', 'protein_g', 'carbs_g', 'fat_g'):
                setattr(target, field, rec[field])
            target.save()
        elif not target.daily_calories or not target.protein_g:
            if mode == 'BULK':
                target.daily_calories = 2700
                target.protein_g = 160
                target.carbs_g = 330
                target.fat_g = 80
            elif mode == 'CUT':
                target.daily_calories = 2160
                target.protein_g = 175
                target.carbs_g = 220
                target.fat_g = 60
            elif mode == 'RECOMP':
                target.daily_calories = 2250
                target.protein_g = 170
                target.carbs_g = 240
                target.fat_g = 65
            target.save()

        pacing_data = calculate_journey_pacing(user, new_program)

        return Response({
            'message': f"Journey successfully started: {new_program.name}",
            'program': {
                'id': str(new_program.id),
                'name': new_program.name,
                'mode': new_program.mode,
                'mode_label': dict(JourneyProgram.MODE_CHOICES).get(new_program.mode, new_program.mode),
                'start_date': str(new_program.start_date),
                'duration_days': new_program.duration_days,
                'current_day': 1,
                'start_weight_kg': new_program.start_weight_kg,
                'target_weight_kg': new_program.target_weight_kg,
                'target_weekly_rate_kg': new_program.target_weekly_rate_kg,
            },
            'pacing': pacing_data,
        }, status=status.HTTP_201_CREATED)

class RoutineViewSet(viewsets.ModelViewSet):
    serializer_class = RoutineSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        # User's active gym IDs
        user_gym_ids = GymMembership.objects.filter(user=user, status='ACTIVE').values_list('gym_id', flat=True)

        # Personal routines OR templates from gyms user belongs to (excluding archived)
        return Routine.objects.filter(
            models.Q(user=user) | models.Q(gym_id__in=user_gym_ids)
        ).filter(is_archived=False).prefetch_related('exercises__exercise').distinct()

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        if gym:
            if not GymMembership.objects.filter(
                user=self.request.user, gym=gym, role__in=('OWNER', 'TRAINER'), status='ACTIVE'
            ).exists():
                raise PermissionDenied('Only an active gym owner or trainer can create a shared routine.')
        serializer.save()

    def perform_update(self, serializer):
        instance = serializer.instance
        if instance.gym_id:
            allowed = GymMembership.objects.filter(
                user=self.request.user, gym_id=instance.gym_id,
                role__in=('OWNER', 'TRAINER'), status='ACTIVE'
            ).exists()
            if not allowed:
                raise PermissionDenied('Only an active gym owner or trainer can edit a shared routine.')
            serializer.validated_data.pop('gym', None)
            serializer.validated_data.pop('user', None)
        elif instance.user_id != self.request.user.id:
            raise PermissionDenied('You can only edit your own routine.')
        serializer.save()

    def perform_destroy(self, instance):
        user = self.request.user
        if instance.gym_id:
            # A gym template: only that gym's owner/trainer may remove it.
            is_gym_manager = GymMembership.objects.filter(
                user=user, gym_id=instance.gym_id, status='ACTIVE', role__in=('OWNER', 'TRAINER')
            ).exists()
            if not is_gym_manager:
                raise PermissionDenied('Only the gym owner or a trainer can delete a shared routine template.')
        elif instance.user_id != user.id:
            raise PermissionDenied('You can only delete your own routine.')

        if instance.program_days.filter(program__active=True).exists():
            raise ValidationError('Cannot delete a routine template currently used by an active program.')

        if instance.program_days.exists():
            # DB-002: Preserve historical program days by archiving rather than failing
            instance.is_archived = True
            instance.save(update_fields=['is_archived'])
            return

        try:
            instance.delete()
        except ProtectedError:
            instance.is_archived = True
            instance.save(update_fields=['is_archived'])

class AssignedWorkoutViewSet(viewsets.ModelViewSet):
    serializer_class = AssignedWorkoutSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        # Return workouts assigned TO the user, or workouts assigned BY the user (if trainer)
        return AssignedWorkout.objects.filter(
            models.Q(client=user) | models.Q(trainer=user)
        ).select_related('routine', 'client', 'trainer', 'gym').order_by('-scheduled_date')

    def _can_manage(self, assignment):
        return GymMembership.objects.filter(
            user=self.request.user, gym_id=assignment.gym_id,
            role__in=('OWNER', 'TRAINER'), status='ACTIVE'
        ).exists() and (
            assignment.trainer_id == self.request.user.id or
            GymMembership.objects.filter(
                user=self.request.user, gym_id=assignment.gym_id,
                role='OWNER', status='ACTIVE'
            ).exists()
        )

    def perform_create(self, serializer):
        gym = serializer.validated_data.get('gym')
        if not gym or not GymMembership.objects.filter(
            user=self.request.user, gym=gym,
            role__in=('OWNER', 'TRAINER'), status='ACTIVE'
        ).exists():
            raise PermissionDenied('Only an active gym trainer or owner can assign workouts.')
        serializer.save()

    def perform_update(self, serializer):
        if not self._can_manage(serializer.instance):
            raise PermissionDenied('Only the assigning trainer or gym owner can edit this assignment.')
        for field in ('gym', 'trainer', 'client', 'routine'):
            serializer.validated_data.pop(field, None)
        serializer.save()

    def perform_destroy(self, instance):
        if not self._can_manage(instance):
            raise PermissionDenied('Only the assigning trainer or gym owner can delete this assignment.')
        instance.delete()

    @action(detail=True, methods=['post'], url_path='feedback')
    def give_feedback(self, request, pk=None):
        assigned = self.get_object()
        if not self._can_manage(assigned):
            raise PermissionDenied('Only the assigning trainer or gym owner can provide feedback.')
        feedback = request.data.get('feedback', '')
        if not feedback:
            return Response({'error': 'Feedback text is required.'}, status=status.HTTP_400_BAD_REQUEST)

        assigned.trainer_feedback = feedback
        assigned.feedback_date = timezone.now()
        assigned.save()

        # Notify member
        Notification.objects.create(
            recipient=assigned.client,
            actor=request.user,
            gym=assigned.gym,
            verb='FEEDBACK_POSTED',
            message=f"Coach {request.user.get_full_name() or request.user.email} left feedback on your workout: {assigned.routine.name}",
            target_type='AssignedWorkout',
            target_id=str(assigned.id)
        )

        AuditLog.objects.create(
            actor=request.user,
            gym=assigned.gym,
            action='FEEDBACK_POSTED',
            resource_type='AssignedWorkout',
            resource_id=str(assigned.id),
            details={'client': assigned.client.email, 'routine': assigned.routine.name}
        )

        return Response(AssignedWorkoutSerializer(assigned).data)

class CreateWorkoutPlanView(APIView):
    """Gym Owner 'Create Workout Plan': builds a gym-template Routine and assigns
    it to a member in a single call. See WorkoutPlanCreateSerializer."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = WorkoutPlanCreateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        assigned = serializer.save()
        return Response(
            AssignedWorkoutSerializer(assigned, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )

class CardioEntryViewSet(viewsets.ModelViewSet):
    serializer_class = CardioEntrySerializer
    permission_classes = [permissions.IsAuthenticated]
    def get_queryset(self):
        return CardioEntry.objects.filter(user=self.request.user).order_by('-date')
    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class CalorieBurnHistoryView(APIView):
    """
    Daily calories-burned history for the Progress > Burn tab, so the client can
    filter it into day/week/month windows the same way nutrition history does.
    Accepts ?days=N (default 30, max 365).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        try:
            days = int(request.query_params.get('days', 30))
        except (ValueError, TypeError):
            days = 30
        days = min(max(1, days), 365)

        today = timezone.localdate()
        start_date = today - timedelta(days=days - 1)

        sessions = (
            WorkoutSession.objects.filter(user=request.user, started_at__date__gte=start_date)
            .prefetch_related('exercises__sets')
        )
        by_day = {}
        for s in sessions:
            d = s.started_at.date()
            entry = by_day.setdefault(d, {'calories_burned': 0, 'session_count': 0, 'duration_seconds': 0, 'cardio_entry_count': 0})
            entry['calories_burned'] += s.total_calories() or 0
            entry['session_count'] += 1
            entry['duration_seconds'] += s.duration_seconds or 0

        # Standalone cardio entries (not tied to a session) aren't covered by
        # WorkoutSession.total_calories() above, so fold their own calorie estimate
        # in separately. Session-linked entries are skipped here since their calories
        # are already counted via the session's sets.
        standalone_cardio = CardioEntry.objects.filter(
            user=request.user, date__gte=start_date, completed=True, session__isnull=True
        )
        for c in standalone_cardio:
            entry = by_day.setdefault(c.date, {'calories_burned': 0, 'session_count': 0, 'duration_seconds': 0, 'cardio_entry_count': 0})
            entry['calories_burned'] += c.calories or 0
            entry['duration_seconds'] += (c.duration_minutes or 0) * 60
            entry['cardio_entry_count'] += 1

        history = []
        for i in range(days):
            d = today - timedelta(days=i)
            entry = by_day.get(d, {'calories_burned': 0, 'session_count': 0, 'duration_seconds': 0, 'cardio_entry_count': 0})
            history.append({
                'date': d.isoformat(),
                'calories_burned': entry['calories_burned'],
                'session_count': entry['session_count'],
                'duration_seconds': entry['duration_seconds'],
                'has_workout': entry['session_count'] > 0 or entry['cardio_entry_count'] > 0,
            })

        return Response({'history': history})
