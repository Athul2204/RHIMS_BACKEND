"""
Midnight job (Stage 6A, D11/D26/H7): close every finished day's interim bill (OPEN -> DRAFT) so the pharmacist can review
and issue it. The day splits at 00:00 hospital time (settings.TIME_ZONE).

Idempotent (running twice never creates or changes anything twice) and catches up EVERY day missed since the last run.
Records its last-run time and raises an in-app alert if a bill fails. Run from cron next to the other nightly jobs:

    15 0 * * *  cd /path/to/rhimsbackend && python manage.py generate_interim_bills >> /var/log/rhims_interim.log 2>&1

Running it more often (e.g. hourly) is safe.
"""
from django.core.management.base import BaseCommand, CommandError

from pharmacist import stay_billing


class Command(BaseCommand):
    help = "Draft the daily interim bill of every finished stay day (catches up missed days)."

    def handle(self, *args, **options):
        try:
            result = stay_billing.run_interim_job()
        except Exception as exc:                 # noqa: BLE001 — the job could not run at all: leave a trace, fail loudly for cron
            try:
                stay_billing.record_job_failure(f"Job crashed: {type(exc).__name__}: {exc}")
            except Exception:                    # noqa: BLE001
                pass
            raise CommandError(f"generate_interim_bills failed: {exc}")
        line = f"generate_interim_bills: {result['summary']}"
        if result['failed']:
            raise CommandError(line)
        self.stdout.write(self.style.SUCCESS(line))
