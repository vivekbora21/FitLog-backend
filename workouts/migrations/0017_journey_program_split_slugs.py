from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('workouts', '0016_routine_is_archived'),
    ]

    operations = [
        migrations.AddField(
            model_name='journeyprogram',
            name='blueprint_slug',
            field=models.CharField(blank=True, max_length=60, null=True),
        ),
        migrations.AddField(
            model_name='journeyprogram',
            name='training_split_slug',
            field=models.CharField(blank=True, max_length=60, null=True),
        ),
    ]
