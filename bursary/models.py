
from django.db import models
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from PIL import Image


class BursaryQuerySet(models.QuerySet):

    def search(self, query):
        lookups = (
            Q(title__icontains=query) |
            Q(summary__icontains=query) |
            Q(posted_as__icontains=query) |
            Q(category__icontains=query) |
            Q(content_type__icontains=query) |
            Q(source_name__icontains=query)
        )
        return self.filter(lookups).distinct()

    def active(self):
        return self.filter(is_active=True)

    def available(self):
        return self.filter(is_active=True).filter(
            Q(closing_date__isnull=True) |
            Q(closing_date__gte=timezone.localdate())
        )

    def published(self):
        return self.filter(is_published=True)

    def opportunities(self):
        return self.filter(
            posted_as__in=[
                'funding',
                'Bursary',
                'Loan',
                'Scholarship',
                'Internship',
                'Learnership',
                'Course',
            ]
        )


class BursaryManager(models.Manager):

    def get_queryset(self):
        return BursaryQuerySet(self.model, using=self._db)

    def search(self, query):
        return self.get_queryset().search(query)

    def active(self):
        return self.get_queryset().active()

    def available(self):
        return self.get_queryset().available()

    def published(self):
        return self.get_queryset().published()

    def opportunities(self):
        return self.get_queryset().opportunities()


class Bursary(models.Model):

    POST_CHOICES = [
        ('funding', 'Funding'),
        ('Bursary', 'Bursary'),
        ('Loan', 'Loan'),
        ('Scholarship', 'Scholarship'),
        ('Internship', 'Internship'),
        ('Learnership', 'Learnership'),
        ('Course', 'Course'),
    ]

    SOURCE_CHOICES = [
        ('manual', 'Manually Added'),
        ('zabursaries', 'ZA Bursaries'),
        ('bursaries', 'Bursaries.co.za'),
        ('external', 'Other External Source'),
    ]

    # Main information
    title = models.CharField(
        max_length=200,
        null=True,
        blank=True
    )

    summary = models.TextField(
        max_length=20000,
        blank=True,
        null=True
    )

    website_url = models.URLField(
        max_length=2000,
        null=True,
        blank=True
    )

    picture = models.ImageField(
        upload_to="profile_pictures/%y/%m/%d/",
        default="default.png",
        null=True,
        blank=True
    )

    posted_as = models.CharField(
        choices=POST_CHOICES,
        max_length=20,
        default='Bursary'
    )

    # Content classification required by external importer
    content_type = models.CharField(
        max_length=100,
        blank=True,
        default=""
    )

    # Classification
    category = models.CharField(
        max_length=200,
        blank=True,
        default=""
    )

    # Application information
    closing_date = models.DateField(
        null=True,
        blank=True
    )

    # External source tracking
    source_name = models.CharField(
        max_length=100,
        blank=True,
        default=""
    )

    source_type = models.CharField(
        max_length=30,
        choices=SOURCE_CHOICES,
        default='manual'
    )

    source_url = models.URLField(
        max_length=2000,
        unique=True,
        null=True,
        blank=True
    )

    source_id = models.CharField(
        max_length=100,
        blank=True,
        default=""
    )

    # Synchronisation tracking
    last_synced = models.DateTimeField(
        null=True,
        blank=True
    )

    sync_enabled = models.BooleanField(
        default=True
    )

    # Publishing controls
    is_active = models.BooleanField(
        default=True
    )

    is_published = models.BooleanField(
        default=True
    )

    # Dates
    updated_date = models.DateTimeField(
        auto_now=True
    )

    upload_time = models.DateTimeField(
        auto_now_add=True
    )

    objects = BursaryManager()

    class Meta:
        ordering = ['-upload_time']
        indexes = [
            models.Index(fields=['posted_as']),
            models.Index(fields=['category']),
            models.Index(fields=['is_active', 'is_published']),
            models.Index(fields=['closing_date']),
            models.Index(fields=['source_type']),
        ]

    def __str__(self):
        return self.title or f"Bursary #{self.pk}"

    def get_picture(self):
        try:
            if self.picture:
                return self.picture.url
        except (ValueError, OSError):
            pass

        return settings.MEDIA_URL + "default.png"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)

        try:
            if self.picture and self.picture.name != "default.png":
                img = Image.open(self.picture.path)

                if img.height > 300 or img.width > 300:
                    img.thumbnail((300, 300))
                    img.save(self.picture.path)

        except (ValueError, OSError, AttributeError):
            pass

    def delete(self, *args, **kwargs):
        if self.picture:
            try:
                if self.picture.name != "default.png":
                    self.picture.delete(save=False)
            except (ValueError, OSError):
                pass

        super().delete(*args, **kwargs)

    @property
    def is_expired(self):
        if not self.closing_date:
            return False

        return self.closing_date < timezone.localdate()

    @property
    def is_open(self):
        return self.is_active and self.is_published and not self.is_expired

    @property
    def is_imported(self):
        return self.source_type != 'manual'

    def mark_synced(self):
        self.last_synced = timezone.now()
        self.save(update_fields=['last_synced', 'updated_date'])
