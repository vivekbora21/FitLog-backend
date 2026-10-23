from django.core.management.base import BaseCommand, CommandError
from users.models import User, Role


class Command(BaseCommand):
    help = 'Grants (or revokes, with --revoke) the SUPER_ADMIN role for a user by email.'

    def add_arguments(self, parser):
        parser.add_argument('email', type=str)
        parser.add_argument('--revoke', action='store_true', help='Revoke super-admin access instead of granting it.')

    def handle(self, *args, **options):
        email = options['email'].strip().lower()
        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            raise CommandError(f'No user found with email "{email}".')

        if options['revoke']:
            user_role, _ = Role.objects.get_or_create(name=Role.USER)
            user.role = user_role
            user.save(update_fields=['role'])
            self.stdout.write(self.style.SUCCESS(f'Revoked super-admin access for {email}.'))
        else:
            super_admin_role, _ = Role.objects.get_or_create(name=Role.SUPER_ADMIN)
            user.role = super_admin_role
            user.save(update_fields=['role'])
            self.stdout.write(self.style.SUCCESS(f'Granted super-admin access to {email}.'))
