from rest_framework import serializers
from .models import GymMembership, TrainerClientAssignment, GymInvitation, GymJoinRequest
from users.serializers import UserSerializer

class GymMembershipSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    gym_name = serializers.CharField(source='gym.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True, default=None)
    membership_plan_name = serializers.CharField(source='membership_plan.name', read_only=True, default=None)
    membership_plan_price_inr = serializers.IntegerField(source='membership_plan.price_inr', read_only=True, default=None)
    created_by_name = serializers.SerializerMethodField()
    updated_by_name = serializers.SerializerMethodField()

    class Meta:
        model = GymMembership
        fields = [
            'id', 'user', 'gym', 'gym_name', 'branch', 'branch_name',
            'membership_plan', 'membership_plan_name', 'membership_plan_price_inr',
            'role', 'status',
            'join_method', 'suspended_at', 'ended_at', 'removal_reason',
            'created_by_name', 'updated_by_name',
            'share_workouts_with_trainers', 'share_progress_with_trainers',
            'share_nutrition_with_trainers', 'share_body_measurements', 'created_at'
        ]
        read_only_fields = [
            'user', 'gym', 'role', 'status', 'join_method',
            'suspended_at', 'ended_at', 'removal_reason', 'created_at',
        ]

    def validate(self, attrs):
        membership = self.instance
        gym = getattr(membership, 'gym', None)
        branch = attrs.get('branch')
        plan = attrs.get('membership_plan')
        if branch is not None and gym and branch.gym_id != gym.id:
            raise serializers.ValidationError({'branch': 'Branch does not belong to this gym.'})
        if plan is not None and gym and plan.gym_id != gym.id:
            raise serializers.ValidationError({'membership_plan': 'Membership plan does not belong to this gym.'})
        return attrs

    def get_created_by_name(self, obj):
        return obj.created_by.get_full_name() or obj.created_by.email if obj.created_by else None

    def get_updated_by_name(self, obj):
        return obj.updated_by.get_full_name() or obj.updated_by.email if obj.updated_by else None

class TrainerClientAssignmentSerializer(serializers.ModelSerializer):
    trainer_name = serializers.SerializerMethodField()
    client_name = serializers.SerializerMethodField()
    client_email = serializers.EmailField(source='client_membership.user.email', read_only=True)
    client_id = serializers.CharField(source='client_membership.user.id', read_only=True)

    class Meta:
        model = TrainerClientAssignment
        fields = ['id', 'trainer_membership', 'client_membership', 'trainer_name', 'client_name', 'client_email', 'client_id', 'is_active', 'start_date', 'notes']
        read_only_fields = ['id', 'trainer_name', 'client_name', 'client_email', 'client_id', 'start_date']

    def validate(self, attrs):
        trainer = attrs.get('trainer_membership', getattr(self.instance, 'trainer_membership', None))
        client = attrs.get('client_membership', getattr(self.instance, 'client_membership', None))
        if not trainer or not client:
            raise serializers.ValidationError('Both trainer and client memberships are required.')
        if trainer.gym_id != client.gym_id:
            raise serializers.ValidationError('Trainer and client must belong to the same gym.')
        if trainer.user_id == client.user_id:
            raise serializers.ValidationError('A user cannot be assigned to themselves.')
        if trainer.status != 'ACTIVE' or trainer.role not in ('OWNER', 'TRAINER'):
            raise serializers.ValidationError('The trainer must be an active trainer or owner.')
        if client.status != 'ACTIVE' or client.role != 'MEMBER':
            raise serializers.ValidationError('The client must be an active gym member.')
        if self.instance is None and TrainerClientAssignment.objects.filter(
            trainer_membership=trainer, client_membership=client, is_active=True
        ).exists():
            raise serializers.ValidationError('This trainer is already actively assigned to this member.')
        return attrs

    def get_trainer_name(self, obj):
        u = obj.trainer_membership.user
        return u.get_full_name() or u.username

    def get_client_name(self, obj):
        u = obj.client_membership.user
        return u.get_full_name() or u.username

class GymInvitationSerializer(serializers.ModelSerializer):
    gym_name = serializers.CharField(source='gym.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True, default=None)
    invited_by_name = serializers.SerializerMethodField()

    class Meta:
        model = GymInvitation
        fields = [
            'id', 'gym', 'gym_name', 'branch', 'branch_name', 'email', 'role',
            'token', 'status', 'expires_at', 'invited_by_name', 'created_at'
        ]
        read_only_fields = ['id', 'gym_name', 'token', 'status', 'expires_at', 'invited_by_name', 'created_at']

    def validate_role(self, value):
        if value not in ('TRAINER', 'MEMBER'):
            raise serializers.ValidationError('Invitations cannot grant gym ownership.')
        return value

    def validate(self, attrs):
        branch = attrs.get('branch')
        gym = attrs.get('gym', getattr(self.instance, 'gym', None))
        if branch and gym and branch.gym_id != gym.id:
            raise serializers.ValidationError({'branch': 'Branch does not belong to this gym.'})
        return attrs

    def get_invited_by_name(self, obj):
        return obj.invited_by.get_full_name() or obj.invited_by.email


class GymJoinRequestSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    gym_name = serializers.CharField(source='gym.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True, default=None)
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = GymJoinRequest
        fields = [
            'id', 'user', 'gym', 'gym_name', 'branch', 'branch_name', 'status',
            'reviewed_by_name', 'reviewed_at', 'rejection_reason', 'created_at',
        ]
        read_only_fields = ['id', 'user', 'status', 'reviewed_by_name', 'reviewed_at', 'rejection_reason', 'created_at']

    def validate(self, attrs):
        branch = attrs.get('branch')
        gym = attrs.get('gym')
        if branch and gym and branch.gym_id != gym.id:
            raise serializers.ValidationError({'branch': 'Branch does not belong to this gym.'})
        return attrs

    def get_reviewed_by_name(self, obj):
        if not obj.reviewed_by:
            return None
        return obj.reviewed_by.get_full_name() or obj.reviewed_by.email
