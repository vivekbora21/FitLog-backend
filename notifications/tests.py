from rest_framework.test import APIClient
from django.test import TestCase

from gyms.models import Gym
from users.models import User
from .models import Notification, NotificationPreference


class NotificationModelTests(TestCase):
    def setUp(self):
        self.gym = Gym.objects.create(name='Iron Temple', slug='iron-temple')
        self.alice = User.objects.create_user(email='alice@example.com', username='alice', password='testpassword123')
        self.bob = User.objects.create_user(email='bob@example.com', username='bob', password='testpassword123')

    def test_str_includes_recipient_email_and_message(self):
        notification = Notification.objects.create(
            recipient=self.alice, actor=self.bob, gym=self.gym,
            verb='FEEDBACK_POSTED', message='Bob left you feedback',
        )
        self.assertEqual(str(notification), f"To {self.alice.email}: Bob left you feedback")

    def test_defaults_to_unread(self):
        notification = Notification.objects.create(
            recipient=self.alice, verb='WORKOUT_ASSIGNED', message='New workout assigned',
        )
        self.assertFalse(notification.is_read)

    def test_actor_is_nullable_and_survives_actor_deletion(self):
        """actor uses SET_NULL so deleting the actor doesn't delete the recipient's notification."""
        notification = Notification.objects.create(
            recipient=self.alice, actor=self.bob, verb='WORKOUT_COMPLETED', message='Bob completed a workout',
        )
        self.bob.delete()
        notification.refresh_from_db()
        self.assertIsNone(notification.actor_id)
        self.assertEqual(notification.recipient_id, self.alice.id)

    def test_ordering_is_newest_first(self):
        first = Notification.objects.create(recipient=self.alice, verb='WORKOUT_ASSIGNED', message='First')
        second = Notification.objects.create(recipient=self.alice, verb='WORKOUT_ASSIGNED', message='Second')
        ids = list(Notification.objects.filter(recipient=self.alice).values_list('id', flat=True))
        self.assertEqual(ids, [second.id, first.id])

    def test_notification_preference_defaults(self):
        prefs = NotificationPreference.objects.create(user=self.alice)
        self.assertTrue(prefs.notify_on_workout_assigned)
        self.assertTrue(prefs.notify_on_feedback)
        self.assertTrue(prefs.notify_on_client_completion)
        self.assertEqual(str(prefs), f"Preferences for {self.alice.email}")


class NotificationViewSetTests(TestCase):
    def setUp(self):
        self.gym = Gym.objects.create(name='Iron Temple', slug='iron-temple')
        self.alice = User.objects.create_user(email='alice2@example.com', username='alice2', password='testpassword123')
        self.bob = User.objects.create_user(email='bob2@example.com', username='bob2', password='testpassword123')

        self.alice_notification = Notification.objects.create(
            recipient=self.alice, actor=self.bob, gym=self.gym,
            verb='FEEDBACK_POSTED', message='Bob left you feedback on your workout',
        )
        self.bob_notification = Notification.objects.create(
            recipient=self.bob, actor=self.alice, gym=self.gym,
            verb='WORKOUT_COMPLETED', message='Alice completed a workout',
        )

        self.client = APIClient()
        self.client.force_authenticate(self.alice)

    def test_list_only_returns_own_notifications(self):
        res = self.client.get('/api/notifications/')
        self.assertEqual(res.status_code, 200)
        results = res.data['results'] if isinstance(res.data, dict) and 'results' in res.data else res.data
        ids = [row['id'] for row in results]
        self.assertIn(str(self.alice_notification.id), ids)
        self.assertNotIn(str(self.bob_notification.id), ids)

    def test_list_requires_authentication(self):
        anon = APIClient()
        res = anon.get('/api/notifications/')
        self.assertEqual(res.status_code, 401)

    def test_retrieve_own_notification_includes_actor_and_gym_names(self):
        res = self.client.get(f'/api/notifications/{self.alice_notification.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['actor_name'], self.bob.get_full_name() or self.bob.email)
        self.assertEqual(res.data['gym_name'], self.gym.name)
        self.assertFalse(res.data['is_read'])

    def test_cannot_retrieve_another_users_notification(self):
        res = self.client.get(f'/api/notifications/{self.bob_notification.id}/')
        self.assertEqual(res.status_code, 404)

    def test_mark_as_read(self):
        res = self.client.patch(f'/api/notifications/{self.alice_notification.id}/read/')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['is_read'])
        self.alice_notification.refresh_from_db()
        self.assertTrue(self.alice_notification.is_read)

    def test_cannot_mark_another_users_notification_as_read(self):
        res = self.client.patch(f'/api/notifications/{self.bob_notification.id}/read/')
        self.assertEqual(res.status_code, 404)
        self.bob_notification.refresh_from_db()
        self.assertFalse(self.bob_notification.is_read)

    def test_mark_all_read_only_affects_requesting_user(self):
        second_alice_notification = Notification.objects.create(
            recipient=self.alice, verb='WORKOUT_ASSIGNED', message='Another one',
        )
        res = self.client.post('/api/notifications/mark-all-read/')
        self.assertEqual(res.status_code, 200)

        self.alice_notification.refresh_from_db()
        second_alice_notification.refresh_from_db()
        self.bob_notification.refresh_from_db()
        self.assertTrue(self.alice_notification.is_read)
        self.assertTrue(second_alice_notification.is_read)
        self.assertFalse(self.bob_notification.is_read)

    def test_delete_own_notification(self):
        res = self.client.delete(f'/api/notifications/{self.alice_notification.id}/')
        self.assertEqual(res.status_code, 204)
        self.assertFalse(Notification.objects.filter(id=self.alice_notification.id).exists())

    def test_cannot_delete_another_users_notification(self):
        res = self.client.delete(f'/api/notifications/{self.bob_notification.id}/')
        self.assertEqual(res.status_code, 404)
        self.assertTrue(Notification.objects.filter(id=self.bob_notification.id).exists())
