from datetime import date
from django.utils import timezone
from rest_framework import permissions
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from progress.models import DailyLog
from workouts.models import JourneyProgram
from .dashboard_service import build_dashboard_stats
from .pacing import calculate_journey_pacing


class DashboardStatsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(build_dashboard_stats(request.user))


class JourneyPacingStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(calculate_journey_pacing(request.user))


class CalendarDayStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        date_str = request.data.get('date')
        new_status = request.data.get('status')
        notes = request.data.get('notes', '')

        if not date_str:
            raise ValidationError('Date is required.')
        if new_status not in ('COMPLETED', 'REST', 'SKIPPED', 'CLEAR'):
            raise ValidationError('Invalid status. Choose COMPLETED, REST, SKIPPED, or CLEAR.')

        try:
            target_date = date.fromisoformat(date_str)
        except ValueError:
            raise ValidationError('Invalid date format (use YYYY-MM-DD).')

        dl, _ = DailyLog.objects.get_or_create(user=user, date=target_date)
        dl.day_status = new_status if new_status != 'CLEAR' else ''
        if notes:
            dl.recovery_notes = notes
        elif new_status == 'REST' and not dl.recovery_notes:
            dl.recovery_notes = 'Rest day & recovery'
        elif new_status == 'SKIPPED' and not dl.recovery_notes:
            dl.recovery_notes = 'Workout skipped'
        dl.save()

        program = JourneyProgram.objects.filter(user=user, active=True).first()
        if program and program.start_date:
            day_num = program.current_day if target_date == timezone.localdate() else (target_date - program.start_date).days + 1
            if day_num >= 1:
                pd = program.days.filter(day_number=day_num).first()
                if pd:
                    if new_status == 'COMPLETED':
                        pd.status = 'COMPLETED'
                    elif new_status == 'REST':
                        pd.status = 'REST'
                    elif new_status == 'SKIPPED':
                        pd.status = 'MISSED'
                    elif new_status == 'CLEAR':
                        pd.status = 'UPCOMING'
                        pd.completed_session = None
                        if day_num <= program.current_day:
                            program.current_day = day_num
                            program.save(update_fields=['current_day', 'updated_at'])

                    pd.save(update_fields=['status', 'completed_session', 'updated_at'])

                    if pd.status in ('COMPLETED', 'MISSED', 'REST') and day_num == program.current_day:
                        next_day = program.days.filter(
                            day_number__gt=program.current_day
                        ).exclude(status='COMPLETED').order_by('day_number').first()
                        if next_day:
                            program.current_day = next_day.day_number
                            program.save(update_fields=['current_day', 'updated_at'])

        return Response({
            'success': True,
            'date': date_str,
            'status': new_status,
            'notes': dl.recovery_notes,
        })
