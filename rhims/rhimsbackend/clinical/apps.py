from django.apps import AppConfig


class ClinicalConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'clinical'

    def ready(self):
        from clinical import signals  # noqa: F401  (registers the stock-added -> resolve-shortage receivers)
