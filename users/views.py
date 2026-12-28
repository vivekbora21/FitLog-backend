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
from .models import User, UserProfile, PasswordResetCode
from core.exceptions import Conflict
from core.models import PlatformSettings
from rest_framework.exceptions import PermissionDenied, ValidationError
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
        platform_settings = PlatformSettings.objects.first()
        if platform_settings and not platform_settings.allow_registrations:
            raise PermissionDenied('New account registrations are currently disabled by the platform administrator.')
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
            raise ValidationError('refresh token is required.')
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
        invalid_detail = 'That code is invalid or has expired. Request a new one.'

        user = User.objects.filter(email__iexact=email, is_active=True).first() if email else None
        reset = user.password_reset_codes.filter(used=False).first() if user else None
        if not reset or reset.expires_at < timezone.now() or reset.attempts >= PasswordResetCode.MAX_ATTEMPTS:
            raise ValidationError(invalid_detail)
        if not check_password(code, reset.code_hash):
            reset.attempts += 1
            reset.save(update_fields=['attempts', 'updated_at'])
            raise ValidationError(invalid_detail)

        try:
            password_validation.validate_password(new_password, user=user)
        except DjangoValidationError as err:
            raise ValidationError({'new_password': list(err.messages)})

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
            raise ValidationError({'password': ['Password is incorrect.']})
        try:
            with transaction.atomic():
                request.user.delete()
        except ProtectedError:
            raise Conflict('This account still owns data other members depend on. Contact support to delete it.')
        return Response(status=status.HTTP_204_NO_CONTENT)

