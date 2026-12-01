# doctor/services/stay_engine.py
"""
Stay engine (Stage 1) — start an Observation, admit as In-Patient, or
convert Observation -> IP, all from an existing OP Consultation.

Deliberately separate from ConsultationEngine (which is left untouched).

Every action runs in one transaction with the consultation row locked,
writes a ConsultationTimeline entry and an explicit AuditLog entry.
"""
from django.db import transaction
from django.utils import timezone

from administration.audit import log_audit
from administration.models import Branch
from doctor.models import (
    Consultation, ConsultationStatus, ConsultationTimeline,
    Stay, StayType, StayStatus,
)

_NUMBER_PREFIX = {StayType.OBSERVATION: "OBS", StayType.IP: "IP"}
_CLOSED_CONSULTATION_STATES = (ConsultationStatus.COMPLETED, ConsultationStatus.CANCELLED)


class StayError(Exception):
    """A rule violation with a message that is safe to show the user."""


def generate_stay_number(branch, stay_type):
    """
    Branch-scoped running number: OBS-0001, IP-0001 ... Must be called inside
    transaction.atomic(); the Branch row is locked so two simultaneous
    requests cannot receive the same number.
    """
    Branch.objects.select_for_update().get(pk=branch.pk)
    prefix = _NUMBER_PREFIX[stay_type]
    last = (
        Stay.objects.filter(branch=branch, stay_type=stay_type)
        .order_by("-stay_id").first()
    )
    n = 1
    if last and last.stay_number:
        try:
            n = int(last.stay_number.split("-")[-1]) + 1
        except ValueError:
            pass
    return f"{prefix}-{str(n).zfill(4)}"


def _clean_text(value, field, max_len=None, required=False):
    value = (value or "").strip()
    if required and not value:
        raise StayError(f"{field} is required.")
    if max_len and len(value) > max_len:
        raise StayError(f"{field} must be at most {max_len} characters.")
    return value


def _lock_startable_consultation(consultation_id):
    """Lock the consultation row and check every rule that applies to a NEW stay."""
    consultation = (
        Consultation.objects.select_for_update()
        .select_related("patient", "consultation_bill")
        .get(pk=consultation_id)
    )
    if consultation.status in _CLOSED_CONSULTATION_STATES:
        raise StayError("A completed or cancelled consultation cannot start a stay.")
    bill = consultation.consultation_bill
    if bill is None:
        raise StayError("This consultation has no consultation bill, so a stay cannot be started.")
    if bill.consultation_type == "HOME_VISIT":
        raise StayError("Home-visit consultations cannot start an Observation or In-Patient stay.")
    if Stay.objects.filter(consultation=consultation, status=StayStatus.ACTIVE).exists():
        raise StayError("This consultation already has an active stay.")
    if consultation.patient.branch_id is None:
        raise StayError("The patient has no branch, so a stay cannot be started.")
    return consultation


def _begin(consultation, stay_type, user, reason, room_bed, *, converted_from=None, event, description):
    branch = consultation.patient.branch
    previous_status = consultation.status
    stay = Stay.objects.create(
        branch=branch,
        stay_type=stay_type,
        stay_number=generate_stay_number(branch, stay_type),
        consultation=consultation,
        reason=reason,
        room_bed=room_bed,
        started_by=user,
        converted_from=converted_from,
    )
    consultation.status = (
        ConsultationStatus.UNDER_OBSERVATION if stay_type == StayType.OBSERVATION
        else ConsultationStatus.ADMITTED
    )
    consultation.save(update_fields=["status", "updated_at"])
    ConsultationTimeline.objects.create(
        consultation=consultation, actor=user, event=event,
        description=f"{description} ({stay.stay_number}). Reason: {reason}",
    )
    log_audit(
        user, "Doctor", "CREATE", stay,
        label=f"Stay {stay.stay_number}", branch=branch,
        extra=(f"Consultation #{consultation.pk} status {previous_status} -> {consultation.status}. "
               f"Reason: {reason}"
               + (f" Converted from {converted_from.stay_number}." if converted_from else "")),
    )
    return stay


def _initial_instructions(user, stay, instructions):
    """Task 5: the doctor may write nursing instructions while starting observation / admitting."""
    if instructions in (None, "", []):
        return
    from clinical import instructions as nursing_instructions
    nursing_instructions.create_initial(user, stay, instructions)


def start_observation(consultation_id, user, reason, room_bed="", instructions=None):
    reason = _clean_text(reason, "Reason", required=True)
    room_bed = _clean_text(room_bed, "Room/bed", max_len=100)
    with transaction.atomic():
        consultation = _lock_startable_consultation(consultation_id)
        stay = _begin(
            consultation, StayType.OBSERVATION, user, reason, room_bed,
            event="OBSERVATION_STARTED", description="Patient put under observation",
        )
        _initial_instructions(user, stay, instructions)
        return stay


def admit(consultation_id, user, reason, room_bed="", instructions=None):
    reason = _clean_text(reason, "Reason", required=True)
    room_bed = _clean_text(room_bed, "Room/bed", max_len=100)
    with transaction.atomic():
        consultation = _lock_startable_consultation(consultation_id)
        stay = _begin(
            consultation, StayType.IP, user, reason, room_bed,
            event="ADMITTED", description="Patient admitted as in-patient",
        )
        _initial_instructions(user, stay, instructions)
        return stay


def convert_to_ip(stay_id, user, reason="", room_bed=None):
    """Close an ACTIVE Observation stay as CONVERTED and open an IP stay on the same consultation."""
    reason = _clean_text(reason, "Reason")
    if room_bed is not None:
        room_bed = _clean_text(room_bed, "Room/bed", max_len=100)
    with transaction.atomic():
        old = Stay.objects.select_for_update().select_related("consultation").get(pk=stay_id)
        if old.status != StayStatus.ACTIVE:
            raise StayError("Only an active stay can be converted.")
        if old.stay_type != StayType.OBSERVATION:
            raise StayError("Only an Observation stay can be converted to In-Patient.")
        consultation = (
            Consultation.objects.select_for_update()
            .select_related("patient").get(pk=old.consultation_id)
        )
        if consultation.status in _CLOSED_CONSULTATION_STATES:
            raise StayError("A completed or cancelled consultation cannot be converted.")

        old.status = StayStatus.CONVERTED
        old.ended_at = timezone.now()
        old.save(update_fields=["status", "ended_at", "updated_at"])   # also clears active_key

        new = _begin(
            consultation, StayType.IP, user,
            reason or old.reason,
            old.room_bed if room_bed is None else room_bed,
            converted_from=old,
            event="CONVERTED_TO_IP",
            description=f"Observation {old.stay_number} converted to in-patient",
        )
        from clinical import instructions as nursing_instructions      # Task 5: open instructions carry over
        nursing_instructions.copy_open_to_stay(old, new, user)
        return new
