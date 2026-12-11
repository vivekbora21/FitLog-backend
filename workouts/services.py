"""Service layer for journey detail telemetry aggregation."""
from datetime import timedelta
from django.utils import timezone

from analytics.pacing import calculate_journey_pacing
from nutrition.models import NutritionDay
from nutrition.targets import TargetTimeline
from progress.models import BodyMeasurement, PersonalRecord, WeightEntry
from .aggregates import compute_session_aggregates
from .models import CardioEntry, JourneyProgram, WorkoutSession
from .plan_state import reconcile_plan
from .serializers import ProgramDaySerializer


def build_journey_detail(user, program, request_context):
    plan_state = reconcile_plan(program)

    days = list(
        program.days.select_related('routine', 'completed_session').prefetch_related(
            'routine__exercises__exercise',
            'routine__exercises__exercise__primary_muscle',
            'completed_session__exercises__exercise',
            'completed_session__exercises__exercise__primary_muscle',
            'completed_session__exercises__sets',
        ).order_by('day_number')
    )

    days_data = ProgramDaySerializer(days, many=True, context=request_context).data
    completed_days = sum(1 for d in days if d.status == 'COMPLETED' and d.completed_session_id)
    missed_days = sum(1 for d in days if d.status == 'MISSED')

    start_date = program.start_date
    original_end = program.original_end_date or start_date + timedelta(days=program.duration_days - 1)
    end_date = program.effective_end_date or original_end
    today = timezone.localdate()
    range_end = min(end_date, today)

    weight_log = list(
        WeightEntry.objects.filter(user=user, date__gte=start_date, date__lte=end_date)
        .order_by('date')
        .values('date', 'weight_kg', 'body_fat_pct', 'notes')
    )
    cardio_log = list(
        CardioEntry.objects.filter(user=user, date__gte=start_date, date__lte=end_date)
        .order_by('date')
        .values('id', 'date', 'modality', 'duration_minutes', 'intensity', 'heart_rate', 'target_zone', 'completed')
    )
    measurements_log = list(
        BodyMeasurement.objects.filter(user=user, date__gte=start_date, date__lte=end_date)
        .order_by('date')
        .values(
            'date', 'neck_cm', 'shoulders_cm', 'chest_cm', 'waist_cm', 'hips_cm',
            'arms_cm', 'biceps_left_cm', 'biceps_right_cm', 'forearms_cm',
            'thighs_cm', 'thigh_left_cm', 'thigh_right_cm', 'calves_cm', 'calf_left_cm', 'calf_right_cm',
        )
    )

    pacing = calculate_journey_pacing(user, program)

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
            user=user, achieved_at__gte=start_date, achieved_at__lte=range_end
        ).select_related('exercise', 'exercise__primary_muscle').order_by('-achieved_at')
    ]

    all_sessions = list(
        WorkoutSession.objects.filter(
            user=user, started_at__date__gte=start_date, started_at__date__lte=end_date
        ).prefetch_related('exercises__sets', 'exercises__exercise__primary_muscle').order_by('started_at')
    )

    aggregates = compute_session_aggregates(all_sessions, today)

    pacing_velocity = pacing.get('velocity') or {}
    start_weight = program.start_weight_kg if program.start_weight_kg else pacing_velocity.get('start_weight')
    current_weight = weight_log[-1]['weight_kg'] if weight_log else start_weight
    weight_change = round(current_weight - start_weight, 2) if (current_weight is not None and start_weight is not None) else None

    waist_readings = [m['waist_cm'] for m in measurements_log if m['waist_cm'] is not None]
    start_waist = waist_readings[0] if waist_readings else None
    current_waist = waist_readings[-1] if waist_readings else None
    waist_change = round(current_waist - start_waist, 1) if (start_waist is not None and current_waist is not None) else None

    days_in_range = max(0, (range_end - start_date).days + 1)
    nutrition_days = list(
        NutritionDay.objects.filter(user=user, date__gte=start_date, date__lte=range_end)
        .prefetch_related('meals')
    )
    macro_target = TargetTimeline(user).on(range_end)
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

    start_bf = weight_log[0].get('body_fat_pct') if (weight_log and weight_log[0].get('body_fat_pct')) else None
    current_bf = weight_log[-1].get('body_fat_pct') if (weight_log and weight_log[-1].get('body_fat_pct')) else None
    fat_burned_kg = 0.0
    if start_weight and current_weight:
        if start_bf and current_bf:
            diff = start_weight * (start_bf / 100.0) - current_weight * (current_bf / 100.0)
            if diff > 0:
                fat_burned_kg = round(diff, 3)
        elif weight_change and weight_change < 0:
            fat_burned_kg = round(abs(weight_change) * 0.85, 3)

    prescribed_count = completed_days + missed_days
    consistency_pct = round((completed_days / max(1, prescribed_count)) * 100) if prescribed_count > 0 else 0
    scheduled_workout_count = plan_state['scheduled_workout_count']
    completion_rate_pct = round((completed_days / max(1, scheduled_workout_count)) * 100)

    today_nd = NutritionDay.objects.filter(user=user, date=today).prefetch_related('meals').first()
    today_cal = today_nd.total_calories() if today_nd else 0
    target_cal = macro_target.daily_calories if macro_target else 2000
    today_pct = round((today_cal / max(1, target_cal)) * 100) if today_cal > 0 else 0
    today_meals_cnt = len(today_nd.meals.all()) if today_nd else 0
    nutrition_status = {
        'consumed_calories': today_cal,
        'target_calories': target_cal,
        'percentage': today_pct,
        'meals_logged': today_meals_cnt,
        'label': f"{today_pct}% Cal / {today_meals_cnt} meals logged today" if today_meals_cnt > 0 else "No meals logged today",
        'is_on_track': today_cal <= target_cal,
    }

    summary = {
        'total_workouts': len(all_sessions),
        'total_volume_kg': aggregates['total_volume_kg'],
        'total_sets': aggregates['total_sets'],
        'total_training_minutes': aggregates['total_training_minutes'],
        'avg_session_rpe': aggregates['avg_session_rpe'],
        'best_session': aggregates['best_session'],
        'muscle_breakdown': aggregates['muscle_breakdown'],
        'start_weight_kg': start_weight,
        'current_weight_kg': current_weight,
        'weight_change_kg': weight_change,
        'fat_burned_kg': fat_burned_kg,
        'consistency_pct': consistency_pct,
        'completion_rate_pct': completion_rate_pct,
        'nutrition_status': nutrition_status,
        'weekly_frequency': aggregates['weekly_frequency'],
        'exercise_stats': aggregates['exercise_stats'],
        'start_waist_cm': start_waist,
        'current_waist_cm': current_waist,
        'waist_change_cm': waist_change,
        'total_cardio_minutes': sum(c['duration_minutes'] for c in cardio_log if c['completed']),
        'total_cardio_sessions': len(cardio_log),
    }

    return {
        'program': {
            'id': str(program.id),
            'name': program.name,
            'mode': program.mode,
            'mode_label': dict(JourneyProgram.MODE_CHOICES).get(program.mode, program.mode),
            'start_date': str(program.start_date),
            'end_date': str(end_date),
            'duration_days': program.duration_days,
            'current_day': program.current_day,
            'elapsed_calendar_days': plan_state['elapsed_calendar_days'],
            'remaining_calendar_days': plan_state['remaining_calendar_days'],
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
        'volume_trend': aggregates['volume_trend'],
        'days': days_data,
        'weight_log': weight_log,
        'measurements_log': measurements_log,
        'cardio_log': cardio_log,
        'nutrition_summary': nutrition_summary,
    }
