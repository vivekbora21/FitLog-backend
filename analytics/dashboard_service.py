"""Service layer for aggregating member dashboard metrics, trends, and calendar state."""
from collections import Counter
from datetime import timedelta
from statistics import mean
from django.utils import timezone

from workouts.models import WorkoutSession, WorkoutSet, AssignedWorkout, CardioEntry, JourneyProgram
from workouts.plan_state import reconcile_plan
from nutrition.defaults import DEFAULT_MACRO_TARGETS
from nutrition.models import NutritionDay
from nutrition.targets import (
    TargetTimeline, weekly_cardio_target, weekly_calories_burned_target,
    weekly_workouts_target as resolve_weekly_workouts,
)
from progress.models import PersonalRecord, WeightEntry, BodyMeasurement, DailyLog
from .pacing import calculate_journey_pacing, calculate_rolling_average, calculate_resilience_streak
from .weekly_health import build_weekly_health
from .weekly_review import build_weekly_review, load_window_logs, window_averages


def _pct(actual, target):
    if actual is None or not target:
        return 0.0
    return min(100.0, round((actual / max(1, target)) * 100.0, 1))


def _build_strength_progression(user, today):
    """Compare current 4w/8w/12w lift performance against the immediately preceding window."""
    lookback_start = today - timedelta(days=167)
    sets_qs = (
        WorkoutSet.objects
        .filter(
            workout_exercise__session__user=user,
            workout_exercise__session__started_at__date__gte=lookback_start,
            workout_exercise__session__started_at__date__lte=today,
            completed=True,
            weight_kg__gt=0,
            reps__gt=0,
        )
        .exclude(set_type='WARMUP')
        .values_list(
            'workout_exercise__exercise_id',
            'workout_exercise__exercise__name',
            'workout_exercise__exercise__primary_muscle__name',
            'workout_exercise__session__started_at',
            'weight_kg',
            'reps',
        )
    )
    set_rows = []
    for ex_id, ex_name, muscle_name, started_at, weight, reps in sets_qs:
        s_date = timezone.localtime(started_at).date() if timezone.is_aware(started_at) else started_at.date()
        e1rm = PersonalRecord.calculate_epley_1rm(float(weight), int(reps))
        set_rows.append((
            str(ex_id),
            ex_name,
            muscle_name or 'Full Body',
            s_date,
            float(weight),
            e1rm,
            float(weight) * int(reps),
        ))

    pr_dates_by_ex = {}
    for pr in PersonalRecord.objects.filter(user=user, achieved_at__gte=lookback_start).values_list('exercise_id', 'achieved_at'):
        ex_key = str(pr[0])
        pr_date = pr[1]
        if hasattr(pr_date, 'date'):
            pr_date = timezone.localtime(pr_date).date() if timezone.is_aware(pr_date) else pr_date.date()
        if ex_key not in pr_dates_by_ex or pr_date > pr_dates_by_ex[ex_key]:
            pr_dates_by_ex[ex_key] = pr_date

    windows = {}
    for key, days in (('4w', 28), ('8w', 56), ('12w', 84)):
        curr_start = today - timedelta(days=days - 1)
        prev_start = curr_start - timedelta(days=days)
        prev_end = curr_start - timedelta(days=1)

        agg = {}
        for ex_id, ex_name, muscle, s_date, wt, e1rm, vol in set_rows:
            if s_date < prev_start or s_date > today:
                continue
            bucket = agg.setdefault(ex_id, {
                'exercise': ex_name,
                'muscle': muscle,
                'curr_max': 0.0,
                'prev_max': 0.0,
                'curr_e1rm': 0.0,
                'prev_e1rm': 0.0,
                'curr_vol': 0.0,
                'prev_vol': 0.0,
                'curr_sets': 0,
                'prev_sets': 0,
            })
            if curr_start <= s_date <= today:
                bucket['curr_max'] = max(bucket['curr_max'], wt)
                bucket['curr_e1rm'] = max(bucket['curr_e1rm'], e1rm)
                bucket['curr_vol'] += vol
                bucket['curr_sets'] += 1
            elif prev_start <= s_date <= prev_end:
                bucket['prev_max'] = max(bucket['prev_max'], wt)
                bucket['prev_e1rm'] = max(bucket['prev_e1rm'], e1rm)
                bucket['prev_vol'] += vol
                bucket['prev_sets'] += 1

        # Attach PR flag and sort by training frequency then load
        items = []
        for ex_id, v in agg.items():
            if v['curr_sets'] == 0:
                continue
            pr_d = pr_dates_by_ex.get(ex_id)
            items.append({
                'exercise': v['exercise'],
                'muscle': v['muscle'],
                'curr_max_weight': round(v['curr_max'], 1),
                'prev_max_weight': round(v['prev_max'], 1) if v['prev_sets'] > 0 else None,
                'curr_e1rm': round(v['curr_e1rm'], 1),
                'prev_e1rm': round(v['prev_e1rm'], 1) if v['prev_sets'] > 0 else None,
                'curr_volume': round(v['curr_vol'], 0),
                'prev_volume': round(v['prev_vol'], 0) if v['prev_sets'] > 0 else None,
                'curr_sets': v['curr_sets'],
                'is_pr': bool(pr_d and pr_d >= curr_start),
            })
        items.sort(key=lambda x: (x['curr_sets'], x['curr_e1rm']), reverse=True)
        windows[key] = items[:6]
    return windows


