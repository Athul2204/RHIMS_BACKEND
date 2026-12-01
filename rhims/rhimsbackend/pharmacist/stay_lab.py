# pharmacist/stay_lab.py — Stage 8 (D53): lab charges of a stay at a HOSPITAL-run lab go on the discharge bill.
"""
THE RULES
  * Branch.lab_operator == 'HOSPITAL': an unpaid lab bill raised for a stay patient is LINKED to the stay (LabStayLink), so
    the lab counter does not take a separate payment; sample collection accepts a linked bill. When the discharge bill is
    issued the linked bills are copied onto it as the "Lab" section and marked ON_BILL; when the discharge completes they
    become SETTLED.
  * Branch.lab_operator == 'THIRD_PARTY': NOTHING here applies. The lab bill is paid at the lab counter before the sample is
    collected (the existing rule), lab charges are never put on the discharge bill, and lab staff have no salary.
  * The LabBill itself is NEVER marked PAID by this module: the money is collected once, on the discharge bill, so marking
    the lab bill PAID as well would count the same amount twice in the manager's lab revenue (H5).
All helpers are safe to call from the lab module: they never raise into a lab request.
"""
import logging
from decimal import Decimal

from django.utils import timezone

from pharmacist.models import LabStayLink

log = logging.getLogger(__name__)
OPEN_STATUSES = ('LINKED', 'ON_BILL')


def branch_runs_lab(branch):
    """True when the HOSPITAL runs this branch's lab (the default when a branch has no settings row yet).
    Read from HospitalSettings.lab_operator in the database, so a stale in-memory object can never decide a bill."""
    from administration.models import HospitalSettings
    if branch is None:
        return False
    return not HospitalSettings.objects.filter(branch_id=branch.pk, lab_operator='THIRD_PARTY').exists()


def _discharge_started(consultation):
    from doctor.models import DischargeRequest
    return DischargeRequest.objects.filter(consultation=consultation, status__in=('INITIATED', 'COMPLETED')).first()


def _first_stay(consultation):
    from doctor.models import Stay
    return Stay.objects.filter(consultation=consultation).order_by('stay_id').first()


def _active_stay(consultation):
    from doctor.models import Stay, StayStatus
    return Stay.objects.filter(consultation=consultation, status=StayStatus.ACTIVE).first()


def link_if_stay(lab_bill):
    """Called right after a lab bill is created. Links it to the patient's ACTIVE stay at a hospital-run lab; otherwise does nothing."""
    try:
        req = lab_bill.lab_request
        consultation = getattr(req, 'consultation', None)
        if consultation is None or lab_bill.patient_id is None or lab_bill.payment_status == 'PAID' or lab_bill.total_amount <= 0:
            return None
        branch = lab_bill.branch or req.branch
        if branch is None or not branch_runs_lab(branch):
            return None
        stay = _active_stay(consultation)
        if stay is None or _discharge_started(consultation):       # charges are frozen once a discharge starts (H1): pay at the lab counter
            return None
        link, _ = LabStayLink.objects.get_or_create(
            lab_bill=lab_bill, defaults={'branch': branch, 'stay': stay, 'consultation': consultation})
        return link
    except Exception:                                  # the lab flow must never break because of billing-to-stay
        log.exception("Stage 8: could not link lab bill %s to a stay", getattr(lab_bill, 'pk', None))
        return None


def is_billed_to_stay(lab_bill):
    return LabStayLink.objects.filter(lab_bill=lab_bill, status__in=OPEN_STATUSES + ('SETTLED',)).exists()


def is_locked_to_bill(lab_bill):
    """Once copied onto the discharge bill the lab amount is fixed (no discount edits)."""
    return LabStayLink.objects.filter(lab_bill=lab_bill, status__in=('ON_BILL', 'SETTLED')).exists()


def open_stay_lab_links(branch):
    return LabStayLink.objects.filter(branch=branch, status__in=OPEN_STATUSES)


# ───────────────────────── the discharge-bill "Lab" section ─────────────────────────

def _candidates(consultation):
    """Lab bills that belong on the discharge bill: linked ones, plus unpaid ones raised during the stay that were never linked."""
    from lab.models import LabBill
    if not branch_runs_lab(consultation.patient.branch):
        return []
    first = _first_stay(consultation)
    if first is None:
        return []
    qs = (LabBill.objects.filter(lab_request__consultation=consultation, patient=consultation.patient,
                                 created_at__gte=first.started_at, total_amount__gt=0)
          .select_related('lab_request').prefetch_related('lab_request__items__test').order_by('bill_id'))
    out = []
    for b in qs:
        link = LabStayLink.objects.filter(lab_bill=b).first()
        if link is not None:
            if link.status == 'LINKED':
                out.append(b)
        elif b.payment_status != 'PAID':
            out.append(b)
    started = _discharge_started(consultation)
    if started is not None:                           # bills raised after the discharge started are collected at the lab counter
        out = [b for b in out if b.created_at <= started.initiated_at]
    return out


def _description(b):
    names = [i.test.name for i in b.lab_request.items.all() if getattr(i, 'test', None)]
    label = ', '.join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else '')
    return f"Lab {b.bill_number or b.bill_id}: {label}"[:300] if label else f"Lab {b.bill_number or b.bill_id}"


def fetch(consultation):
    """Section provider: the lab lines for the discharge bill. Read-only (the preview calls it too)."""
    rows = []
    for b in _candidates(consultation):
        rows.append({'section': 'LAB', 'description': _description(b), 'quantity': Decimal('1'),
                     'unit_price': Decimal(str(b.total_amount)), 'gst_percentage': Decimal('0'),
                     'line_date': timezone.localdate(b.created_at), 'source_kind': 'LAB', 'source_id': b.pk})
    return rows


def mark(consultation_id, bill_id, user):
    """Section provider: lock the lab bills now sitting on the issued discharge bill."""
    from doctor.models import Consultation
    from lab.models import LabBill
    consultation = Consultation.objects.select_related('patient__branch').get(pk=consultation_id)
    stay = _active_stay(consultation) or _first_stay(consultation)
    for b in _candidates(consultation):
        link, _ = LabStayLink.objects.get_or_create(
            lab_bill=b, defaults={'branch': consultation.patient.branch, 'stay': stay, 'consultation': consultation})
        link.status, link.final_bill_id = 'ON_BILL', bill_id
        link.save(update_fields=['status', 'final_bill'])


def settle(consultation, user):
    """At discharge completion (the gate guarantees the discharge bill is covered): the lab links become SETTLED."""
    n = LabStayLink.objects.filter(consultation=consultation, status='ON_BILL').update(status='SETTLED', settled_at=timezone.now())
    return n


def pending_unbilled(consultation):
    """Lab amounts that are still outside any issued discharge bill (shown by the lab clearance check)."""
    total = Decimal('0')
    for b in _candidates(consultation):
        total += Decimal(str(b.total_amount))
    return total


def requests_without_bill(consultation):
    """Task 2: ids of DELIVERED lab requests of this consultation that have no bill. A request that is not delivered
    yet does not count (its bill can still be made); a request without any bill would otherwise leave the discharge
    bill short of money."""
    from lab.models import LabRequest, LabRequestStatus
    return list(LabRequest.objects.filter(consultation=consultation, status=LabRequestStatus.DELIVERED, bill__isnull=True)
                .order_by('request_id').values_list('request_id', flat=True))
