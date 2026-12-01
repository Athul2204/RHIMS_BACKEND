# clinical/exception_report.py — Stage 9 (H10): the manager's daily exception report. Read-only; no tables of its own.
"""
One list per category for ONE branch and ONE local day. Every row:
    {category, time, actor, original_actor, reference, reason, detail, amount}
`actor` is who did the exception; `original_actor` is who made the entry it concerns, only when that is a different person.

  backdated   approvals asked for, backdated completions without one, and late-entry bill lines
  voids       voided completions, bill lines, supply use, nursing-charge and doctor-visit lines
  refunds     cancellations, refund requests that never became a cancellation, and refund payments with no cancellation
  waivers     waiver requests (the decider is the actor once decided)
  credits     credit approvals (the decider is the actor once decided)
  nurse_procedures  procedures a nurse added to an order list
  allergy_overrides doctor overrides and doses given on an override
  controlled  every controlled-drug register entry (voided ones are marked)

Reasons come from the records themselves. Nothing here is emailed (D61) — it is read in the app or downloaded as CSV.
"""
import csv
import io
from datetime import datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone

CATEGORIES = (
    ('backdated', 'Backdated and late entries'),
    ('voids', 'Voids'),
    ('refunds', 'Refunds and cancellations'),
    ('waivers', 'Waivers'),
    ('credits', 'Credit approvals'),
    ('nurse_procedures', 'Nurse-added procedures'),
    ('allergy_overrides', 'Allergy overrides'),
    ('controlled', 'Controlled-drug entries'),
)
MAX_ROWS_PER_CATEGORY = 500
CSV_COLUMNS = ('category', 'time', 'actor', 'original_actor', 'reference', 'reason', 'detail', 'amount')


def day_bounds(day):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), tz)
    return start, start + timedelta(days=1)


def _u(user):
    if not user:
        return ''
    return (user.get_full_name() or user.username or '').strip()


def _other(actor, original):
    """The original actor only when it is a different person."""
    if original is None:
        return ''
    if actor is not None and original.pk == actor.pk:
        return ''
    return _u(original)


def _row(category, when, actor, original, reference, reason, detail='', amount=None):
    return {'category': category, 'time': when.isoformat() if when else None, 'actor': _u(actor), 'original_actor': _other(actor, original),
            'reference': reference or '', 'reason': (reason or '')[:500], 'detail': detail or '', 'amount': str(amount) if amount is not None else None}


def _original(obj, path):
    """Follow 'a__b' through already-selected relations; None when any link is empty."""
    for part in path.split('__'):
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def _patient_name(p):
    from doctor.serializers import safe_get_patient_name
    return safe_get_patient_name(p) if p is not None else ''


def _in(field, start, end):
    return Q(**{f'{field}__gte': start, f'{field}__lt': end})


# ───────────────────────── categories ─────────────────────────

def _backdated(branch, start, end):
    from clinical.models import BackdateApproval, TaskCompletion
    from pharmacist.models import PharmacyBillAdministeredItem, PharmacyBillProcedureItem, PharmacyBillSupplyItem
    rows = []
    for a in (BackdateApproval.objects.filter(_in('created_at', start, end), task__order__branch=branch)
              .select_related('requested_by', 'decided_by', 'task__order__consultation__patient')):
        ref = f"{_patient_name(a.task.order.consultation.patient)} · {a.task.order.title}"
        who = a.decided_by if a.status != 'PENDING' else a.requested_by
        rows.append(_row('backdated', a.decided_at or a.created_at, who, a.requested_by, ref, a.reason,
                         f"Backdated approval {a.status.lower()} — entry time {timezone.localtime(a.requested_done_at):%d %b %H:%M}" if a.requested_done_at else f"Backdated approval {a.status.lower()}"))
    for c in (TaskCompletion.objects.filter(_in('created_at', start, end), was_backdated=True, backdate_approval__isnull=True, task__order__branch=branch)
              .select_related('done_by', 'task__order__consultation__patient')):
        rows.append(_row('backdated', c.created_at, c.done_by, None, f"{_patient_name(c.task.order.consultation.patient)} · {c.task.order.title}",
                         c.timing_reason or c.note or 'Entered after the fact (no approval needed within the allowed window)',
                         f"Done at {timezone.localtime(c.done_at):%d %b %H:%M}"))
    for model, tfield, rel in ((PharmacyBillAdministeredItem, 'created_at', 'task_completion__done_by'), (PharmacyBillSupplyItem, 'created_at', 'usage_log__used_by'),
                               (PharmacyBillProcedureItem, 'given_at', 'task_completion__done_by')):
        for l in model.objects.filter(_in(tfield, start, end), is_late_entry=True, bill__branch=branch).select_related('bill', rel):
            rows.append(_row('backdated', getattr(l, tfield), _original(l, rel), None, f"{l.bill.patient_name or ''} · bill {l.bill.bill_number}",
                             f"Late entry for {l.late_for_date}" if l.late_for_date else 'Late entry', 'Billed line entered late', l.item_total))
    return rows


