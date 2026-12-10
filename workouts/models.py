from django.db import models
from django.conf import settings
from django.core.validators import MinValueValidator
from core.models import UUIDTimeStampedModel
from .calories import estimate_cardio_calories

class Routine(UUIDTimeStampedModel):
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True, default='')
    gym = models.ForeignKey(
        'gyms.Gym',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='routines'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='personal_routines'
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_routines'
    )
    last_modified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='modified_routines'
    )
    is_archived = models.BooleanField(default=False)

    def is_gym_template(self):
        return self.gym is not None

    def __str__(self):
        prefix = f"[{self.gym.name} Template] " if self.gym else "[Personal] "
        return f"{prefix}{self.name}"

class RoutineExercise(UUIDTimeStampedModel):
    routine = models.ForeignKey(Routine, on_delete=models.CASCADE, related_name='exercises')
    exercise = models.ForeignKey('exercises.Exercise', on_delete=models.CASCADE)
    order = models.PositiveIntegerField(default=1)
    target_sets = models.PositiveIntegerField(default=3)
    target_reps = models.CharField(max_length=20, default='8-12')
    rest_seconds = models.PositiveIntegerField(default=90)
    notes = models.TextField(blank=True, default='')
    target_rpe = models.FloatField(null=True, blank=True)
    suggested_weight_kg = models.FloatField(null=True, blank=True)
    focus = models.CharField(max_length=80, blank=True, default='')

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f"{self.routine.name} - #{self.order} {self.exercise.name}"

class JourneyProgram(UUIDTimeStampedModel):
    """Calendar-independent member program; it advances only on completion."""
    MODE_CHOICES = [
        ('CUT', 'Cut Mode'),
        ('BULK', 'Bulk Mode'),
        ('FOCUS', 'Focus Mode'),
        ('RECOMP', 'Recomp Mode'),
        ('HABIT', 'Habit Reset Mode'),
    ]
    # Plan length is the member's choice (any day count or target end date within these bounds).
    MIN_DURATION_DAYS = 7
    MAX_DURATION_DAYS = 365
    # Early cardio phase covers the first quarter of the plan, but never less than one week.
    EARLY_CARDIO_FRACTION = 0.25

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='journey_programs')
    name = models.CharField(max_length=150, default='Fitness Journey')
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, default='CUT')
    start_date = models.DateField()
    duration_days = models.PositiveSmallIntegerField()
    original_end_date = models.DateField(null=True, blank=True)
    effective_end_date = models.DateField(null=True, blank=True)
    current_day = models.PositiveSmallIntegerField(default=1)
    active = models.BooleanField(default=True)
    PLAN_STATUS_CHOICES = [('ACTIVE', 'Active'), ('COMPLETED', 'Completed')]
    plan_status = models.CharField(max_length=12, choices=PLAN_STATUS_CHOICES, default='ACTIVE')
    EXTENSION_STATUS_CHOICES = [('NONE', 'None'), ('DECLINED', 'Declined'), ('ACCEPTED', 'Accepted')]
    extension_status = models.CharField(max_length=12, choices=EXTENSION_STATUS_CHOICES, default='NONE')
    extension_days = models.PositiveSmallIntegerField(default=0)
    target_cardio_minutes_early = models.PositiveSmallIntegerField(default=120)
    target_cardio_minutes_later = models.PositiveSmallIntegerField(default=150)
    # Which Blueprint/TrainingSplit this plan was generated from, so a later
    # schedule edit (see PlanViewSet.weekdays) can re-resolve the same
    # workout content for a day that switches from rest to training. Null for
    # plans created before this field existed, or when no TrainingSplit was
    # used.
    blueprint_slug = models.CharField(max_length=60, null=True, blank=True)
    training_split_slug = models.CharField(max_length=60, null=True, blank=True)

    # Mode-specific targets & anchors
    start_weight_kg = models.FloatField(null=True, blank=True)
    target_weight_kg = models.FloatField(null=True, blank=True)
    target_weekly_rate_kg = models.FloatField(null=True, blank=True)
    focus_exercise = models.ForeignKey(
        'exercises.Exercise',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='focus_programs'
    )
    target_focus_1rm = models.FloatField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    # --- Plan-engine fields (spec v1.6 section 7.1) ---------------------
    # All nullable/blank: legacy plans (created before the plan_engine was
    # wired in) leave every one of these null, and `engine_version IS NULL`
    # is how callers (e.g. analytics.pacing) distinguish a legacy plan from
    # one the new engine computed. Purely additive -- no backfill, no
    # change to any existing row's data.
    ENGINE_PRECISION_CHOICES = [
        ('calorie_projected', 'Calorie projected'),
        ('directional', 'Directional'),
        ('maintenance', 'Maintenance'),
    ]
    engine_version = models.CharField(max_length=20, null=True, blank=True)
    # The full PlanInputs the engine was given, serialized to JSON, so a
    # saved plan can be recomputed/audited later (section 7.1).
    inputs = models.JSONField(null=True, blank=True)
    # 4.8 overrides, as submitted (None if no override was active).
    calorie_override = models.IntegerField(null=True, blank=True)
    macro_override_protein_g = models.IntegerField(null=True, blank=True)
    macro_override_fat_g = models.IntegerField(null=True, blank=True)
    macro_override_carbs_g = models.IntegerField(null=True, blank=True)
    # Resulting engine targets (PlanTargets, serialized form -- section 4.9).
    target_calories = models.IntegerField(null=True, blank=True)
    target_protein_g = models.IntegerField(null=True, blank=True)
    target_fat_g = models.IntegerField(null=True, blank=True)
    target_carbs_g = models.IntegerField(null=True, blank=True)
    activity_factor = models.FloatField(null=True, blank=True)
    predicted_weekly_change_kg = models.FloatField(null=True, blank=True)
    precision = models.CharField(
        max_length=20, choices=ENGINE_PRECISION_CHOICES, null=True, blank=True
    )

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user'], condition=models.Q(active=True), name='one_active_journey_per_user')]

    @property
    def early_cardio_phase_days(self):
        return min(self.duration_days, max(7, round(self.duration_days * self.EARLY_CARDIO_FRACTION)))

    def cardio_target_for_day(self, day=None):
        day = self.current_day if day is None else day
        if day <= self.early_cardio_phase_days:
            return self.target_cardio_minutes_early
        return self.target_cardio_minutes_later

