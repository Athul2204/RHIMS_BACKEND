# doctor/services/consultation_status.py
"""
Task 1: the ONE place that decides whether the lab may change a consultation's status.

The lab moves an ordinary outpatient consultation through
STARTED -> LAB_REQUESTED -> WAITING_FOR_LAB -> LAB_COMPLETED. It must never touch a
consultation whose status is owned by something else: a stay (UNDER_OBSERVATION / ADMITTED),
a discharge in progress, or a finished consultation (COMPLETED / CANCELLED).
"""
from doctor.models import ConsultationStatus, Stay, StayStatus

# Statuses the lab must leave alone.
LAB_PROTECTED_STATUSES = (
    ConsultationStatus.UNDER_OBSERVATION,
    ConsultationStatus.ADMITTED,
    ConsultationStatus.DISCHARGE_INITIATED,
    ConsultationStatus.COMPLETED,
    ConsultationStatus.CANCELLED,
)

LAB_TARGET_STATUSES = (
    ConsultationStatus.LAB_REQUESTED,
    ConsultationStatus.WAITING_FOR_LAB,
    ConsultationStatus.LAB_COMPLETED,
)


def lab_may_change_status(consultation):
    """True only for a normal outpatient visit with no active stay."""
    if consultation is None or consultation.status in LAB_PROTECTED_STATUSES:
        return False
    # Belt and braces: a damaged row may carry a lab status while a stay is still active.
    return not Stay.objects.filter(consultation=consultation, status=StayStatus.ACTIVE).exists()


def apply_lab_status(consultation, target, *, only_from=None):
    """
    Move the consultation to `target` if the lab is allowed to. Returns True if the row changed.
    `only_from` (optional iterable) limits the move to consultations currently in one of those statuses.
    """
    if target not in LAB_TARGET_STATUSES:
        raise ValueError(f"{target} is not a lab status.")
    if not lab_may_change_status(consultation):
        return False
    if only_from is not None and consultation.status not in only_from:
        return False
    if consultation.status == target:
        return False
    consultation.status = target
    consultation.save(update_fields=['status', 'updated_at'])
    return True


def lab_requests_all_delivered(consultation, *, exclude_request_id=None):
    from lab.models import LabRequestStatus
    qs = consultation.lab_requests.all()
    if exclude_request_id is not None:
        qs = qs.exclude(request_id=exclude_request_id)
    return all(r.status == LabRequestStatus.DELIVERED for r in qs)
