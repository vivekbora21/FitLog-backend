from datetime import datetime, timezone as dt_timezone
from io import StringIO
from unittest.mock import patch
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework import status
from users.models import User, UserProfile
from gyms.models import Gym
from memberships.models import GymMembership, TrainerClientAssignment
from workouts.models import WorkoutSession, WorkoutExercise, WorkoutSet
from exercises.models import MuscleGroup, EquipmentType, Exercise


class TimezoneMiddlewareTests(TestCase):
    """BUG-02: the backend had no per-user timezone handling at all, so every
    'today' boundary resolved against server UTC. These pin the fix to a
    specific, deterministic UTC instant that falls on different calendar
    dates in UTC vs. Asia/Kolkata (2026-01-01 19:00 UTC == 2026-01-02 00:30 IST)."""

    FIXED_NOW = datetime(2026, 1, 1, 19, 0, 0, tzinfo=dt_timezone.utc)

    def _authed_client(self, email, username, tz_name):
        user = User.objects.create_user(email=email, username=username, password='testpassword123')
        UserProfile.objects.filter(user=user).update(timezone=tz_name) if UserProfile.objects.filter(user=user).exists() \
            else UserProfile.objects.create(user=user, timezone=tz_name)
        login = self.client.post('/api/auth/login/', {'email': email, 'password': 'testpassword123'}, format='json')
        self.assertEqual(login.status_code, 200, login.data)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
        return user, client

    @patch('django.utils.timezone.now')
    def test_plan_start_date_uses_member_local_date_not_utc(self, mock_now):
        mock_now.return_value = self.FIXED_NOW
        call_command('seed_blueprints')
        call_command('seed_training_splits')
        _, kolkata_client = self._authed_client('ist@example.com', 'ist-user', 'Asia/Kolkata')
        res = kolkata_client.post(
            '/api/plans/',
            {
                'mode': 'CUT',
                'duration_days': 30,
                'days_per_week': 4,
                'weekdays': [1, 2, 4, 5],
                'current_weight_kg': 80,
                'goal_weight_kg': 77,
                'height_cm': 178,
                'age': 28,
                'sex': 'MALE',
            },
            format='json',
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['program']['start_date'], '2026-01-02')

    @patch('django.utils.timezone.now')
    def test_plan_start_date_still_correct_for_utc_user(self, mock_now):
        mock_now.return_value = self.FIXED_NOW
        call_command('seed_blueprints')
        call_command('seed_training_splits')
        _, utc_client = self._authed_client('utc@example.com', 'utc-user', 'UTC')
        res = utc_client.post(
            '/api/plans/',
            {
                'mode': 'CUT',
                'duration_days': 30,
                'days_per_week': 4,
                'weekdays': [1, 2, 4, 5],
                'current_weight_kg': 80,
                'goal_weight_kg': 77,
                'height_cm': 178,
                'age': 28,
                'sex': 'MALE',
            },
            format='json',
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['program']['start_date'], '2026-01-01')

    @patch('django.utils.timezone.now')
    def test_exercise_calories_attributed_to_members_local_today(self, mock_now):
        mock_now.return_value = self.FIXED_NOW
        user, client = self._authed_client('calories@example.com', 'calories-user', 'Asia/Kolkata')
        muscle = MuscleGroup.objects.create(name='Legs', slug='legs-tz')
        equipment = EquipmentType.objects.create(name='Barbell', slug='barbell-tz')
        exercise = Exercise.objects.create(name='Squat TZ', slug='squat-tz', primary_muscle=muscle, equipment=equipment)
        session = WorkoutSession.objects.create(user=user, title='Late session', started_at=self.FIXED_NOW, completed_at=self.FIXED_NOW)
        we = WorkoutExercise.objects.create(session=session, exercise=exercise)
        WorkoutSet.objects.create(workout_exercise=we, set_number=1, set_type='NORMAL', weight_kg=100, reps=5, completed=True, calories=250)

        res = client.get('/api/nutrition/macro-targets/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['exercise_calories'], 250)

    def test_invalid_timezone_name_is_rejected(self):
        user = User.objects.create_user(email='badtz@example.com', username='badtz-user', password='testpassword123')
        client = APIClient()
        client.force_authenticate(user)
        res = client.patch('/api/auth/me/', {'profile': {'timezone': 'Not/AZone'}}, format='json')
        self.assertEqual(res.status_code, 400)

    @patch('django.utils.timezone.now')
    def test_export_filename_uses_member_local_date_across_midnight(self, mock_now):
        # 2026-01-01 19:00:00 UTC is:
        # - 2026-01-02 00:30:00 in Asia/Kolkata (past midnight)
        # - 2026-01-01 14:00:00 in America/New_York (same day)
        # - 2026-01-01 19:00:00 in UTC
        mock_now.return_value = self.FIXED_NOW

        _, kolkata_client = self._authed_client('export-ist@example.com', 'export-ist-user', 'Asia/Kolkata')
        res_ist = kolkata_client.get('/api/auth/export-data/')
        self.assertEqual(res_ist.status_code, 200)
        self.assertIn('filename="fitlog-export-2026-01-02.pdf"', res_ist['Content-Disposition'])

        _, ny_client = self._authed_client('export-ny@example.com', 'export-ny-user', 'America/New_York')
        res_ny = ny_client.get('/api/auth/export-data/')
        self.assertEqual(res_ny.status_code, 200)
        self.assertIn('filename="fitlog-export-2026-01-01.pdf"', res_ny['Content-Disposition'])

        _, utc_client = self._authed_client('export-utc@example.com', 'export-utc-user', 'UTC')
        res_utc = utc_client.get('/api/auth/export-data/')
        self.assertEqual(res_utc.status_code, 200)
        self.assertIn('filename="fitlog-export-2026-01-01.pdf"', res_utc['Content-Disposition'])

    @patch('django.utils.timezone.now')
    def test_export_filename_honors_x_timezone_header(self, mock_now):
        mock_now.return_value = self.FIXED_NOW
        _, utc_client = self._authed_client('header-tz@example.com', 'header-tz-user', 'UTC')
        res = utc_client.get('/api/auth/export-data/', HTTP_X_TIMEZONE='Asia/Kolkata')
        self.assertEqual(res.status_code, 200)
        self.assertIn('filename="fitlog-export-2026-01-02.pdf"', res['Content-Disposition'])


class FitLogCoreTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="test.member@example.com",
            username="test_member",
            password="testpassword123"
        )
        self.trainer = User.objects.create_user(
            email="test.trainer@example.com",
            username="test_trainer",
            password="testpassword123"
        )
        self.gym = Gym.objects.create(name="Test Performance Gym", slug="test-gym")
        self.member_ship = GymMembership.objects.create(
            user=self.user,
            gym=self.gym,
            role='MEMBER',
            status='ACTIVE'
        )
        self.trainer_ship = GymMembership.objects.create(
            user=self.trainer,
            gym=self.gym,
            role='TRAINER',
            status='ACTIVE'
        )
        self.assignment = TrainerClientAssignment.objects.create(
            trainer_membership=self.trainer_ship,
            client_membership=self.member_ship,
            is_active=True
        )

        muscle = MuscleGroup.objects.create(name="Chest", slug="chest")
        equipment = EquipmentType.objects.create(name="Barbell", slug="barbell")
        self.exercise = Exercise.objects.create(
            name="Bench Press",
            slug="bench-press",
            primary_muscle=muscle,
            equipment=equipment
        )

    def test_auth_login(self):
        response = self.client.post('/api/auth/login/', {
            'email': 'test.member@example.com',
            'password': 'testpassword123'
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data)

    def test_workout_session_creation(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            'title': 'Test Upper Body Session',
            'started_at': '2026-09-18T10:00:00Z',
            'duration_seconds': 3600,
            'exercises': [
                {
                    'exercise': str(self.exercise.id),
                    'order': 1,
                    'rest_seconds': 90,
                    'sets': [
                        {'set_number': 1, 'set_type': 'NORMAL', 'weight_kg': 80.0, 'reps': 8, 'completed': True},
                        {'set_number': 2, 'set_type': 'NORMAL', 'weight_kg': 80.0, 'reps': 8, 'completed': True}
                    ]
                }
            ]
        }
        response = self.client.post('/api/workouts/sessions/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(WorkoutSession.objects.filter(user=self.user).count(), 1)
        self.assertEqual(WorkoutSet.objects.count(), 2)

    def test_tenant_isolation_and_memberships(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(f'/api/memberships/?gym_id={self.gym.id}')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Member can only see their own membership
        data = response.data.get('results', response.data)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['user']['email'], self.user.email)


@override_settings(CORS_ALLOW_ALL_ORIGINS=True)
class CorsAllowHeadersRegressionTests(TestCase):
    """BUG-CORS-01: CORS_ALLOW_HEADERS was missing 'x-timezone', which every
    frontend request sends (see frontend/src/lib/api.ts). The browser's CORS
    preflight then failed for *every* cross-origin API call, silently
    breaking login and signup whenever the frontend and backend run on
    different origins (e.g. local dev, or a split Render deployment).

    This pins the preflight response itself, not just the settings value, so
    it fails the same way a real browser would if the header is ever dropped
    from the allow-list again.
    """

    def _preflight(self, requested_headers):
        return self.client.options(
            '/api/auth/login/',
            HTTP_ORIGIN='http://localhost:3000',
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS=requested_headers,
        )

    def test_preflight_allows_x_timezone_header(self):
        response = self._preflight('content-type, x-timezone')
        self.assertEqual(response.status_code, 200)
        allowed = response.get('Access-Control-Allow-Headers', '')
        allowed_lower = [h.strip().lower() for h in allowed.split(',')]
        self.assertIn(
            'x-timezone', allowed_lower,
            f"'x-timezone' missing from Access-Control-Allow-Headers ({allowed!r}); "
            "the frontend sends this on every request (lib/api.ts) — without it, "
            "every cross-origin login/signup/API call fails CORS preflight."
        )

    def test_preflight_still_allows_default_headers(self):
        # Guards against a future fix that adds x-timezone by replacing
        # CORS_ALLOW_HEADERS outright instead of extending it.
        response = self._preflight('content-type, authorization, x-timezone')
        self.assertEqual(response.status_code, 200)
        allowed_lower = [h.strip().lower() for h in response.get('Access-Control-Allow-Headers', '').split(',')]
        self.assertIn('authorization', allowed_lower)
        self.assertIn('content-type', allowed_lower)


class SeedExercisesIdempotencyTests(TestCase):
    """Regression guard: Postgres treats NULL != NULL inside UniqueConstraint(gym, slug),
    so duplicate global rows or custom rows with gym=None can share a catalog slug."""

    def test_seed_exercises_handles_duplicate_slug_with_null_gym(self):
        chest, _ = MuscleGroup.objects.get_or_create(slug='chest', defaults={'name': 'Chest'})
        barbell, _ = EquipmentType.objects.get_or_create(slug='barbell', defaults={'name': 'Barbell'})
        custom_user = User.objects.create_user(
            email='custom-seed@example.com',
            username='customseed',
            password='testpassword123',
        )
        Exercise.objects.create(
            name='Barbell Bench Press (Legacy Duplicate)',
            slug='barbell-bench-press',
            gym=None,
            created_by=None,
            primary_muscle=chest,
            equipment=barbell,
        )
        custom_ex = Exercise.objects.create(
            name='My Custom Bench',
            slug='barbell-bench-press',
            gym=None,
            created_by=custom_user,
            primary_muscle=chest,
            equipment=barbell,
        )

        call_command('seed_exercises', stdout=StringIO())

        custom_ex.refresh_from_db()
        self.assertEqual(custom_ex.name, 'My Custom Bench')
        global_rows = Exercise.objects.filter(
            slug='barbell-bench-press',
            gym__isnull=True,
            created_by__isnull=True,
        )
        self.assertEqual(global_rows.count(), 1)
        self.assertEqual(global_rows.first().name, 'Barbell Bench Press')
