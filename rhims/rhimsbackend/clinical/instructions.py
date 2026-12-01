# clinical/instructions.py — Task 5: manual nursing instructions.
"""
RULES
  * The doctor writes an instruction for an ACTIVE stay (when starting observation / admitting, or later). Free text.
  * The doctor can edit or close it. A nurse can only ADD ENTRIES (time + text), and only while the instruction is OPEN
    and its stay is ACTIVE. Nobody else writes here.
  * No timers, no tasks, no overdue alerts, nothing blocks anything else.
  * Converting observation -> in-patient copies the OPEN instructions onto the new stay (the old stay keeps its own,
    now read-only). Discharge does NOT close instructions. A finished stay (not ACTIVE) is read-only.
"""
from django.db import transaction

from administration.audit import log_audit
from authentication.permissions import _get_role
from clinical.models import InstructionStatus, NursingInstruction, NursingInstructionEntry
from clinical.services import ClinicalError, _now, _parse_dt, _text
from doctor.models import StayStatus

MAX_TEXT = 1000
MAX_ENTRY = 1000
FUTURE_SLACK_SECONDS = 300


def _require_doctor(user):
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can do this.", 'forbidden', 403)


def _require_active_stay(stay):
    if stay.status != StayStatus.ACTIVE:
        raise ClinicalError("This stay is finished, so its nursing instructions are read-only.", 'stay_finished', 409)


def _audit(user, action, obj, extra, branch):
    log_audit(user, 'Clinical', action, obj, label=f"Nursing instruction #{obj.pk}", extra=extra, branch=branch)


@transaction.atomic
def create_instruction(user, stay, text):
    _require_doctor(user)
    _require_active_stay(stay)
    text = _text(text, 'text', MAX_TEXT, required=True)
    ins = NursingInstruction.objects.create(
        branch=stay.branch, consultation_id=stay.consultation_id, stay=stay, text=text, created_by=user)
    _audit(user, 'CREATE', ins, f"{stay.stay_number}: {text[:200]}", stay.branch)
    return ins


@transaction.atomic
def update_instruction(user, instruction, text):
    _require_doctor(user)
    instruction = NursingInstruction.objects.select_for_update().select_related('stay').get(pk=instruction.pk)
    _require_active_stay(instruction.stay)
    if instruction.status != InstructionStatus.OPEN:
        raise ClinicalError("A closed instruction cannot be edited.", 'instruction_closed', 409)
    text = _text(text, 'text', MAX_TEXT, required=True)
    old = instruction.text
    instruction.text, instruction.updated_by = text, user
    instruction.save(update_fields=['text', 'updated_by', 'updated_at'])
    _audit(user, 'UPDATE', instruction, f"Edited: '{old[:100]}' -> '{text[:100]}'", instruction.branch)
    return instruction


@transaction.atomic
def close_instruction(user, instruction):
    _require_doctor(user)
    instruction = NursingInstruction.objects.select_for_update().select_related('stay').get(pk=instruction.pk)
    _require_active_stay(instruction.stay)
    if instruction.status == InstructionStatus.CLOSED:
        raise ClinicalError("This instruction is already closed.", 'instruction_closed', 409)
    instruction.status, instruction.closed_by, instruction.closed_at = InstructionStatus.CLOSED, user, _now()
    instruction.save(update_fields=['status', 'closed_by', 'closed_at', 'updated_at'])
    _audit(user, 'UPDATE', instruction, "Closed", instruction.branch)
    return instruction


@transaction.atomic
def add_entry(user, instruction, text, noted_at=None, client_key=None):
    """Nurse only. Returns (entry, created)."""
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can add entries to a nursing instruction.", 'forbidden', 403)
    key = _text(client_key, 'client_key', 64) or None
    if key:
        prior = NursingInstructionEntry.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    instruction = NursingInstruction.objects.select_for_update().select_related('stay').get(pk=instruction.pk)
    _require_active_stay(instruction.stay)
    if instruction.status != InstructionStatus.OPEN:
        raise ClinicalError("This instruction is closed; entries can no longer be added.", 'instruction_closed', 409)
    text = _text(text, 'text', MAX_ENTRY, required=True)
    when = _parse_dt(noted_at, 'noted_at') if noted_at else None
    if when is not None and (when - _now()).total_seconds() > FUTURE_SLACK_SECONDS:
        raise ClinicalError("The time cannot be in the future.")
    entry = NursingInstructionEntry.objects.create(
        instruction=instruction, text=text, noted_at=when or _now(), recorded_by=user, client_key=key)
    return entry, True


def copy_open_to_stay(old_stay, new_stay, user):
    """Observation -> in-patient: the open instructions continue on the new stay. Returns the copies."""
    copies = []
    for ins in NursingInstruction.objects.filter(stay=old_stay, status=InstructionStatus.OPEN).order_by('instruction_id'):
        copy = NursingInstruction.objects.create(
            branch=new_stay.branch, consultation_id=new_stay.consultation_id, stay=new_stay,
            text=ins.text, created_by=ins.created_by, copied_from=ins)
        _audit(user, 'CREATE', copy, f"Copied from #{ins.pk} when {old_stay.stay_number} became {new_stay.stay_number}", new_stay.branch)
        copies.append(copy)
    return copies


def create_initial(user, stay, instructions):
    """Instructions written while starting observation / admitting: a string or a list of strings."""
    if instructions in (None, '', []):
        return []
    if isinstance(instructions, str):
        instructions = [instructions]
    out = []
    for t in instructions:
        if str(t or '').strip():
            out.append(create_instruction(user, stay, t))
    return out


def instruction_dict(ins, with_entries=True):
    from clinical.presenters import _name
    stay_active = ins.stay.status == StayStatus.ACTIVE
    d = {
        'instruction_id': ins.instruction_id, 'stay_id': ins.stay_id, 'stay_number': ins.stay.stay_number,
        'text': ins.text, 'status': ins.status, 'created_by_name': _name(ins.created_by), 'created_at': ins.created_at,
        'updated_at': ins.updated_at, 'closed_at': ins.closed_at, 'closed_by_name': _name(ins.closed_by),
        'copied_from': ins.copied_from_id,
        'stay_active': stay_active,
        'read_only': (not stay_active),                                  # a finished stay is read-only
        'can_add_entries': stay_active and ins.status == InstructionStatus.OPEN,
    }
    if with_entries:
        d['entries'] = [{'entry_id': e.entry_id, 'noted_at': e.noted_at, 'text': e.text,
                         'recorded_by_name': _name(e.recorded_by)} for e in ins.entries.all()]
    return d


def instructions_for_consultation(consultation):
    qs = (NursingInstruction.objects.filter(consultation=consultation)
          .select_related('stay', 'created_by', 'closed_by').prefetch_related('entries__recorded_by').order_by('-stay_id', 'instruction_id'))
    return [instruction_dict(i) for i in qs]
