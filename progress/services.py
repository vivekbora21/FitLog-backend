"""Domain calculations for body measurement summaries and date-to-date comparisons."""
from datetime import timedelta


BODY_MEASUREMENT_SITES = (
    ('shoulders_cm', 'Shoulders', 'Shoulders', 'torso', 'hypertrophy', 'shoulders'),
    ('chest_cm', 'Chest', 'Chest', 'torso', 'hypertrophy', 'chest'),
    ('waist_cm', 'Waist', 'Waist', 'torso', 'reduction', 'waist'),
    ('hips_cm', 'Hips', 'Hips', 'torso', 'reduction', 'hips'),
    ('arms_cm', 'Arms', 'Arms / Biceps', 'arms', 'hypertrophy', 'arms'),
    ('thighs_cm', 'Thighs', 'Thighs', 'legs', 'hypertrophy', 'thighs'),
    ('calves_cm', 'Calves', 'Calves', 'legs', 'hypertrophy', 'calves'),
    ('neck_cm', 'Neck', 'Neck', 'torso', 'neutral', 'neck'),
)


def _calc_symmetry(left, right, label, icon_type):
    if left is None or right is None:
        return None
    l_val = float(left)
    r_val = float(right)
    diff = round(abs(l_val - r_val), 1)
    max_v = max(l_val, r_val) or 1
    return {
        'label': label,
        'icon_type': icon_type,
        'left_cm': l_val,
        'right_cm': r_val,
        'diff_cm': diff,
        'is_balanced': diff <= 0.4,
        'left_ratio': round((l_val / max_v) * 100),
        'right_ratio': round((r_val / max_v) * 100),
    }


def compute_measurement_summary(measurements, today_date):
    if not measurements:
        return {
            'has_data': False,
            'total_logs': 0,
            'kpis': None,
            'overview': [],
            'symmetry': [],
            'dates': [],
            'baseline_date': None,
            'latest_date': None,
        }

    baseline = measurements[0]
    latest = measurements[-1]

    waist_baseline = baseline.waist_cm
    waist_latest = latest.waist_cm
    waist_diff = (
        round(float(waist_latest - waist_baseline), 1)
        if (waist_latest is not None and waist_baseline is not None)
        else None
    )
    waist_diff_pct = (
        round(abs(waist_diff / float(waist_baseline)) * 100, 1)
        if (waist_diff is not None and waist_baseline)
        else None
    )
    waist_sparkline = [float(m.waist_cm) for m in measurements if m.waist_cm is not None]

    shoulder_val = latest.shoulders_cm
    shoulder_to_waist = round(float(shoulder_val / waist_latest), 2) if (shoulder_val and waist_latest) else None
    shoulder_target = 1.45
    shoulder_progress_pct = min(100, round((shoulder_to_waist / shoulder_target) * 100)) if shoulder_to_waist else None

    chest_val = latest.chest_cm
    chest_to_waist = round(float(chest_val / waist_latest), 2) if (chest_val and waist_latest) else None
    chest_target = 1.20
    chest_progress_pct = min(100, round((chest_to_waist / chest_target) * 100)) if chest_to_waist else None

    total_logs = len(measurements)
    overview = []
    for field, label, _cmp_label, category, target_type, icon_type in BODY_MEASUREMENT_SITES:
        cur = getattr(latest, field, None)
        base = getattr(baseline, field, None)
        cur_f = float(cur) if cur is not None else None
        base_f = float(base) if base is not None else None
        diff_f = round(cur_f - base_f, 1) if (cur_f is not None and base_f is not None) else None
        diff_pct_f = round((diff_f / base_f) * 100, 1) if (diff_f is not None and base_f) else None
        overview.append({
            'key': field,
            'label': label,
            'category': category,
            'target_type': target_type,
            'icon_type': icon_type,
            'current_cm': cur_f,
            'baseline_cm': base_f,
            'diff_cm': diff_f,
            'diff_pct': diff_pct_f,
        })

    symmetry = [
        item for item in (
            _calc_symmetry(latest.biceps_left_cm, latest.biceps_right_cm, 'Arms / Biceps', 'arms'),
            _calc_symmetry(latest.thigh_left_cm, latest.thigh_right_cm, 'Thighs / Quads', 'thighs'),
            _calc_symmetry(latest.calf_left_cm, latest.calf_right_cm, 'Calves', 'calves'),
        )
        if item is not None
    ]

    thirty_days_ago = today_date - timedelta(days=30)
    sixty_days_ago = today_date - timedelta(days=60)
    recent_count = sum(1 for m in measurements if m.date >= thirty_days_ago)
    prev_count = sum(1 for m in measurements if sixty_days_ago <= m.date < thirty_days_ago)
    delta_month = recent_count - prev_count
    if prev_count == 0 and recent_count == 0:
        recent_pill = None
    elif delta_month > 0:
        recent_pill = f"↑ +{delta_month} vs last month"
    elif delta_month < 0:
        recent_pill = f"↓ {delta_month} vs last month"
    else:
        recent_pill = "Same as last month"

    return {
        'has_data': True,
        'total_logs': total_logs,
        'kpis': {
            'waist_change': {
                'baseline_cm': float(waist_baseline) if waist_baseline else None,
                'current_cm': float(waist_latest) if waist_latest else None,
                'diff_cm': waist_diff,
                'diff_pct': waist_diff_pct,
                'sparkline': waist_sparkline,
            },
            'shoulder_to_waist': {
                'ratio': shoulder_to_waist,
                'target': shoulder_target,
                'progress_pct': shoulder_progress_pct,
            },
            'chest_to_waist': {
                'ratio': chest_to_waist,
                'target': chest_target,
                'progress_pct': chest_progress_pct,
            },
            'measurements_logged': {
                'total': total_logs,
                'recent_pill': recent_pill,
            },
        },
        'overview': overview,
        'symmetry': symmetry,
        'baseline_date': baseline.date.isoformat(),
        'latest_date': latest.date.isoformat(),
        'dates': [m.date.isoformat() for m in measurements],
    }


def compute_measurement_comparison(measurements, date_a_str, date_b_str):
    if not measurements:
        return {'rows': []}

    date_map = {m.date.isoformat(): m for m in measurements}
    m_a = date_map.get(date_a_str) or measurements[0]
    m_b = date_map.get(date_b_str) or measurements[-1]

    rows = []
    for field, _label, cmp_label, _category, target_type, _icon in BODY_MEASUREMENT_SITES:
        val_a = getattr(m_a, field, None)
        val_b = getattr(m_b, field, None)
        val_a_f = float(val_a) if val_a is not None else None
        val_b_f = float(val_b) if val_b is not None else None
        diff_f = round(val_b_f - val_a_f, 1) if (val_b_f is not None and val_a_f is not None) else None
        diff_pct_f = round((diff_f / val_a_f) * 100, 1) if (diff_f is not None and val_a_f) else None
        rows.append({
            'key': field,
            'site': cmp_label,
            'target_type': target_type,
            'val_a_cm': val_a_f,
            'val_b_cm': val_b_f,
            'diff_cm': diff_f,
            'diff_pct': diff_pct_f,
        })

    return {
        'date_a': m_a.date.isoformat(),
        'date_b': m_b.date.isoformat(),
        'rows': rows,
    }