def _voids(branch, start, end):
    from clinical.models import DoctorVisitLog, NursingChargeLog, TaskCompletion
    from pharmacist.models import PharmacyBillAdministeredItem, PharmacyBillProcedureItem, PharmacyBillSupplyItem, SupplyUsageLog
    rows = []
    for c in (TaskCompletion.objects.filter(_in('voided_at', start, end), voided=True, task__order__branch=branch)
              .select_related('done_by', 'voided_by', 'task__order__consultation__patient')):
        rows.append(_row('voids', c.voided_at, c.voided_by, c.done_by, f"{_patient_name(c.task.order.consultation.patient)} · {c.task.order.title}", c.void_reason, 'Dose/task entry undone'))
    for model, label, rel in ((PharmacyBillAdministeredItem, 'Medicine line', 'task_completion__done_by'), (PharmacyBillProcedureItem, 'Procedure line', 'task_completion__done_by'),
                              (PharmacyBillSupplyItem, 'Supply line', 'usage_log__used_by')):
        for l in model.objects.filter(_in('voided_at', start, end), voided=True, bill__branch=branch).select_related('bill', 'voided_by', rel):
            rows.append(_row('voids', l.voided_at, l.voided_by, _original(l, rel), f"{l.bill.patient_name or ''} · bill {l.bill.bill_number}", l.void_reason,
                             f"{label} voided ({l.void_action or 'void'})", l.item_total))
    for l in (SupplyUsageLog.objects.filter(_in('voided_at', start, end), voided=True, supply_item__branch=branch)
              .select_related('voided_by', 'used_by', 'patient', 'supply_item')):
        rows.append(_row('voids', l.voided_at, l.voided_by, l.used_by, f"{_patient_name(l.patient)} · {l.supply_item.name}", l.void_reason, 'Supply use voided'))
    for model, label in ((NursingChargeLog, 'Nursing charge voided'), (DoctorVisitLog, 'Doctor visit voided')):
        for l in (model.objects.filter(_in('voided_at', start, end), voided=True, branch=branch)
                  .select_related('voided_by', 'recorded_by', 'consultation__patient', 'stay')):
            rows.append(_row('voids', l.voided_at, l.voided_by, l.recorded_by, f"{_patient_name(l.consultation.patient)} · {getattr(l.stay, 'stay_number', '')}", l.void_reason, label, l.line_total))
    return rows


def _refunds(branch, start, end):
    from pharmacist.models import Cancellation, Payment, RefundRequest
    rows = []
    cancelled = Cancellation.objects.filter(branch=branch).filter(_in('created_at', start, end)).select_related('bill', 'requested_by', 'approved_by')
    for c in cancelled:
        who = c.approved_by or c.requested_by
        rows.append(_row('refunds', c.created_at, who, c.requested_by, f"{c.bill.patient_name or ''} · bill {c.bill.bill_number}", c.reason,
                         f"Cancellation ({c.scope.lower()}); {'inside' if c.within_window else 'after'} the 5-minute window; refunded {c.amount_refunded}", c.amount_cancelled))
    for r in (RefundRequest.objects.filter(branch=branch, cancellation__isnull=True)
              .filter(Q(decided_at__gte=start, decided_at__lt=end) | Q(decided_at__isnull=True, requested_at__gte=start, requested_at__lt=end))
              .select_related('bill', 'requested_by', 'decided_by')):
        who = r.decided_by or r.requested_by
        rows.append(_row('refunds', r.decided_at or r.requested_at, who, r.requested_by, f"{r.bill.patient_name or ''} · bill {r.bill.bill_number}", r.reason,
                         f"Refund request {r.status.lower()}" + (f" — {r.decision_note}" if r.decision_note else ''), r.amount))
    linked = set(Cancellation.objects.filter(branch=branch, refund_payment__isnull=False).values_list('refund_payment_id', flat=True))
    for p in (Payment.objects.filter(branch=branch, kind='REFUND').filter(_in('collected_at', start, end)).exclude(pk__in=linked)
              .select_related('collected_by', 'bill', 'account')):
        ref = f"bill {p.bill.bill_number}" if p.bill_id else (f"deposit refund · account {p.account_id}" if p.account_id else 'refund')
        rows.append(_row('refunds', p.collected_at, p.collected_by, None, f"{ref} · receipt {p.receipt_number}", p.notes or 'Refund payment', f"Refund paid by {p.method}", p.amount))
    return rows


