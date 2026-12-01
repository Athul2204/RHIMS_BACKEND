from django.core.management.base import BaseCommand

from administration.models import Branch
from pharmacist import data_checks


class Command(BaseCommand):
    help = ("Stage 9: read-only data integrity checks (unpriced sources, stock invariants, paid amounts, and the stock / payments / credit "
            "reconciles). Prints CLEAN or every problem. Exit code 1 when anything is found. Safe to run any time; changes nothing.")

    def add_arguments(self, parser):
        parser.add_argument('--branch', type=int, help='Branch id (default: every branch)')

    def handle(self, *args, **opts):
        branch = Branch.objects.filter(pk=opts['branch']).first() if opts.get('branch') else None
        if opts.get('branch') and branch is None:
            self.stderr.write(self.style.ERROR(f"No branch with id {opts['branch']}."))
            raise SystemExit(2)
        results = data_checks.check_all(branch)
        total = data_checks.problem_count(results)
        for name, problems in results.items():
            if problems:
                self.stdout.write(self.style.ERROR(f"{name}: {len(problems)} problem(s)"))
                for p in problems:
                    self.stdout.write(self.style.ERROR(f"   [{p['code']}] {p['message']}"))
            else:
                self.stdout.write(f"{name}: CLEAN")
        if total:
            self.stdout.write(self.style.ERROR(f"{total} problem(s) found."))
            raise SystemExit(1)
        self.stdout.write(self.style.SUCCESS("CLEAN — every data check passed."))
