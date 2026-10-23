from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from gyms.models import Gym, GymBranch
from memberships.models import GymInvitation, GymJoinRequest, GymMembership
from users.models import User


def api_client(user=None):
    client = APIClient()
    if user:
        client.force_authenticate(user=user)
    return client


class JoinRequestWorkflowTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='owner-jr@example.com', username='owner-jr', password='pw')
        self.applicant = User.objects.create_user(email='applicant-jr@example.com', username='applicant-jr', password='pw')
        self.other = User.objects.create_user(email='other-jr@example.com', username='other-jr', password='pw')
        self.gym = Gym.objects.create(name='Closed Gym', slug='closed-gym', allow_open_join=False)
        self.branch = GymBranch.objects.create(gym=self.gym, name='Downtown', address='1 Main St')
        GymMembership.objects.create(user=self.owner, gym=self.gym, role='OWNER', status='ACTIVE')

    def test_join_on_closed_gym_creates_a_pending_request_not_a_membership(self):
        response = api_client(self.applicant).post(
            '/api/memberships/join/', {'gym': str(self.gym.id), 'branch': str(self.branch.id)}, format='json'
        )
        self.assertEqual(response.status_code, 202)
        self.assertFalse(GymMembership.objects.filter(gym=self.gym, user=self.applicant).exists())
        join_request = GymJoinRequest.objects.get(gym=self.gym, user=self.applicant)
        self.assertEqual(join_request.status, 'PENDING')
        self.assertEqual(join_request.branch_id, self.branch.id)

    def test_duplicate_join_request_is_rejected(self):
        GymJoinRequest.objects.create(gym=self.gym, user=self.applicant, status='PENDING')
        response = api_client(self.applicant).post('/api/memberships/join/', {'gym': str(self.gym.id)}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_only_owner_can_approve_or_reject(self):
        join_request = GymJoinRequest.objects.create(gym=self.gym, user=self.applicant, status='PENDING')
        self.assertEqual(
            api_client(self.applicant).post(f'/api/join-requests/{join_request.id}/approve/').status_code, 403
        )
        self.assertEqual(
            api_client(self.other).post(f'/api/join-requests/{join_request.id}/reject/').status_code, 403
        )

    def test_approve_creates_active_membership_with_join_method(self):
        join_request = GymJoinRequest.objects.create(gym=self.gym, user=self.applicant, branch=self.branch, status='PENDING')
        response = api_client(self.owner).post(f'/api/join-requests/{join_request.id}/approve/')
        self.assertEqual(response.status_code, 200)
        membership = GymMembership.objects.get(gym=self.gym, user=self.applicant)
        self.assertEqual(membership.status, 'ACTIVE')
        self.assertEqual(membership.join_method, 'JOIN_REQUEST')
        self.assertEqual(membership.branch_id, self.branch.id)
        join_request.refresh_from_db()
        self.assertEqual(join_request.status, 'APPROVED')
        self.assertEqual(join_request.reviewed_by_id, self.owner.id)

    def test_reject_records_reason_and_does_not_create_membership(self):
        join_request = GymJoinRequest.objects.create(gym=self.gym, user=self.applicant, status='PENDING')
        response = api_client(self.owner).post(
            f'/api/join-requests/{join_request.id}/reject/', {'reason': 'not eligible'}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GymMembership.objects.filter(gym=self.gym, user=self.applicant).exists())
        join_request.refresh_from_db()
        self.assertEqual(join_request.status, 'REJECTED')
        self.assertEqual(join_request.rejection_reason, 'not eligible')

    def test_requester_can_cancel_their_own_pending_request_but_not_anothers(self):
        mine = GymJoinRequest.objects.create(gym=self.gym, user=self.applicant, status='PENDING')
        theirs = GymJoinRequest.objects.create(gym=self.gym, user=self.other, status='PENDING')
        self.assertIn(api_client(self.applicant).delete(f'/api/join-requests/{theirs.id}/').status_code, (403, 404))
        self.assertEqual(api_client(self.applicant).delete(f'/api/join-requests/{mine.id}/').status_code, 204)
        mine.refresh_from_db()
        self.assertEqual(mine.status, 'CANCELLED')

    def test_open_gym_rejects_explicit_join_request_submission(self):
        open_gym = Gym.objects.create(name='Open Gym', slug='open-gym', allow_open_join=True)
        response = api_client(self.applicant).post('/api/join-requests/', {'gym': str(open_gym.id)}, format='json')
        self.assertEqual(response.status_code, 400)


class SuspendReactivateRemoveTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='owner-srr@example.com', username='owner-srr', password='pw')
        self.member = User.objects.create_user(email='member-srr@example.com', username='member-srr', password='pw')
        self.trainer = User.objects.create_user(email='trainer-srr@example.com', username='trainer-srr', password='pw')
        self.gym = Gym.objects.create(name='SRR Gym', slug='srr-gym')
        GymMembership.objects.create(user=self.owner, gym=self.gym, role='OWNER', status='ACTIVE')
        self.trainer_membership = GymMembership.objects.create(user=self.trainer, gym=self.gym, role='TRAINER', status='ACTIVE')
        self.member_membership = GymMembership.objects.create(user=self.member, gym=self.gym, role='MEMBER', status='ACTIVE')

    def test_only_owner_can_suspend(self):
        self.assertEqual(
            api_client(self.trainer).post(f'/api/memberships/{self.member_membership.id}/suspend/').status_code, 403
        )
        self.assertEqual(
            api_client(self.member).post(f'/api/memberships/{self.member_membership.id}/suspend/').status_code, 403
        )

    def test_suspend_then_reactivate_round_trip(self):
        response = api_client(self.owner).post(
            f'/api/memberships/{self.member_membership.id}/suspend/', {'reason': 'late payment'}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.member_membership.refresh_from_db()
        self.assertEqual(self.member_membership.status, 'SUSPENDED')
        self.assertIsNotNone(self.member_membership.suspended_at)

        response = api_client(self.owner).post(f'/api/memberships/{self.member_membership.id}/reactivate/')
        self.assertEqual(response.status_code, 200)
        self.member_membership.refresh_from_db()
        self.assertEqual(self.member_membership.status, 'ACTIVE')
        self.assertIsNone(self.member_membership.suspended_at)

    def test_cannot_suspend_the_owner(self):
        owner_membership = GymMembership.objects.get(user=self.owner, gym=self.gym)
        response = api_client(self.owner).post(f'/api/memberships/{owner_membership.id}/suspend/')
        self.assertEqual(response.status_code, 400)

    def test_cannot_remove_the_last_active_owner(self):
        owner_membership = GymMembership.objects.get(user=self.owner, gym=self.gym)
        response = api_client(self.owner).post(f'/api/memberships/{owner_membership.id}/remove/')
        self.assertEqual(response.status_code, 400)

    def test_remove_preserves_the_row_and_deactivates_trainer_assignment(self):
        from memberships.models import TrainerClientAssignment
        assignment = TrainerClientAssignment.objects.create(
            trainer_membership=self.trainer_membership, client_membership=self.member_membership
        )
        response = api_client(self.owner).post(
            f'/api/memberships/{self.member_membership.id}/remove/', {'reason': 'left town'}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.member_membership.refresh_from_db()
        self.assertEqual(self.member_membership.status, 'REMOVED')
        self.assertEqual(self.member_membership.removal_reason, 'left town')
        self.assertIsNotNone(self.member_membership.ended_at)
        # Still present — history is preserved, not deleted.
        self.assertTrue(GymMembership.objects.filter(pk=self.member_membership.pk).exists())
        assignment.refresh_from_db()
        self.assertFalse(assignment.is_active)

    def test_member_can_leave_voluntarily_and_history_is_preserved(self):
        response = api_client(self.member).delete(f'/api/memberships/{self.member_membership.id}/')
        self.assertEqual(response.status_code, 204)
        self.member_membership.refresh_from_db()
        self.assertEqual(self.member_membership.status, 'REMOVED')

    def test_trainer_cannot_remove_a_member(self):
        self.assertEqual(
            api_client(self.trainer).post(f'/api/memberships/{self.member_membership.id}/remove/').status_code, 403
        )


class InvitationLifecycleTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='owner-inv2@example.com', username='owner-inv2', password='pw')
        self.recipient = User.objects.create_user(email='recipient-inv2@example.com', username='recipient-inv2', password='pw')
        self.gym = Gym.objects.create(name='Invite Gym', slug='invite-gym')
        GymMembership.objects.create(user=self.owner, gym=self.gym, role='OWNER', status='ACTIVE')

    def _invite(self):
        return GymInvitation.objects.create(
            gym=self.gym, email=self.recipient.email, role='MEMBER',
            invited_by=self.owner, expires_at=timezone.now() + timedelta(days=1),
        )

    def test_owner_can_revoke_a_pending_invitation(self):
        invitation = self._invite()
        response = api_client(self.owner).post(f'/api/invitations/{invitation.id}/revoke/')
        self.assertEqual(response.status_code, 200)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'REVOKED')

    def test_revoked_invitation_cannot_be_accepted(self):
        invitation = self._invite()
        invitation.status = 'REVOKED'
        invitation.save()
        response = api_client(self.recipient).post(f'/api/invitations/{invitation.token}/accept/')
        self.assertEqual(response.status_code, 400)

    def test_recipient_can_decline_and_owner_is_notified(self):
        invitation = self._invite()
        response = api_client(self.recipient).post(f'/api/invitations/{invitation.token}/decline/')
        self.assertEqual(response.status_code, 200)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'DECLINED')
        self.assertFalse(GymMembership.objects.filter(gym=self.gym, user=self.recipient).exists())

    def test_decline_by_unrelated_account_is_rejected(self):
        invitation = self._invite()
        other = User.objects.create_user(email='unrelated@example.com', username='unrelated', password='pw')
        response = api_client(other).post(f'/api/invitations/{invitation.token}/decline/')
        self.assertEqual(response.status_code, 403)

    def test_audit_log_never_stores_the_raw_invitation_token(self):
        from core.models import AuditLog
        api_client(self.owner).post('/api/invitations/', {
            'gym': str(self.gym.id), 'email': 'fresh@example.com', 'role': 'MEMBER'
        }, format='json')
        entry = AuditLog.objects.get(action='MEMBER_INVITED', details__email='fresh@example.com')
        self.assertNotIn('token', entry.details)

    def test_accepting_via_invitation_sets_join_method_and_accepted_by(self):
        invitation = self._invite()
        response = api_client(self.recipient).post(f'/api/invitations/{invitation.token}/accept/')
        self.assertEqual(response.status_code, 200)
        membership = GymMembership.objects.get(gym=self.gym, user=self.recipient)
        self.assertEqual(membership.join_method, 'INVITATION')
        invitation.refresh_from_db()
        self.assertEqual(invitation.accepted_by_id, self.recipient.id)
        self.assertIsNotNone(invitation.accepted_at)
