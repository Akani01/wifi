
from django.db import models
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from PIL import Image


class CollegeAndUniversitiesQuerySet(models.QuerySet):

    def search(self, query):
        lookups = (
            Q(title__icontains=query) |
            Q(summary__icontains=query) |
            Q(posted_as__icontains=query) |
            Q(category__icontains=query) |
            Q(city__icontains=query) |
            Q(province__icontains=query) |
            Q(country__icontains=query) |
            Q(source_name__icontains=query)
        )
        return self.filter(lookups).distinct()

    def active(self):
        return self.filter(is_active=True)

    def published(self):
        return self.filter(is_active=True, is_published=True)


class CollegeAndUniversitiesManager(models.Manager):

    def get_queryset(self):
        return CollegeAndUniversitiesQuerySet(
            self.model,
            using=self._db
        )

    def search(self, query):
        return self.get_queryset().search(query)

    def active(self):
        return self.get_queryset().active()

    def published(self):
        return self.get_queryset().published()


class CollegeAndUniversities(models.Model):

    POST_CHOICES = [
        ('university', 'University'),
        ('college', 'College'),
        ('tvet', 'TVET College'),
        ('technical', 'Technical Institution'),
        ('other', 'Other Institution'),
    ]

    SOURCE_CHOICES = [
        ('manual', 'Manually Added'),
        ('external', 'External Website'),
        ('official', 'Official Institution Website'),
        ('directory', 'Education Directory'),
        ('feed', 'Authorised Data Feed'),
    ]

    # Institution information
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
        upload_to="college_pictures/%Y/%m/%d/",
        default="default.png",
        null=True,
        blank=True
    )

    posted_as = models.CharField(
        choices=POST_CHOICES,
        max_length=20,
        default='college'
    )

    # Institution classification
    category = models.CharField(
        max_length=200,
        blank=True,
        default=""
    )

    # Location details
    address = models.CharField(
        max_length=500,
        blank=True,
        default=""
    )

    city = models.CharField(
        max_length=150,
        blank=True,
        default=""
    )

    province = models.CharField(
        max_length=150,
        blank=True,
        default=""
    )

    country = models.CharField(
        max_length=150,
        blank=True,
        default="South Africa"
    )

    # Contact information
    email = models.EmailField(
        blank=True,
        default=""
    )

    phone = models.CharField(
        max_length=50,
        blank=True,
        default=""
    )

    # External source tracking
    source_name = models.CharField(
        max_length=150,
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
        max_length=150,
        blank=True,
        default=""
    )

    # Synchronisation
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

    # Timestamps
    updated_date = models.DateTimeField(
        auto_now=True
    )

    upload_time = models.DateTimeField(
        auto_now_add=True
    )

    objects = CollegeAndUniversitiesManager()

    class Meta:
        ordering = ['title']
        indexes = [
            models.Index(fields=['posted_as']),
            models.Index(fields=['category']),
            models.Index(fields=['city']),
            models.Index(fields=['province']),
            models.Index(fields=['country']),
            models.Index(fields=['is_active', 'is_published']),
            models.Index(fields=['source_type']),
        ]

    def __str__(self):
        return self.title or f"Institution #{self.pk}"

    def get_picture(self):
        try:
            if self.picture:
                return self.picture.url
        except (ValueError, OSError):
            pass

        return settings.MEDIA_URL + "default.png"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)

        # Some cloud storage backends do not provide a local file path.
        try:
            if self.picture and self.picture.name != "default.png":
                image = Image.open(self.picture.path)

                if image.height > 300 or image.width > 300:
                    image.thumbnail((300, 300))
                    image.save(self.picture.path)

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
    def is_imported(self):
        return self.source_type != 'manual'

    def mark_synced(self):
        self.last_synced = timezone.now()
        self.save(update_fields=['last_synced', 'updated_date'])
