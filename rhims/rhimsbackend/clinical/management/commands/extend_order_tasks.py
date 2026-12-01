"""
Nightly job (D23/D26): top up the rolling 24-hour task horizon for every ACTIVE order.
Idempotent and catches up any missed days. No scheduler exists in this project, so run it from cron, e.g.

    5 0 * * *  cd /path/to/rhimsbackend && python manage.py extend_order_tasks >> /var/log/rhims_tasks.log 2>&1

Running it more often (e.g. hourly) is safe.
"""
from django.core.management.base import BaseCommand

from clinical.services import extend_all_tasks


class Command(BaseCommand):
    help = "Extend the rolling task horizon for all active clinical orders."

    def handle(self, *args, **options):
        created = extend_all_tasks()
        self.stdout.write(self.style.SUCCESS(f"extend_order_tasks: {created} task(s) created/re-opened."))
