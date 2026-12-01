"""
Task 5: "instruction" orders no longer create nursing tasks (instructions are now written by the doctor and answered by
hand-entered nurse entries). This cancels the PENDING tasks that old instruction orders already created, so the nurse's
task list stops showing them. Done / held / missed / refused tasks are history and are never touched.

    python manage.py retire_instruction_tasks --dry-run
    python manage.py retire_instruction_tasks
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from clinical.models import OrderKind, Task, TaskStatus

REASON = "Instruction orders no longer create tasks"


class Command(BaseCommand):
    help = "Cancel the pending tasks of old 'instruction' orders."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count only; write nothing.")

    def handle(self, *args, **opts):
        qs = Task.objects.filter(order__kind=OrderKind.INSTRUCTION, status=TaskStatus.PENDING)
        n = qs.count()
        if opts["dry_run"]:
            self.stdout.write(f"[dry-run] would cancel {n} pending instruction task(s).")
            return
        with transaction.atomic():
            qs.update(status=TaskStatus.CANCELLED, cancel_reason=REASON)
        self.stdout.write(self.style.SUCCESS(f"cancelled {n} pending instruction task(s)."))
