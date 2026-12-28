from datetime import date, datetime, time, timedelta
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework import status
from users.models import User
from workouts.models import CardioEntry, JourneyProgram, ProgramDay, Routine, WorkoutSession
from progress.models import DailyLog, WeightEntry
from nutrition.models import MacroTarget, NutritionDay, MealEntry
from analytics.pacing import calculate_journey_pacing

class AnalyticsAdherenceTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="athlete@example.com",
            username="athlete",
            password="testpassword123"
        )
        self.client.force_authenticate(user=self.user)

    def test_dashboard_stats_adherence_without_program(self):
        response = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('adherence', data)
        adherence = data['adherence']
        self.assertIn('workout', adherence)
        self.assertIn('weekly_workouts', adherence)
        self.assertIn('calories', adherence)
        self.assertIn('protein', adherence)
        self.assertIn('water', adherence)
        self.assertIn('cardio', adherence)

    def test_standalone_cardio_entry_counts_toward_weekly_calories_burned(self):
        """Regression test: cardio logged outside a workout session used to be
        invisible to the weekly calories-burned figure on the Progress Activity tab."""
        from users.models import UserProfile
        UserProfile.objects.create(user=self.user, weight_kg=75)
        CardioEntry.objects.create(
            user=self.user,
            date=date.today(),
            modality='ROWING',
            duration_minutes=30,
            completed=True,
            calories=250,
        )
        response = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['adherence']['calories_burned']['actual'], 250)

    def test_dashboard_stats_adherence_matches_pacing_with_program(self):
        routine = Routine.objects.create(
            user=self.user,
            name="Upper Body Power",
        )
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Cut 60",
            mode="CUT",
            current_day=3,
            duration_days=60,
            active=True,
            start_date=date.today(),
        )
        ProgramDay.objects.create(program=program, day_number=1, routine=routine, status='COMPLETED')
        ProgramDay.objects.create(program=program, day_number=2, routine=routine, status='COMPLETED')
        ProgramDay.objects.create(program=program, day_number=3, routine=routine, status='UPCOMING')

        response = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        adherence = data['adherence']
        pacing_adherence = data['journey_pacing']['adherence']

        # Verify adherence in both places is synchronized to identical numbers
        self.assertEqual(adherence['workout']['percent'], pacing_adherence['adherence_pct'])
        self.assertEqual(adherence['workout']['actual'], pacing_adherence['completed_sessions'])
        self.assertEqual(adherence['workout']['target'], pacing_adherence['scheduled_sessions'])
        self.assertEqual(adherence['workout']['status'], pacing_adherence['status'])

    def test_calendar_shows_gap_inside_stuck_plan_as_skipped_not_upcoming(self):
        """BUG-14: once a plan is 'stuck' on an unfinished day, every day_number from
        current_day onward is projected onto today/future (see program_days_map's own
        comment in views.py), leaving the real past calendar dates in between with no
        session, no log, and no program-day entry. Those dates must not render
        identically to genuine future days."""
        routine = Routine.objects.create(user=self.user, name="Push Day")
        start_date = date.today() - timedelta(days=10)
        program = JourneyProgram.objects.create(
            user=self.user, name="Cut 30", mode="CUT",
            current_day=2, duration_days=30, active=True, start_date=start_date,
        )
        from django.utils import timezone as dj_timezone
        day1_session = WorkoutSession.objects.create(
            user=self.user, title='Day 1',
            started_at=dj_timezone.make_aware(datetime.combine(start_date, time(9, 0))),
            completed_at=dj_timezone.make_aware(datetime.combine(start_date, time(10, 0))),
        )
        ProgramDay.objects.create(
            program=program, day_number=1, routine=routine, status='COMPLETED',
            completed_session=day1_session,
        )
        ProgramDay.objects.create(program=program, day_number=2, routine=routine, status='UPCOMING')

        response = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        calendar_days = response.json()['calendar_days']

        gap_date = (start_date + timedelta(days=3)).isoformat()
        self.assertEqual(calendar_days[gap_date]['status'], 'SKIPPED')

        future_date = (date.today() + timedelta(days=3)).isoformat()
        self.assertEqual(calendar_days[future_date]['status'], 'UPCOMING')

    def test_streak_calculation_preserves_rest_days(self):
        today = date.today()
        two_days_ago = today - timedelta(days=2)
        WorkoutSession.objects.create(
            user=self.user,
            title="Chest Day",
            started_at=datetime.combine(two_days_ago, time(10, 0)),
            completed_at=datetime.combine(two_days_ago, time(11, 0)),
        )
        yesterday = today - timedelta(days=1)
        DailyLog.objects.create(
            user=self.user,
            date=yesterday,
            day_status='REST',
            recovery_notes='Scheduled rest day'
        )
        WorkoutSession.objects.create(
            user=self.user,
            title="Leg Day",
            started_at=datetime.combine(today, time(10, 0)),
            completed_at=datetime.combine(today, time(11, 0)),
        )
        response = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data['streak_days'], 3)

    def test_recovery_pillar_and_weekly_review_aggregation(self):
        start_d = date.today() - timedelta(days=6)
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Cut 60",
            mode="CUT",
            current_day=7,
            duration_days=60,
            active=True,
            start_date=start_d,
            start_weight_kg=80.0,
        )

        # Log daily step & sleep entries across the week
        for i in range(7):
            d = start_d + timedelta(days=i)
            DailyLog.objects.create(
                user=self.user,
                date=d,
                steps=8500,
                sleep_hours=8.0,
                energy_level=4,
                recovery_notes="Feeling recovered"
            )
            WeightEntry.objects.create(user=self.user, date=d, weight_kg=79.5)

        response = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Check recovery pillar
        pacing = data['journey_pacing']
        self.assertIn('recovery', pacing)
        rec = pacing['recovery']
        self.assertEqual(rec['status'], 'OPTIMAL')
        self.assertEqual(rec['avg_sleep_hours'], 8.0)
        self.assertEqual(rec['avg_daily_steps'], 8500)
        self.assertFalse(rec['fatigue_debt_detected'])

        # Check adherence payload includes steps and sleep
        self.assertIn('steps', data['adherence'])
        self.assertIn('sleep', data['adherence'])

        # Check weekly review sheet
        self.assertIn('weekly_review', data)
        self.assertTrue(len(data['weekly_review']) > 0)
        w1 = data['weekly_review'][0]
        self.assertEqual(w1['week'], 'Week 1')
        self.assertEqual(w1['avg_steps'], 8500)
        self.assertEqual(w1['avg_sleep'], 8.0)
        self.assertEqual(w1['avg_weight'], 79.5)
        self.assertEqual(w1['weight_change'], -0.5)

    def test_fatigue_debt_detection_rule_5(self):
        start_d = date.today() - timedelta(days=6)
        JourneyProgram.objects.create(
            user=self.user,
            name="Cut 60",
            mode="CUT",
            current_day=7,
            duration_days=60,
            active=True,
            start_date=start_d,
            start_weight_kg=80.0,
        )

        # Log daily entries with sleep deficit (< 6.5h)
        for i in range(7):
            d = start_d + timedelta(days=i)
            DailyLog.objects.create(
                user=self.user,
                date=d,
                steps=5000,
                sleep_hours=5.5,
                energy_level=2,
            )
            WeightEntry.objects.create(user=self.user, date=d, weight_kg=79.5)

        response = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        pacing = data['journey_pacing']
        rec = pacing['recovery']
        self.assertTrue(rec['fatigue_debt_detected'])
        self.assertEqual(rec['status'], 'FATIGUE_RISK')
        # Rule 5 check in insight
        self.assertIn('Rule 5', pacing['copilot_insight'])


class RightPathPacingEngineTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="pacing_athlete@example.com",
            username="pacing_athlete",
            password="testpassword123"
        )
        self.client.force_authenticate(user=self.user)
        self.macro_target, _ = MacroTarget.objects.update_or_create(
            user=self.user,
            defaults={
                'daily_calories': 2160,
                'protein_g': 165,
                'carbs_g': 240,
                'fat_g': 55,
                'water_ml': 3500,
            }
        )

    def test_copilot_insight_calibration_references_macro_target(self):
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Cut 60",
            mode="CUT",
            current_day=3,
            duration_days=60,
            active=True,
            start_date=date.today(),
            start_weight_kg=80.0,
        )
        pacing = calculate_journey_pacing(self.user, program)
        self.assertTrue(pacing['is_calibrating'])
        self.assertIn("165g protein target", pacing['copilot_insight'])
        self.assertIn("2,160 kcal/day", pacing['copilot_insight'])

    def test_copilot_insight_cut_too_fast_with_logged_intake_gap(self):
        start_d = date.today() - timedelta(days=14)
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Cut 60",
            mode="CUT",
            current_day=14,
            duration_days=60,
            active=True,
            start_date=start_d,
            start_weight_kg=80.0,
            target_weight_kg=75.7,
            target_weekly_rate_kg=-0.5,
        )
        # Log fast weight drop (80.0 -> 77.8 in 14 days = -1.1 kg/wk)
        WeightEntry.objects.create(user=self.user, date=start_d, weight_kg=80.0)
        WeightEntry.objects.create(user=self.user, date=start_d + timedelta(days=7), weight_kg=78.9)
        WeightEntry.objects.create(user=self.user, date=date.today(), weight_kg=77.8)

        # Log meals averaging 1,800 kcal (360 kcal deficit gap below 2,160 target)
        for i in range(5):
            d = date.today() - timedelta(days=i)
            nd = NutritionDay.objects.create(user=self.user, date=d)
            MealEntry.objects.create(nutrition_day=nd, meal_type='LUNCH', name='Lunch', calories=1000, protein_g=80)
            MealEntry.objects.create(nutrition_day=nd, meal_type='DINNER', name='Dinner', calories=800, protein_g=70)

        pacing = calculate_journey_pacing(self.user, program)
        self.assertEqual(pacing['velocity']['status'], 'TOO_FAST')
        insight = pacing['copilot_insight']
        self.assertIn("1,800 kcal/day", insight)
        self.assertIn("2,160 kcal target", insight)
        self.assertIn("360 kcal deficit gap", insight)
        self.assertIn("165g protein", insight)

    def test_copilot_insight_cut_too_fast_without_meal_logs_uses_velocity_gap(self):
        start_d = date.today() - timedelta(days=14)
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Cut 60",
            mode="CUT",
            current_day=14,
            duration_days=60,
            active=True,
            start_date=start_d,
            start_weight_kg=80.0,
            target_weight_kg=75.7,
            target_weekly_rate_kg=-0.5,
        )
        WeightEntry.objects.create(user=self.user, date=start_d, weight_kg=80.0)
        WeightEntry.objects.create(user=self.user, date=start_d + timedelta(days=7), weight_kg=78.9)
        WeightEntry.objects.create(user=self.user, date=date.today(), weight_kg=77.8)

        pacing = calculate_journey_pacing(self.user, program)
        self.assertEqual(pacing['velocity']['status'], 'TOO_FAST')
        insight = pacing['copilot_insight']
        self.assertIn("velocity gap calls for", insight)
        self.assertIn("2,160 kcal", insight)
        self.assertIn("165g protein", insight)

    def test_copilot_insight_cut_stalled_with_excess_intake(self):
        start_d = date.today() - timedelta(days=14)
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Cut 60",
            mode="CUT",
            current_day=14,
            duration_days=60,
            active=True,
            start_date=start_d,
            start_weight_kg=80.0,
            target_weight_kg=75.7,
            target_weekly_rate_kg=-0.5,
        )
        # Stalled weight (80.0 -> 80.0 over 14 days)
        WeightEntry.objects.create(user=self.user, date=start_d, weight_kg=80.0)
        WeightEntry.objects.create(user=self.user, date=start_d + timedelta(days=7), weight_kg=80.0)
        WeightEntry.objects.create(user=self.user, date=date.today(), weight_kg=80.0)

        # Log meals averaging 2,360 kcal (+200 kcal above 2,160 target)
        for i in range(5):
            d = date.today() - timedelta(days=i)
            nd = NutritionDay.objects.create(user=self.user, date=d)
            MealEntry.objects.create(nutrition_day=nd, meal_type='LUNCH', name='Lunch', calories=1360, protein_g=80)
            MealEntry.objects.create(nutrition_day=nd, meal_type='DINNER', name='Dinner', calories=1000, protein_g=70)

        pacing = calculate_journey_pacing(self.user, program)
        self.assertEqual(pacing['velocity']['status'], 'STALLED')
        insight = pacing['copilot_insight']
        self.assertIn("2,360 kcal/day", insight)
        self.assertIn("200 kcal above your 2,160 kcal target", insight)

    def test_cardio_phase_scales_with_plan_length(self):
        program = JourneyProgram(duration_days=120, target_cardio_minutes_early=120, target_cardio_minutes_later=150)
        self.assertEqual(program.early_cardio_phase_days, 30)
        self.assertEqual(program.cardio_target_for_day(30), 120)
        self.assertEqual(program.cardio_target_for_day(31), 150)
        # Short plans still get a full first week in the early phase.
        self.assertEqual(JourneyProgram(duration_days=14).early_cardio_phase_days, 7)


