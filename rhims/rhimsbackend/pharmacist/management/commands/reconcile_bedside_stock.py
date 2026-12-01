from django.core.management.base import BaseCommand

from administration.models import Branch
from pharmacist import bedside


class Command(BaseCommand):
    help = ("Stage 4: compare stock logs, bedside bill lines and nurse task completions and print every mismatch "
            "(deduction without a line, line without a deduction, orphan usage). Exit code 1 when anything is found.")

    def add_arguments(self, parser):
        parser.add_argument('--branch', type=int, help='Branch id (default: every branch)')

    def handle(self, *args, **opts):
        branch = Branch.objects.filter(pk=opts['branch']).first() if opts.get('branch') else None
        problems = bedside.reconcile(branch)
        if not problems:
            self.stdout.write(self.style.SUCCESS("Bedside stock is consistent: stock logs, bill lines and completions agree."))
            return
        for p in problems:
            self.stdout.write(self.style.ERROR(f"[{p['code']}] {p['message']}"))
        self.stdout.write(self.style.ERROR(f"{len(problems)} mismatch(es) found."))
        raise SystemExit(1)
