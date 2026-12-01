"""
Nightly job (Stage 5B, D26/H7): add the daily nursing-care line for every ACTIVE stay.

Idempotent and catches up every day missed since the last run (a day that already has a line — even a voided one —
is never created again). Records its last-run time and raises an in-app alert if a stay fails. Run it from cron
next to extend_order_tasks, e.g.

    10 0 * * *  cd /path/to/rhimsbackend && python manage.py generate_daily_nursing_charges >> /var/log/rhims_nursing.log 2>&1

Running it more often (e.g. hourly) is safe.
"""
from django.core.management.base import BaseCommand, CommandError

from clinical import service_charges


class Command(BaseCommand):
    help = "Create the daily nursing-care line for every active stay (catches up missed days)."

    def handle(self, *args, **options):
        try:
            result = service_charges.run_daily_nursing_job()
        except Exception as exc:                 # noqa: BLE001 — the job could not run at all: leave a trace and fail loudly for cron
            try:
                service_charges.record_job_failure(f"Job crashed: {type(exc).__name__}: {exc}")
            except Exception:                    # noqa: BLE001
                pass
            raise CommandError(f"generate_daily_nursing_charges failed: {exc}")
        line = f"generate_daily_nursing_charges: {result['summary']}"
        if result['failed']:
            raise CommandError(line)
        self.stdout.write(self.style.SUCCESS(line))
