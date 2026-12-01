# clinical/presenters.py
"""
Explicit dict builders for API output. Deliberately NOT ModelSerializers with
auto fields: nothing price-like can leak to a nurse (R7) because no price field
is ever read here.
"""
from django.conf import settings
from django.utils import timezone
from datetime import timedelta

from collections import defaultdict

from clinical import allergy as allergy_rules
from clinical.availability import medicine_availability
from clinical.models import AllergyStatus, AssociatedItemKind, OrderKind, PatientAllergy, TaskStatus
from doctor.serializers import safe_get_patient_mrd, safe_get_patient_name


def _name(user):
    if not user:
        return ''
    return (user.get_full_name() or user.username).strip()


def task_state(task, now=None):
    now = now or timezone.now()
    if task.status != TaskStatus.PENDING:
        return task.status
    grace = timedelta(minutes=settings.NURSE_TASK_OVERDUE_GRACE_MINUTES)
    if task.due_at < now - grace:
        return 'OVERDUE'
    if task.due_at <= now + timedelta(minutes=60):
        return 'DUE'
    return 'UPCOMING'


def _associated_items_list(o, allergies=None, availability=None):
    """Associated medicines & supplies for a PROCEDURE order. Never includes any price-like keys (R7)."""
    if o.kind != OrderKind.PROCEDURE:
        return []
    items = list(o.associated_items.select_related('medicine', 'supply_item').all())
    if not items:
        return []
    med_ids = [a.medicine_id for a in items if a.kind == AssociatedItemKind.MEDICINE and a.medicine_id]
    avail = availability if availability is not None else (medicine_availability(med_ids) if med_ids else {})
    out = []
    for a in items:
        row = {
            'assoc_id': a.assoc_id,
            'kind': a.kind,
            'ordered_quantity': a.ordered_quantity,
            'instructions': a.instructions,
            'has_allergy_override': bool(a.allergy_override_reason),
            'allergy_override_reason': a.allergy_override_reason,
        }
        if a.kind == AssociatedItemKind.MEDICINE and a.medicine_id:
            av = avail.get(a.medicine_id, {})
            row.update({
                'medicine_id': a.medicine_id,
                'medicine_name': a.medicine.name,
                'medicine_strength': a.medicine.strength or '',
                'available_quantity': av.get('available_quantity', 0),
                'out_of_stock': av.get('out_of_stock', True),
            })
            if allergies is not None:
                matches = allergy_rules.match_medicine(a.medicine, allergies)
                covered = set(a.allergy_override_ids or [])
                row['allergy_matches'] = matches
                row['allergy_blocked'] = any(m['allergy_id'] not in covered for m in matches)
                row['allergy_overridden'] = bool(matches) and all(m['allergy_id'] in covered for m in matches)
        elif a.supply_item_id:
            row.update({
                'supply_item_id': a.supply_item_id,
                'supply_item_name': a.supply_item.name,
                'supply_unit': a.supply_item.unit,
                'available_quantity': a.supply_item.total_stock,
            })
        out.append(row)
    return out


