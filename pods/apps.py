from django.apps import AppConfig
from django.conf import settings
from django.db.backends.signals import connection_created
from django.db.models.signals import post_save
from django.dispatch import receiver


class PodsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "pods"
    verbose_name = "CI Pod Resource Dashboard"


@receiver(connection_created)
def configure_sqlite_connection(sender, connection, **kwargs):
    """Make SQLite more tolerant of the web + watcher/collector processes."""
    if connection.vendor != "sqlite":
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA busy_timeout=30000;")
    except Exception:
        # PRAGMA is an optimization; do not prevent the service from starting.
        pass


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def ensure_user_profile(sender, instance, created, **kwargs):
    if not created:
        return
    from .models import UserProfile

    UserProfile.objects.get_or_create(user=instance)
