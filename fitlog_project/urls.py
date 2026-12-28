from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView

from users.views import (
    RegisterView, LoginView, LogoutView, MeView, ChangePasswordView,
    PasswordResetRequestView, PasswordResetConfirmView, DeleteAccountView, ExportUserDataView,
)
from users.admin_views import (
    AdminUserListView, AdminUserDetailView, AdminRoleListView,
    AdminUserAssignGymView, AdminUserRevokeSessionsView, AdminUserSendPasswordResetView,
)
from core.admin_views import (
    AdminOverviewView, AdminGymListCreateView, AdminGymDetailView,
    AdminPlanListCreateView, AdminPlanDetailView,
    AdminExerciseListCreateView, AdminExerciseDetailView,
    AdminFoodListCreateView, AdminFoodDetailView,
    AdminAuditLogListView, AdminSettingsView,
)
from gyms.views import GymViewSet, GymBranchViewSet, GymHolidayViewSet, GymPlanViewSet, GymCheckInViewSet
from memberships.views import (
    GymMembershipViewSet, TrainerClientViewSet, GymInvitationViewSet,
    GymJoinRequestViewSet, AcceptInvitationView, DeclineInvitationView,
)
from exercises.views import ExerciseViewSet, MuscleGroupViewSet, EquipmentTypeViewSet
from workouts.views import WorkoutSessionViewSet, RoutineViewSet, AssignedWorkoutViewSet, CardioEntryViewSet, CalorieBurnHistoryView, CreateWorkoutPlanView
from nutrition.views import NutritionDayView, MealEntryViewSet, MacroTargetView, FoodViewSet, RecommendedMacroTargetView, RecentFoodsView, RepeatYesterdayView, NutritionHistoryView
from progress.views import WeightEntryViewSet, BodyMeasurementViewSet, PersonalRecordViewSet, DailyLogViewSet, ProgressPhotoViewSet, PersonalRecordTrendView
from notifications.views import NotificationViewSet
from core.views import AuditLogViewSet
from analytics.views import DashboardStatsView, JourneyPacingStatusView, CalendarDayStatusView
from plans.views import PlanViewSet

router = DefaultRouter()
router.register(r'gyms', GymViewSet, basename='gym')
router.register(r'gym-branches', GymBranchViewSet, basename='gym-branch')
router.register(r'gym-holidays', GymHolidayViewSet, basename='gym-holiday')
router.register(r'gym-plans', GymPlanViewSet, basename='gym-plan')
router.register(r'gym-checkins', GymCheckInViewSet, basename='gym-checkin')
router.register(r'memberships', GymMembershipViewSet, basename='membership')
router.register(r'trainer-clients', TrainerClientViewSet, basename='trainer-client')
router.register(r'invitations', GymInvitationViewSet, basename='invitation')
router.register(r'join-requests', GymJoinRequestViewSet, basename='join-request')
router.register(r'exercises', ExerciseViewSet, basename='exercise')
router.register(r'muscle-groups', MuscleGroupViewSet, basename='muscle-group')
router.register(r'equipment-types', EquipmentTypeViewSet, basename='equipment-type')
router.register(r'workouts/sessions', WorkoutSessionViewSet, basename='workout-session')
router.register(r'workouts/routines', RoutineViewSet, basename='routine')
router.register(r'assigned-workouts', AssignedWorkoutViewSet, basename='assigned-workout')
router.register(r'workouts/cardio', CardioEntryViewSet, basename='cardio')
router.register(r'nutrition/meals', MealEntryViewSet, basename='meal')
router.register(r'nutrition/foods', FoodViewSet, basename='food')
router.register(r'progress/weight', WeightEntryViewSet, basename='weight')
router.register(r'progress/measurements', BodyMeasurementViewSet, basename='measurement')
router.register(r'progress/prs', PersonalRecordViewSet, basename='pr')
router.register(r'progress/daily', DailyLogViewSet, basename='daily-log')
router.register(r'progress/photos', ProgressPhotoViewSet, basename='progress-photo')
router.register(r'notifications', NotificationViewSet, basename='notification')
router.register(r'audit-logs', AuditLogViewSet, basename='audit-log')
router.register(r'plans', PlanViewSet, basename='plan')