def order_execution_history(o):
    """Each order's tasks, completions, actual consumption, nurse and time. Never includes prices (R7)."""
    from pharmacist.models import PharmacyBillAdministeredItem, SupplyUsageLog
    tasks_out = []
    for t in o.tasks.prefetch_related('completions__done_by').order_by('due_at', 'task_id'):
        comps_out = []
        for c in t.completions.all():
            adm = [
                {
                    'medicine_id': l.medicine_id,
                    'medicine_name': l.medicine.name,
                    'quantity': l.quantity,
                    'batch_number': l.batch.batch_number if l.batch_id else '',
                    'voided': l.voided,
                }
                for l in PharmacyBillAdministeredItem.objects.filter(task_completion=c).select_related('medicine', 'batch')
            ]
            sup = [
                {
                    'supply_item_id': l.supply_item_id,
                    'supply_item_name': l.supply_item.name,
                    'quantity': l.quantity_used,
                    'batch_number': l.batch.batch_number if l.batch_id else '',
                    'voided': l.voided,
                }
                for l in SupplyUsageLog.objects.filter(task_completion=c).select_related('supply_item', 'batch')
            ]
            comps_out.append({
                'completion_id': c.completion_id,
                'outcome': c.outcome,
                'done_by_name': _name(c.done_by),
                'done_at': c.done_at,
                'note': c.note,
                'voided': c.voided,
                'void_reason': c.void_reason,
                'consumed_medicines': adm,
                'consumed_supplies': sup,
            })
        tasks_out.append({
            'task_id': t.task_id,
            'due_at': t.due_at,
            'status': t.status,
            'completions': comps_out,
        })
    return {
        'order_id': o.order_id,
        'title': o.title,
        'kind': o.kind,
        'status': o.status,
        'tasks': tasks_out,
    }


def order_dict(o, availability=None, allergies=None):
    d = {
        'order_id': o.order_id, 'kind': o.kind, 'title': o.title, 'details': o.details,
        'consultation_id': o.consultation_id, 'stay_id': o.stay_id,
        'status': o.status, 'frequency': o.frequency, 'frequency_display': o.get_frequency_display(),
        'is_prn': o.is_prn, 'start_at': o.start_at, 'stop_at': o.stop_at, 'stop_reason': o.stop_reason,
        'ordered_by': o.ordered_by_id, 'ordered_by_name': _name(o.ordered_by), 'created_at': o.created_at,
        'is_nurse_added': o.is_nurse_added, 'needs_acknowledgement': o.is_nurse_added and not o.acknowledged_at,
        'acknowledged_by_name': _name(o.acknowledged_by), 'acknowledged_at': o.acknowledged_at,
        'medicine_id': o.medicine_id, 'dose_quantity': str(o.dose_quantity) if o.dose_quantity is not None else None,
        'route': o.route, 'meal_timing': o.meal_timing, 'prn_reason': o.prn_reason, 'prn_reason_other': o.prn_reason_other,
        'procedure_id': o.procedure_id, 'lab_test_ids': o.lab_test_ids, 'lab_group_ids': o.lab_group_ids,
        **_procedure_drug(o, availability),
        'vitals_thresholds': o.vitals_thresholds,
        'max_doses_per_day': o.max_doses_per_day,
        'has_allergy_override': bool(o.allergy_override_at),
        'allergy_override_reason': o.allergy_override_reason,
        'allergy_override_by_name': _name(o.allergy_override_by),
        'allergy_override_at': o.allergy_override_at,
        'associated_items': _associated_items_list(o, allergies=allergies, availability=availability),
    }
    if o.kind == OrderKind.MEDICINE and o.medicine_id:
        a = (availability or medicine_availability([o.medicine_id])).get(o.medicine_id, {})
        d['out_of_stock'] = a.get('out_of_stock', True)
        d['is_controlled'] = bool(o.medicine.is_controlled)
        if allergies is not None:           # Stage 2B: the patient's ACTIVE allergies, matched once for the whole list
            matches = allergy_rules.match_medicine(o.medicine, allergies)
            covered = set(o.allergy_override_ids or [])
            d['allergy_matches'] = matches
            d['allergy_blocked'] = any(m['allergy_id'] not in covered for m in matches)
            d['allergy_overridden'] = bool(matches) and all(m['allergy_id'] in covered for m in matches)
    return d


def prime_completion_locks(tasks, viewer):
    """Stage 9: work out 'is this completion locked by an issued bill' for ALL the viewer's own live completions in one go,
    so completion_dict() does not run three queries per completion. Output is unchanged; without priming it falls back to the old check."""
    from pharmacist import bedside
    mine = []
    for t in tasks:
        live = next((x for x in t.completions.all() if not x.voided), None)
        if live is not None and viewer is not None and live.done_by_id == viewer.pk:
            mine.append(live)
    locked = bedside.locked_completion_ids([c.pk for c in mine])
    for c in mine:
        c._locked = c.pk in locked


