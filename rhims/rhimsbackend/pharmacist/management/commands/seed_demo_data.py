from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from reception.models import Patient


class Command(BaseCommand):
    help = ("Stage 9: build a small demo data set through the real services (one branch, a user per role, priced stock, an OP visit, a stay with "
            "interim bills, a partial payment, a refund and a change due). Refuses unless DEBUG is on or --staging is given, and refuses on a "
            "database that already has patients unless --force is also given. NEVER run this on production.")

    def add_arguments(self, parser):
        parser.add_argument('--staging', action='store_true', help='Allow running with DEBUG off (a staging copy only).')
        parser.add_argument('--force', action='store_true', help='Allow running although patients already exist.')
        parser.add_argument('--code', default='DEMO', help='Branch code to create (default DEMO).')

    def handle(self, *args, **opts):
        if not (settings.DEBUG or opts['staging']):
            raise CommandError("Refusing to seed: DEBUG is off. Pass --staging only on a staging copy of the database.")
        if Patient.objects.exists() and not opts['force']:
            raise CommandError("Refusing to seed: the patient table is not empty. Pass --force if you really mean it (staging only).")
        from administration.models import Branch
        if Branch.objects.filter(code=opts['code']).exists():
            raise CommandError(f"A branch with code {opts['code']} already exists; choose another with --code.")
        from pharmacist import demo_seed
        with transaction.atomic():
            try:
                out = demo_seed.seed(log=lambda m: self.stdout.write(f"  {m}"), code=opts['code'])
            except demo_seed.SeedError as exc:
                raise CommandError(str(exc))
        self.stdout.write(self.style.SUCCESS(f"Demo data created in branch {out['branch'].code}. Password for every demo user: {out['password']}"))
        for role, username in out['users'].items():
            self.stdout.write(f"  {role:15s} {username}")
