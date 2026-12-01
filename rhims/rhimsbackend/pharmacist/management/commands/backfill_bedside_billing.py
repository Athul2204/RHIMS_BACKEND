"""
Backfill stock deduction + bill lines for nurse task completions that were saved while
NURSE_ADMINISTRATION_BILLING_ENABLED was off (so they were marked Done but never billed / deducted).

    python manage.py backfill_bedside_billing                 # dry run: lists what would be billed
    python manage.py backfill_bedside_billing --apply         # bills them
    python manage.py backfill_bedside_billing --apply --consultation 14 --branch 1 --since 2026-11-01

Safe to re-run: a completion that already has a bill line is skipped. Each completion is processed in its own
transaction, so one stock shortage does not block the rest (it is reported and left for the next run).
"""
from datetime import datetime

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from clinical.models import OrderKind, TaskCompletion, TaskStatus
from pharmacist import bedside


class Command(BaseCommand):
    help = "Bill + deduct stock for DONE medicine/procedure completions that have no bill line (done while billing was off)."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Actually deduct stock and create bill lines (default: dry run).')
        parser.add_argument('--branch', type=int)
        parser.add_argument('--consultation', type=int)
        parser.add_argument('--since', help='Only completions on/after this date (YYYY-MM-DD).')

    def handle(self, *args, **opts):
        qs = TaskCompletion.objects.filter(outcome=TaskStatus.DONE, voided=False,
                                           task__order__kind__in=[OrderKind.MEDICINE, OrderKind.PROCEDURE])
        qs = qs.filter(administered_lines__isnull=True, procedure_line__isnull=True)
        # a medicine dose taken from an already-open container legitimately has no line
        qs = qs.filter(container_dose__isnull=True)
        if opts.get('branch'):
            qs = qs.filter(task__order__branch_id=opts['branch'])
        if opts.get('consultation'):
            qs = qs.filter(task__order__consultation_id=opts['consultation'])
        if opts.get('since'):
            since = timezone.make_aware(datetime.strptime(opts['since'], '%Y-%m-%d'))
            qs = qs.filter(done_at__gte=since)
        qs = qs.select_related('task__order__consultation__patient', 'done_by').order_by('completion_id').distinct()

        todo = list(qs)
        if not todo:
            self.stdout.write(self.style.SUCCESS("Nothing to backfill."))
            return
        billed = failed = 0
        for c in todo:
            o = c.task.order
            who = f"{o.consultation.patient.first_name} {o.consultation.patient.last_name}"
            label = f"completion #{c.pk}: {o.title} for {who} (consultation #{o.consultation_id}, {c.done_at:%Y-%m-%d %H:%M})"
            if not opts['apply']:
                self.stdout.write(f"WOULD BILL  {label}")
                continue
            try:
                with transaction.atomic():
                    bedside.bill_completion(c)
                billed += 1
                self.stdout.write(self.style.SUCCESS(f"BILLED      {label}"))
            except Exception as exc:                       # stock shortage etc. — leave for a later run
                failed += 1
                self.stdout.write(self.style.ERROR(f"FAILED      {label}: {exc}"))
        if opts['apply']:
            self.stdout.write(f"Done. billed={billed} failed={failed}")
        else:
            self.stdout.write(f"{len(todo)} completion(s) would be billed. Re-run with --apply.")
