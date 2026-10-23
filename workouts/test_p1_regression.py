from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from gyms.models import Gym
from users.models import User
from .models import AssignedWorkout, JourneyProgram, ProgramDay, Routine
from .plan_state import reconcile_plan


class PlanIntegrityRegressionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='p1-regression@example.com', username='p1-regression', password='testpassword123'
        )
        self.routine = Routine.objects.create(name='P1 Routine', user=self.user, created_by=self.user)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def make_program(self, **overrides):
        start = timezone.localdate() - timedelta(days=10)
        values = {
            'user': self.user, 'name': 'P1 Plan', 'mode': 'CUT', 'start_date': start,
            'duration_days': 7, 'original_end_date': start + timedelta(days=6),
            'effective_end_date': start + timedelta(days=6), 'current_day': 3,
        }
        values.update(overrides)
        return JourneyProgram.objects.create(**values)

    def test_reconcile_does_not_rewind_pointer_or_restore_missed_days(self):
        program = self.make_program()
        day_one = ProgramDay.objects.create(
            program=program, day_number=1, scheduled_date=program.start_date,
            routine=self.routine, status='MISSED',
        )
        day_two = ProgramDay.objects.create(
            program=program, day_number=2, scheduled_date=program.start_date + timedelta(days=1),
            routine=self.routine, status='UPCOMING',
        )
        reconcile_plan(program, today=timezone.localdate())
        program.refresh_from_db()
        day_one.refresh_from_db()
        day_two.refresh_from_db()
        # No UPCOMING day remains among the two that exist, so the pointer
        # advances past them rather than staying frozen behind missed days.
        self.assertEqual(program.current_day, program.duration_days + 1)
        self.assertEqual(day_one.status, 'MISSED')
        self.assertEqual(day_two.status, 'MISSED')

    def test_extension_days_copy_guided_plan_payloads(self):
        program = self.make_program(current_day=1, plan_status='COMPLETED')
        missed = ProgramDay.objects.create(
            program=program, day_number=1, scheduled_date=program.start_date,
            routine=self.routine, status='MISSED', label='Push',
            workout_payload={'exercises': [{'name': 'Squat'}]},
            meal_payload={'breakfast': {'kcal': 400}},
            macro_targets={'protein_g': 150}, expected_weight_kg=78.5,
        )
        response = self.client.post('/api/workouts/sessions/extend-plan/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        copy = ProgramDay.objects.get(program=program, day_number=8)
        self.assertEqual(copy.workout_payload, missed.workout_payload)
        self.assertEqual(copy.meal_payload, missed.meal_payload)
        self.assertEqual(copy.macro_targets, missed.macro_targets)
        self.assertEqual(copy.expected_weight_kg, missed.expected_weight_kg)

    def test_workout_completion_requires_explicit_day_for_ad_hoc_session(self):
        program = self.make_program(start_date=timezone.localdate(), current_day=1, duration_days=7)
        program.original_end_date = program.start_date + timedelta(days=6)
        program.effective_end_date = program.original_end_date
        program.save(update_fields=['original_end_date', 'effective_end_date'])
        day = ProgramDay.objects.create(
            program=program, day_number=1, scheduled_date=program.start_date, routine=self.routine,
        )
        payload = {
            'title': 'P1 Routine', 'started_at': timezone.now().isoformat(),
            'duration_seconds': 60, 'exercises': [],
        }
        response = self.client.post('/api/workouts/sessions/', payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        day.refresh_from_db()
        self.assertEqual(day.status, 'UPCOMING')
        response = self.client.post(
            '/api/workouts/sessions/',
            {**payload, 'idempotency_key': 'explicit-day-test', 'program_day_id': str(day.id)},
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        day.refresh_from_db()
        self.assertEqual(day.status, 'COMPLETED')

    def test_implicit_routine_match_never_completes_a_future_day(self):
        program = self.make_program(current_day=3, duration_days=10)
        ProgramDay.objects.create(
            program=program, day_number=3, scheduled_date=program.start_date + timedelta(days=2),
            routine=Routine.objects.create(name='Different Routine', user=self.user, created_by=self.user),
        )
        future_day = ProgramDay.objects.create(
            program=program, day_number=9, scheduled_date=program.start_date + timedelta(days=8),
            routine=self.routine,
        )
        payload = {
            'title': 'Bonus session', 'started_at': timezone.now().isoformat(),
            'duration_seconds': 60, 'exercises': [], 'routine': str(self.routine.id),
        }
        response = self.client.post('/api/workouts/sessions/', payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        future_day.refresh_from_db()
        self.assertEqual(future_day.status, 'UPCOMING')
        self.assertIsNone(future_day.completed_session)

    def test_cannot_log_workout_against_another_users_routine(self):
        other_user = User.objects.create_user(
            email='p1-other@example.com', username='p1-other', password='testpassword123'
        )
        other_routine = Routine.objects.create(name='Other Routine', user=other_user, created_by=other_user)
        payload = {
            'title': 'Hijack', 'started_at': timezone.now().isoformat(),
            'duration_seconds': 60, 'exercises': [], 'routine': str(other_routine.id),
        }
        response = self.client.post('/api/workouts/sessions/', payload, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('routine', response.data)

    def test_cannot_log_workout_against_another_users_assigned_workout(self):
        trainer = User.objects.create_user(
            email='p1-trainer@example.com', username='p1-trainer', password='testpassword123'
        )
        other_client = User.objects.create_user(
            email='p1-client@example.com', username='p1-client', password='testpassword123'
        )
        gym = Gym.objects.create(name='P1 Gym', slug='p1-gym')
        other_routine = Routine.objects.create(name='Other Routine', user=other_client, created_by=trainer)
        assigned = AssignedWorkout.objects.create(
            gym=gym, trainer=trainer, client=other_client, routine=other_routine,
            scheduled_date=timezone.localdate(),
        )
        payload = {
            'title': 'Hijack', 'started_at': timezone.now().isoformat(),
            'duration_seconds': 60, 'exercises': [], 'assigned_workout': str(assigned.id),
        }
        response = self.client.post('/api/workouts/sessions/', payload, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('assigned_workout', response.data)
        assigned.refresh_from_db()
        self.assertEqual(assigned.status, 'PENDING')

    def test_reconcile_never_marks_an_optional_rest_day_missed(self):
        program = self.make_program(current_day=6)
        rest_day = ProgramDay.objects.create(
            program=program, day_number=2, scheduled_date=program.start_date + timedelta(days=1),
            routine=self.routine, status='UPCOMING', is_optional=True, workout_payload=None,
        )
        reconcile_plan(program, today=timezone.localdate())
        rest_day.refresh_from_db()
        self.assertEqual(rest_day.status, 'UPCOMING')

    def test_extend_plan_does_not_copy_an_empty_rest_day_as_a_make_up_day(self):
        program = self.make_program(duration_days=3, current_day=4, plan_status='COMPLETED')
        program.original_end_date = program.start_date + timedelta(days=2)
        program.effective_end_date = program.original_end_date
        program.save(update_fields=['original_end_date', 'effective_end_date'])
        ProgramDay.objects.create(
            program=program, day_number=1, scheduled_date=program.start_date,
            routine=self.routine, status='MISSED', workout_payload={'exercises': [{'name': 'Squat'}]},
        )
        ProgramDay.objects.create(
            program=program, day_number=2, scheduled_date=program.start_date + timedelta(days=1),
            routine=self.routine, status='UPCOMING', is_optional=True, workout_payload=None,
        )
        response = self.client.post('/api/workouts/sessions/extend-plan/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        make_up_days = ProgramDay.objects.filter(program=program, day_number__gt=3)
        self.assertEqual(make_up_days.count(), 1)
        self.assertIsNotNone(make_up_days.first().workout_payload)

    def test_calendar_status_transition_is_persisted(self):
        program = self.make_program(start_date=timezone.localdate(), current_day=1, duration_days=7)
        program.original_end_date = program.start_date + timedelta(days=6)
        program.effective_end_date = program.original_end_date
        program.save(update_fields=['original_end_date', 'effective_end_date'])
        day = ProgramDay.objects.create(
            program=program, day_number=1, scheduled_date=program.start_date, routine=self.routine,
        )
        response = self.client.post('/api/analytics/calendar-day-status/', {
            'date': program.start_date.isoformat(), 'status': 'SKIPPED',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        day.refresh_from_db()
        self.assertEqual(day.status, 'MISSED')
