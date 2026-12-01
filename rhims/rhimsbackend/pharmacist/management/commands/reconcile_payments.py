from django.core.management.base import BaseCommand, CommandError

from administration.models import Branch
from pharmacist import payments


class Command(BaseCommand):
    help = ("Stage 6B: check the payment ledger against bill payment states, refunds and stay-account deposits (read-only). "
            "Without --branch it checks every branch (an operator command, not an API); with --branch it checks one.")

    def add_arguments(self, parser):
        parser.add_argument('--branch', help="Branch id or code. Default: all branches.")

    def handle(self, *args, **opts):
        branch = None
        if opts.get('branch'):
            ref = str(opts['branch'])
            qs = Branch.objects.filter(pk=int(ref)) if ref.isdigit() else Branch.objects.filter(code=ref)
            branch = qs.first()
            if branch is None:
                raise CommandError(f"No branch '{ref}'.")
        problems = payments.reconcile(branch)
        if not problems:
            self.stdout.write("Payment ledger is consistent.")
            return
        for p in problems:
            self.stdout.write(self.style.ERROR(str(p)))
        raise CommandError(f"{len(problems)} problem(s) found.")
