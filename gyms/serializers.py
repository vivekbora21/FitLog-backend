from rest_framework import serializers
from .models import (
    Gym, GymBranch, GymEquipment, GymOpeningHours, GymHoliday,
    GymMembershipPlan, GymCheckIn,
)

class GymBranchSerializer(serializers.ModelSerializer):
    """Nested shape embedded in GymSerializer.branches."""
    class Meta:
        model = GymBranch
        fields = [
            'id', 'name', 'address', 'phone', 'email', 'manager_name',
            'is_active', 'is_main', 'city', 'state', 'country', 'postal_code',
        ]

class GymBranchWriteSerializer(serializers.ModelSerializer):
    """Standalone create/update/delete of a single branch, used by GymBranchViewSet."""
    class Meta:
        model = GymBranch
        fields = [
            'id', 'gym', 'name', 'address', 'phone', 'email', 'manager_name',
            'is_active', 'is_main', 'city', 'state', 'country', 'postal_code',
        ]
        # is_main is only ever changed through GymBranchViewSet.set_main, which
        # also unsets it on sibling branches — never through a plain create/update.
        read_only_fields = ['is_main']

class GymEquipmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = GymEquipment
        fields = ['id', 'name', 'category', 'quantity']

class GymSerializer(serializers.ModelSerializer):
    branches = GymBranchSerializer(many=True, required=False)
    equipment = GymEquipmentSerializer(many=True, read_only=True)
    members_count = serializers.SerializerMethodField()

    class Meta:
        model = Gym
        fields = [
            'id', 'name', 'slug', 'description', 'address', 'city',
            'phone', 'email', 'logo_url', 'business_type', 'website',
            'country', 'state', 'postal_code', 'facilities', 'allow_open_join',
            'status', 'plan', 'branches', 'equipment', 'members_count', 'created_at',
        ]
        # The view derives the slug from the name, so it's never client-supplied.
        # status & plan are platform-admin-managed fields.
        read_only_fields = ['slug', 'status', 'plan']

    def get_members_count(self, obj):
        annotated = getattr(obj, 'active_members_count', None)
        if annotated is not None:
            return annotated
        return obj.memberships.filter(status='ACTIVE').count()

    def create(self, validated_data):
        branches_data = validated_data.pop('branches', [])
        gym = Gym.objects.create(**validated_data)
        for branch_data in branches_data:
            GymBranch.objects.create(gym=gym, **branch_data)
        return gym

    def update(self, instance, validated_data):
        # Branches are managed exclusively through GymBranchViewSet (which also
        # enforces the single-main-branch invariant); drop any nested payload
        # here instead of attempting a naive, unsafe replace-all.
        validated_data.pop('branches', None)
        return super().update(instance, validated_data)

class GymDirectoryBranchSerializer(serializers.ModelSerializer):
    """Minimal, public branch shape for branch selection during join —
    excludes contact/manager details that are only relevant to staff."""
    class Meta:
        model = GymBranch
        fields = ['id', 'name', 'city', 'state', 'is_main']


class GymDirectorySerializer(serializers.ModelSerializer):
    """Public, read-only shape for browsing gyms to self-join — excludes
    operational details (contact info, facilities) that are only
    relevant to staff."""
    members_count = serializers.SerializerMethodField()
    branches = serializers.SerializerMethodField()

    class Meta:
        model = Gym
        fields = [
            'id', 'name', 'slug', 'description', 'address', 'city',
            'state', 'country', 'logo_url', 'business_type', 'members_count',
            'allow_open_join', 'branches',
        ]

    def get_members_count(self, obj):
        annotated = getattr(obj, 'active_members_count', None)
        if annotated is not None:
            return annotated
        return obj.memberships.filter(status='ACTIVE').count()

    def get_branches(self, obj):
        branches = getattr(obj, 'active_branches', None)
        if branches is None:
            branches = obj.branches.filter(is_active=True)
        return GymDirectoryBranchSerializer(branches, many=True).data

class GymOpeningHoursSerializer(serializers.ModelSerializer):
    class Meta:
        model = GymOpeningHours
        fields = ['id', 'day', 'is_open', 'open_time', 'close_time']

class GymHolidaySerializer(serializers.ModelSerializer):
    class Meta:
        model = GymHoliday
        fields = ['id', 'gym', 'date', 'label']


class GymMembershipPlanSerializer(serializers.ModelSerializer):
    members_count = serializers.SerializerMethodField()

    class Meta:
        model = GymMembershipPlan
        fields = [
            'id', 'gym', 'name', 'description', 'price_inr',
            'duration_days', 'duration_label', 'features', 'is_active',
            'members_count', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'members_count', 'created_at', 'updated_at']

    def get_members_count(self, obj):
        annotated = getattr(obj, 'active_members_count', None)
        if annotated is not None:
            return annotated
        return obj.memberships.filter(status='ACTIVE', role='MEMBER').count()

    def validate_name(self, value):
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError('Plan name cannot be blank.')
        return cleaned

    def validate(self, attrs):
        gym = attrs.get('gym', getattr(self.instance, 'gym', None))
        name = attrs.get('name', getattr(self.instance, 'name', None))
        if gym and name:
            qs = GymMembershipPlan.objects.filter(gym=gym, name__iexact=name)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({'name': 'A membership plan with this name already exists for this gym.'})
        return attrs


class GymCheckInSerializer(serializers.ModelSerializer):
    member_name = serializers.SerializerMethodField()
    member_email = serializers.EmailField(source='membership.user.email', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True, default=None)
    recorded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = GymCheckIn
        fields = [
            'id', 'gym', 'branch', 'branch_name', 'membership',
            'member_name', 'member_email', 'checked_in_at', 'checked_out_at',
            'recorded_by', 'recorded_by_name', 'notes', 'created_at',
        ]
        read_only_fields = [
            'id', 'branch_name', 'member_name', 'member_email',
            'checked_out_at', 'recorded_by', 'recorded_by_name', 'created_at',
        ]

    def get_member_name(self, obj):
        u = obj.membership.user
        return u.get_full_name() or u.email

    def get_recorded_by_name(self, obj):
        if not obj.recorded_by:
            return None
        return obj.recorded_by.get_full_name() or obj.recorded_by.email

    def validate(self, attrs):
        gym = attrs.get('gym', getattr(self.instance, 'gym', None))
        membership = attrs.get('membership', getattr(self.instance, 'membership', None))
        branch = attrs.get('branch', getattr(self.instance, 'branch', None))
        if membership and gym:
            if membership.gym_id != gym.id:
                raise serializers.ValidationError({'membership': 'Membership does not belong to this gym.'})
            if membership.status != 'ACTIVE':
                raise serializers.ValidationError({'membership': 'Only active memberships can check in.'})
        if branch and gym and branch.gym_id != gym.id:
            raise serializers.ValidationError({'branch': 'Branch does not belong to this gym.'})
        return attrs
