from django.db import models
from core.models import UUIDTimeStampedModel

class Gym(UUIDTimeStampedModel):
    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=150, unique=True)
    description = models.TextField(blank=True, default='')
    address = models.CharField(max_length=255, blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    phone = models.CharField(max_length=30, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    logo_url = models.URLField(max_length=500, blank=True, null=True)
    business_type = models.CharField(max_length=50, blank=True, default='')
    website = models.URLField(max_length=300, blank=True, default='')
    country = models.CharField(max_length=100, blank=True, default='')
    state = models.CharField(max_length=100, blank=True, default='')
    postal_code = models.CharField(max_length=20, blank=True, default='')
    # Facility catalog selections ({"groups": [{"category","items":[{"id","label","selected"}]}], "custom": [str]}).
    # A JSON blob rather than a relational catalog — there's no cross-gym facility
    # taxonomy to enforce yet, so this avoids a table that would just mirror the
    # frontend's static option list.
    facilities = models.JSONField(default=dict, blank=True)
    # Controls how a user without an invitation can join: True = instant
    # self-join (today's default, unchanged), False = a GymJoinRequest is
    # created instead and must be approved by an owner before a membership
    # exists.
    allow_open_join = models.BooleanField(default=True)

    def __str__(self):
        return self.name

class GymBranch(UUIDTimeStampedModel):
    gym = models.ForeignKey(Gym, on_delete=models.CASCADE, related_name='branches')
    name = models.CharField(max_length=100)
    address = models.CharField(max_length=255)
    phone = models.CharField(max_length=30, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    manager_name = models.CharField(max_length=150, blank=True, default='')
    is_active = models.BooleanField(default=True)
    is_main = models.BooleanField(default=False)
    city = models.CharField(max_length=100, blank=True, default='')
    state = models.CharField(max_length=100, blank=True, default='')
    country = models.CharField(max_length=100, blank=True, default='')
    postal_code = models.CharField(max_length=20, blank=True, default='')

    def __str__(self):
        return f"{self.gym.name} - {self.name}"

class GymOpeningHours(UUIDTimeStampedModel):
    WEEKDAYS = [
        ('MON', 'Monday'), ('TUE', 'Tuesday'), ('WED', 'Wednesday'), ('THU', 'Thursday'),
        ('FRI', 'Friday'), ('SAT', 'Saturday'), ('SUN', 'Sunday'),
    ]

    gym = models.ForeignKey(Gym, on_delete=models.CASCADE, related_name='opening_hours')
    day = models.CharField(max_length=3, choices=WEEKDAYS)
    is_open = models.BooleanField(default=True)
    open_time = models.TimeField(null=True, blank=True)
    close_time = models.TimeField(null=True, blank=True)

    class Meta:
        unique_together = ('gym', 'day')
        ordering = ['gym', 'id']

    def __str__(self):
        return f"{self.gym.name} - {self.day}"

class GymHoliday(UUIDTimeStampedModel):
    gym = models.ForeignKey(Gym, on_delete=models.CASCADE, related_name='holidays')
    date = models.DateField()
    label = models.CharField(max_length=150)

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f"{self.gym.name} - {self.label} ({self.date})"

class GymEquipment(UUIDTimeStampedModel):
    EQUIPMENT_CATEGORIES = [
        ('BARBELL', 'Barbell & Plates'),
        ('DUMBBELL', 'Dumbbells & Kettlebells'),
        ('CABLE', 'Cable Stations'),
        ('MACHINE', 'Pin/Plate-Loaded Machines'),
        ('CARDIO', 'Cardio Machines'),
        ('BODYWEIGHT', 'Calisthenics & Bodyweight'),
        ('ACCESSORY', 'Bands, Belts & Accessories'),
    ]

    gym = models.ForeignKey(Gym, on_delete=models.CASCADE, related_name='equipment')
    name = models.CharField(max_length=100)
    category = models.CharField(max_length=30, choices=EQUIPMENT_CATEGORIES)
    quantity = models.PositiveIntegerField(default=1)

    def __str__(self):
        return f"{self.name} ({self.gym.name})"
