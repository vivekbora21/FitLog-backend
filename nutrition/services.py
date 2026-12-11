"""Domain services for nutrition history, period analytics, and weekly nutrition summaries."""
from datetime import date, timedelta
from workouts.models import JourneyProgram
from .models import NutritionDay
from .serializers import MacroTargetSerializer
from .targets import TargetTimeline, resolve_goal_mode


def build_nutrition_history(user, days, start_date, today):
    nutrition_days = (
        NutritionDay.objects.filter(
            user=user,
            date__gte=start_date,
            date__lte=today,
        )
        .prefetch_related('meals')
        .order_by('-date')
    )
    nutrition_days_map = {nd.date: nd for nd in nutrition_days}

    timeline = TargetTimeline(user)
    program = JourneyProgram.objects.filter(user=user, active=True).first()
    profile = getattr(user, 'profile', None)

    mode, mode_label, target_type = resolve_goal_mode(program, profile)

    history_list = []
    for i in range(days):
        d = today - timedelta(days=i)
        nd = nutrition_days_map.get(d)
        day_target = timeline.on(d)

        prog_day_num = None
        if program and program.start_date:
            diff_days = (d - program.start_date).days
            day_num = diff_days + 1
            if 1 <= day_num <= program.duration_days:
                prog_day_num = day_num

        meals_data = []
        if nd:
            for m in nd.meals.all():
                meals_data.append({
                    'id': str(m.id),
                    'name': m.name,
                    'meal_type': m.meal_type,
                    'calories': m.calories,
                    'protein_g': m.protein_g,
                    'carbs_g': m.carbs_g,
                    'fat_g': m.fat_g,
                    'servings': m.servings,
                })

        history_list.append({
            'date': d.isoformat(),
            'program_day_number': prog_day_num,
            'total_calories': nd.total_calories() if nd else 0,
            'total_protein': nd.total_protein() if nd else 0.0,
            'total_carbs': nd.total_carbs() if nd else 0.0,
            'total_fat': nd.total_fat() if nd else 0.0,
            'water_consumed_ml': nd.water_consumed_ml if nd else 0,
            'meal_count': len(meals_data),
            'meals': meals_data,
            'has_logged': bool(meals_data or (nd and nd.water_consumed_ml > 0)),
            'target_calories': day_target.daily_calories,
            'target_protein': day_target.protein_g,
            'target_carbs': day_target.carbs_g,
            'target_fat': day_target.fat_g,
            'target_water': day_target.water_ml,
            'target_type': target_type,
            'mode': mode,
        })

    weeks = build_weekly_nutrition_summaries(history_list, today, mode, target_type, timeline)

    logged_items = [h for h in history_list if h['has_logged']]
    logged_count = len(logged_items)
    avg_cal = round(sum(h['total_calories'] for h in logged_items) / logged_count) if logged_count else 0
    avg_pro = round(sum(h['total_protein'] for h in logged_items) / logged_count, 1) if logged_count else 0.0
    avg_carbs = round(sum(h['total_carbs'] for h in logged_items) / logged_count, 1) if logged_count else 0.0
    avg_fat = round(sum(h['total_fat'] for h in logged_items) / logged_count, 1) if logged_count else 0.0
    avg_water = round(sum(h['water_consumed_ml'] for h in logged_items) / logged_count) if logged_count else 0

    latest_target = timeline.current
    period_analytics = {
        'range': f"{days}D",
        'total_days': days,
        'logged_days_count': logged_count,
        'avg_calories': avg_cal,
        'avg_protein': avg_pro,
        'avg_carbs': avg_carbs,
        'avg_fat': avg_fat,
        'avg_water_ml': avg_water,
        'target_calories': latest_target.daily_calories,
        'target_protein': latest_target.protein_g,
        'target_carbs': latest_target.carbs_g,
        'target_fat': latest_target.fat_g,
        'target_water_ml': latest_target.water_ml,
        'calorie_adherence_pct': round((avg_cal / max(1, latest_target.daily_calories)) * 100) if logged_count else 0,
    }

    return {
        'history': history_list,
        'weeks': weeks,
        'analytics': period_analytics,
        'targets': MacroTargetSerializer(timeline.current).data,
        'program': {
            'start_date': program.start_date.isoformat() if program and program.start_date else None,
            'duration_days': program.duration_days if program else 30,
            'name': program.name if program else 'Fitness Journey',
            'mode': mode,
            'target_type': target_type,
        } if program else None,
        'plan': {
            'mode': mode,
            'mode_label': mode_label,
            'target_type': target_type,
        },
    }