class EngineBackedPacingDispatchTests(TestCase):
    """Spec v1.6 section 7.3: `calculate_journey_pacing` must read a plan's
    stored `predicted_weekly_change_kg` instead of recomputing it when the
    plan is engine-backed (`engine_version` is not null), while a legacy
    plan (`engine_version IS NULL`) must go through the exact same
    resolution it always has. See the branch at the top of
    `calculate_journey_pacing` in analytics/pacing.py."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="engine_pacing@example.com",
            username="engine_pacing",
            password="testpassword123",
        )
        self.start_d = date.today() - timedelta(days=14)

    def test_legacy_plan_pacing_is_unaffected_by_the_engine_dispatch(self):
        # Regression pin: engine_version is null here, so this must take the
        # exact same resolve_target_weekly_rate(...) path (and therefore the
        # exact same numeric output) as before the dispatch branch existed.
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Legacy Cut 60",
            mode="CUT",
            current_day=14,
            duration_days=60,
            active=True,
            start_date=self.start_d,
            start_weight_kg=80.0,
            target_weight_kg=75.7,
            target_weekly_rate_kg=-0.5,
        )
        pacing = calculate_journey_pacing(self.user, program)
        self.assertIsNone(pacing['engine_version'])
        self.assertIsNone(pacing['precision'])
        self.assertEqual(pacing['velocity']['target_weekly_rate'], -0.5)
        self.assertEqual(pacing['velocity']['target_today'], round(80.0 + (-0.5 * (13 / 7.0)), 2))
        self.assertEqual(pacing['velocity']['expected_final_weight'], round(80.0 + (-0.5 * (60 / 7.0)), 2))

    def test_engine_backed_calorie_projected_plan_uses_stored_predicted_rate(self):
        # target_weekly_rate_kg (the legacy field) is deliberately set to a
        # different, stale value here -- the stored engine prediction must
        # win for an engine-backed plan, not the legacy field/derivation.
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Engine Cut 60",
            mode="CUT",
            current_day=14,
            duration_days=60,
            active=True,
            start_date=self.start_d,
            start_weight_kg=80.0,
            target_weight_kg=75.0,
            target_weekly_rate_kg=-0.5,
            engine_version="1.0.0",
            precision="calorie_projected",
            target_calories=2200,
            predicted_weekly_change_kg=-0.42,
        )
        pacing = calculate_journey_pacing(self.user, program)
        self.assertEqual(pacing['engine_version'], "1.0.0")
        self.assertEqual(pacing['precision'], "calorie_projected")
        self.assertEqual(pacing['velocity']['target_weekly_rate'], -0.42)

    def test_engine_backed_maintenance_plan_falls_back_to_legacy_resolution(self):
        # Directional/maintenance plans never get a predicted_weekly_change_kg
        # from the engine (spec 7.3: "not a weight target" for these) -- the
        # trajectory-curve baseline falls back to the same mode-default
        # resolution a legacy plan would use.
        program = JourneyProgram.objects.create(
            user=self.user,
            name="Engine Habit",
            mode="HABIT",
            current_day=14,
            duration_days=30,
            active=True,
            start_date=self.start_d,
            start_weight_kg=80.0,
            engine_version="1.0.0",
            precision="maintenance",
            target_calories=2700,
            predicted_weekly_change_kg=None,
        )
        pacing = calculate_journey_pacing(self.user, program)
        self.assertEqual(pacing['engine_version'], "1.0.0")
        self.assertEqual(pacing['precision'], "maintenance")
        self.assertEqual(pacing['velocity']['target_weekly_rate'], 0.0)


class DashboardAnalyticsPayloadTests(TestCase):
    def setUp(self):
        from exercises.models import MuscleGroup, EquipmentType, Exercise
        from workouts.models import WorkoutExercise, WorkoutSet
        from django.utils import timezone as dj_timezone

        self.client = APIClient()
        self.user = User.objects.create_user(
            email="dash_analytics@example.com",
            username="dash_analytics",
            password="testpassword123",
        )
        self.client.force_authenticate(user=self.user)

        chest = MuscleGroup.objects.create(name="Chest", slug="chest")
        barbell = EquipmentType.objects.create(name="Barbell", slug="barbell")
        self.bench = Exercise.objects.create(
            name="Barbell Bench Press",
            slug="barbell-bench-press",
            primary_muscle=chest,
            equipment=barbell,
        )

        today = dj_timezone.localdate()
        # Session in previous 4w window (35 days ago): 80kg x 5
        prev_dt = dj_timezone.make_aware(datetime.combine(today - timedelta(days=35), time(9, 0)))
        s_prev = WorkoutSession.objects.create(user=self.user, title="Prev Chest", started_at=prev_dt, completed_at=prev_dt)
        we_prev = WorkoutExercise.objects.create(session=s_prev, exercise=self.bench, order=1)
        WorkoutSet.objects.create(workout_exercise=we_prev, set_number=1, set_type="NORMAL", weight_kg=80, reps=5, completed=True)

        # Session in current 4w window (2 days ago): 90kg x 5 + 1 warmup set (warmup ignored)
        curr_dt = dj_timezone.make_aware(datetime.combine(today - timedelta(days=2), time(9, 0)))
        s_curr = WorkoutSession.objects.create(user=self.user, title="Curr Chest", started_at=curr_dt, completed_at=curr_dt)
        we_curr = WorkoutExercise.objects.create(session=s_curr, exercise=self.bench, order=1)
        WorkoutSet.objects.create(workout_exercise=we_curr, set_number=1, set_type="WARMUP", weight_kg=40, reps=10, completed=True)
        WorkoutSet.objects.create(workout_exercise=we_curr, set_number=2, set_type="NORMAL", weight_kg=90, reps=5, completed=True)

        WeightEntry.objects.create(user=self.user, date=today - timedelta(days=2), weight_kg=80.0)
        WeightEntry.objects.create(user=self.user, date=today, weight_kg=79.0)

        nd = NutritionDay.objects.create(user=self.user, date=today, water_consumed_ml=2000)
        MealEntry.objects.create(
            nutrition_day=nd, meal_type="LUNCH", name="Chicken Rice",
            calories=650, protein_g=55, carbs_g=70, fat_g=14,
        )

    def test_dashboard_returns_strength_muscle_weekly_snapshots_and_extended_trends(self):
        res = self.client.get('/api/analytics/dashboard/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.json()

        # Strength progression 4w vs prev 4w
        sp = data['strength_progression']
        self.assertIn('4w', sp)
        self.assertIn('8w', sp)
        self.assertIn('12w', sp)
        bench_4w = sp['4w'][0]
        self.assertEqual(bench_4w['exercise'], 'Barbell Bench Press')
        self.assertEqual(bench_4w['curr_max_weight'], 90.0)
        self.assertEqual(bench_4w['prev_max_weight'], 80.0)

        # Muscle breakdown (excludes warmup)
        mb = data['muscle_breakdown_30d']
        self.assertEqual(len(mb), 1)
        self.assertEqual(mb[0]['muscle'], 'Chest')
        self.assertEqual(mb[0]['sets'], 1)

        # Weekly snapshots (current + 3 prior weeks)
        snaps = data['weekly_snapshots']
        self.assertEqual(len(snaps), 4)
        self.assertTrue(snaps[0]['is_current'])
        self.assertEqual(snaps[0]['week_offset'], 0)
        self.assertEqual(snaps[0]['calories']['actual'], 650)

        # Weight rolling avg & nutrition carbs/fat
        w_trend = data['trends']['weight']
        self.assertEqual(len(w_trend), 2)
        self.assertEqual(w_trend[-1]['rolling_avg_7d'], 79.5)
        n_trend = data['trends']['nutrition']
        self.assertEqual(len(n_trend), 30)
        self.assertEqual(n_trend[-1]['carbs'], 70)
        self.assertEqual(n_trend[-1]['fat'], 14)

