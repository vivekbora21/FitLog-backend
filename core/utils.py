"""Shared, dependency-free utility helpers for the FitLog backend."""

COMMON_TIMEZONE_ALIASES = {
    'Asia/Calcutta': 'Asia/Kolkata',
    'Asia/Katmandu': 'Asia/Kathmandu',
    'Asia/Saigon': 'Asia/Ho_Chi_Minh',
    'US/Eastern': 'America/New_York',
    'US/Central': 'America/Chicago',
    'US/Mountain': 'America/Denver',
    'US/Pacific': 'America/Los_Angeles',
}


def canonicalize_timezone(tz_name: str | None) -> str | None:
    if not tz_name:
        return tz_name
    return COMMON_TIMEZONE_ALIASES.get(tz_name, tz_name)


def user_display_name(user) -> str:
    if not user:
        return ''
    return user.get_full_name() or getattr(user, 'username', '') or getattr(user, 'email', '') or ''


def mifflin_st_jeor_bmr(weight_kg: float, height_cm: float, age_years: int, sex: str) -> float:
    """Standard Mifflin-St Jeor resting metabolic rate equation."""
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age_years
    return base + 5 if str(sex).upper() == 'MALE' else base - 161


def calculate_age(dob, today) -> int | None:
    if not dob:
        return None
    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    return age if 0 < age < 120 else None