def build_weekly_nutrition_summaries(history_list, today, mode, target_type, timeline):
    history_by_date = {item['date']: item for item in history_list}
    current_monday = today - timedelta(days=today.weekday())
    earliest_date_str = history_list[-1]['date'] if history_list else today.isoformat()
    earliest_date = date.fromisoformat(earliest_date_str)
    earliest_monday = earliest_date - timedelta(days=earliest_date.weekday())

    weeks = []
    w_monday = current_monday
    week_idx = 0

    while w_monday >= earliest_monday:
        w_sunday = w_monday + timedelta(days=6)
        days_in_week = []
        for i in range(7):
            d = w_monday + timedelta(days=i)
            d_str = d.isoformat()
            hist_item = history_by_date.get(d_str)
            is_future = d > today
            is_today = d == today

            if hist_item:
                days_in_week.append({
                    'date': d_str,
                    'weekday': d.strftime('%a'),
                    'day_number': d.day,
                    'total_calories': hist_item['total_calories'],
                    'total_protein': hist_item['total_protein'],
                    'total_carbs': hist_item['total_carbs'],
                    'total_fat': hist_item['total_fat'],
                    'water_consumed_ml': hist_item['water_consumed_ml'],
                    'has_logged': hist_item['has_logged'],
                    'is_today': is_today,
                    'is_future': is_future,
                    'target_calories': hist_item['target_calories'],
                })
            else:
                days_in_week.append({
                    'date': d_str,
                    'weekday': d.strftime('%a'),
                    'day_number': d.day,
                    'total_calories': 0,
                    'total_protein': 0.0,
                    'total_carbs': 0.0,
                    'total_fat': 0.0,
                    'water_consumed_ml': 0,
                    'has_logged': False,
                    'is_today': is_today,
                    'is_future': is_future,
                    'target_calories': timeline.on(d).daily_calories,
                })

        logged_days = [d for d in days_in_week if d['has_logged']]
        logged_count = len(logged_days)

        avg_calories = round(sum(d['total_calories'] for d in logged_days) / logged_count) if logged_count > 0 else 0
        avg_protein = round(sum(d['total_protein'] for d in logged_days) / logged_count, 1) if logged_count > 0 else 0.0
        avg_carbs = round(sum(d['total_carbs'] for d in logged_days) / logged_count, 1) if logged_count > 0 else 0.0
        avg_fat = round(sum(d['total_fat'] for d in logged_days) / logged_count, 1) if logged_count > 0 else 0.0
        avg_water_ml = round(sum(d['water_consumed_ml'] for d in logged_days) / logged_count) if logged_count > 0 else 0

        first_day_hist = next(
            (history_by_date.get((w_monday + timedelta(days=i)).isoformat()) for i in range(7) if (w_monday + timedelta(days=i)).isoformat() in history_by_date),
            None,
        )
        week_target = timeline.on(w_monday)
        t_cal = first_day_hist['target_calories'] if first_day_hist else week_target.daily_calories
        t_pro = first_day_hist['target_protein'] if first_day_hist else week_target.protein_g
        t_carb = first_day_hist['target_carbs'] if first_day_hist else week_target.carbs_g
        t_fat = first_day_hist['target_fat'] if first_day_hist else week_target.fat_g
        t_water = first_day_hist['target_water'] if first_day_hist else week_target.water_ml

        cal_diff = avg_calories - t_cal if logged_count > 0 else 0
        net_calorie_diff = cal_diff * logged_count

        cal_adherence = round((avg_calories / max(1, t_cal)) * 100) if logged_count > 0 else 0
        pro_adherence = round((avg_protein / max(1, t_pro)) * 100) if logged_count > 0 else 0
        adherence_rate = round((logged_count / 7) * 100)

        if week_idx == 0:
            label = "This Week"
        elif week_idx == 1:
            label = "Last Week"
        else:
            label = f"{w_monday.strftime('%b %d')} – {w_sunday.strftime('%b %d')}"

        if logged_count == 0:
            copilot_insight = "No meals logged yet for this week. Start logging your fuel to track weekly averages."
        elif mode == 'CUT':
            if avg_calories <= t_cal:
                copilot_insight = f"Weekly avg {avg_calories:,} kcal is {abs(cal_diff):,} kcal below your {t_cal:,} kcal ceiling. Deficit on track across {logged_count} logged day{'s' if logged_count > 1 else ''}!"
            else:
                copilot_insight = f"Weekly avg {avg_calories:,} kcal is {cal_diff:,} kcal above deficit ceiling. Aim to tighten remaining days to protect your deficit."
        elif mode == 'BULK':
            if avg_calories >= t_cal:
                copilot_insight = f"Weekly avg {avg_calories:,} kcal meets your {t_cal:,} kcal surplus floor. Growth targets hit across {logged_count} day{'s' if logged_count > 1 else ''}!"
            else:
                copilot_insight = f"Weekly avg {avg_calories:,} kcal is {abs(cal_diff):,} kcal below your minimum floor. Lift intake to sustain muscle hypertrophy."
        else:
            copilot_insight = f"Weekly avg {avg_calories:,} kcal ({cal_adherence}% of target) with {avg_protein}g protein across {logged_count}/7 logged days."

        weeks.append({
            'week_start': w_monday.isoformat(),
            'week_end': w_sunday.isoformat(),
            'label': label,
            'logged_count': logged_count,
            'total_days': 7,
            'avg_calories': avg_calories,
            'avg_protein': avg_protein,
            'avg_carbs': avg_carbs,
            'avg_fat': avg_fat,
            'avg_water_ml': avg_water_ml,
            'target_calories': t_cal,
            'target_protein': t_pro,
            'target_carbs': t_carb,
            'target_fat': t_fat,
            'target_water': t_water,
            'net_calorie_diff': net_calorie_diff,
            'calorie_adherence_pct': cal_adherence,
            'protein_adherence_pct': pro_adherence,
            'adherence_rate_pct': adherence_rate,
            'copilot_insight': copilot_insight,
            'days': days_in_week,
        })

        w_monday -= timedelta(days=7)
        week_idx += 1

    return weeks
