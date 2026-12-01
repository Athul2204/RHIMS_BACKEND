"""
Task 1 repair: put back the status of consultations whose stay status was overwritten by a lab update.

A consultation with an ACTIVE stay must read UNDER_OBSERVATION (observation stay) or ADMITTED (IP stay),
or DISCHARGE_INITIATED while a discharge request is open. Rows that show a lab status instead
(LAB_REQUESTED / WAITING_FOR_LAB / LAB_COMPLETED) or STARTED / FOLLOWUP_REQUIRED are repaired.
COMPLETED / CANCELLED rows are never touched.

    python manage.py repair_stay_status --dry-run
    python manage.py repair_stay_status
    python manage.py repair_stay_status --consultation 9
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from administration.audit import log_audit
from doctor.models import (
    ConsultationStatus, ConsultationTimeline, DischargeRequest, Stay, StayStatus, StayType,
)

DAMAGED = (
    ConsultationStatus.STARTED, ConsultationStatus.LAB_REQUESTED, ConsultationStatus.WAITING_FOR_LAB,
    ConsultationStatus.LAB_COMPLETED, ConsultationStatus.FOLLOWUP_REQUIRED,
)


def expected_status(stay):
    if DischargeRequest.objects.filter(stay=stay, status='INITIATED').exists():
        return ConsultationStatus.DISCHARGE_INITIATED
    return ConsultationStatus.UNDER_OBSERVATION if stay.stay_type == StayType.OBSERVATION else ConsultationStatus.ADMITTED


class Command(BaseCommand):
    help = "Repair consultations with an active stay whose status was overwritten by a lab update."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show what would change; write nothing.")
        parser.add_argument("--consultation", type=int, help="Only this consultation id.")

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        stays = Stay.objects.filter(status=StayStatus.ACTIVE, consultation__status__in=DAMAGED).select_related("consultation")
        if opts.get("consultation"):
            stays = stays.filter(consultation_id=opts["consultation"])
        changed = 0
        for stay in stays.order_by("stay_id"):
            cons = stay.consultation
            target = expected_status(stay)
            line = f"Consultation #{cons.pk} ({stay.stay_number}): {cons.status} -> {target}"
            if dry:
                self.stdout.write(f"[dry-run] {line}")
                changed += 1
                continue
            with transaction.atomic():
                cons.refresh_from_db()
                if cons.status not in DAMAGED:
                    continue
                before = cons.status
                cons.status = target
                cons.save(update_fields=["status", "updated_at"])
                ConsultationTimeline.objects.create(
                    consultation=cons, actor=None, event="STATUS_CHANGED",
                    description=f"Status repaired from {before} to {target} (stay {stay.stay_number}).",
                )
                log_audit(None, "Doctor", "UPDATE", cons, label=f"Consultation #{cons.pk}",
                          branch=stay.branch, extra=f"repair_stay_status: {before} -> {target}")
            self.stdout.write(line)
            changed += 1
        verb = "would repair" if dry else "repaired"
        self.stdout.write(self.style.SUCCESS(f"{verb} {changed} consultation(s)."))
