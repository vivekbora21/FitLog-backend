from datetime import timedelta
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from core.models import AuditLog, PlatformPlan, PlatformSettings
from exercises.models import EquipmentType, Exercise, MuscleGroup
from gyms.models import Gym
from memberships.models import GymMembership, TrainerClientAssignment
from nutrition.models import Food
from users.models import PasswordResetCode, Role, User
from workouts.models import WorkoutExercise, WorkoutSession


class SuperAdminFlowTests(TestCase):
    def setUp(self):
        self.super_role, _ = Role.objects.get_or_create(name=Role.SUPER_ADMIN)
        self.user_role, _ = Role.objects.get_or_create(name=Role.USER)
        self.owner_role, _ = Role.objects.get_or_create(name=Role.GYM_OWNER)
        self.trainer_role, _ = Role.objects.get_or_create(name=Role.TRAINER)

        self.superadmin = User.objects.create_user(
            email='super@fitlog.test',
            username='super@fitlog.test',
            password='StrongPassword123!',
            first_name='Super',
            last_name='Admin',
            role=self.super_role,
        )
        self.member = User.objects.create_user(
            email='member@fitlog.test',
            username='member@fitlog.test',
            password='StrongPassword123!',
            first_name='Regular',
            last_name='Member',
            role=self.user_role,
        )
        self.owner = User.objects.create_user(
            email='owner@fitlog.test',
            username='owner@fitlog.test',
            password='StrongPassword123!',
            first_name='Gym',
            last_name='Owner',
            role=self.owner_role,
        )
        self.trainer = User.objects.create_user(
            email='trainer@fitlog.test',
            username='trainer@fitlog.test',
            password='StrongPassword123!',
            first_name='Coach',
            last_name='Trainer',
            role=self.trainer_role,
        )
        self.gym = Gym.objects.create(
            name='Titan Gym',
            slug='titan-gym',
            city='Mumbai',
            plan='GROWTH',
            monthly_price_inr=2999,
            status='ACTIVE',
        )
        self.muscle = MuscleGroup.objects.create(name='Chest', slug='chest-sa')
        self.equipment = EquipmentType.objects.create(name='Barbell', slug='barbell-sa')
        for code, name, price, order in [
            ('starter', 'Starter', 1499, 1),
            ('growth', 'Growth', 2999, 2),
            ('pro', 'Pro', 5999, 3),
        ]:
            PlatformPlan.objects.get_or_create(
                code=code,
                defaults={
                    'name': name,
                    'price_monthly': price,
                    'max_members': 100 * order,
                    'max_branches': order,
                    'display_order': order,
                },
            )

    def _client(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def test_admin_endpoints_enforce_superadmin_authorization(self):
        endpoints = [
            '/api/admin/overview/',
            '/api/admin/gyms/',
            '/api/admin/users/',
            f'/api/admin/users/{self.member.id}/',
            '/api/admin/roles/',
            '/api/admin/plans/',
            '/api/admin/exercises/',
            '/api/admin/foods/',
            '/api/admin/audit-logs/',
            '/api/admin/settings/',
        ]
        anon = self._client()
        for url in endpoints:
            self.assertEqual(anon.get(url).status_code, status.HTTP_401_UNAUTHORIZED, url)

        for non_admin in (self.member, self.owner, self.trainer):
            c = self._client(non_admin)
            for url in endpoints:
                self.assertEqual(c.get(url).status_code, status.HTTP_403_FORBIDDEN, f'{non_admin.email} -> {url}')

        admin_client = self._client(self.superadmin)
        for url in endpoints:
            self.assertEqual(admin_client.get(url).status_code, status.HTTP_200_OK, url)

    def test_superadmin_login_and_me_return_super_admin_role(self):
        client = self._client()
        login_res = client.post(
            '/api/auth/login/',
            {'email': 'super@fitlog.test', 'password': 'StrongPassword123!'},
            format='json',
        )
        self.assertEqual(login_res.status_code, 200)
        self.assertEqual(login_res.data['user']['role'], 'SUPER_ADMIN')

        client.credentials(HTTP_AUTHORIZATION=f"Bearer {login_res.data['access']}")
        me_res = client.get('/api/auth/me/')
        self.assertEqual(me_res.status_code, 200)
        self.assertEqual(me_res.data['role'], 'SUPER_ADMIN')

    def test_user_update_role_promotion_demotion_and_self_protection(self):
        admin_client = self._client(self.superadmin)

        # Cannot deactivate self or remove own SUPER_ADMIN role
        self.assertEqual(
            admin_client.patch(
                f'/api/admin/users/{self.superadmin.id}/',
                {'status': 'Inactive'},
                format='json',
            ).status_code,
            400,
        )
        self.assertEqual(
            admin_client.patch(
                f'/api/admin/users/{self.superadmin.id}/',
                {'role': 'Member'},
                format='json',
            ).status_code,
            400,
        )

        # Promote a user who also has is_superuser=True, then demote them -> is_superuser must clear
        self.member.is_superuser = True
        self.member.save(update_fields=['is_superuser'])

        res_promote = admin_client.patch(
            f'/api/admin/users/{self.member.id}/',
            {
                'firstName': 'Updated',
                'lastName': 'Athlete',
                'email': 'updated.member@fitlog.test',
                'phone': '+91 99999 00000',
                'role': 'Super Admin',
            },
            format='json',
        )
        self.assertEqual(res_promote.status_code, 200, res_promote.data)
        self.assertEqual(res_promote.data['platformRole'], 'Super Admin')
        self.assertEqual(res_promote.data['email'], 'updated.member@fitlog.test')

        res_demote = admin_client.patch(
            f'/api/admin/users/{self.member.id}/',
            {'role': 'Member'},
            format='json',
        )
        self.assertEqual(res_demote.status_code, 200)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_superuser)
        self.assertFalse(self.member.is_super_admin)
        self.assertEqual(res_demote.data['platformRole'], 'Member')

        # Duplicate email is cleanly rejected with 400 (no 500 IntegrityError)
        dup_res = admin_client.patch(
            f'/api/admin/users/{self.member.id}/',
            {'email': self.owner.email},
            format='json',
        )
        self.assertEqual(dup_res.status_code, 400)

    def test_user_deactivation_and_revoke_sessions_invalidate_refresh_tokens(self):
        login_res = self._client().post(
            '/api/auth/login/',
            {'email': 'member@fitlog.test', 'password': 'StrongPassword123!'},
            format='json',
        )
        self.assertEqual(login_res.status_code, 200)
        refresh_token = login_res.data['refresh']

        admin_client = self._client(self.superadmin)
        revoke_res = admin_client.post(f'/api/admin/users/{self.member.id}/revoke-sessions/')
        self.assertEqual(revoke_res.status_code, 200)
        self.assertEqual(revoke_res.data['revokedCount'], 1)
        self.assertEqual(
            self._client().post('/api/auth/refresh/', {'refresh': refresh_token}, format='json').status_code,
            401,
        )

        # New login followed by deactivation also invalidates tokens
        login_res2 = self._client().post(
            '/api/auth/login/',
            {'email': 'member@fitlog.test', 'password': 'StrongPassword123!'},
            format='json',
        )
        refresh_token2 = login_res2.data['refresh']
        deact_res = admin_client.patch(
            f'/api/admin/users/{self.member.id}/',
            {'status': 'Inactive', 'reason': 'Policy test'},
            format='json',
        )
        self.assertEqual(deact_res.status_code, 200)
        self.assertEqual(deact_res.data['status'], 'Inactive')
        self.assertEqual(
            self._client().post('/api/auth/refresh/', {'refresh': refresh_token2}, format='json').status_code,
            401,
        )

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_admin_send_password_reset_and_personal_premium_override(self):
        admin_client = self._client(self.superadmin)
        reset_res = admin_client.post(f'/api/admin/users/{self.member.id}/send-password-reset/')
        self.assertEqual(reset_res.status_code, 200)
        self.assertEqual(PasswordResetCode.objects.filter(user=self.member, used=False).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

        # Grant Personal Pro
        grant_res = admin_client.patch(
            f'/api/admin/users/{self.member.id}/',
            {'isPremium': True},
            format='json',
        )
        self.assertEqual(grant_res.status_code, 200)
        self.assertTrue(grant_res.data['subscription']['isPremium'])
        self.assertEqual(grant_res.data['subscription']['plan'], 'Personal Pro')

        users_list = admin_client.get('/api/admin/users/').data
        member_row = next(u for u in users_list if u['id'] == str(self.member.id))
        self.assertTrue(member_row['isPremium'])

    def test_assign_gym_and_suspend_membership_flow(self):
        admin_client = self._client(self.superadmin)
        assign_res = admin_client.post(
            f'/api/admin/users/{self.member.id}/memberships/',
            {'gymId': str(self.gym.id), 'role': 'MEMBER'},
            format='json',
        )
        self.assertEqual(assign_res.status_code, 201, assign_res.data)
        self.assertEqual(len(assign_res.data['memberships']), 1)
        mem_id = assign_res.data['memberships'][0]['id']

        # Duplicate active membership blocked with 409
        dup_res = admin_client.post(
            f'/api/admin/users/{self.member.id}/memberships/',
            {'gymId': str(self.gym.id), 'role': 'TRAINER'},
            format='json',
        )
        self.assertEqual(dup_res.status_code, 409)

        # Suspend membership -> also deactivates TrainerClientAssignment
        trainer_mem = GymMembership.objects.create(user=self.trainer, gym=self.gym, role='TRAINER', status='ACTIVE')
        client_mem = GymMembership.objects.get(id=mem_id)
        assignment = TrainerClientAssignment.objects.create(
            trainer_membership=trainer_mem,
            client_membership=client_mem,
            is_active=True,
        )

        susp_res = admin_client.patch(
            f'/api/admin/users/{self.member.id}/',
            {'membershipId': mem_id, 'membershipStatus': 'SUSPENDED'},
            format='json',
        )
        self.assertEqual(susp_res.status_code, 200)
        assignment.refresh_from_db()
        self.assertFalse(assignment.is_active)

    def test_admin_gyms_plans_content_audit_logs_and_settings(self):
        admin_client = self._client(self.superadmin)

        # Create Gym with ownerEmail
        gym_res = admin_client.post(
            '/api/admin/gyms/',
            {
                'name': 'Apex Iron Studio',
                'city': 'Pune',
                'ownerEmail': self.member.email,
                'plan': 'Pro',
                'address': 'Lane 5',
            },
            format='json',
        )
        self.assertEqual(gym_res.status_code, 201, gym_res.data)
        gym_id = gym_res.data['id']
        self.assertEqual(gym_res.data['plan'], 'Pro')
        self.assertEqual(gym_res.data['amountMonthly'], 5999)
        self.member.refresh_from_db()
        self.assertEqual(self.member.role.name, Role.GYM_OWNER)

        # Suspend & Delete Gym -> sync_platform_role reverts member back to USER
        self.assertEqual(
            admin_client.patch(f'/api/admin/gyms/{gym_id}/', {'status': 'Suspended'}, format='json').data['status'],
            'Suspended',
        )
        self.assertEqual(admin_client.delete(f'/api/admin/gyms/{gym_id}/').status_code, 204)
        self.member.refresh_from_db()
        self.assertEqual(self.member.role.name, Role.USER)

        # Plans CRUD
        plans_res = admin_client.get('/api/admin/plans/')
        self.assertEqual(plans_res.status_code, 200)
        self.assertGreaterEqual(len(plans_res.data), 3)
        new_plan = admin_client.post(
            '/api/admin/plans/',
            {'name': 'Enterprise', 'priceMonthly': 9999, 'maxMembers': 'Unlimited', 'maxBranches': 10},
            format='json',
        )
        self.assertEqual(new_plan.status_code, 201, new_plan.data)

        # Global Exercises CRUD + ProtectedError guard
        ex_res = admin_client.post(
            '/api/admin/exercises/',
            {
                'name': 'Admin Cable Fly',
                'primaryMuscleId': str(self.muscle.id),
                'equipmentId': str(self.equipment.id),
                'instructions': 'Control eccentric',
            },
            format='json',
        )
        self.assertEqual(ex_res.status_code, 201, ex_res.data)
        ex_id = ex_res.data['id']
        self.assertEqual(
            admin_client.patch(f'/api/admin/exercises/{ex_id}/', {'name': 'Updated Fly'}, format='json').data['name'],
            'Updated Fly',
        )
        session = WorkoutSession.objects.create(user=self.member, title='S1', started_at=timezone.now())
        WorkoutExercise.objects.create(session=session, exercise_id=ex_id)
        self.assertEqual(admin_client.delete(f'/api/admin/exercises/{ex_id}/').status_code, 409)

        # Global Foods CRUD
        food_res = admin_client.post(
            '/api/admin/foods/',
            {'name': 'Paneer Bhurji', 'servingLabel': '150g', 'calories': 280, 'proteinG': 20, 'carbsG': 6, 'fatG': 19},
            format='json',
        )
        self.assertEqual(food_res.status_code, 201, food_res.data)
        self.assertEqual(admin_client.delete(f"/api/admin/foods/{food_res.data['id']}/").status_code, 204)

        # Overview & Audit Logs
        ov_res = admin_client.get('/api/admin/overview/?range=30d')
        self.assertEqual(ov_res.status_code, 200)
        self.assertGreaterEqual(ov_res.data['kpis']['totalUsers'], 4)
        self.assertGreater(len(ov_res.data['recentActivity']), 0)

        logs_res = admin_client.get('/api/admin/audit-logs/')
        self.assertEqual(logs_res.status_code, 200)
        self.assertGreater(len(logs_res.data), 0)

        # Settings toggle blocks new registrations when allowRegistrations=False
        set_res = admin_client.patch('/api/admin/settings/', {'allowRegistrations': False}, format='json')
        self.assertEqual(set_res.status_code, 200)
        self.assertFalse(set_res.data['allowRegistrations'])

        reg_res = self._client().post(
            '/api/auth/register/',
            {
                'first_name': 'Blocked',
                'last_name': 'User',
                'email': 'blocked@fitlog.test',
                'password': 'StrongPassword123!',
            },
            format='json',
        )
        self.assertEqual(reg_res.status_code, 403)
