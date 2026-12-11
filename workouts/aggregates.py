"""
Aggregate computations over a set of logged WorkoutSessions, for journey/plan
history views (volume, sets, muscle-group breakdown, weekly frequency,
per-exercise stats). Pulled out of workouts/views.py so the view stays a thin
orchestrator and this logic can be unit-tested and reused on its own.
"""
from collections import Counter
from datetime import timedelta
from django.utils import timezone
from progress.models import PersonalRecord


def compute_session_aggregates(all_sessions, today):
    """
    Given a journey window's logged WorkoutSessions (each prefetched with
    `exercises__sets` and `exercises__exercise__primary_muscle`) and the
    current local date, returns the volume/set/muscle-group/exercise
    aggregates used by the journey detail view's `summary`, `volume_trend`
    section.

    Returns a dict with keys: total_volume_kg, total_sets,
    total_training_minutes, avg_session_rpe, best_session, muscle_breakdown,
    volume_trend, weekly_frequency, exercise_stats.
    """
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
            'date': timezone.localtime(best_session.started_at).strftime('%Y-%m-%d'),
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
            'date': timezone.localtime(s.started_at).strftime('%Y-%m-%d'),
            'label': timezone.localtime(s.started_at).strftime('%b %d'),
            'title': s.title,
            'volume_kg': round(s.total_volume_kg(), 1),
            'duration_min': round(s.duration_seconds / 60),
        }
        for s in all_sessions
    ]

    # Weekly training frequency and volume buckets
    weekly_frequency = []
    for w_idx in range(4):
        w_start = today - timedelta(days=(3 - w_idx) * 7 + today.weekday())
        w_end = w_start + timedelta(days=6)
        w_sessions = [s for s in all_sessions if w_start <= timezone.localtime(s.started_at).date() <= w_end]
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
        s_date_str = timezone.localtime(s.started_at).strftime('%Y-%m-%d')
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
                    'best_date': s_date_str,
                }
            for st in we.sets.all():
                if st.completed:
                    w = float(st.weight_kg)
                    r = st.reps
                    vol = w * r
                    exercise_agg[ex_name]['total_volume_kg'] += vol
                    e1rm = PersonalRecord.calculate_epley_1rm(w, r)
                    if w > exercise_agg[ex_name]['best_weight_kg'] or (w == exercise_agg[ex_name]['best_weight_kg'] and r > exercise_agg[ex_name]['best_reps']):
                        exercise_agg[ex_name]['best_weight_kg'] = w
                        exercise_agg[ex_name]['best_reps'] = r
                        exercise_agg[ex_name]['best_date'] = s_date_str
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

    return {
        'total_volume_kg': total_volume_kg,
        'total_sets': total_sets,
        'total_training_minutes': total_training_minutes,
        'avg_session_rpe': avg_session_rpe,
        'best_session': best_session_data,
        'muscle_breakdown': muscle_breakdown,
        'volume_trend': volume_trend,
        'weekly_frequency': weekly_frequency,
        'exercise_stats': exercise_stats,
    }