def _decided(model, branch, start, end, category, label, reference, related=()):
    qs = (model.objects.filter(branch=branch)
          .filter(Q(decided_at__gte=start, decided_at__lt=end) | Q(decided_at__isnull=True, requested_at__gte=start, requested_at__lt=end))
          .select_related('requested_by', 'decided_by', 'patient', *related))
    rows = []
    for r in qs:
        who = r.decided_by or r.requested_by
        rows.append(_row(category, r.decided_at or r.requested_at, who, r.requested_by, reference(r), r.reason,
                         f"{label} {r.status.lower()}" + (f" — {r.decision_note}" if r.decision_note else ''), r.amount))
    return rows


def _waivers(branch, start, end):
    from pharmacist.models import WaiverRequest
    return _decided(WaiverRequest, branch, start, end, 'waivers', 'Waiver',
                    lambda r: f"{_patient_name(r.patient)} · {getattr(r.stay, 'stay_number', '') if r.stay_id else ''}".strip(' ·'), related=('stay',))


def _credits(branch, start, end):
    from pharmacist.models import CreditRequest
    return _decided(CreditRequest, branch, start, end, 'credits', 'Credit', lambda r: f"{_patient_name(r.patient)} · responsible {r.responsible_name}")


def _nurse_procedures(branch, start, end):
    from clinical.models import Order, OrderKind
    rows = []
    for o in (Order.objects.filter(_in('created_at', start, end), branch=branch, is_nurse_added=True, kind=OrderKind.PROCEDURE)
              .select_related('ordered_by', 'acknowledged_by', 'consultation__patient')):
        ack = f"acknowledged by {_u(o.acknowledged_by)}" if o.acknowledged_by_id else 'not yet acknowledged by the doctor'
        rows.append(_row('nurse_procedures', o.created_at, o.ordered_by, None, f"{_patient_name(o.consultation.patient)} · {o.title}", o.details or 'Added by the nurse', ack))
    return rows


def _allergy_overrides(branch, start, end):
    from clinical.models import SafetyEvent, SafetyEventKind
    rows = []
    for e in (SafetyEvent.objects.filter(_in('created_at', start, end), branch=branch,
                                         kind__in=[SafetyEventKind.ALLERGY_OVERRIDE, SafetyEventKind.ALLERGY_OVERRIDE_USED])
              .select_related('actor', 'consultation__patient')):
        pat = _patient_name(e.consultation.patient) if e.consultation_id else ''
        rows.append(_row('allergy_overrides', e.created_at, e.actor, None, pat, e.message, 'Doctor override' if e.kind == SafetyEventKind.ALLERGY_OVERRIDE else 'Dose given on an override'))
    return rows


def _controlled(branch, start, end):
    from clinical.models import ControlledDrugRegister
    rows = []
    for r in (ControlledDrugRegister.objects.filter(_in('given_at', start, end), branch=branch).select_related('given_by', 'witness', 'patient')):
        detail = f"{r.dose_quantity or ''} given; witness {_u(r.witness) or 'none'}" + (f"; VOIDED — {r.void_reason}" if r.voided else '')
        rows.append(_row('controlled', r.given_at, r.given_by, None, f"{_patient_name(r.patient)} · {r.medicine_name}", r.wastage_note or ('Voided: ' + r.void_reason if r.voided else 'Controlled drug given'), detail))
    return rows


_BUILDERS = {'backdated': _backdated, 'voids': _voids, 'refunds': _refunds, 'waivers': _waivers, 'credits': _credits,
             'nurse_procedures': _nurse_procedures, 'allergy_overrides': _allergy_overrides, 'controlled': _controlled}


def build(branch, day):
    start, end = day_bounds(day)
    cats, counts = {}, {}
    for key, label in CATEGORIES:
        rows = _BUILDERS[key](branch, start, end)
        rows.sort(key=lambda r: r['time'] or '')
        counts[key] = len(rows)
        cats[key] = {'label': label, 'count': len(rows), 'rows': rows[:MAX_ROWS_PER_CATEGORY], 'truncated': len(rows) > MAX_ROWS_PER_CATEGORY}
    return {'date': day.isoformat(), 'branch': branch.pk, 'counts': counts, 'total': sum(counts.values()), 'categories': cats}


# ───────────────────────── CSV ─────────────────────────

def _safe_cell(v):
    """A spreadsheet treats a cell that starts with = + - @ as a formula; patient-typed text must not run as one."""
    s = '' if v is None else str(v)
    return "'" + s if s[:1] in ('=', '+', '-', '@', '\t', '\r') else s


def to_csv(report):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(CSV_COLUMNS)
    for key, _ in CATEGORIES:
        for r in report['categories'][key]['rows']:
            w.writerow([_safe_cell(report['categories'][key]['label'])] + [_safe_cell(r[c]) for c in CSV_COLUMNS[1:]])
    return out.getvalue()