def _build_muscle_breakdown_30d(cal_sessions, today):
    """Completed working sets and volume per primary muscle over the last 30 days."""
    cutoff = today - timedelta(days=29)
    sets_counter = Counter()
    vol_counter = Counter()
    for s in cal_sessions:
        s_date = timezone.localtime(s.started_at).date()
        if s_date < cutoff or s_date > today:
            continue
        for we in s.exercises.all():
            muscle = we.exercise.primary_muscle.name if we.exercise and we.exercise.primary_muscle else 'Full Body'
            for st in we.sets.all():
                if not st.completed or st.set_type == 'WARMUP':
                    continue
                sets_counter[muscle] += 1
                vol_counter[muscle] += float(st.weight_kg or 0) * int(st.reps or 0)

    total_sets = sum(sets_counter.values())
    if total_sets == 0:
        return []
    return [
        {
            'muscle': muscle,
            'sets': count,
            'volume_kg': round(vol_counter[muscle], 1),
            'percent': round((count / total_sets) * 100),
        }
        for muscle, count in sets_counter.most_common(8)
    ]


def _build_weekly_snapshots(user, today, timeline, program, all_sessions, all_cardio):
    """Build current + 3 prior calendar week adherence snapshots for WeeklyTargetsCard."""
    base_monday = today - timedelta(days=today.weekday())
    earliest_start = base_monday - timedelta(days=21)
    logs = load_window_logs(user, earliest_start, today)

    snapshots = []
    for offset in (0, -1, -2, -3):
        w_start = base_monday + timedelta(days=offset * 7)
        w_end = w_start + timedelta(days=6)
        effective_end = min(w_end, today)
        wk_targets = timeline.on(effective_end)
        wk_workouts_target = resolve_weekly_workouts(wk_targets, program)
        wk_cardio_target = weekly_cardio_target(wk_targets, program)
        wk_burn_target = weekly_calories_burned_target(wk_targets)
        wk_water_target = wk_targets.water_ml or DEFAULT_MACRO_TARGETS['water_ml']

        avgs = window_averages(logs, w_start, effective_end)
        wk_sessions = [
            s for s in all_sessions
            if w_start <= timezone.localtime(s.started_at).date() <= effective_end
        ]
        workouts_done = len(wk_sessions)
        cardio_mins = avgs['cardio_minutes']
        burn_kcal = sum(s.total_calories() or 0 for s in wk_sessions) + sum(
            c.calories or 0
            for c in all_cardio
            if w_start <= c.date <= effective_end and c.session_id is None
        )

        water_vals = [
            nd.water_consumed_ml
            for nd in logs['nutrition']
            if w_start <= nd.date <= effective_end and (nd.water_consumed_ml or 0) > 0
        ]
        avg_water = round(mean(water_vals)) if water_vals else None

        prefix = 'This Week' if offset == 0 else ('Last Week' if offset == -1 else f'{abs(offset)}w Ago')
        snapshots.append({
            'week_offset': offset,
            'label': f"{prefix} · {w_start.strftime('%b %d')} – {w_end.strftime('%b %d')}",
            'start': w_start.isoformat(),
            'end': w_end.isoformat(),
            'is_current': offset == 0,
            'workouts': {
                'actual': workouts_done,
                'target': wk_workouts_target,
                'percent': _pct(workouts_done, wk_workouts_target),
            },
            'cardio': {
                'actual': cardio_mins,
                'target': wk_cardio_target,
                'percent': _pct(cardio_mins, wk_cardio_target),
            },
            'calories_burned': {
                'actual': burn_kcal,
                'target': wk_burn_target,
                'percent': _pct(burn_kcal, wk_burn_target),
            },
            'calories': {
                'actual': avgs['avg_calories'],
                'target': wk_targets.daily_calories,
                'percent': _pct(avgs['avg_calories'], wk_targets.daily_calories),
                'is_daily_avg': True,
            },
            'protein': {
                'actual': avgs['avg_protein'],
                'target': wk_targets.protein_g,
                'percent': _pct(avgs['avg_protein'], wk_targets.protein_g),
                'is_daily_avg': True,
            },
            'water': {
                'actual': avg_water,
                'target': wk_water_target,
                'percent': _pct(avg_water, wk_water_target),
                'is_daily_avg': True,
            },
            'steps': {
                'actual': avgs['avg_steps'],
                'target': wk_targets.daily_steps,
                'percent': _pct(avgs['avg_steps'], wk_targets.daily_steps),
                'is_daily_avg': True,
            },
            'sleep': {
                'actual': avgs['avg_sleep'],
                'target': wk_targets.sleep_hours,
                'percent': _pct(avgs['avg_sleep'], wk_targets.sleep_hours),
                'is_daily_avg': True,
            },
        })
    return snapshots



