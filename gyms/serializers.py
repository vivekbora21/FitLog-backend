from rest_framework import serializers
from .models import Gym, GymBranch, GymEquipment, GymOpeningHours, GymHoliday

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
            'branches', 'equipment', 'members_count', 'created_at',
        ]
        # The view derives the slug from the name, so it's never client-supplied.
        read_only_fields = ['slug']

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