class ProgramDay(UUIDTimeStampedModel):
    STATUS_CHOICES = [('UPCOMING', 'Upcoming'), ('COMPLETED', 'Completed'), ('MISSED', 'Missed'), ('REST', 'Rest Day')]
    program = models.ForeignKey(JourneyProgram, on_delete=models.CASCADE, related_name='days')
    day_number = models.PositiveSmallIntegerField()
    scheduled_date = models.DateField(null=True, blank=True)
    routine = models.ForeignKey(Routine, on_delete=models.PROTECT, related_name='program_days')
    label = models.CharField(max_length=60, blank=True, default='')
    is_optional = models.BooleanField(default=False)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='UPCOMING')
    completed_session = models.OneToOneField('WorkoutSession', null=True, blank=True, on_delete=models.SET_NULL, related_name='program_day_completion')
    workout_payload = models.JSONField(null=True, blank=True)
    meal_payload = models.JSONField(null=True, blank=True)
    macro_targets = models.JSONField(null=True, blank=True)
    expected_weight_kg = models.FloatField(null=True, blank=True)
    class Meta:
        ordering = ['day_number']
        constraints = [models.UniqueConstraint(fields=['program', 'day_number'], name='unique_program_day')]
        indexes = [models.Index(fields=['program', 'status'])]

class ProgramDayExerciseSwap(UUIDTimeStampedModel):
    """
    A member's per-day override of a recommended RoutineExercise slot.
    Scoped to one ProgramDay so other days sharing the same Routine are unaffected.
    """
    program_day = models.ForeignKey(ProgramDay, on_delete=models.CASCADE, related_name='exercise_swaps')
    routine_exercise = models.ForeignKey(RoutineExercise, on_delete=models.CASCADE, related_name='swaps')
    replacement_exercise = models.ForeignKey(
        'exercises.Exercise', on_delete=models.CASCADE, related_name='swapped_into_program_days'
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['program_day', 'routine_exercise'], name='unique_program_day_exercise_swap')
        ]

    def __str__(self):
        return f"Day {self.program_day.day_number}: {self.routine_exercise.exercise.name} -> {self.replacement_exercise.name}"

