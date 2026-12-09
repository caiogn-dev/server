from django.apps import AppConfig


class EntregasConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.entregas'
    verbose_name = 'Entregas'

    def ready(self):
        import contextlib
        with contextlib.suppress(ImportError):
            from apps.entregas import signals  # noqa: F401
