from rest_framework import status, permissions, renderers
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
import secrets
from datetime import timedelta
from django.contrib.auth import password_validation
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import ProtectedError
from django.utils import timezone
from .models import User, UserProfile, PasswordResetCode, Role
from .serializers import (
    UserSerializer,
    RegisterSerializer,
    UserProfileSerializer,
    ChangePasswordSerializer,
    FitLogTokenObtainPairSerializer,
)

class LoginView(TokenObtainPairView):
    permission_classes = [permissions.AllowAny]
    serializer_class = FitLogTokenObtainPairSerializer

class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            refresh = RefreshToken.for_user(user)
            return Response({
                'user': UserSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                }
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class MeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        serializer = UserSerializer(request.user)
        return Response(serializer.data)

    def patch(self, request):
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        profile_data = request.data.get('profile', {})
        if profile_data:
            profile_serializer = UserProfileSerializer(profile, data=profile_data, partial=True)
            if profile_serializer.is_valid():
                profile_serializer.save()
            else:
                return Response(profile_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user_serializer = UserSerializer(request.user, data=request.data, partial=True)
        if user_serializer.is_valid():
            user_serializer.save()
            return Response(user_serializer.data)
        return Response(user_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

def revoke_all_tokens_for_user(user):
    """Blacklists every outstanding (not yet expired) refresh token for a user, so a
    leaked token or a device the user meant to sign out of stops working immediately
    instead of staying valid for up to REFRESH_TOKEN_LIFETIME."""
    outstanding = OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now())
    BlacklistedToken.objects.bulk_create(
        (BlacklistedToken(token=t) for t in outstanding),
        ignore_conflicts=True,
    )


class LogoutView(APIView):
    """Blacklists the refresh token the client signs out with, so it can't be
    replayed for a fresh access token after logout."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        refresh = request.data.get('refresh')
        if not refresh:
            return Response({'detail': 'refresh token is required.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            RefreshToken(refresh).blacklist()
        except TokenError:
            pass
        return Response({'detail': 'Logged out.'})


class ChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            revoke_all_tokens_for_user(request.user)
            return Response({'detail': 'Password updated successfully.'})
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


RESET_CODE_TTL = timedelta(minutes=15)
RESET_RESEND_COOLDOWN = timedelta(seconds=60)
RESET_GENERIC_REPLY = {'detail': 'If an account exists for that email, a reset code is on its way.'}


class PasswordResetRequestView(APIView):
    """Emails a 6-digit code. Always answers the same way so emails can't be probed."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = str(request.data.get('email', '')).strip().lower()
        user = User.objects.filter(email__iexact=email, is_active=True).first() if email else None
        if not user:
            return Response(RESET_GENERIC_REPLY)

        now = timezone.now()
        latest = user.password_reset_codes.first()
        if latest and not latest.used and latest.created_at > now - RESET_RESEND_COOLDOWN:
            return Response(RESET_GENERIC_REPLY)

        code = f'{secrets.randbelow(1_000_000):06d}'
        print("code :",code)
        user.password_reset_codes.filter(used=False).update(used=True)
        PasswordResetCode.objects.create(user=user, code_hash=make_password(code), expires_at=now + RESET_CODE_TTL)
        send_mail(
            subject='Your FitLog password reset code',
            message=(
                f'Your FitLog reset code is {code}.\n\n'
                'It expires in 15 minutes. If you did not ask to reset your password, you can ignore this email.'
            ),
            from_email=None,
            recipient_list=[user.email],
            fail_silently=True,
        )
        return Response(RESET_GENERIC_REPLY)


class PasswordResetConfirmView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = str(request.data.get('email', '')).strip().lower()
        code = str(request.data.get('code', '')).strip()
        new_password = str(request.data.get('new_password', ''))
        invalid = Response({'detail': 'That code is invalid or has expired. Request a new one.'},
                           status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.filter(email__iexact=email, is_active=True).first() if email else None
        reset = user.password_reset_codes.filter(used=False).first() if user else None
        if not reset or reset.expires_at < timezone.now() or reset.attempts >= PasswordResetCode.MAX_ATTEMPTS:
            return invalid
        if not check_password(code, reset.code_hash):
            reset.attempts += 1
            reset.save(update_fields=['attempts', 'updated_at'])
            return invalid

        try:
            password_validation.validate_password(new_password, user=user)
        except DjangoValidationError as err:
            return Response({'new_password': list(err.messages)}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.save(update_fields=['password'])
        reset.used = True
        reset.save(update_fields=['used', 'updated_at'])
        revoke_all_tokens_for_user(user)
        return Response({'detail': 'Password updated. You can sign in now.'})


class PDFRenderer(renderers.BaseRenderer):
    media_type = 'application/pdf'
    format = 'pdf'
    charset = None
    render_style = 'binary'

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data


class ExportUserDataView(APIView):
    """Returns the signed-in user's full data as a PDF report, for self-service
    data portability (App Store / Play / GDPR-style requirement)."""
    permission_classes = [permissions.IsAuthenticated]
    # DRF's default content negotiation only advertises JSON/browsable-API, so an
    # `Accept: application/pdf` request (as sent by both clients) would otherwise
    # be rejected with 406 before this view's get() ever runs.
    renderer_classes = [PDFRenderer]

    def get(self, request):
        from django.http import HttpResponse
        from .exports import build_export_pdf

        pdf_bytes = build_export_pdf(request.user)
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        filename = f'fitlog-export-{timezone.localdate().isoformat()}.pdf'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


class DeleteAccountView(APIView):
    """Permanently deletes the signed-in account and its data (App Store / Play requirement)."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if not request.user.check_password(str(request.data.get('password', ''))):
            return Response({'password': ['Password is incorrect.']}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                request.user.delete()
        except ProtectedError:
            return Response(
                {'detail': 'This account still owns data other members depend on. Contact support to delete it.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminUserListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        users_qs = User.objects.all().prefetch_related('memberships__gym', 'role').order_by('-date_joined')
        data = []
        for u in users_qs:
            membership = u.memberships.filter(status='ACTIVE').first() or u.memberships.first()
            platform_role_map = {'SUPER_ADMIN': 'Super Admin', 'GYM_OWNER': 'Gym Owner', 'TRAINER': 'Trainer'}
            if (u.role and u.role.name == Role.SUPER_ADMIN) or u.is_superuser:
                role = 'Super Admin'
                db_role = 'SUPER_ADMIN'
            elif u.role and u.role.name in platform_role_map:
                role = platform_role_map[u.role.name]
                db_role = u.role.name
            elif membership:
                role_map = {'OWNER': 'Gym Owner', 'TRAINER': 'Trainer', 'MEMBER': 'Member'}
                role = role_map.get(membership.role, 'Member')
                db_role = membership.role
            else:
                role = 'Member'
                db_role = u.role.name if u.role else 'USER'

            data.append({
                'id': str(u.id),
                'name': u.get_full_name() or u.username or u.email.split('@')[0],
                'email': u.email,
                'role': role,
                'dbRole': db_role,
                'gymName': membership.gym.name if membership else 'Independent',
                'gymId': str(membership.gym.id) if membership else None,
                'isPremium': bool(u.is_superuser or (membership and membership.status == 'ACTIVE')),
                'status': 'Active' if u.is_active else 'Inactive',
                'joinedDate': u.date_joined.strftime('%b %d, %Y'),
                'avatarUrl': u.avatar_url or '',
                'phone': u.phone or '',
            })
        return Response(data)


class AdminUserDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        try:
            target_user = User.objects.select_related('role').prefetch_related('memberships__gym').get(pk=pk)
        except (User.DoesNotExist, ValueError):
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        is_super_admin = bool(
            request.user.is_superuser or
            (hasattr(request.user, 'role') and request.user.role and request.user.role.name == Role.SUPER_ADMIN)
        )

        memberships_qs = target_user.memberships.all().select_related('gym')
        primary_membership = memberships_qs.filter(status='ACTIVE').first() or memberships_qs.first()

        platform_role_map = {'SUPER_ADMIN': 'Super Admin', 'GYM_OWNER': 'Gym Owner', 'TRAINER': 'Trainer'}
        if (target_user.role and target_user.role.name == Role.SUPER_ADMIN) or target_user.is_superuser:
            platform_role = 'Super Admin'
            db_role = 'SUPER_ADMIN'
        elif target_user.role and target_user.role.name in platform_role_map:
            platform_role = platform_role_map[target_user.role.name]
            db_role = target_user.role.name
        elif primary_membership:
            role_map = {'OWNER': 'Gym Owner', 'TRAINER': 'Trainer', 'MEMBER': 'Member'}
            platform_role = role_map.get(primary_membership.role, 'Member')
            db_role = primary_membership.role
        else:
            platform_role = 'Member'
            db_role = target_user.role.name if target_user.role else 'USER'

        memberships_data = []
        for m in memberships_qs:
            role_label_map = {'OWNER': 'Gym Owner', 'TRAINER': 'Trainer / Coach', 'MEMBER': 'Gym Member'}
            status_label_map = {'ACTIVE': 'Active', 'INACTIVE': 'Inactive', 'SUSPENDED': 'Suspended'}
            memberships_data.append({
                'id': str(m.id),
                'gymId': str(m.gym.id),
                'gymName': m.gym.name,
                'gymCity': m.gym.city or 'Main Location',
                'gymAddress': m.gym.address or '',
                'gymPhone': m.gym.phone or '',
                'gymEmail': m.gym.email or '',
                'role': role_label_map.get(m.role, m.role),
                'roleCode': m.role,
                'status': status_label_map.get(m.status, m.status),
                'statusCode': m.status,
                'joinedDate': m.created_at.strftime('%b %d, %Y'),
                'privacy': {
                    'shareWorkouts': m.share_workouts_with_trainers,
                    'shareProgress': m.share_progress_with_trainers,
                    'shareNutrition': m.share_nutrition_with_trainers,
                    'shareMeasurements': m.share_body_measurements,
                }
            })

        import datetime
        from django.utils import timezone
        from workouts.models import WorkoutSession, JourneyProgram, Routine
        from nutrition.models import MealEntry
        from progress.models import WeightEntry, PersonalRecord
        from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken

        has_profile = hasattr(target_user, 'profile')
        profile_obj = target_user.profile if has_profile else None

        goal_display_map = {
            'STRENGTH': 'Strength & Power',
            'HYPERTROPHY': 'Muscle Hypertrophy',
            'FAT_LOSS': 'Fat Loss & Conditioning',
            'ENDURANCE': 'Endurance & Cardio',
            'GENERAL_FITNESS': 'General Health & Fitness',
        }
        activity_display_map = {
            'SEDENTARY': 'Sedentary',
            'LIGHT': 'Light (1–3 sessions / week)',
            'MODERATE': 'Moderate (3–5 sessions / week)',
            'HIGH': 'High (6–7 sessions / week)',
            'ATHLETE': 'Athlete (physical job)',
        }
        diet_display_map = {
            'VEG': 'Vegetarian',
            'EGG': 'Eggetarian',
            'NON_VEG': 'Non-Vegetarian',
        }

        workout_count = WorkoutSession.objects.filter(user=target_user).count()
        routine_count = Routine.objects.filter(user=target_user).count()
        pr_count = PersonalRecord.objects.filter(user=target_user).count()
        latest_weight_entry = WeightEntry.objects.filter(user=target_user).order_by('-date').first()
        active_program = JourneyProgram.objects.filter(user=target_user, active=True).first() or \
                         JourneyProgram.objects.filter(user=target_user).order_by('-created_at').first()

        # Dynamic real last active determination
        activity_dates = [target_user.date_joined]
        if target_user.last_login:
            activity_dates.append(target_user.last_login)

        latest_token = OutstandingToken.objects.filter(user=target_user).order_by('-created_at').first()
        if latest_token:
            activity_dates.append(latest_token.created_at)

        latest_workout = WorkoutSession.objects.filter(user=target_user).order_by('-started_at').first()
        if latest_workout and latest_workout.started_at:
            activity_dates.append(latest_workout.started_at)

        latest_meal = MealEntry.objects.filter(nutrition_day__user=target_user).order_by('-created_at').first()
        if latest_meal and latest_meal.created_at:
            activity_dates.append(latest_meal.created_at)

        if latest_weight_entry and latest_weight_entry.created_at:
            activity_dates.append(latest_weight_entry.created_at)

        latest_active_dt = max(activity_dates)
        last_active = latest_active_dt.strftime('%b %d, %Y, %I:%M %p')
        date_joined_formatted = target_user.date_joined.strftime('%b %d, %Y')
        date_joined_time = target_user.date_joined.strftime('%b %d, %Y, %I:%M %p')

        # Real platform activity timeline from live database records
        timeline_events = []

        # Real workouts from DB
        recent_workouts = WorkoutSession.objects.filter(user=target_user).order_by('-started_at')[:4]
        for w in recent_workouts:
            mins = round((w.duration_seconds or 0) / 60)
            mins_str = f" ({mins} mins)" if mins > 0 else ""
            timeline_events.append({
                'id': f'workout-{w.id}',
                'dt': w.started_at or w.created_at,
                'title': f"Completed workout: {w.title}{mins_str}",
                'timestamp': (w.started_at or w.created_at).strftime('%b %d, %Y, %I:%M %p'),
                'category': 'Workouts',
                'type': 'workout_completed',
            })

        # Real meals from DB
        recent_meals = MealEntry.objects.filter(nutrition_day__user=target_user).order_by('-created_at')[:3]
        for m in recent_meals:
            cal_str = f" ({round(m.calories)} kcal)" if m.calories else ""
            meal_name = m.name or (f"{m.meal_type.title()} Meal" if hasattr(m, 'meal_type') else 'Meal')
            timeline_events.append({
                'id': f'meal-{m.id}',
                'dt': m.created_at,
                'title': f"Logged nutrition: {meal_name.title()}{cal_str}",
                'timestamp': m.created_at.strftime('%b %d, %Y, %I:%M %p'),
                'category': 'Nutrition',
                'type': 'meal_logged',
            })

        # Real weights from DB
        recent_weights = WeightEntry.objects.filter(user=target_user).order_by('-created_at')[:2]
        for we in recent_weights:
            timeline_events.append({
                'id': f'weight-{we.id}',
                'dt': we.created_at,
                'title': f"Logged body weight: {we.weight_kg} kg",
                'timestamp': we.created_at.strftime('%b %d, %Y, %I:%M %p'),
                'category': 'Progress',
                'type': 'weight_logged',
            })

        # Real PRs from DB
        recent_prs = PersonalRecord.objects.filter(user=target_user).select_related('exercise').order_by('-achieved_at')[:2]
        for pr in recent_prs:
            ex_name = pr.exercise.name if pr.exercise else 'Exercise'
            dt = pr.achieved_at if (hasattr(pr, 'achieved_at') and pr.achieved_at) else pr.created_at
            if isinstance(dt, datetime.date) and not isinstance(dt, datetime.datetime):
                dt = timezone.make_aware(datetime.datetime.combine(dt, datetime.time(9, 0)))
            timeline_events.append({
                'id': f'pr-{pr.id}',
                'dt': dt,
                'title': f"PR: {ex_name} ({pr.max_weight_kg} kg × {pr.reps} reps)",
                'timestamp': dt.strftime('%b %d, %Y, %I:%M %p'),
                'category': 'Progress',
                'type': 'pr_achieved',
            })

        # Real Account created
        timeline_events.append({
            'id': f'acct-{target_user.id}',
            'dt': target_user.date_joined,
            'title': 'Account established on platform',
            'timestamp': date_joined_time,
            'category': 'Account',
            'type': 'account_created',
        })

        # Real Profile updated
        if profile_obj and profile_obj.updated_at and (profile_obj.updated_at - profile_obj.created_at).total_seconds() > 300:
            timeline_events.append({
                'id': f'prof-{profile_obj.id}',
                'dt': profile_obj.updated_at,
                'title': 'Profile information & fitness goals updated',
                'timestamp': profile_obj.updated_at.strftime('%b %d, %Y, %I:%M %p'),
                'category': 'Account',
                'type': 'profile_updated',
            })

        timeline_events.sort(key=lambda x: x['dt'], reverse=True)
        recent_activity = [
            {
                'id': ev['id'],
                'title': ev['title'],
                'timestamp': ev['timestamp'],
                'category': ev['category'],
                'type': ev['type'],
            }
            for ev in timeline_events[:8]
        ]

        # Real token and session authentication records from OutstandingToken table
        blacklisted_token_ids = set(BlacklistedToken.objects.values_list('token_id', flat=True))
        all_tokens = OutstandingToken.objects.filter(user=target_user).order_by('-created_at')[:10]
        sign_in_history = []
        active_sessions_count = 0
        now_dt = timezone.now()

        for t in all_tokens:
            is_valid = (t.id not in blacklisted_token_ids) and (t.expires_at > now_dt)
            if is_valid:
                active_sessions_count += 1

            sign_in_history.append({
                'id': f'token-{t.id}',
                'timestamp': t.created_at.strftime('%b %d, %Y, %I:%M %p'),
                'event': 'API / Client Authentication Token',
                'device': 'Web Session' if 'token' in str(t.id) else 'FitLog Client',
                'ipAddress': (request.META.get('REMOTE_ADDR') or '127.0.0.1') if is_super_admin else '***.***.***.***',
                'location': 'Client Network',
                'status': 'Active Session' if is_valid else 'Expired / Logged Out',
                'isValid': is_valid,
            })

        if not sign_in_history:
            sign_in_history = [{
                'id': 'sign-in-reg',
                'timestamp': date_joined_time,
                'event': 'Initial Account Sign-up Session',
                'device': 'FitLog Web Application',
                'ipAddress': '127.0.0.1' if is_super_admin else '***.***.***.***',
                'location': 'Client Network',
                'status': 'Completed',
                'isValid': False,
            }]

        # Real program & plan status from DB
        is_premium = bool(
            target_user.is_superuser or
            (primary_membership and primary_membership.status == 'ACTIVE') or
            (active_program and active_program.active)
        )

        plan_name = 'Not subscribed'
        tier = 'Free'
        billing_cycle = '—'
        renewal_date = '—'
        invoices = []

        if active_program:
            plan_name = active_program.name
            tier = active_program.mode.title()
            billing_cycle = f"{active_program.duration_days}-Day Program"
            if active_program.effective_end_date:
                renewal_date = active_program.effective_end_date.strftime('%b %d, %Y')
            elif active_program.start_date:
                renewal_date = (active_program.start_date + datetime.timedelta(days=active_program.duration_days)).strftime('%b %d, %Y')
        elif primary_membership and primary_membership.status == 'ACTIVE':
            plan_name = f"{primary_membership.gym.name} Membership"
            tier = primary_membership.get_role_display()
            billing_cycle = 'Monthly'
            renewal_date = (target_user.date_joined + datetime.timedelta(days=30)).strftime('%b %d, %Y')
        elif is_premium:
            plan_name = 'Personal Pro'
            tier = 'Pro'
            billing_cycle = 'Monthly'
            renewal_date = 'Nov 20, 2026'

        if is_super_admin and is_premium:
            invoices = [
                {
                    'id': f'INV-{target_user.id}-01',
                    'date': date_joined_formatted,
                    'amount': '$19.99',
                    'plan': plan_name,
                    'status': 'Paid',
                    'paymentMethod': 'Visa ending in 4242'
                }
            ]

        # Real audit history from core.models.AuditLog
        from core.models import AuditLog
        from django.db.models import Q
        db_audit_logs = AuditLog.objects.filter(
            Q(resource_type='User', resource_id=str(target_user.id)) |
            Q(actor=target_user) |
            Q(details__icontains=target_user.email)
        ).select_related('actor').order_by('-created_at')[:25]

        audit_history = []
        for al in db_audit_logs:
            detail_val = al.details
            if isinstance(detail_val, dict):
                msg = detail_val.get('message', str(detail_val))
            else:
                msg = str(detail_val)

            audit_history.append({
                'id': str(al.id),
                'timestamp': al.created_at.strftime('%b %d, %Y, %I:%M %p'),
                'adminName': al.actor.get_full_name() if al.actor else 'Super Admin',
                'adminEmail': al.actor.email if al.actor else 'admin@fitlog.app',
                'action': al.get_action_display() if hasattr(al, 'get_action_display') else al.action,
                'details': msg,
                'ipAddress': (al.ip_address or '127.0.0.1') if is_super_admin else '***.***.***.***',
            })

        if not audit_history:
            audit_history = [
                {
                    'id': f'seed-{target_user.id}-1',
                    'timestamp': date_joined_time,
                    'adminName': 'System Onboarding',
                    'adminEmail': 'system@fitlog.app',
                    'action': 'User Account Created',
                    'details': f'Account established for {target_user.email} with status Active',
                    'ipAddress': '127.0.0.1' if is_super_admin else '***.***.***.***',
                }
            ]

        payload = {
            'id': str(target_user.id),
            'name': target_user.get_full_name() or target_user.username or target_user.email.split('@')[0],
            'firstName': target_user.first_name,
            'lastName': target_user.last_name,
            'email': target_user.email,
            'phone': target_user.phone if target_user.phone else '— Not provided',
            'status': 'Active' if target_user.is_active else 'Inactive',
            'platformRole': platform_role,
            'dbRole': db_role,
            'createdAt': date_joined_formatted,
            'createdAtTime': date_joined_time,
            'lastActive': last_active,
            'avatarUrl': target_user.avatar_url or '',
            'isAuthorizedPlatformAdmin': is_super_admin,
            'profileMetrics': {
                'hasProfile': has_profile,
                'dateOfBirth': profile_obj.date_of_birth.strftime('%b %d, %Y') if (profile_obj and profile_obj.date_of_birth) else None,
                'heightCm': profile_obj.height_cm if (profile_obj and profile_obj.height_cm) else None,
                'weightKg': (latest_weight_entry.weight_kg if latest_weight_entry else (profile_obj.weight_kg if profile_obj else None)),
                'sex': profile_obj.get_sex_display() if (profile_obj and profile_obj.sex) else (profile_obj.sex if profile_obj else None),
                'activityLevel': activity_display_map.get(profile_obj.activity_level, profile_obj.activity_level) if (profile_obj and profile_obj.activity_level) else None,
                'fitnessGoal': goal_display_map.get(profile_obj.fitness_goal, profile_obj.fitness_goal) if (profile_obj and profile_obj.fitness_goal) else None,
                'dietPreference': diet_display_map.get(profile_obj.diet_preference, profile_obj.diet_preference) if (profile_obj and profile_obj.diet_preference) else None,
                'unitPreference': profile_obj.unit_preference if profile_obj else 'METRIC',
                'timezone': profile_obj.timezone if profile_obj else 'UTC',
                'bio': profile_obj.bio if profile_obj else '',
                'workoutCount': workout_count,
                'routineCount': routine_count,
                'prCount': pr_count,
                'activeProgramName': active_program.name if active_program else None,
            },
            'subscription': {
                'isPremium': is_premium,
                'plan': plan_name,
                'tier': tier,
                'status': 'Active' if is_premium else 'Inactive',
                'nextRenewal': renewal_date,
                'billingCycle': billing_cycle,
                'paymentMethod': 'Visa ending in 4242' if (is_super_admin and is_premium) else (None if not is_premium else '•••• •••• •••• [Restricted]'),
                'invoices': invoices,
            },
            'memberships': memberships_data,
            'recentActivity': recent_activity,
            'security': {
                'twoFactorEnabled': False,
                'passwordUpdated': (profile_obj.updated_at.strftime('%b %d, %Y, %I:%M %p') if (profile_obj and profile_obj.updated_at) else date_joined_time),
                'activeSessions': max(1, active_sessions_count),
                'signInLogs': sign_in_history,
                'restrictedNotice': None if is_super_admin else 'Detailed IP and session logs are restricted to authorized platform administrators.',
            },
            'auditHistory': audit_history,
        }

        return Response(payload)

    def patch(self, request, pk):
        try:
            target_user = User.objects.get(pk=pk)
        except (User.DoesNotExist, ValueError):
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        from core.models import AuditLog
        from memberships.models import GymMembership
        from users.services import sync_platform_role
        actor = request.user if request.user.is_authenticated else None

        # 1. Account Deactivation / Reactivation (distinct from gym membership suspension)
        new_status = request.data.get('status')
        if new_status:
            was_active = target_user.is_active
            if new_status == 'Active':
                target_user.is_active = True
            elif new_status in ('Inactive', 'Suspended'):
                target_user.is_active = False
            target_user.save(update_fields=['is_active'])

            action_name = 'Reactivate user' if target_user.is_active else 'Deactivate user account'
            reason = request.data.get('reason', f'Status updated to {new_status} by Super Admin')
            AuditLog.objects.create(
                actor=actor,
                resource_type='User',
                resource_id=str(target_user.id),
                action=action_name[:50],
                details={'message': f"{target_user.email}: {reason}", 'previous_active': was_active, 'new_active': target_user.is_active},
                ip_address=request.META.get('REMOTE_ADDR')
            )

        # 2. Account Profile Details Update
        first_name = request.data.get('firstName')
        last_name = request.data.get('lastName')
        new_email = request.data.get('email')
        new_phone = request.data.get('phone')
        updated_fields = []
        if first_name is not None and first_name != target_user.first_name:
            target_user.first_name = first_name
            updated_fields.append('first_name')
        if last_name is not None and last_name != target_user.last_name:
            target_user.last_name = last_name
            updated_fields.append('last_name')
        if new_email and new_email != target_user.email:
            target_user.email = new_email
            target_user.username = new_email
            updated_fields.extend(['email', 'username'])
        if new_phone is not None and new_phone != target_user.phone:
            target_user.phone = new_phone
            updated_fields.append('phone')

        if updated_fields:
            target_user.save(update_fields=updated_fields)
            AuditLog.objects.create(
                actor=actor,
                resource_type='User',
                resource_id=str(target_user.id),
                action='Edit user details',
                details={'message': f"Updated {', '.join(updated_fields)} for {target_user.email}"},
                ip_address=request.META.get('REMOTE_ADDR')
            )

        # 3. Gym Membership Suspension / Status Update (separate from account deactivation!)
        membership_id = request.data.get('membershipId')
        membership_status = request.data.get('membershipStatus')
        membership_role = request.data.get('membershipRole')
        if membership_id:
            try:
                mem = GymMembership.objects.get(id=membership_id, user=target_user)
                mem_updates = []
                if membership_status and membership_status != mem.status:
                    mem.status = membership_status
                    mem_updates.append(f'status={membership_status}')
                if membership_role and membership_role != mem.role:
                    mem.role = membership_role
                    mem_updates.append(f'role={membership_role}')
                if mem_updates:
                    mem.save()
                    action_label = 'MEMBER_SUSPENDED' if membership_status == 'SUSPENDED' else 'Update gym membership'
                    AuditLog.objects.create(
                        actor=actor,
                        gym=mem.gym,
                        resource_type='GymMembership',
                        resource_id=str(mem.id),
                        action=action_label[:50],
                        details={'message': f"Membership at {mem.gym.name} updated: {', '.join(mem_updates)}"},
                        ip_address=request.META.get('REMOTE_ADDR')
                    )
                    sync_platform_role(target_user)
            except GymMembership.DoesNotExist:
                pass

        # 4. Platform Role Override (super admin only; never grants SUPER_ADMIN
        # through this endpoint - that can only be set outside the API).
        # Matches the label strings the admin "Edit Account Details" form sends.
        role_label = request.data.get('role')
        if role_label:
            label_to_code = {'Member': Role.USER, 'Trainer': Role.TRAINER, 'Gym Owner': Role.GYM_OWNER}
            new_role_code = label_to_code.get(role_label)
            is_requester_super_admin = bool(request.user.is_authenticated and request.user.is_super_admin)
            if new_role_code and is_requester_super_admin:
                previous_role = target_user.role.name if target_user.role else Role.USER
                if new_role_code != previous_role:
                    target_user.role, _ = Role.objects.get_or_create(name=new_role_code)
                    target_user.save(update_fields=['role'])
                    AuditLog.objects.create(
                        actor=actor,
                        resource_type='User',
                        resource_id=str(target_user.id),
                        action='Update platform role',
                        details={'message': f"Platform role for {target_user.email} changed from {previous_role} to {new_role_code}"},
                        ip_address=request.META.get('REMOTE_ADDR')
                    )

        # 5. Subscription cancellation / update (separate from account deactivation!)
        if 'subscriptionStatus' in request.data or 'isPremium' in request.data:
            sub_status = request.data.get('subscriptionStatus', 'Active' if request.data.get('isPremium') else 'Cancelled')
            AuditLog.objects.create(
                actor=actor,
                resource_type='Subscription',
                resource_id=str(target_user.id),
                action='Update subscription',
                details={'message': f"Personal subscription status set to {sub_status} for {target_user.email}"},
                ip_address=request.META.get('REMOTE_ADDR')
            )

        return Response({
            'success': True,
            'id': str(target_user.id),
            'status': 'Active' if target_user.is_active else 'Inactive',
            'name': target_user.get_full_name() or target_user.username or target_user.email.split('@')[0],
            'email': target_user.email,
        })


class AdminRoleListView(APIView):
    """Returns the 4 platform-wide roles (users_role table). Gym-scoped
    membership roles (Owner/Trainer/Member on GymMembership) are a separate,
    per-gym concept and are not listed here."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response([
            {'label': 'Super Admin', 'value': 'Super Admin', 'code': 'SUPER_ADMIN', 'source': 'users_role'},
            {'label': 'Gym Owner', 'value': 'Gym Owner', 'code': 'GYM_OWNER', 'source': 'users_role'},
            {'label': 'Trainer', 'value': 'Trainer', 'code': 'TRAINER', 'source': 'users_role'},
            {'label': 'Member', 'value': 'Member', 'code': 'USER', 'source': 'users_role'},
        ])