class CardioEntry(UUIDTimeStampedModel):
    MODALITIES = [('TREADMILL', 'Treadmill'), ('CYCLING', 'Cycling'), ('CROSS_TRAINER', 'Cross Trainer'), ('ELLIPTICAL', 'Elliptical'), ('ROWING', 'Rowing'), ('OTHER', 'Other')]
    # Approximate Metabolic Equivalent of Task per modality, used to estimate calories
    # for entries logged directly (no linked Exercise/MET value to draw from like
    # WorkoutSet does).
    MODALITY_MET_VALUES = {
        'TREADMILL': 8.0,
        'CYCLING': 7.5,
        'CROSS_TRAINER': 6.0,
        'ELLIPTICAL': 5.0,
        'ROWING': 7.0,
        'OTHER': 5.0,
    }
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cardio_entries')
    session = models.ForeignKey(
        'WorkoutSession',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='auto_cardio_entries',
        help_text='Set when this entry was auto-generated from a workout session\'s cardio sets, so it can be kept in sync on edit.'
    )
    date = models.DateField()
    modality = models.CharField(max_length=20, choices=MODALITIES)
    duration_minutes = models.PositiveSmallIntegerField()
    intensity = models.CharField(max_length=40, default='Zone 2')
    heart_rate = models.PositiveSmallIntegerField(null=True, blank=True)
    target_zone = models.CharField(max_length=40, blank=True, default='')
    completed = models.BooleanField(default=True)
    calories = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Estimated calories burned. Only set for entries not tied to a WorkoutSession '
                   '(session-linked entries get their calories from the underlying WorkoutSet rows, '
                   'so summing both would double-count).'
    )

    def estimate_calories(self, weight_kg, age=None, sex=None):
        """Estimate for a standalone cardio entry (no linked Exercise to pull a MET
        value from, so modality maps to an approximate MET constant). Uses heart
        rate and intensity when logged — see workouts/calories.py."""
        result = estimate_cardio_calories(
            name=self.modality,
            met_value=self.MODALITY_MET_VALUES.get(self.modality, self.MODALITY_MET_VALUES['OTHER']),
            duration_minutes=self.duration_minutes,
            intensity=self.intensity,
            heart_rate=self.heart_rate,
            weight_kg=weight_kg,
            age=age,
            sex=sex,
        )
        return result[0] if result else None

class AssignedWorkout(UUIDTimeStampedModel):
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('COMPLETED', 'Completed'),
        ('SKIPPED', 'Skipped'),
    ]

    gym = models.ForeignKey(
        'gyms.Gym',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_workouts'
    )
    trainer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='trainer_assignments_made'
    )
    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='assigned_workouts_received'
    )
    routine = models.ForeignKey(Routine, on_delete=models.SET_NULL, null=True, blank=True, related_name='assignments')
    scheduled_date = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')
    trainer_feedback = models.TextField(blank=True, default='')
    feedback_date = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-scheduled_date']

    def __str__(self):
        routine_name = self.routine.name if self.routine else '(deleted routine)'
        return f"Assigned: {routine_name} to {self.client.email} ({self.status})"

