from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from gyms.models import Gym
from memberships.models import GymInvitation, GymMembership, TrainerClientAssignment
from users.models import User
from workouts.models import AssignedWorkout, Routine


class GymAuthorizationRegressionTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='owner-sec@example.com', username='owner-sec', password='pw')
        self.trainer = User.objects.create_user(email='trainer-sec@example.com', username='trainer-sec', password='pw')
        self.member = User.objects.create_user(email='member-sec@example.com', username='member-sec', password='pw')
        self.inactive = User.objects.create_user(email='inactive-sec@example.com', username='inactive-sec', password='pw')
        self.other = User.objects.create_user(email='other-sec@example.com', username='other-sec', password='pw')
        self.gym = Gym.objects.create(name='Secure Gym', slug='secure-gym')
        self.other_gym = Gym.objects.create(name='Other Gym', slug='other-gym')
        GymMembership.objects.create(user=self.owner, gym=self.gym, role='OWNER', status='ACTIVE')
        GymMembership.objects.create(user=self.trainer, gym=self.gym, role='TRAINER', status='ACTIVE')
        GymMembership.objects.create(user=self.member, gym=self.gym, role='MEMBER', status='ACTIVE')
        GymMembership.objects.create(user=self.inactive, gym=self.gym, role='MEMBER', status='INACTIVE')
        GymMembership.objects.create(user=self.other, gym=self.other_gym, role='OWNER', status='ACTIVE')
        self.trainer_membership = GymMembership.objects.get(user=self.trainer, gym=self.gym)
        self.member_membership = GymMembership.objects.get(user=self.member, gym=self.gym)
        self.other_owner_membership = GymMembership.objects.get(user=self.other, gym=self.other_gym)

    def api_client(self, user=None):
        client = APIClient()
        if user:
            client.force_authenticate(user=user)
        return client

    def test_gym_update_and_delete_require_active_owner_and_unrelated_gym_is_hidden(self):
        for user in (self.trainer, self.member, self.other):
            response = self.api_client(user).patch(f'/api/gyms/{self.gym.id}/', {'name': 'Forged'})
            self.assertIn(response.status_code, (403, 404))
        self.assertEqual(self.api_client(self.owner).patch(
            f'/api/gyms/{self.gym.id}/', {'name': 'Renamed'}
        ).status_code, 200)
        self.assertEqual(self.api_client(self.member).delete(f'/api/gyms/{self.gym.id}/').status_code, 403)

    def test_membership_role_identity_and_status_are_not_writable_and_creation_is_invitation_only(self):
        membership = GymMembership.objects.get(user=self.member, gym=self.gym)
        response = self.api_client(self.owner).patch(
            f'/api/memberships/{membership.id}/?gym_id={self.gym.id}',
            {'role': 'OWNER', 'status': 'ACTIVE', 'user': self.owner.id, 'gym': self.other_gym.id},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        membership.refresh_from_db()
        self.assertEqual((membership.user_id, membership.gym_id, membership.role, membership.status),
                         (self.member.id, self.gym.id, 'MEMBER', 'ACTIVE'))
        self.assertEqual(self.api_client(self.owner).post('/api/memberships/', {
            'user': self.member.id, 'gym': self.gym.id, 'role': 'OWNER', 'status': 'ACTIVE'
        }, format='json').status_code, 403)

    def test_trainer_client_assignment_requires_same_gym_active_roles_and_owner_mutation(self):
        payload = {'trainer_membership': self.trainer_membership.id, 'client_membership': self.member_membership.id}
        self.assertEqual(self.api_client(self.member).post('/api/trainer-clients/', payload, format='json').status_code, 403)
        self.assertEqual(self.api_client(self.owner).post('/api/trainer-clients/', payload, format='json').status_code, 201)

        inactive_membership = GymMembership.objects.get(user=self.inactive, gym=self.gym)
        response = self.api_client(self.owner).post('/api/trainer-clients/', {
            **payload, 'client_membership': inactive_membership.id
        }, format='json')
        self.assertEqual(response.status_code, 400)

        response = self.api_client(self.owner).post('/api/trainer-clients/', {
            **payload, 'client_membership': self.other_owner_membership.id
        }, format='json')
        self.assertEqual(response.status_code, 400)

        assignment = TrainerClientAssignment.objects.get()
        self.assertEqual(self.api_client(self.trainer).patch(
            f'/api/trainer-clients/{assignment.id}/', {'notes': 'forged'}, format='json'
        ).status_code, 403)
        self.assertEqual(self.api_client(self.member).delete(f'/api/trainer-clients/{assignment.id}/').status_code, 403)

    def test_invitations_are_owner_managed_and_cannot_grant_ownership(self):
        payload = {'gym': self.gym.id, 'email': 'new-member@example.com', 'role': 'MEMBER'}
        self.assertEqual(self.api_client(self.trainer).post('/api/invitations/', payload, format='json').status_code, 403)
        self.assertEqual(self.api_client(self.owner).post('/api/invitations/', payload, format='json').status_code, 201)
        response = self.api_client(self.owner).post('/api/invitations/', {
            **payload, 'email': 'owner-escalation@example.com', 'role': 'OWNER'
        }, format='json')
        self.assertEqual(response.status_code, 400)

        invitation = GymInvitation.objects.get(email='new-member@example.com')
        self.assertIn(self.api_client(self.trainer).patch(
            f'/api/invitations/{invitation.id}/?gym_id={self.gym.id}',
            {'email': 'changed@example.com'}, format='json'
        ).status_code, (403, 404))
        self.assertIn(self.api_client(self.trainer).delete(
            f'/api/invitations/{invitation.id}/?gym_id={self.gym.id}'
        ).status_code, (403, 404))

    def test_invitation_acceptance_requires_matching_email(self):
        invitation = GymInvitation.objects.create(
            gym=self.gym, email='new-member@example.com', role='MEMBER',
            invited_by=self.owner, expires_at=timezone.now() + timedelta(days=1),
        )
        self.assertEqual(self.api_client(self.other).post(f'/api/invitations/{invitation.token}/accept/').status_code, 403)
        self.assertEqual(self.api_client(User.objects.create_user(
            email='new-member@example.com', username='new-member', password='pw'
        )).post(f'/api/invitations/{invitation.token}/accept/').status_code, 200)

    def test_routines_and_assigned_workouts_validate_owner_gym_and_relationships(self):
        routine = Routine.objects.create(name='Gym Routine', gym=self.gym, created_by=self.owner)
        other_routine = Routine.objects.create(name='Other Routine', gym=self.other_gym, created_by=self.other)
        self.assertEqual(self.api_client(self.member).patch(
            f'/api/workouts/routines/{routine.id}/', {'name': 'forged'}, format='json'
        ).status_code, 403)
        self.assertEqual(self.api_client(self.member).post('/api/workouts/routines/', {
            'name': 'Forged shared', 'gym': self.gym.id
        }, format='json').status_code, 403)
        self.assertEqual(self.api_client(self.trainer).post('/api/workouts/routines/', {
            'name': 'Trainer shared', 'gym': self.gym.id
        }, format='json').status_code, 201)

        payload = {
            'gym': self.gym.id, 'client': self.member.id, 'routine': routine.id,
            'scheduled_date': timezone.localdate().isoformat(),
        }
        self.assertEqual(self.api_client(self.member).post('/api/assigned-workouts/', payload, format='json').status_code, 403)
        response = self.api_client(self.trainer).post('/api/assigned-workouts/', payload, format='json')
        self.assertEqual(response.status_code, 201)
        assigned = AssignedWorkout.objects.get()
        self.assertEqual(assigned.trainer_id, self.trainer.id)
        self.assertIn(self.api_client(self.member).patch(
            f'/api/assigned-workouts/{assigned.id}/', {'gym': self.other_gym.id}, format='json'
        ).status_code, (400, 403))
        self.assertEqual(self.api_client(self.member).patch(
            f'/api/assigned-workouts/{assigned.id}/', {'status': 'COMPLETED'}, format='json'
        ).status_code, 403)
        self.assertEqual(self.api_client(self.member).post(
            f'/api/assigned-workouts/{assigned.id}/feedback/', {'feedback': 'forged'}, format='json'
        ).status_code, 403)
        self.assertEqual(self.api_client(self.other).get(f'/api/assigned-workouts/{assigned.id}/').status_code, 404)
        self.assertEqual(self.api_client(self.other).delete(f'/api/assigned-workouts/{assigned.id}/').status_code, 404)


class InvitationConcurrencyRegressionTests(TransactionTestCase):
    reset_sequences = True

    def test_only_one_concurrent_acceptance_can_consume_an_invitation(self):
        owner = User.objects.create_user(email='owner-concurrent@example.com', username='owner-concurrent', password='pw')
        first = User.objects.create_user(email='accept-concurrent@example.com', username='accept-concurrent', password='pw')
        gym = Gym.objects.create(name='Concurrent Gym', slug='concurrent-gym')
        GymMembership.objects.create(user=owner, gym=gym, role='OWNER', status='ACTIVE')
        invitation = GymInvitation.objects.create(
            gym=gym, email=first.email, role='MEMBER', invited_by=owner,
            expires_at=timezone.now() + timedelta(days=1),
        )
        token = str(invitation.token)

        def accept():
            close_old_connections()
            try:
                return APIClient().post(f'/api/invitations/{token}/accept/', HTTP_AUTHORIZATION='')
            finally:
                close_old_connections()

        # Authenticate each request in its own client; force_authenticate state is
        # not shared safely across worker threads, so use the JWT login endpoint.
        def accept_authenticated():
            close_old_connections()
            try:
                client = APIClient()
                login = client.post('/api/auth/login/', {'email': first.email, 'password': 'pw'}, format='json')
                client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
                return client.post(f'/api/invitations/{token}/accept/')
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(lambda _: accept_authenticated(), range(2)))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 400])
        self.assertEqual(GymMembership.objects.filter(user=first, gym=gym).count(), 1)


