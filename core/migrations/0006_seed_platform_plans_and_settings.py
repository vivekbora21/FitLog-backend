from django.db import migrations


def seed_platform_defaults(apps, schema_editor):
    PlatformPlan = apps.get_model('core', 'PlatformPlan')
    PlatformSettings = apps.get_model('core', 'PlatformSettings')

    default_plans = [
        {
            'code': 'starter',
            'name': 'Starter',
            'price_monthly': 0,
            'subtitle': 'Getting started with FitLog',
            'popular': False,
            'features': [
                'Up to 50 members',
                'Basic workout tracking',
                'FitLog branding',
                'Email support',
            ],
            'unsupported_features': [
                'Custom branding',
                'Multi-branch management',
                'Priority 24/7 support',
                'White-label mobile apps',
            ],
            'max_members': 50,
            'max_branches': 1,
            'support_tier': 'Email support',
            'branding_tier': 'FitLog badge',
            'custom_integrations': False,
            'display_order': 1,
            'is_active': True,
        },
        {
            'code': 'growth',
            'name': 'Growth',
            'price_monthly': 2999,
            'subtitle': 'For growing gyms',
            'popular': True,
            'features': [
                'Unlimited members',
                'Advanced platform analytics',
                'Custom branding (partial)',
                'Branch management',
                'Standard support',
            ],
            'unsupported_features': [
                'Full white-label',
                'Priority 24/7 support',
                'Dedicated account manager',
            ],
            'max_members': None,
            'max_branches': 3,
            'support_tier': 'Priority ticketing',
            'branding_tier': 'Co-branded logo',
            'custom_integrations': False,
            'display_order': 2,
            'is_active': True,
        },
        {
            'code': 'pro',
            'name': 'Pro',
            'price_monthly': 5999,
            'subtitle': 'For established chains',
            'popular': False,
            'features': [
                'Unlimited members',
                'Advanced analytics & exports',
                'Full white-label styling',
                'Multi-branch chain support',
                'Priority phone & slack support',
                'Custom integrations & webhooks',
                'Dedicated account manager',
            ],
            'unsupported_features': [],
            'max_members': None,
            'max_branches': None,
            'support_tier': 'Dedicated manager + 24/7 SLA',
            'branding_tier': 'Complete white-label',
            'custom_integrations': True,
            'display_order': 3,
            'is_active': True,
        },
    ]

    for plan in default_plans:
        PlatformPlan.objects.get_or_create(code=plan['code'], defaults=plan)

    if not PlatformSettings.objects.exists():
        PlatformSettings.objects.create(
            platform_name='FitLog',
            support_email='support@fitlog.app',
            default_currency='INR (₹)',
            timezone='Asia/Kolkata (GMT+5:30)',
            maintenance_mode=False,
            allow_registrations=True,
            enforce_mfa=True,
            session_timeout_minutes=60,
            brand_primary_color='#10B981',
            email_from_name='FitLog',
            razorpay_webhook_url='',
        )


def unseed_platform_defaults(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0005_platformplan_platformsettings_alter_auditlog_action'),
    ]

    operations = [
        migrations.RunPython(seed_platform_defaults, unseed_platform_defaults),
    ]