class WorkoutSession(UUIDTimeStampedModel):
    """
    Member-owned personal workout session.
    Retained for life by user, with optional gym & assigned program context.
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='workout_sessions'
    )
    gym = models.ForeignKey(
        'gyms.Gym',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='logged_sessions'
    )
    assigned_workout = models.OneToOneField(
        AssignedWorkout,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='completed_session'
    )
    routine = models.ForeignKey(
        Routine,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sessions'
    )
    title = models.CharField(max_length=150, default='Workout Session')
    started_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0)
    overall_rpe = models.PositiveSmallIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True, default='')
    # Client-generated token (e.g. a UUID minted once per "finish workout" tap) so a
    # retried/duplicated completion request (timeout, double-tap) is a no-op instead
    # of creating a second session. Null for older rows and any caller that omits it.
    idempotency_key = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        ordering = ['-started_at']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'idempotency_key'],
                name='unique_session_idempotency_key_per_user',
                condition=models.Q(idempotency_key__isnull=False),
            )
        ]

    def total_volume_kg(self):
        total = 0.0
        for we in self.exercises.all():
            for s in we.sets.filter(completed=True):
                total += (s.weight_kg * s.reps)
        return round(total, 1)

    def total_calories(self):
        total = 0
        for we in self.exercises.all():
            for s in we.sets.filter(completed=True):
                if s.calories:
                    total += s.calories
        return total or None

    def __str__(self):
        return f"{self.title} - {self.user.email} ({self.started_at.strftime('%Y-%m-%d')})"

class WorkoutExercise(UUIDTimeStampedModel):
    """
    Structural bridge between WorkoutSession and WorkoutSet.
    Enables exercise-level ordering, notes, and superset logic.
    """
    session = models.ForeignKey(WorkoutSession, on_delete=models.CASCADE, related_name='exercises')
    exercise = models.ForeignKey('exercises.Exercise', on_delete=models.CASCADE, related_name='performed_exercises')
    order = models.PositiveIntegerField(default=1)
    rest_seconds = models.PositiveIntegerField(default=90)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f"{self.session.title} - #{self.order} {self.exercise.name}"

class WorkoutSet(UUIDTimeStampedModel):
    SET_TYPES = [
        ('WARMUP', 'Warmup'),
        ('NORMAL', 'Normal'),
        ('DROP', 'Drop Set'),
        ('FAILURE', 'To Failure'),
    ]

    workout_exercise = models.ForeignKey(WorkoutExercise, on_delete=models.CASCADE, related_name='sets')
    set_number = models.PositiveIntegerField(default=1)
    set_type = models.CharField(max_length=15, choices=SET_TYPES, default='NORMAL')
    weight_kg = models.FloatField(default=0, validators=[MinValueValidator(0)])
    reps = models.PositiveIntegerField(default=0)
    rpe = models.FloatField(null=True, blank=True)
    rir = models.FloatField(null=True, blank=True, help_text='Reps in Reserve — inverse complement of RPE')
    completed = models.BooleanField(default=True)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True, help_text='Duration in seconds for cardio sets')
    distance_km = models.FloatField(null=True, blank=True, help_text='Distance in km')
    incline_percent = models.FloatField(null=True, blank=True, help_text='Incline percentage for treadmill/cardio')
    speed_kmh = models.FloatField(null=True, blank=True, help_text='Speed in km/h')
    resistance_level = models.PositiveSmallIntegerField(null=True, blank=True, help_text='Resistance level')
    calories = models.PositiveIntegerField(null=True, blank=True, help_text='Estimated calories burned')
    heart_rate = models.PositiveSmallIntegerField(null=True, blank=True, help_text='Average heart rate bpm')
    intensity = models.CharField(max_length=40, blank=True, default='', help_text='Cardio intensity / zone')

    class Meta:
        ordering = ['set_number']

    def volume_kg(self):
        return round(self.weight_kg * self.reps, 1) if self.completed else 0.0

    def estimate_calories(self, weight_kg, age=None, sex=None):
        """Server-side calorie estimate for when the client didn't supply one.
        Cardio (timed) sets are estimated from what was logged — heart rate,
        speed/incline, or intensity zone (see workouts/calories.py); strength sets
        fall back to an average 3 seconds of time-under-tension per rep, since no
        duration is logged for them."""
        exercise = self.workout_exercise.exercise
        if not weight_kg:
            return None
        if self.duration_seconds:
            result = estimate_cardio_calories(
                name=exercise.name,
                met_value=exercise.met_value,
                duration_minutes=self.duration_seconds / 60,
                speed_kmh=self.speed_kmh,
                incline_percent=self.incline_percent,
                intensity=self.intensity,
                heart_rate=self.heart_rate,
                weight_kg=weight_kg,
                age=age,
                sex=sex,
            )
            return result[0] if result else None
        if exercise.met_value is None or not self.reps:
            return None
        duration_minutes = (self.reps * 3) / 60
        estimated = exercise.estimated_calories_burned(weight_kg, duration_minutes)
        return round(estimated) if estimated is not None else None

    def __str__(self):
        if self.duration_seconds or self.incline_percent is not None or self.speed_kmh is not None:
            mins = round((self.duration_seconds or 0) / 60, 1)
            incline_str = f" @ {self.incline_percent}% inc" if self.incline_percent is not None else ""
            return f"Interval {self.set_number}: {mins}min{incline_str}"
        return f"Set {self.set_number}: {self.weight_kg}kg x {self.reps} reps"