class SuspendedMembershipAccessRegressionTests(TestCase):
    """A suspended trainer or client must immediately lose coach-access to
    the other side's workouts/progress — suspend() must deactivate the
    TrainerClientAssignment, and the data endpoints must check membership
    status, not just TrainerClientAssignment.is_active."""

    def setUp(self):
        self.owner = User.objects.create_user(email='owner-susp@example.com', username='owner-susp', password='pw')
        self.trainer = User.objects.create_user(email='trainer-susp@example.com', username='trainer-susp', password='pw')
        self.client_user = User.objects.create_user(email='client-susp@example.com', username='client-susp', password='pw')
        self.gym = Gym.objects.create(name='Suspend Gym', slug='suspend-gym')
        GymMembership.objects.create(user=self.owner, gym=self.gym, role='OWNER', status='ACTIVE')
        self.trainer_membership = GymMembership.objects.create(user=self.trainer, gym=self.gym, role='TRAINER', status='ACTIVE')
        self.client_membership = GymMembership.objects.create(user=self.client_user, gym=self.gym, role='MEMBER', status='ACTIVE')
        self.assignment = TrainerClientAssignment.objects.create(
            trainer_membership=self.trainer_membership, client_membership=self.client_membership, is_active=True,
        )

    def api_client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_suspending_trainer_deactivates_assignment_and_revokes_data_access(self):
        workouts_url = f'/api/workouts/sessions/?client_id={self.client_user.id}'
        progress_url = f'/api/progress/weight/?client_id={self.client_user.id}'
        self.assertEqual(self.api_client(self.trainer).get(workouts_url).data['count'], 0)
        self.assertEqual(self.api_client(self.trainer).get(progress_url).data['count'], 0)

        response = self.api_client(self.owner).post(f'/api/memberships/{self.trainer_membership.id}/suspend/')
        self.assertEqual(response.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertFalse(self.assignment.is_active)

    def test_suspending_client_revokes_trainer_data_access(self):
        response = self.api_client(self.owner).post(f'/api/memberships/{self.client_membership.id}/suspend/')
        self.assertEqual(response.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertFalse(self.assignment.is_active)

        workouts_url = f'/api/workouts/sessions/?client_id={self.client_user.id}'
        progress_url = f'/api/progress/weight/?client_id={self.client_user.id}'
        self.assertEqual(self.api_client(self.trainer).get(workouts_url).data['count'], 0)
        self.assertEqual(self.api_client(self.trainer).get(progress_url).data['count'], 0)