def completion_dict(c, viewer=None):
    from clinical.services import is_completion_locked

    def locked():
        cached = getattr(c, '_locked', None)
        return cached if cached is not None else is_completion_locked(c)
    return {
        'completion_id': c.completion_id, 'outcome': c.outcome, 'done_by_name': _name(c.done_by),
        'done_at': c.done_at, 'note': c.note, 'was_backdated': c.was_backdated,
        'can_undo': bool(viewer and not c.voided and c.done_by_id == viewer.pk and not locked()),
    }


def safety_map(tasks):
    """{task_id: allergy/controlled info} for the medicine tasks in a list — one allergy query for the whole list."""
    meds = [t for t in tasks if t.order.kind == OrderKind.MEDICINE and t.order.medicine_id]
    pids = {t.order.consultation.patient_id for t in meds}
    by_patient = defaultdict(list)
    if pids:
        for a in PatientAllergy.objects.filter(patient_id__in=pids, status=AllergyStatus.ACTIVE):
            by_patient[a.patient_id].append(a)
    out = {}
    for t in meds:
        matches = allergy_rules.match_medicine(t.order.medicine, by_patient.get(t.order.consultation.patient_id, []))
        covered = set(t.order.allergy_override_ids or [])
        out[t.task_id] = {
            'allergy_matches': matches,
            'allergy_blocked': any(m['allergy_id'] not in covered for m in matches),
            'allergy_overridden': bool(matches) and all(m['allergy_id'] in covered for m in matches),
            'override_reason': t.order.allergy_override_reason if matches else '',
            'is_controlled': bool(t.order.medicine.is_controlled),
        }
    return out


def allergy_dict(a):
    return {
        'allergy_id': a.allergy_id, 'patient_id': a.patient_id, 'substance': a.substance, 'medicine_id': a.medicine_id,
        'medicine_name': a.medicine.name if a.medicine_id else '', 'reaction': a.reaction, 'severity': a.severity,
        'status': a.status, 'note': a.note, 'recorded_by_name': _name(a.recorded_by), 'recorded_by_role': a.recorded_by_role,
        'recorded_at': a.recorded_at, 'deactivated_by_name': _name(a.deactivated_by), 'deactivated_at': a.deactivated_at,
        'deactivate_reason': a.deactivate_reason,
    }


def register_dict(e):
    return {
        'entry_id': e.entry_id, 'given_at': e.given_at, 'patient_name': safe_get_patient_name(e.patient),
        'patient_mrd': safe_get_patient_mrd(e.patient), 'consultation_id': e.consultation_id,
        'stay_number': e.stay.stay_number if e.stay_id else None, 'medicine_id': e.medicine_id, 'medicine_name': e.medicine_name,
        'batch_number': e.batch.batch_number if e.batch_id else '', 'dose_quantity': str(e.dose_quantity) if e.dose_quantity is not None else None,
        'given_by_name': _name(e.given_by), 'witness_name': _name(e.witness), 'wastage_note': e.wastage_note,
        'voided': e.voided, 'void_reason': e.void_reason, 'voided_at': e.voided_at,
    }


def _procedure_drug(o, availability=None):
    """The drug a PROCEDURE gives (e.g. one Pantop vial). The nurse screen shows it and offers its batches. Names only, never a price."""
    p = o.procedure if (o.kind == 'PROCEDURE' and o.procedure_id) else None
    if p is None or not p.medicine_id:
        return {'procedure_medicine_id': None, 'procedure_medicine_name': None, 'procedure_medicine_quantity': None,
                'procedure_medicine_available': None, 'procedure_medicine_out_of_stock': False}
    a = (availability or medicine_availability([p.medicine_id])).get(p.medicine_id, {})
    return {'procedure_medicine_id': p.medicine_id, 'procedure_medicine_name': p.medicine.name,
            'procedure_medicine_quantity': p.medicine_quantity,
            'procedure_medicine_available': a.get('available_quantity', 0),
            # out of stock = nothing usable, or fewer than one run of the procedure needs
            'procedure_medicine_out_of_stock': a.get('out_of_stock', True) or a.get('available_quantity', 0) < p.medicine_quantity}