def build_dashboard_stats(user):
    today = timezone.localdate()
    start_of_week = today - timedelta(days=today.weekday())
    start_of_month = today.replace(day=1)
    ninety_days_ago = today - timedelta(days=90)
    cal_start = ninety_days_ago
    cal_end = today + timedelta(days=14)
    last_7_days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    last_30_days = [today - timedelta(days=i) for i in range(29, -1, -1)]

    user_sessions = WorkoutSession.objects.filter(user=user)
    workouts_this_week = user_sessions.filter(started_at__date__gte=start_of_week).count()
    workouts_this_month = user_sessions.filter(started_at__date__gte=start_of_month).count()

    # Fetch the calendar window once with prefetched exercises/sets/routine
    # instead of issuing 4 separate WorkoutSession queries across the same window.
    cal_sessions = list(
        user_sessions.filter(
            started_at__date__gte=cal_start,
            started_at__date__lte=cal_end,
        )
        .select_related('routine')
        .prefetch_related('exercises__sets', 'exercises__exercise__primary_muscle')
        .order_by('started_at')
    )

    week_sessions = []
    sessions_by_date = {}
    activity_dates = {}
    calories_burned_by_day = {}
    for s in cal_sessions:
        s_date = timezone.localtime(s.started_at).date()
        d_key = s_date.strftime('%Y-%m-%d')
        sessions_by_date.setdefault(d_key, []).append(s)
        if s_date <= today:
            activity_dates[d_key] = activity_dates.get(d_key, 0) + 1
        if s_date >= start_of_week:
            week_sessions.append(s)
        if s_date >= last_30_days[0]:
            calories_burned_by_day[s_date] = calories_burned_by_day.get(s_date, 0) + (s.total_calories() or 0)

    total_volume_week = sum(s.total_volume_kg() for s in week_sessions)

    cardio_entries_90d = list(CardioEntry.objects.filter(user=user, date__gte=ninety_days_ago, completed=True))
    for c in cardio_entries_90d:
        d_str = c.date.strftime('%Y-%m-%d')
        activity_dates[d_str] = activity_dates.get(d_str, 0) + 1
        if c.session_id is None and c.date >= last_30_days[0]:
            calories_burned_by_day[c.date] = calories_burned_by_day.get(c.date, 0) + (c.calories or 0)
    cardio_minutes = sum(c.duration_minutes for c in cardio_entries_90d if c.date >= start_of_week)

    timeline = TargetTimeline(user)
    target = timeline.current

    nutrition_days_map = {
        nd.date: nd
        for nd in NutritionDay.objects.filter(
            user=user, date__gte=last_30_days[0], date__lte=last_30_days[-1]
        ).prefetch_related('meals')
    }
    nutrition_day = nutrition_days_map.get(today)
    calories_consumed = nutrition_day.total_calories() if nutrition_day else 0
    protein_consumed = nutrition_day.total_protein() if nutrition_day else 0
    carbs_consumed = nutrition_day.total_carbs() if nutrition_day else 0
    fat_consumed = nutrition_day.total_fat() if nutrition_day else 0
    water_consumed = nutrition_day.water_consumed_ml if nutrition_day else 0

    daily_logs_map = {
        dl.date.strftime('%Y-%m-%d'): dl
        for dl in DailyLog.objects.filter(user=user, date__gte=cal_start, date__lte=cal_end)
    }
    daily_log_today = daily_logs_map.get(today.strftime('%Y-%m-%d'))
    steps_today = daily_log_today.steps if daily_log_today and daily_log_today.steps is not None else 0
    sleep_today = daily_log_today.sleep_hours if daily_log_today and daily_log_today.sleep_hours is not None else 0.0
    sleep_quality_today = daily_log_today.sleep_quality if daily_log_today else None
    energy_level_today = daily_log_today.energy_level if daily_log_today else None
    recovery_notes_today = daily_log_today.recovery_notes if daily_log_today else ''

    pending_assigned = AssignedWorkout.objects.filter(
        client=user, status='PENDING'
    ).select_related('routine', 'trainer').first()

    pending_workout_data = None
    if pending_assigned:
        pending_workout_data = {
            'id': str(pending_assigned.id),
            'routine_name': pending_assigned.routine.name if pending_assigned.routine else 'Assigned workout',
            'routine_id': str(pending_assigned.routine.id) if pending_assigned.routine else None,
            'trainer_name': pending_assigned.trainer.get_full_name() or pending_assigned.trainer.email,
            'scheduled_date': str(pending_assigned.scheduled_date),
        }

    prs = PersonalRecord.objects.filter(user=user).select_related('exercise')[:5]
    prs_data = [
        {
            'exercise': pr.exercise.name,
            'max_weight_kg': pr.max_weight_kg,
            'reps': pr.reps,
            'estimated_1rm': pr.estimated_one_rep_max,
            'achieved_at': str(pr.achieved_at),
        }
        for pr in prs
    ]

    weights = list(WeightEntry.objects.filter(user=user).order_by('date'))
    current_weight = weights[-1].weight_kg if weights else None
    starting_weight = weights[0].weight_kg if weights else None
    rolling = calculate_rolling_average([w.weight_kg for w in weights])
    previous_avg = calculate_rolling_average([w.weight_kg for w in weights[-14:-7]])
    weekly_change = round(rolling - previous_avg, 2) if rolling is not None and previous_avg is not None else None
    measurements = list(BodyMeasurement.objects.filter(user=user).order_by('date'))
    current_waist = next((m.waist_cm for m in reversed(measurements) if m.waist_cm is not None), None)
    starting_waist = next((m.waist_cm for m in measurements if m.waist_cm is not None), None)

    program = JourneyProgram.objects.filter(user=user, active=True).first()
    plan_state = reconcile_plan(program, today=today) if program else None
    target_cardio = weekly_cardio_target(target, program)
    calories_burned_week = sum(s.total_calories() or 0 for s in week_sessions)
    calories_burned_week += sum(
        c.calories or 0
        for c in cardio_entries_90d
        if c.date >= start_of_week and c.session_id is None
    )
    target_calories_burned = weekly_calories_burned_target(target)

    measurement_waist_by_date = {m.date: m.waist_cm for m in measurements if m.waist_cm is not None}
    weight_trend = []
    weights_90d_start = max(0, len(weights) - 90)
    for idx, w in enumerate(weights):
        if w.date < ninety_days_ago and idx < weights_90d_start:
            continue
        window_slice = [float(x.weight_kg) for x in weights[max(0, idx - 6):idx + 1]]
        rolling_7d = round(sum(window_slice) / len(window_slice), 2) if window_slice else float(w.weight_kg)
        weight_trend.append({
            'date': w.date.strftime('%Y-%m-%d'),
            'label': w.date.strftime('%b %d'),
            'weight_kg': float(w.weight_kg),
            'rolling_avg_7d': rolling_7d,
            'waist_cm': float(measurement_waist_by_date[w.date]) if w.date in measurement_waist_by_date else None,
        })

    recent_sessions = list(
        user_sessions.select_related('routine')
        .prefetch_related('exercises__sets')
        .order_by('-started_at')[:12]
    )[::-1]
    volume_trend = [
        {
            'date': timezone.localtime(s.started_at).strftime('%Y-%m-%d'),
            'label': timezone.localtime(s.started_at).strftime('%b %d'),
            'title': s.title or (s.routine.name if s.routine else 'Session'),
            'volume_kg': round(s.total_volume_kg(), 1),
            'calories_burned': s.total_calories() or 0,
            'duration_min': round((s.duration_seconds or 0) / 60),
        }
        for s in recent_sessions
    ]

    nutrition_trend = [
        {
            'date': d.strftime('%Y-%m-%d'),
            'label': d.strftime('%b %d') if len(last_30_days) > 7 else d.strftime('%a'),
            'calories': nutrition_days_map[d].total_calories() if d in nutrition_days_map else 0,
            'calories_target': timeline.on(d).daily_calories,
            'protein': nutrition_days_map[d].total_protein() if d in nutrition_days_map else 0,
            'protein_target': timeline.on(d).protein_g,
            'carbs': nutrition_days_map[d].total_carbs() if d in nutrition_days_map else 0,
            'carbs_target': timeline.on(d).carbs_g,
            'fat': nutrition_days_map[d].total_fat() if d in nutrition_days_map else 0,
            'fat_target': timeline.on(d).fat_g,
        }
        for d in last_30_days
    ]

    calories_burned_trend = [
        {
            'date': d.strftime('%Y-%m-%d'),
            'label': d.strftime('%b %d'),
            'calories_burned': calories_burned_by_day.get(d, 0),
        }
        for d in last_30_days
    ]

    pacing_data = calculate_journey_pacing(user, program)
    resolved_starting_weight = (pacing_data.get('velocity') or {}).get('start_weight') or starting_weight
    resolved_starting_waist = pacing_data.get('starting_waist') or starting_waist
    resolved_current_waist = pacing_data.get('current_waist') or current_waist
    weekly_workouts_target = resolve_weekly_workouts(target, program)

    adh_pacing = pacing_data.get('adherence') or {}
    workout_adh_pct = adh_pacing.get('adherence_pct')
    if workout_adh_pct is None:
        workout_adh_pct = min(100.0, round((workouts_this_week / max(1, weekly_workouts_target)) * 100.0, 1))

    cal_target = target.daily_calories or 0
    cal_pct = min(100.0, round((calories_consumed / max(1, cal_target)) * 100.0, 1)) if cal_target else 0.0
    protein_target = target.protein_g or 0
    protein_pct = min(100.0, round((protein_consumed / max(1, protein_target)) * 100.0, 1)) if protein_target else 0.0
    water_target = target.water_ml or DEFAULT_MACRO_TARGETS['water_ml']
    water_pct = min(100.0, round((water_consumed / max(1, water_target)) * 100.0, 1)) if water_target else 0.0
    cardio_pct = min(100.0, round((cardio_minutes / max(1, target_cardio)) * 100.0, 1)) if target_cardio else 0.0

    adherence_data = {
        'workout': {
            'label': 'Workout Adherence' if program else 'Weekly Workouts',
            'actual': adh_pacing.get('completed_sessions', workouts_this_week),
            'target': adh_pacing.get('scheduled_sessions', weekly_workouts_target),
            'percent': workout_adh_pct,
            'unit': 'sessions',
            'status': adh_pacing.get('status', 'EXCELLENT' if workout_adh_pct >= 85 else 'WARN'),
            'is_program': bool(program),
            'message': adh_pacing.get('message', ''),
        },
        'weekly_workouts': {
            'label': 'Weekly Workouts',
            'actual': workouts_this_week,
            'target': weekly_workouts_target,
            'percent': min(100.0, round((workouts_this_week / max(1, weekly_workouts_target)) * 100.0, 1)),
            'unit': 'sessions',
        },
        'calories': {
            'label': 'Calories',
            'actual': calories_consumed,
            'target': cal_target,
            'percent': cal_pct,
            'unit': 'kcal',
        },
        'protein': {
            'label': 'Protein',
            'actual': protein_consumed,
            'target': protein_target,
            'percent': protein_pct,
            'unit': 'g',
        },
        'water': {
            'label': 'Water',
            'actual': water_consumed,
            'target': water_target,
            'actual_cups': round(water_consumed / 250),
            'target_cups': round(water_target / 250),
            'percent': water_pct,
            'unit': 'cups',
        },
        'cardio': {
            'label': 'Weekly Cardio',
            'actual': cardio_minutes,
            'target': target_cardio,
            'percent': cardio_pct,
            'unit': 'min',
        },
        'calories_burned': {
            'label': 'Calories Burned',
            'actual': calories_burned_week,
            'target': target_calories_burned,
            'percent': min(100.0, round((calories_burned_week / max(1, target_calories_burned)) * 100.0, 1)) if target_calories_burned else 0.0,
            'unit': 'kcal',
        },
        'steps': {
            'label': 'Daily Steps',
            'actual': steps_today,
            'target': target.daily_steps,
            'percent': min(100.0, round((steps_today / max(1, target.daily_steps)) * 100.0, 1)),
            'unit': 'steps',
        },
        'sleep': {
            'label': 'Nightly Sleep',
            'actual': sleep_today,
            'target': target.sleep_hours,
            'percent': min(100.0, round((sleep_today / target.sleep_hours) * 100.0, 1)),
            'unit': 'hours',
        },
    }

    weekly_review = []
    if program and program.start_date:
        weekly_review = build_weekly_review(
            user, program,
            start_weight=resolved_starting_weight,
            start_waist=resolved_starting_waist,
            today=today,
            timeline=timeline,
        )

    weekly_health = build_weekly_health(
        user, weekly_review,
        weekly_workouts_target=weekly_workouts_target,
        cardio_target=target_cardio,
        calories_target=target.daily_calories,
        protein_target=target.protein_g,
        today=today,
        steps_target=target.daily_steps,
        sleep_target=target.sleep_hours,
    )

    program_days_map = {}
    if program and program.start_date:
        all_program_days = list(program.days.select_related('routine', 'completed_session').all())
        for pd in all_program_days:
            if pd.completed_session_id:
                d_key = timezone.localtime(pd.completed_session.started_at).date().strftime('%Y-%m-%d')
                program_days_map[d_key] = pd

        for pd in all_program_days:
            if pd.completed_session_id or pd.status != 'MISSED':
                continue
            missed_date = pd.scheduled_date or (program.start_date + timedelta(days=pd.day_number - 1))
            program_days_map.setdefault(missed_date.strftime('%Y-%m-%d'), pd)

        upcoming = sorted(
            (pd for pd in all_program_days
             if not pd.completed_session_id and pd.status != 'MISSED' and pd.day_number >= program.current_day),
            key=lambda pd: pd.day_number,
        )
        cursor = today
        for pd in upcoming:
            original_date = pd.scheduled_date or (program.start_date + timedelta(days=pd.day_number - 1))
            target_weekday = original_date.weekday()
            candidate = cursor
            while candidate.weekday() != target_weekday:
                candidate += timedelta(days=1)
            program_days_map.setdefault(candidate.strftime('%Y-%m-%d'), pd)
            cursor = candidate + timedelta(days=1)

    calendar_days = {}
    curr_d = cal_start
    while curr_d <= cal_end:
        k = curr_d.strftime('%Y-%m-%d')
        s_list = sessions_by_date.get(k, [])
        dl = daily_logs_map.get(k)
        pd = program_days_map.get(k)

        c_status = 'UPCOMING'
        workout_title = None
        duration_min = 0
        volume_kg = 0.0
        exercises_count = 0
        first_s = None

        if s_list:
            c_status = 'COMPLETED'
            first_s = s_list[0]
            workout_title = first_s.title or (first_s.routine.name if first_s.routine else 'Workout Session')
            duration_min = round(sum(s.duration_seconds for s in s_list) / 60)
            volume_kg = round(sum(s.total_volume_kg() for s in s_list), 1)
            exercises_count = sum(len(s.exercises.all()) for s in s_list)
        elif dl and dl.day_status:
            c_status = dl.day_status
        elif dl and dl.recovery_notes:
            rn = dl.recovery_notes.lower()
            if 'rest' in rn or 'recovery' in rn:
                c_status = 'REST'
            elif 'skip' in rn or 'missed' in rn:
                c_status = 'SKIPPED'
            elif 'completed' in rn:
                c_status = 'COMPLETED'
        elif pd:
            r_name = (pd.routine.name if pd.routine else pd.label).lower()
            is_rest = 'rest' in r_name or 'recovery' in r_name or pd.is_optional
            if pd.status == 'COMPLETED':
                c_status = 'REST' if is_rest else 'COMPLETED'
            elif pd.status == 'REST':
                c_status = 'REST'
            elif pd.status == 'MISSED':
                c_status = 'SKIPPED'

        if (
            c_status == 'UPCOMING'
            and curr_d < today
            and program and program.start_date
            and program.start_date <= curr_d <= (program.effective_end_date or program.start_date)
        ):
            c_status = 'SKIPPED'

        calendar_days[k] = {
            'date': k,
            'status': c_status,
            'has_workout': len(s_list) > 0,
            'sessions_count': len(s_list),
            'session_id': str(first_s.id) if first_s else None,
            'workout_title': workout_title,
            'duration_min': duration_min,
            'volume_kg': volume_kg,
            'exercises_count': exercises_count,
            'notes': dl.recovery_notes if dl else '',
            'steps': dl.steps if dl else None,
            'sleep_hours': dl.sleep_hours if dl else None,
            'program_day': {
                'day_number': pd.day_number,
                'label': pd.label or (pd.routine.name if pd.routine else f'Day {pd.day_number}'),
                'routine_id': str(pd.routine_id) if pd.routine_id else None,
                'routine_name': pd.routine.name if pd.routine else '',
                'status': pd.status,
                'calendar_date': k,
                'is_optional': pd.is_optional,
            } if pd else None,
        }
        curr_d += timedelta(days=1)

    streak = calculate_resilience_streak(
        user, today, ninety_days_ago, activity_dates, weights, daily_logs_map, calendar_days, program_days_map
    )
    account_age_days = (today - user.date_joined.date()).days
    strength_progression = _build_strength_progression(user, today)
    muscle_breakdown_30d = _build_muscle_breakdown_30d(cal_sessions, today)
    weekly_snapshots = _build_weekly_snapshots(
        user, today, timeline, program, cal_sessions, cardio_entries_90d
    )

    return {
        'streak_days': streak,
        'account_age_days': account_age_days,
        'workouts_this_week': workouts_this_week,
        'workouts_this_month': workouts_this_month,
        'weekly_workouts_target': weekly_workouts_target,
        'total_volume_kg_week': round(total_volume_week, 1),
        'nutrition': {
            'calories_consumed': calories_consumed,
            'calories_target': target.daily_calories,
            'protein_consumed': protein_consumed,
            'protein_target': target.protein_g,
            'carbs_consumed': carbs_consumed,
            'carbs_target': target.carbs_g,
            'fat_consumed': fat_consumed,
            'fat_target': target.fat_g,
            'water_consumed_ml': water_consumed,
            'water_target_ml': target.water_ml,
        },
        'daily_log': {
            'steps': steps_today,
            'sleep_hours': sleep_today,
            'sleep_quality': sleep_quality_today,
            'energy_level': energy_level_today,
            'recovery_notes': recovery_notes_today,
            'weight_kg': weights[-1].weight_kg if weights and weights[-1].date == today else None,
        },
        'activity_heatmap': activity_dates,
        'calendar_days': calendar_days,
        'pending_assigned_workout': pending_workout_data,
        'recent_prs': prs_data,
        'journey': {
            'mode': program.mode if program else 'CUT',
            'mode_label': dict(JourneyProgram.MODE_CHOICES).get(program.mode, program.mode) if program else 'Cut Mode',
            'start_date': program.start_date.isoformat() if program and program.start_date else None,
            'copilot_insight': pacing_data.get('copilot_insight', ''),
            'current_weight': current_weight,
            'starting_weight': resolved_starting_weight,
            'target_weight': pacing_data.get('target_weight'),
            'weight_change': round(current_weight - resolved_starting_weight, 2) if current_weight is not None and resolved_starting_weight is not None else None,
            'seven_day_average': rolling,
            'weekly_weight_change': weekly_change,
            'current_waist': resolved_current_waist,
            'starting_waist': resolved_starting_waist,
            'waist_change': round(resolved_current_waist - resolved_starting_waist, 1) if resolved_current_waist is not None and resolved_starting_waist is not None else None,
            'cardio_minutes': cardio_minutes,
            'cardio_target': target_cardio,
            'weekly_workouts_target': weekly_workouts_target,
            'program_day': program.current_day if program else None,
            'program_length': program.duration_days if program else None,
            'program_completion_percent': plan_state['calendar_progress_percent'] if program and plan_state else 0,
            'plan_state': plan_state,
        },
        'journey_pacing': pacing_data,
        'weekly_review': weekly_review,
        'weekly_health': weekly_health,
        'weekly_snapshots': weekly_snapshots,
        'strength_progression': strength_progression,
        'muscle_breakdown_30d': muscle_breakdown_30d,
        'adherence': adherence_data,
        'trends': {
            'weight': weight_trend,
            'volume': volume_trend,
            'nutrition': nutrition_trend,
            'calories_burned': calories_burned_trend,
        },
    }
