from rest_framework import serializers
from users.models import UserProfile
from workouts.models import JourneyProgram
from .models import Blueprint, TrainingSplit
from .split_approval import EQUIPMENT_LEVELS, DEFAULT_EQUIPMENT_LEVEL

class BlueprintSerializer(serializers.ModelSerializer):
    default_training_split_slug = serializers.SlugRelatedField(
        source='default_training_split', slug_field='slug', read_only=True
    )

    class Meta:
        model = Blueprint
        fields = [
            'id', 'slug', 'name', 'mode', 'description', 'difficulty',
            'default_duration_days', 'default_days_per_week', 'pacing_kg_per_week',
            'phases', 'workout_templates', 'meal_templates',
            'default_training_split_slug', 'is_active',
            'display_order', 'created_at', 'updated_at',
        ]

class TrainingSplitSerializer(serializers.ModelSerializer):
    class Meta:
        model = TrainingSplit
        fields = [
            'id', 'slug', 'name', 'description', 'days_per_week',
            'workout_templates', 'is_active', 'display_order',
            'experience_levels', 'compatible_goals', 'rest_days', 'muscle_groups',
            'equipment_requirements', 'estimated_session_minutes', 'weekly_volume',
            'progression_strategy', 'recovery_rules', 'approval_status', 'catalog_version',
        ]

# Modes where a large goal-weight swing doesn't make sense (strength/skill focus
# or a fixed-habit reset) - allow only a trivial change over the plan.
TRIVIAL_GOAL_MODES = ('FOCUS', 'HABIT')
TRIVIAL_GOAL_DELTA_KG = 2.0

# Spec v1.6 section 4.3/V-05 GOAL_WEIGHT_REQUIRED: Cut/Bulk cannot compute
# a calorie_delta without a goal weight. The plan engine itself flags this with
# a block message ('GOAL_WEIGHT_REQUIRED') and returns can_start = False on preview
# (spec section 5 & section 10 Case B). For /api/plans/options/, a goal weight is
# strictly required in the serializer to generate comparisons.
GOAL_WEIGHT_REQUIRED_MODES = ('CUT', 'BULK')

# Spec v1.6 section 4.3: only meaningful for RECOMP (the engine ignores it
# for every other mode -- see workouts/plan_engine/engine.py), matching the
# engine's own `RecompDirection` enum values exactly (lower snake_case), so
# no case-mapping is needed on the way in (see .services.engine_adapter).
RECOMP_DIRECTION_CHOICES = ['lean_out', 'maintain', 'lean_gain']


class MacroOverrideSerializer(serializers.Serializer):
    """Spec v1.6 section 4.8: a macro override is always a full triple --
    the client must send all three values (filling in the other two from
    what is currently displayed when the member edits just one), so the
    engine never has to guess a missing gram value."""
    protein_g = serializers.IntegerField(min_value=0)
    fat_g = serializers.IntegerField(min_value=0)
    carbs_g = serializers.IntegerField(min_value=0)


class PlanPreviewRequestSerializer(serializers.Serializer):
    blueprint_slug = serializers.CharField(required=False)
    mode = serializers.ChoiceField(choices=JourneyProgram.MODE_CHOICES, required=False)
    split_slug = serializers.CharField(required=False)
    duration_days = serializers.IntegerField(
        min_value=JourneyProgram.MIN_DURATION_DAYS, max_value=JourneyProgram.MAX_DURATION_DAYS
    )
    days_per_week = serializers.IntegerField(min_value=2, max_value=6)
    # New field (spec v1.6 section 6.2/6.7): which equipment the member has
    # access to, used only to gate split selection through SPLIT_APPROVAL
    # (V-21 NO_SUPPORTED_SPLIT) -- see plans/split_approval.py. Optional with
    # a default of 'full_gym' so existing callers that never send this field
    # see no behavior change (full gym is approved for every split today).
    equipment_level = serializers.ChoiceField(
        choices=list(EQUIPMENT_LEVELS), required=False, default=DEFAULT_EQUIPMENT_LEVEL
    )
    # New field (spec v1.6 section 6.2/6.4): training experience, used only
    # to pick the weekly-hard-sets-per-muscle-group range for the volume
    # check (plan_generator.EXPERIENCE_VOLUME_RANGES / VOLUME_OUTSIDE_RANGE).
    # Optional with a default of 'INTERMEDIATE' so existing callers that
    # never send this field see no behavior change beyond that default tier.
    experience = serializers.ChoiceField(
        choices=['BEGINNER', 'INTERMEDIATE', 'ADVANCED'], required=False, default='INTERMEDIATE'
    )
    # New field: real lifestyle activity (desk job vs. on-your-feet vs.
    # physically demanding), independent of training days per week -- drives
    # the engine's TDEE multiplier (plan_engine.config.ACTIVITY_FACTOR_BY_LEVEL).
    # Same choices as users.UserProfile.activity_level so a client can prefill
    # this from the member's profile. Optional with a default of 'MODERATE',
    # which reproduces the pre-fix days_per_week=4 TDEE figure exactly, so an
    # existing caller that never sends this field sees no change at that one
    # combination.
    activity_level = serializers.ChoiceField(
        choices=[c[0] for c in UserProfile.ACTIVITY_CHOICES], required=False, default='MODERATE'
    )
    weekdays = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=7), required=False
    )
    # New field (spec v1.6 section 6.6): an injected plan start date. Optional
    # -- when omitted, generate_roadmap defaults it to the first selected
    # training weekday on or after today (server timezone, via
    # core.middleware.TimezoneMiddleware).
    start_date = serializers.DateField(required=False)
    current_weight_kg = serializers.FloatField()
    goal_weight_kg = serializers.FloatField(required=False)
    height_cm = serializers.FloatField()
    age = serializers.IntegerField()
    sex = serializers.ChoiceField(choices=['MALE', 'FEMALE'])
    # Spec v1.6 section 4.3: pre-selected by the client from the goal weight
    # on switching to Recomp, but always overridable; ignored by the engine
    # outside Recomp. Optional -- the engine defaults to lean_out (4.3) when
    # omitted.
    recomp_direction = serializers.ChoiceField(choices=RECOMP_DIRECTION_CHOICES, required=False)
    # Spec v1.6 section 4.8 (overrides). The client sends at most one of
    # calorie_override / macro_override, never both -- the engine rejects
    # both at once with block OVERRIDE_CONFLICT (V-23) rather than guessing
    # which edit was last (see workouts/plan_engine/engine.py). Whenever
    # either is present, override_for_mode is mandatory (V-22
    # OVERRIDE_MODE_REQUIRED) and must match the current `mode`, or the
    # engine treats it as stale from a prior mode and ignores it (V-20
    # OVERRIDE_CLEARED_MODE_CHANGED).
    calorie_override = serializers.IntegerField(required=False)
    macro_override = MacroOverrideSerializer(required=False)
    override_for_mode = serializers.ChoiceField(choices=JourneyProgram.MODE_CHOICES, required=False)

    def validate(self, attrs):
        blueprint_slug = attrs.get('blueprint_slug')
        mode = attrs.get('mode')
        if not blueprint_slug and not mode:
            raise serializers.ValidationError('Either blueprint_slug or mode is required.')

        weekdays = attrs.get('weekdays')
        if weekdays and len(weekdays) != attrs['days_per_week']:
            raise serializers.ValidationError('weekdays must contain exactly days_per_week entries.')

        goal_weight_kg = attrs.get('goal_weight_kg')
        if mode in TRIVIAL_GOAL_MODES and goal_weight_kg is not None:
            delta = abs(goal_weight_kg - attrs['current_weight_kg'])
            if delta > TRIVIAL_GOAL_DELTA_KG:
                raise serializers.ValidationError(
                    f"{mode} mode plans should not target more than a "
                    f"{TRIVIAL_GOAL_DELTA_KG}kg weight change over the plan."
                )
        return attrs