def task_dict(t, viewer=None, availability=None, now=None, safety=None):
    o = t.order
    c = o.consultation
    stay = getattr(o, '_active_stay', None)
    live = next((x for x in t.completions.all() if not x.voided), None)
    d = {
        'task_id': t.task_id, 'due_at': t.due_at, 'status': t.status, 'state': task_state(t, now),
        'order_id': o.order_id, 'kind': o.kind, 'title': o.title, 'details': o.details,
        'dose_quantity': str(o.dose_quantity) if o.dose_quantity is not None else None,
        'route': o.route, 'meal_timing': o.meal_timing, 'is_prn': o.is_prn, 'is_nurse_added': o.is_nurse_added,
        'consultation_id': c.consultation_id, 'medicine_id': o.medicine_id, 'procedure_id': o.procedure_id,
        **_procedure_drug(o, availability),
        'patient_name': safe_get_patient_name(c.patient), 'patient_mrd': safe_get_patient_mrd(c.patient),
        'stay_number': stay.stay_number if stay else None, 'stay_type': stay.stay_type if stay else None,
        'room_bed': stay.room_bed if stay else '',
        'lab_request_id': t.lab_request_id,
        'cancel_reason': t.cancel_reason,
        'completion': completion_dict(live, viewer) if live else None,
        'associated_items': _associated_items_list(
            o,
            allergies=allergy_rules.active_allergies(c.patient) if o.kind == OrderKind.PROCEDURE else None,
            availability=availability,
        ),
    }
    if o.kind == OrderKind.MEDICINE and o.medicine_id:
        d['out_of_stock'] = (availability or {}).get(o.medicine_id, {}).get('out_of_stock', False)
        s = (safety or {}).get(t.task_id) or {}
        d['is_controlled'] = s.get('is_controlled', bool(o.medicine.is_controlled))
        d['allergy_matches'] = s.get('allergy_matches', [])
        d['allergy_blocked'] = s.get('allergy_blocked', False)
        d['allergy_overridden'] = s.get('allergy_overridden', False)
        d['override_reason'] = s.get('override_reason', '')
    return d


def vitals_dict(v):
    return {
        'reading_id': v.reading_id, 'bp_systolic': v.bp_systolic, 'bp_diastolic': v.bp_diastolic, 'pulse': v.pulse,
        'temperature': str(v.temperature) if v.temperature is not None else None, 'resp_rate': v.resp_rate,
        'spo2': v.spo2, 'blood_sugar': str(v.blood_sugar) if v.blood_sugar is not None else None,
        'pain_score': v.pain_score, 'abnormal': v.abnormal, 'abnormal_fields': v.abnormal_fields,
        'recorded_by_name': _name(v.recorded_by), 'recorded_at': v.recorded_at, 'task_id': v.task_id,
    }


def note_dict(n):
    return {'note_id': n.note_id, 'author_name': _name(n.author), 'author_role': n.author_role,
            'text': n.text, 'noted_at': n.noted_at}


def backdate_dict(a):
    return {'approval_id': a.approval_id, 'task_id': a.task_id, 'status': a.status, 'outcome': a.outcome,
            'requested_by_name': _name(a.requested_by), 'requested_done_at': a.requested_done_at,
            'reason': a.reason, 'decided_by_name': _name(a.decided_by), 'decision_note': a.decision_note,
            'order_title': a.task.order.title, 'created_at': a.created_at}
