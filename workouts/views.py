import uuid
from core.query_params import apply_date_range
from datetime import date, timedelta
from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError, NotFound
from core.exceptions import Conflict
from rest_framework.response import Response
from rest_framework.views import APIView
from django.utils import timezone
from django.db import models, transaction
from django.db.models import ProtectedError
from django.db.models import Count, Q
from .models import Routine, RoutineExercise, AssignedWorkout, WorkoutSession, WorkoutExercise, JourneyProgram, ProgramDay, CardioEntry, ProgramDayExerciseSwap
from progress.records import recompute_personal_records
from .serializers import RoutineSerializer, AssignedWorkoutSerializer, WorkoutSessionSerializer, ProgramDaySerializer, CardioEntrySerializer, WorkoutPlanCreateSerializer
from .services import build_journey_detail
from exercises.models import Exercise
from memberships.models import TrainerClientAssignment, GymMembership
from progress.models import DailyLog
from core.models import AuditLog
from notifications.models import Notification
from .plan_state import reconcile_plan, build_plan_state, sync_current_day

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
                trainer_membership__status='ACTIVE',
                client_membership__user_id=client_id,
                client_membership__status='ACTIVE',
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
                    sync_current_day(pd.program)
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
        if ids:
            qs = WorkoutExercise.objects.filter(session__user=request.user, exercise_id__in=ids)
            if exclude:
                qs = qs.exclude(session_id=exclude)
            rows = qs.select_related('session').prefetch_related('sets').order_by('exercise_id', '-session__started_at')
            for latest in rows:
                ex_key = str(latest.exercise_id)
                if ex_key in result:
                    continue
                result[ex_key] = {
                    'date': timezone.localtime(latest.session.started_at).date().isoformat(),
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
                'last_date': timezone.localtime(row.session.started_at).date().isoformat(),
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
                raise ValidationError('Invalid date format (use YYYY-MM-DD).')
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
            raise ValidationError('Invalid date format (use YYYY-MM-DD).')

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
            raise NotFound('No active plan.')
        state = reconcile_plan(program)
        missed = list(program.days.select_related('routine').filter(status='MISSED').order_by('scheduled_date', 'day_number'))
        if program.extension_status != 'NONE' or program.plan_status != 'COMPLETED' or not missed:
            raise Conflict({'message': 'This plan is not eligible for extension.', 'plan_state': state})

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
            raise NotFound('No active plan.')
        state = reconcile_plan(program)
        if program.plan_status != 'COMPLETED' or program.extension_status != 'NONE':
            return Response({'plan_state': state})
        program.extension_status = 'DECLINED'
        program.save(update_fields=['extension_status', 'updated_at'])
        return Response({'success': True, 'plan_state': build_plan_state(program)})

    @staticmethod
    def _parse_day_number(raw):
        try:
            val = int(raw)
        except (TypeError, ValueError):
            raise ValidationError({'day_number': 'day_number must be a positive integer.'})
        if val < 1:
            raise ValidationError({'day_number': 'day_number must be a positive integer.'})
        return val

    @action(detail=False, methods=['post'], url_path='update-program-day')
    def update_program_day(self, request):
        user = request.user
        day_number = request.data.get('day_number')
        new_status = request.data.get('status')
        if not day_number or new_status not in ('COMPLETED', 'MISSED', 'UPCOMING', 'REST'):
            raise ValidationError('day_number and valid status (COMPLETED, MISSED, UPCOMING, REST) required.')
        day_num = self._parse_day_number(day_number)
        program = JourneyProgram.objects.filter(user=user, active=True).first()
        if not program:
            raise NotFound('No active program.')
        pd = program.days.filter(day_number=day_num).first()
        if not pd:
            raise NotFound('Program day not found.')
        pd.status = new_status
        pd.save(update_fields=['status', 'updated_at'])
        if new_status in ('COMPLETED', 'MISSED', 'REST') and day_num == program.current_day:
            next_day = program.days.filter(day_number__gt=program.current_day, status='UPCOMING').order_by('day_number').first()
            if next_day:
                program.current_day = next_day.day_number
                program.save(update_fields=['current_day', 'updated_at'])
        elif new_status == 'UPCOMING' and day_num < program.current_day:
            program.current_day = day_num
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
            raise ValidationError('day_number, routine_exercise_id and exercise_id are required.')
        day_num = self._parse_day_number(day_number)

        program = JourneyProgram.objects.filter(user=user, active=True).first()
        if not program:
            raise NotFound('No active program.')

        program_day = program.days.filter(day_number=day_num).select_related('routine').first()
        if not program_day:
            raise NotFound('Program day not found.')

        routine_exercise = RoutineExercise.objects.filter(
            id=routine_exercise_id, routine_id=program_day.routine_id
        ).first()
        if not routine_exercise:
            raise NotFound("Exercise not found on this day's routine.")

        new_exercise = Exercise.objects.filter(id=new_exercise_id).first()
        if not new_exercise:
            raise NotFound('Replacement exercise not found.')

        if str(new_exercise.id) == str(routine_exercise.exercise_id):
            ProgramDayExerciseSwap.objects.filter(program_day=program_day, routine_exercise=routine_exercise).delete()
        else:
            ProgramDayExerciseSwap.objects.update_or_create(
                program_day=program_day, routine_exercise=routine_exercise,
                defaults={'replacement_exercise': new_exercise}
            )

        day = program.days.filter(day_number=day_num).select_related('routine').prefetch_related(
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
            raise ValidationError('day_number and a non-empty exercises list are required.')
        day_num = self._parse_day_number(day_number)

        program = JourneyProgram.objects.filter(user=user, active=True).first()
        if not program:
            raise NotFound('No active program.')

        program_day = program.days.filter(day_number=day_num).first()
        if not program_day:
            raise NotFound('Program day not found.')

        exercise_ids = [item.get('exercise_id') for item in exercises_data if item.get('exercise_id')]
        exercise_map = {
            str(ex.id): ex
            for ex in Exercise.objects.filter(id__in=exercise_ids).select_related('primary_muscle')
        }

        payload_exercises = []
        for idx, item in enumerate(exercises_data):
            ex_obj = exercise_map.get(str(item.get('exercise_id')))
            if not ex_obj:
                raise ValidationError(f"Exercise not found: {item.get('exercise_id')}")
            try:
                target_sets = max(1, int(item.get('target_sets') or 3))
                rest_seconds = max(0, int(item.get('rest_seconds') or 90))
            except (TypeError, ValueError):
                raise ValidationError('target_sets and rest_seconds must be numbers.')

            target_rpe = item.get('target_rpe')
            suggested_weight_kg = item.get('suggested_weight_kg')
            try:
                target_rpe = float(target_rpe) if target_rpe not in (None, '') else None
                suggested_weight_kg = float(suggested_weight_kg) if suggested_weight_kg not in (None, '') else None
            except (TypeError, ValueError):
                raise ValidationError('target_rpe and suggested_weight_kg must be numbers.')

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

        day = program.days.filter(day_number=day_num).select_related('routine').prefetch_related(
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
            raise NotFound('Journey not found.')
        return Response(build_journey_detail(request.user, program, {'request': request}))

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
        if assignment.gym_id is None:
            return assignment.trainer_id == self.request.user.id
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
            raise ValidationError('Feedback text is required.')

        assigned.trainer_feedback = feedback
        assigned.feedback_date = timezone.now()
        assigned.save()

        # Notify member
        routine_label = assigned.routine.name if assigned.routine else 'Assigned workout'
        Notification.objects.create(
            recipient=assigned.client,
            actor=request.user,
            gym=assigned.gym,
            verb='FEEDBACK_POSTED',
            message=f"Coach {request.user.get_full_name() or request.user.email} left feedback on your workout: {routine_label}",
            target_type='AssignedWorkout',
            target_id=str(assigned.id)
        )

        AuditLog.objects.create(
            actor=request.user,
            gym=assigned.gym,
            action='FEEDBACK_POSTED',
            resource_type='AssignedWorkout',
            resource_id=str(assigned.id),
            details={'client': assigned.client.email, 'routine': routine_label}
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
            d = timezone.localtime(s.started_at).date()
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
