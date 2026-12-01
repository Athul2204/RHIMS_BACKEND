"""
Nightly reconciliation (Stage 9). Run it from cron AFTER the other three nightly jobs, e.g.

    30 0 * * *  cd /path/to/rhimsbackend && python manage.py run_daily_reconciliation >> /var/log/rhims_reconcile.log 2>&1

For every branch it runs the STOCK, PAYMENTS and DATA reconciliations and records each as a ReconciliationRun. One failing branch never
stops the others. Idempotent: running it again only adds more run records (and never repeats an alert raised in the last 6 hours).
Exits non-zero when anything mismatches or fails, so cron logs it; the pharmacist and manager also get an in-app alert.
"""
from django.core.management.base import BaseCommand, CommandError

from administration.models import Branch
from pharmacist import reconciliation as rec


class Command(BaseCommand):
    help = "Run the stock, payments and data reconciliations for every branch and record the result (exit code 1 on mismatch or failure)."

    def add_arguments(self, parser):
        parser.add_argument('--branch', type=int, help='Only this branch id (default: every branch)')

    def handle(self, *args, **opts):
        branches = Branch.objects.all().order_by('pk')
        if opts.get('branch'):
            branches = branches.filter(pk=opts['branch'])
        bad = 0
        for branch in branches:
            try:
                runs = rec.run_branch(branch, user=None, trigger='SCHEDULED')
            except Exception as exc:                                   # noqa: BLE001 — a bad branch must not stop the others
                bad += 1
                self.stderr.write(self.style.ERROR(f"[{branch.code}] reconciliation crashed: {type(exc).__name__}: {exc}"))
                try:
                    from clinical import safety
                    from clinical.models import SafetyEventKind
                    safety.record_event(branch, SafetyEventKind.RECON_JOB_FAILED,
                                        "Nightly reconciliation could not run for this branch. Check the nightly job.", 'danger')
                except Exception:                                      # noqa: BLE001
                    pass
                continue
            for run in runs:
                line = f"[{branch.code}] {run.kind}: {run.status} ({run.problem_count} problem(s))"
                if run.status == 'CLEAN':
                    self.stdout.write(line)
                else:
                    bad += 1
                    self.stdout.write(self.style.ERROR(line))
                    rec.raise_alert(run)
        if bad:
            raise CommandError(f"run_daily_reconciliation: {bad} run(s) found a mismatch or failed.")
        self.stdout.write(self.style.SUCCESS("run_daily_reconciliation: every branch CLEAN."))