urlpatterns = [
    path('admin/', admin.site.urls),

    # Authentication
    path('api/auth/register/', RegisterView.as_view(), name='register'),
    path('api/auth/login/', LoginView.as_view(), name='token_obtain_pair'),
    path('api/auth/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/auth/logout/', LogoutView.as_view(), name='logout'),
    path('api/auth/me/', MeView.as_view(), name='auth_me'),
    path('api/auth/change-password/', ChangePasswordView.as_view(), name='change_password'),
    path('api/auth/password-reset/', PasswordResetRequestView.as_view(), name='password_reset'),
    path('api/auth/password-reset/confirm/', PasswordResetConfirmView.as_view(), name='password_reset_confirm'),
    path('api/auth/delete-account/', DeleteAccountView.as_view(), name='delete_account'),
    path('api/auth/export-data/', ExportUserDataView.as_view(), name='export_user_data'),

    # Admin Portal Endpoints
    path('api/admin/overview/', AdminOverviewView.as_view(), name='admin_overview'),
    path('api/admin/gyms/', AdminGymListCreateView.as_view(), name='admin_gym_list'),
    path('api/admin/gyms/<uuid:pk>/', AdminGymDetailView.as_view(), name='admin_gym_detail'),
    path('api/admin/users/', AdminUserListView.as_view(), name='admin_user_list'),
    path('api/admin/users/<int:pk>/', AdminUserDetailView.as_view(), name='admin_user_detail'),
    path('api/admin/users/<int:pk>/memberships/', AdminUserAssignGymView.as_view(), name='admin_user_assign_gym'),
    path('api/admin/users/<int:pk>/revoke-sessions/', AdminUserRevokeSessionsView.as_view(), name='admin_user_revoke_sessions'),
    path('api/admin/users/<int:pk>/send-password-reset/', AdminUserSendPasswordResetView.as_view(), name='admin_user_send_password_reset'),
    path('api/admin/roles/', AdminRoleListView.as_view(), name='admin_role_list'),
    path('api/admin/plans/', AdminPlanListCreateView.as_view(), name='admin_plan_list'),
    path('api/admin/plans/<uuid:pk>/', AdminPlanDetailView.as_view(), name='admin_plan_detail'),
    path('api/admin/exercises/', AdminExerciseListCreateView.as_view(), name='admin_exercise_list'),
    path('api/admin/exercises/<uuid:pk>/', AdminExerciseDetailView.as_view(), name='admin_exercise_detail'),
    path('api/admin/foods/', AdminFoodListCreateView.as_view(), name='admin_food_list'),
    path('api/admin/foods/<uuid:pk>/', AdminFoodDetailView.as_view(), name='admin_food_detail'),
    path('api/admin/audit-logs/', AdminAuditLogListView.as_view(), name='admin_audit_log_list'),
    path('api/admin/settings/', AdminSettingsView.as_view(), name='admin_settings'),

    # Custom Domain Actions
    path('api/invitations/<uuid:token>/accept/', AcceptInvitationView.as_view(), name='accept_invitation'),
    path('api/invitations/<uuid:token>/decline/', DeclineInvitationView.as_view(), name='decline_invitation'),
    path('api/nutrition/macro-targets/', MacroTargetView.as_view(), name='macro_targets'),
    path('api/nutrition/macro-targets/recommended/', RecommendedMacroTargetView.as_view(), name='macro_targets_recommended'),
    path('api/nutrition/recent-foods/', RecentFoodsView.as_view(), name='recent_foods'),
    path('api/nutrition/repeat-yesterday/', RepeatYesterdayView.as_view(), name='repeat_yesterday'),
    path('api/nutrition/history/', NutritionHistoryView.as_view(), name='nutrition_history'),
    path('api/nutrition-history/', NutritionHistoryView.as_view(), name='nutrition_history_alt'),
    path('api/workouts/calorie-history/', CalorieBurnHistoryView.as_view(), name='calorie_burn_history'),
    path('api/workouts/plans/', CreateWorkoutPlanView.as_view(), name='create_workout_plan'),
    path('api/analytics/dashboard/', DashboardStatsView.as_view(), name='dashboard_stats'),
    path('api/analytics/journey-status/', JourneyPacingStatusView.as_view(), name='journey_pacing_status'),
    path('api/analytics/calendar-day-status/', CalendarDayStatusView.as_view(), name='calendar_day_status'),
    path('api/progress/pr-trend/', PersonalRecordTrendView.as_view(), name='pr_trend'),

    # DRF Router endpoints
    path('api/', include(router.urls)),

    # Catch-all must come after the router so it doesn't shadow routes like /api/nutrition/meals/
    path('api/nutrition/<str:date_str>/', NutritionDayView.as_view(), name='nutrition_day'),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
