from django.test import TestCase
from rest_framework.test import APIClient
from users.models import User, Role
from .models import Gym, GymBranch


class GymCreationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='owner@example.com', username='owner', password='OwnerPass123!'
        )
        self.client = APIClient()
        login = self.client.post('/api/auth/login/', {
            'email': 'owner@example.com', 'password': 'OwnerPass123!',
        }, format='json')
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

    def test_create_gym_does_not_require_a_client_supplied_slug(self):
        res = self.client.post('/api/gyms/', {
            'name': 'Iron Pulse Fitness',
            'address': '12 MG Road',
            'city': 'Pune',
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['slug'], 'iron-pulse-fitness')

    def test_create_gym_with_branches_creates_nested_branch_rows(self):
        res = self.client.post('/api/gyms/', {
            'name': 'Iron Pulse Fitness',
            'address': '12 MG Road',
            'city': 'Pune',
            'branches': [
                {'name': 'Downtown', 'address': '1 Main St', 'phone': '555-0100'},
            ],
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        gym = Gym.objects.get(id=res.data['id'])
        self.assertEqual(gym.branches.count(), 1)
        self.assertEqual(gym.branches.first().name, 'Downtown')

    def test_creator_becomes_active_owner_and_gym_owner_role(self):
        res = self.client.post('/api/gyms/', {
            'name': 'Iron Pulse Fitness',
            'address': '12 MG Road',
            'city': 'Pune',
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)

        self.user.refresh_from_db()
        self.assertEqual(self.user.role.name, Role.GYM_OWNER)

        list_res = self.client.get('/api/gyms/')
        self.assertEqual(list_res.status_code, 200)
        results = list_res.data.get('results', list_res.data)
        self.assertEqual(len(results), 1)

    def test_update_does_not_wipe_existing_branches(self):
        create_res = self.client.post('/api/gyms/', {
            'name': 'Iron Pulse Fitness',
            'address': '12 MG Road',
            'city': 'Pune',
            'branches': [{'name': 'Downtown', 'address': '1 Main St', 'phone': ''}],
        }, format='json')
        gym_id = create_res.data['id']

        patch_res = self.client.patch(f'/api/gyms/{gym_id}/', {
            'description': 'Updated description',
        }, format='json')
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertEqual(GymBranch.objects.filter(gym_id=gym_id).count(), 1)


class GymBranchManagementTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email='owner2@example.com', username='owner2', password='OwnerPass123!'
        )
        self.client = APIClient()
        login = self.client.post('/api/auth/login/', {
            'email': 'owner2@example.com', 'password': 'OwnerPass123!',
        }, format='json')
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

        create_res = self.client.post('/api/gyms/', {
            'name': 'Iron Pulse Fitness', 'address': '12 MG Road', 'city': 'Pune',
        }, format='json')
        self.gym_id = create_res.data['id']

    def test_owner_can_add_a_branch_after_gym_creation(self):
        res = self.client.post('/api/gym-branches/', {
            'gym': self.gym_id, 'name': 'Downtown', 'address': '1 Main St', 'phone': '555-0100',
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)

        gym_res = self.client.get(f'/api/gyms/{self.gym_id}/')
        self.assertEqual(len(gym_res.data['branches']), 1)
        self.assertEqual(gym_res.data['branches'][0]['name'], 'Downtown')

    def test_owner_can_update_and_delete_a_branch(self):
        branch_id = self.client.post('/api/gym-branches/', {
            'gym': self.gym_id, 'name': 'Downtown', 'address': '1 Main St',
        }, format='json').data['id']

        patch_res = self.client.patch(f'/api/gym-branches/{branch_id}/', {
            'name': 'Downtown Renamed',
        }, format='json')
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertEqual(GymBranch.objects.get(id=branch_id).name, 'Downtown Renamed')

        delete_res = self.client.delete(f'/api/gym-branches/{branch_id}/')
        self.assertEqual(delete_res.status_code, 204)
        self.assertFalse(GymBranch.objects.filter(id=branch_id).exists())

    def test_non_owner_member_cannot_add_a_branch(self):
        member = User.objects.create_user(
            email='member@example.com', username='member', password='MemberPass123!'
        )
        from memberships.models import GymMembership
        GymMembership.objects.create(user=member, gym_id=self.gym_id, role='MEMBER', status='ACTIVE')

        member_client = APIClient()
        login = member_client.post('/api/auth/login/', {
            'email': 'member@example.com', 'password': 'MemberPass123!',
        }, format='json')
        member_client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

        res = member_client.post('/api/gym-branches/', {
            'gym': self.gym_id, 'name': 'Downtown', 'address': '1 Main St',
        }, format='json')
        self.assertEqual(res.status_code, 403, res.data)

    def test_set_main_unsets_the_previous_main_branch(self):
        branch_a = self.client.post('/api/gym-branches/', {
            'gym': self.gym_id, 'name': 'Branch A', 'address': '1 Main St',
        }, format='json').data
        branch_b = self.client.post('/api/gym-branches/', {
            'gym': self.gym_id, 'name': 'Branch B', 'address': '2 Main St',
        }, format='json').data

        res_a = self.client.post(f"/api/gym-branches/{branch_a['id']}/set-main/")
        self.assertEqual(res_a.status_code, 200, res_a.data)
        self.assertTrue(GymBranch.objects.get(id=branch_a['id']).is_main)

        res_b = self.client.post(f"/api/gym-branches/{branch_b['id']}/set-main/")
        self.assertEqual(res_b.status_code, 200, res_b.data)
        self.assertTrue(GymBranch.objects.get(id=branch_b['id']).is_main)
        self.assertFalse(GymBranch.objects.get(id=branch_a['id']).is_main)


class GymProfileExtendedFieldsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='owner3@example.com', username='owner3', password='OwnerPass123!'
        )
        self.client = APIClient()
        login = self.client.post('/api/auth/login/', {
            'email': 'owner3@example.com', 'password': 'OwnerPass123!',
        }, format='json')
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

        create_res = self.client.post('/api/gyms/', {
            'name': 'Iron Pulse Fitness', 'address': '12 MG Road', 'city': 'Pune',
        }, format='json')
        self.gym_id = create_res.data['id']

    def test_profile_extras_and_facilities_persist(self):
        patch_res = self.client.patch(f'/api/gyms/{self.gym_id}/', {
            'business_type': 'CrossFit Box',
            'website': 'https://www.ironpulse.example',
            'country': 'India', 'state': 'Maharashtra', 'postal_code': '411001',
            'facilities': {'groups': [{'category': 'Equipment', 'items': [{'id': 'cardio', 'label': 'Cardio', 'selected': True}]}], 'custom': ['Swimming Pool']},
        }, format='json')
        self.assertEqual(patch_res.status_code, 200, patch_res.data)

        gym_res = self.client.get(f'/api/gyms/{self.gym_id}/')
        self.assertEqual(gym_res.data['business_type'], 'CrossFit Box')
        self.assertEqual(gym_res.data['postal_code'], '411001')
        self.assertEqual(gym_res.data['facilities']['custom'], ['Swimming Pool'])

    def test_opening_hours_defaults_then_bulk_update(self):
        get_res = self.client.get(f'/api/gyms/{self.gym_id}/opening-hours/')
        self.assertEqual(get_res.status_code, 200, get_res.data)
        self.assertEqual(len(get_res.data), 7)
        self.assertEqual(get_res.data[0]['day'], 'MON')

        days = get_res.data
        days[6]['is_open'] = False  # Sunday closed
        put_res = self.client.put(f'/api/gyms/{self.gym_id}/opening-hours/', days, format='json')
        self.assertEqual(put_res.status_code, 200, put_res.data)
        self.assertFalse(put_res.data[6]['is_open'])

    def test_opening_hours_rejects_open_after_close(self):
        get_res = self.client.get(f'/api/gyms/{self.gym_id}/opening-hours/')
        days = get_res.data
        days[0]['open_time'] = '22:00:00'
        days[0]['close_time'] = '06:00:00'
        put_res = self.client.put(f'/api/gyms/{self.gym_id}/opening-hours/', days, format='json')
        self.assertEqual(put_res.status_code, 400)

    def test_holiday_crud(self):
        create_res = self.client.post('/api/gym-holidays/', {
            'gym': self.gym_id, 'date': '2026-01-01', 'label': "New Year's Day",
        }, format='json')
        self.assertEqual(create_res.status_code, 201, create_res.data)
        holiday_id = create_res.data['id']

        list_res = self.client.get(f'/api/gym-holidays/?gym_id={self.gym_id}')
        self.assertEqual(len(list_res.data.get('results', list_res.data)), 1)

        delete_res = self.client.delete(f'/api/gym-holidays/{holiday_id}/')
        self.assertEqual(delete_res.status_code, 204)


class GymOwnerFlowTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email='flow-owner@example.com', username='flow_owner', password='OwnerPass123!'
        )
        self.trainer = User.objects.create_user(
            email='flow-trainer@example.com', username='flow_trainer', password='TrainerPass123!'
        )
        self.member = User.objects.create_user(
            email='flow-member@example.com', username='flow_member', password='MemberPass123!'
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)
        res = self.client.post('/api/gyms/', {
            'name': 'Flow Fitness', 'address': '100 Main Rd', 'city': 'Pune',
        }, format='json')
        self.gym_id = res.data['id']

        from memberships.models import GymMembership
        trainer_role, _ = Role.objects.get_or_create(name=Role.TRAINER)
        self.trainer.role = trainer_role
        self.trainer.save(update_fields=['role'])
        self.trainer_membership = GymMembership.objects.create(
            user=self.trainer, gym_id=self.gym_id, role='TRAINER', status='ACTIVE',
        )
        self.member_membership = GymMembership.objects.create(
            user=self.member, gym_id=self.gym_id, role='MEMBER', status='ACTIVE',
        )

    def test_plans_checkins_and_analytics_end_to_end(self):
        # Owner creates membership plan
        plan_res = self.client.post('/api/gym-plans/', {
            'gym': self.gym_id,
            'name': 'Monthly Pro',
            'price_inr': 2500,
            'duration_days': 30,
            'duration_label': 'Monthly',
            'features': ['Gym access', 'Trainer check-in'],
        }, format='json')
        self.assertEqual(plan_res.status_code, 201, plan_res.data)
        plan_id = plan_res.data['id']

        # Owner assigns plan to member
        patch_res = self.client.patch(f'/api/memberships/{self.member_membership.id}/', {
            'membership_plan': plan_id,
        }, format='json')
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertEqual(patch_res.data['membership_plan_name'], 'Monthly Pro')

        # Member cannot create plan or assign own plan
        member_client = APIClient()
        member_client.force_authenticate(user=self.member)
        self.assertEqual(member_client.post('/api/gym-plans/', {
            'gym': self.gym_id, 'name': 'Hack Plan', 'price_inr': 1,
        }, format='json').status_code, 403)

        # Check-in and check-out flow
        checkin_res = self.client.post('/api/gym-checkins/', {
            'gym': self.gym_id, 'membership': str(self.member_membership.id),
        }, format='json')
        self.assertEqual(checkin_res.status_code, 201, checkin_res.data)
        checkin_id = checkin_res.data['id']

        checkout_res = self.client.post(f'/api/gym-checkins/{checkin_id}/checkout/')
        self.assertEqual(checkout_res.status_code, 200)
        self.assertIsNotNone(checkout_res.data['checked_out_at'])

        # Analytics reflects live members, trainers, revenue, and today's check-in
        analytics_res = self.client.get(f'/api/gyms/{self.gym_id}/analytics/?days=30')
        self.assertEqual(analytics_res.status_code, 200, analytics_res.data)
        self.assertEqual(analytics_res.data['kpi']['active_members'], 1)
        self.assertEqual(analytics_res.data['kpi']['active_trainers'], 1)
        self.assertEqual(analytics_res.data['kpi']['todays_checkins'], 1)
        self.assertEqual(analytics_res.data['kpi']['estimated_monthly_revenue_inr'], 2500)

    def test_trainer_suspend_reactivate_and_gym_delete_syncs_roles(self):
        # Suspend trainer downgrades platform role
        suspend_res = self.client.post(f'/api/memberships/{self.trainer_membership.id}/suspend/')
        self.assertEqual(suspend_res.status_code, 200)
        self.trainer.refresh_from_db()
        self.assertEqual(self.trainer.role.name, Role.USER)

        # Reactivate trainer restores TRAINER platform role
        reactivate_res = self.client.post(f'/api/memberships/{self.trainer_membership.id}/reactivate/')
        self.assertEqual(reactivate_res.status_code, 200)
        self.trainer.refresh_from_db()
        self.assertEqual(self.trainer.role.name, Role.TRAINER)

        # Deleting the gym downgrades both owner and trainer back to USER
        del_res = self.client.delete(f'/api/gyms/{self.gym_id}/')
        self.assertEqual(del_res.status_code, 204)
        self.owner.refresh_from_db()
        self.trainer.refresh_from_db()
        self.assertEqual(self.owner.role.name, Role.USER)
        self.assertEqual(self.trainer.role.name, Role.USER)
