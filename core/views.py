from rest_framework import viewsets, permissions
from .models import AuditLog
from .serializers import AuditLogSerializer
from memberships.models import GymMembership

class AuditLogViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AuditLogSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        gym_id = self.request.query_params.get('gym_id')
        resource_id = self.request.query_params.get('resource_id')
        user = self.request.user

        if gym_id:
            # Only owners and trainers of the gym can see its audit trail
            is_staff = GymMembership.objects.filter(
                user=user,
                gym_id=gym_id,
                role__in=['OWNER', 'TRAINER'],
                status='ACTIVE'
            ).exists()
            if is_staff:
                qs = AuditLog.objects.filter(gym_id=gym_id).select_related('actor', 'gym').order_by('-created_at')
                if resource_id:
                    qs = qs.filter(resource_id=resource_id)
                return qs
        return AuditLog.objects.none()