class PlanCreateRequestSerializer(PlanPreviewRequestSerializer):
    name = serializers.CharField(required=False)


class UpdateWeekdaysRequestSerializer(serializers.Serializer):
    """Input for `PlanViewSet.weekdays`: which weekdays (1=Mon..7=Sun) are
    training days going forward on an already-active plan. Everything else
    becomes a rest day. Only applied to days the member hasn't reached yet
    (ProgramDay.status == 'UPCOMING') -- history is never rewritten."""
    weekdays = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=7), min_length=1
    )

    def validate_weekdays(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError('weekdays must not contain duplicates.')
        if len(value) > 6:
            raise serializers.ValidationError('At least one rest day is required.')
        return value


class GoalWeightRecommendationRequestSerializer(serializers.Serializer):
    """Input for `PlanViewSet.recommended_goal_weight` -- just enough to compute a
    safe-paced goal via `plan_generator.recommend_goal_weight`."""
    mode = serializers.ChoiceField(choices=JourneyProgram.MODE_CHOICES)
    current_weight_kg = serializers.FloatField()
    height_cm = serializers.FloatField()
    duration_days = serializers.IntegerField(
        min_value=JourneyProgram.MIN_DURATION_DAYS, max_value=JourneyProgram.MAX_DURATION_DAYS
    )


class PlanOptionsRequestSerializer(serializers.Serializer):
    """Input for `PlanViewSet.options` ("choose from multiple"): everything
    `PlanPreviewRequestSerializer` needs EXCEPT `days_per_week`/`weekdays`/
    `split_slug` -- the whole point of this endpoint is to compute one
    option per approved (days_per_week, split) combination at the member's
    equipment level, not take days_per_week as an input."""
    mode = serializers.ChoiceField(choices=JourneyProgram.MODE_CHOICES)
    days_per_week = serializers.IntegerField(min_value=2, max_value=6, required=False)
    duration_days = serializers.IntegerField(
        min_value=JourneyProgram.MIN_DURATION_DAYS, max_value=JourneyProgram.MAX_DURATION_DAYS
    )
    equipment_level = serializers.ChoiceField(
        choices=list(EQUIPMENT_LEVELS), required=False, default=DEFAULT_EQUIPMENT_LEVEL
    )
    experience = serializers.ChoiceField(
        choices=['BEGINNER', 'INTERMEDIATE', 'ADVANCED'], required=False, default='INTERMEDIATE'
    )
    session_duration_minutes = serializers.IntegerField(min_value=20, max_value=180, required=False)
    activity_level = serializers.ChoiceField(
        choices=[c[0] for c in UserProfile.ACTIVITY_CHOICES], required=False, default='MODERATE'
    )
    current_weight_kg = serializers.FloatField()
    goal_weight_kg = serializers.FloatField(required=False)
    height_cm = serializers.FloatField()
    age = serializers.IntegerField()
    sex = serializers.ChoiceField(choices=['MALE', 'FEMALE'])
    recomp_direction = serializers.ChoiceField(choices=RECOMP_DIRECTION_CHOICES, required=False)

    def validate(self, attrs):
        mode = attrs.get('mode')
        goal_weight_kg = attrs.get('goal_weight_kg')
        if mode in GOAL_WEIGHT_REQUIRED_MODES and goal_weight_kg is None:
            raise serializers.ValidationError(
                {'goal_weight_kg': f'goal_weight_kg is required for {mode} mode.'}
            )
        return attrs
