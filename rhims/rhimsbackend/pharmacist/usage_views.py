# pharmacist/usage_views.py — Stage 7: the patient-wise Usage tab (pharmacy).
"""
  GET  usage/patients/                          left list (D18): active Observation/IP stays + OP patients with usage today
                                                + anyone with unpaid bedside charges; ?filter=all|today|observation|ip|op|walkin
                                                and ?q= (name / MRD / OP / IP number) also offers patients to ADD
  GET  usage/patients/<consultation_id>/        one patient: header (bill status, Total / Paid / Balance), every line
                                                (voided ones kept, with who / when / why), bills
  POST usage/patients/<consultation_id>/add-item/   pharmacist adds a SUPPLY item for the patient (source=PHARMACIST)
  GET  usage/by-item/?item=<supply item id>     history of one item with patient, stay and nurse columns

Voiding is NOT re-implemented: it goes through the existing  POST treatment-lines/<kind>/<id>/void/  (bedside.void_line),
so a paid bill stays locked (R10) and the same audit entry names both people (R8).

Pharmacist / admin only (R7: nurses never reach these, they show MRP). Every query is branch-scoped.
Totals are read from the bills and payments.paid_amount / payments.balance, so they always match the bill screens.
"""
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import IsAdminOrPharmacist, _get_role
from authentication.utils import scope_queryset_to_branch
from clinical.services import ACTIVE_CONSULTATION_STATES, ClinicalError, _text
from doctor.models import Consultation, Stay, StayStatus
from pharmacist import bedside, deduction, payments
from pharmacist.bedside_views import _name, api
from pharmacist.models import (
    DepositApplication, NURSE_LINE_KINDS, Payment, PharmacyBill, PharmacyBillAdministeredItem,
    PharmacyBillProcedureItem, PharmacyBillSupplyItem, SupplyUsageLog,
)

ZERO = Decimal('0.00')
UNPAID_STATUSES = ('OPEN', 'DRAFT', 'READY', 'COMPLETED')           # bills that can still have a balance
EDITABLE_FOR_VOID = ('OPEN', 'DRAFT', 'COMPLETED')                  # same set bedside.void_line accepts (R10)
FILTERS = ('all', 'today', 'observation', 'ip', 'op', 'walkin')
LIST_CAP = 200


def _q2(v):
    return Decimal(str(v or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _amount(item_total, gst):
    """Line amount INCLUDING GST (R5: item_total excludes GST). Informational — bill totals are the authority."""
    t = Decimal(str(item_total or 0))
    return _q2(t + t * Decimal(str(gst or 0)) / 100)


def _iso(dt):
    return dt.isoformat() if dt else None


def _day_bounds(day=None):
    day = day or timezone.localdate()
    start = timezone.make_aware(datetime.combine(day, time.min))
    return start, start + timedelta(days=1)


def _consultations(request):
    qs = Consultation.objects.select_related('patient', 'consultation_bill')
    return scope_queryset_to_branch(qs, request.user, branch_field='patient__branch', branch_id=request.query_params.get('branch'))


def _scoped_bills(request):
    return scope_queryset_to_branch(PharmacyBill.objects.all(), request.user, branch_field='branch', branch_id=request.query_params.get('branch'))


def _patient_name(p):
    return f"{p.first_name} {p.last_name}".strip() if p else ''


def _op_number(c):
    bill = getattr(c, 'consultation_bill', None)
    return getattr(bill, 'op_number', None) or ''


def _stay_of(consultation_id):
    """The stay shown for a consultation: the active one, else the latest."""
    stays = Stay.objects.filter(consultation_id=consultation_id).order_by('-stay_id')
    return stays.filter(status=StayStatus.ACTIVE).first() or stays.first()


# ───────────────────────── lines ─────────────────────────

def _bills_locked(bill_ids):
    """Bill ids on which money was received — a void there must go through Cancel & refund (R10)."""
    ids = set(Payment.objects.filter(bill_id__in=bill_ids, kind='PAYMENT').values_list('bill_id', flat=True))
    ids |= set(DepositApplication.objects.filter(bill_id__in=bill_ids).values_list('bill_id', flat=True))
    return ids


def _collect_lines(**bill_filter):
    """Every medicine / surgical / procedure line on bedside bills matching the filter, newest first. Voided rows included."""
    f = {f'bill__{k}': v for k, v in bill_filter.items()}
    f['bill__bill_kind__in'] = NURSE_LINE_KINDS
    rows = []
    for l in (PharmacyBillAdministeredItem.objects.filter(**f)
              .select_related('bill', 'medicine', 'batch', 'task_completion__done_by', 'voided_by')):
        rows.append(_row('administered', 'Medicine', l, l.medicine.name, l.batch.batch_number, l.given_at,
                         l.unit_mrp, 'NURSE', _name(l.task_completion.done_by), l.container_id and f"container #{l.container_id}" or ''))
    for l in (PharmacyBillSupplyItem.objects.filter(**f)
              .select_related('bill', 'supply_item', 'batch', 'usage_log__used_by', 'voided_by')):
        rows.append(_row('supply', 'Surgical', l, l.supply_item.name, l.batch.batch_number, l.used_at,
                         l.unit_mrp, l.usage_log.source or 'NURSE', _name(l.usage_log.used_by), l.usage_log.notes or ''))
    for l in (PharmacyBillProcedureItem.objects.filter(**f)
              .select_related('bill', 'procedure', 'task_completion__done_by', 'voided_by')):
        rows.append(_row('procedure', 'Procedure', l, l.display_name, '', l.given_at or l.bill.created_at,
                         l.unit_charge, 'NURSE', _name(l.task_completion.done_by) if l.task_completion_id else None,
                         'nurse-added' if l.source == 'NURSE_ADDED' else ''))
    locked = _bills_locked({r['bill_id'] for r in rows})
    for r in rows:
        r['locked'] = r['bill_id'] in locked or r['bill_status'] not in EDITABLE_FOR_VOID
        r['can_void'] = (not r['voided']) and not r['locked']
    rows.sort(key=lambda r: (r['at'] or ''), reverse=True)
    return rows


def _row(kind, label, l, name, batch_number, at, unit_price, source, recorded_by, note):
    b = l.bill
    return {
        'kind': kind, 'type': label, 'line_id': l.pk, 'name': name, 'batch_number': batch_number,
        'quantity': l.quantity, 'unit_mrp': str(_q2(unit_price)), 'gst_percentage': str(_q2(l.gst_percentage)),
        'item_total': str(_q2(l.item_total)), 'amount': str(_amount(l.item_total, l.gst_percentage)),
        'at': _iso(at), 'source': source, 'recorded_by': recorded_by, 'note': note,
        'is_late_entry': l.is_late_entry, 'late_for_date': l.late_for_date.isoformat() if l.late_for_date else None,
        'bill_id': b.bill_id, 'bill_number': b.bill_number, 'bill_status': b.bill_status, 'bill_kind': b.bill_kind,
        'voided': l.voided, 'void_reason': l.void_reason, 'void_action': l.void_action,
        'voided_by': _name(l.voided_by), 'voided_at': _iso(l.voided_at),
    }


def _bill_summaries(bills):
    out, total, paid, balance = [], ZERO, ZERO, ZERO
    for b in bills:
        if b.bill_status == 'CANCELLED':
            p, bal, t = ZERO, ZERO, ZERO
        else:
            t, p = _q2(b.total_amount), _q2(payments.paid_amount(b))
            bal = max(t - p, ZERO)                       # exactly payments.balance(): max(total - paid, 0) — one paid_amount call, not two
        total, paid, balance = total + t, paid + p, balance + bal
        out.append({'bill_id': b.bill_id, 'bill_number': b.bill_number, 'bill_kind': b.bill_kind, 'bill_status': b.bill_status,
                    'payment_state': b.payment_state, 'bill_date': b.bill_date.isoformat(),
                    'total': str(t), 'paid': str(p), 'balance': str(bal)})
    return out, total, paid, balance


def _bills_by_consultation(consultation_ids):
    grouped = {}
    qs = (PharmacyBill.objects.filter(consultation_id__in=consultation_ids, bill_kind__in=NURSE_LINE_KINDS)
          .exclude(bill_status='CANCELLED').order_by('bill_id'))
    for b in qs:
        grouped.setdefault(b.consultation_id, []).append(b)
    return grouped


def _live_line_bill_ids(bill_ids):
    ids = set()
    for model in (PharmacyBillAdministeredItem, PharmacyBillSupplyItem, PharmacyBillProcedureItem):
        ids |= set(model.objects.filter(bill_id__in=bill_ids, voided=False).values_list('bill_id', flat=True))
    return ids


def _today_consultation_ids(consultation_ids):
    start, end = _day_bounds()
    out = set()
    for model, field in ((PharmacyBillAdministeredItem, 'given_at'), (PharmacyBillSupplyItem, 'used_at'), (PharmacyBillProcedureItem, 'given_at')):
        out |= set(model.objects.filter(bill__consultation_id__in=consultation_ids, bill__bill_kind__in=NURSE_LINE_KINDS, voided=False,
                                        **{f'{field}__gte': start, f'{field}__lt': end}).values_list('bill__consultation_id', flat=True))
    return out


# ───────────────────────── left list ─────────────────────────

def _visit_type(stay):
    return stay.stay_type if stay else 'OP'


def _consultation_row(c, stay, bills, live_bills, today_ids, in_list=True):
    summaries, total, paid, balance = _bill_summaries(bills)
    live = sum(1 for b in bills if b.bill_id in live_bills)
    return {
        'key': f"c{c.pk}", 'kind': _visit_type(stay), 'consultation_id': c.pk, 'patient_id': c.patient_id,
        'name': _patient_name(c.patient), 'mrd_number': c.patient.mrd_number or '', 'op_number': _op_number(c),
        'stay_id': stay.pk if stay else None, 'stay_number': stay.stay_number if stay else '',
        'stay_active': bool(stay and stay.status == StayStatus.ACTIVE), 'consultation_status': c.status,
        'running_total': str(total), 'paid': str(paid), 'balance': str(balance),
        'bills_with_lines': live, 'has_unpaid': balance > 0, 'usage_today': c.pk in today_ids,
        'can_add': c.status in ACTIVE_CONSULTATION_STATES, 'in_list': in_list,
    }


def _walkin_rows(request, q):
    today = timezone.localdate()
    qs = (_scoped_bills(request).filter(is_walkin=True).exclude(bill_status='CANCELLED')
          .filter(Q(bill_date=today) | Q(bill_status__in=UNPAID_STATUSES)))
    if q:
        qs = qs.filter(Q(walkin_name__icontains=q) | Q(walkin_phone__icontains=q) | Q(bill_number__icontains=q))
    rows = []
    for b in qs.order_by('-bill_id')[:100]:
        paid = _q2(payments.paid_amount(b))
        bal = max(_q2(b.total_amount) - paid, ZERO)
        rows.append({'key': f"w{b.bill_id}", 'kind': 'WALKIN', 'consultation_id': None, 'bill_id': b.bill_id, 'bill_number': b.bill_number,
                     'bill_status': b.bill_status, 'name': b.walkin_name or 'Walk-in', 'mrd_number': '', 'op_number': '', 'stay_number': '',
                     'running_total': str(_q2(b.total_amount)), 'paid': str(paid), 'balance': str(bal),
                     'has_unpaid': bal > 0, 'usage_today': b.bill_date == today, 'can_add': False, 'in_list': True,
                     'bill_date': b.bill_date.isoformat()})
    return rows


class UsagePatientListView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrPharmacist]

    @api
    def get(self, request):
        flt = (request.query_params.get('filter') or 'all').lower()
        if flt not in FILTERS:
            raise ClinicalError("Unknown filter.", 'invalid', 400)
        q = (request.query_params.get('q') or '').strip()
        base = _consultations(request)

        rows = []
        if flt != 'walkin':
            ids = set(Stay.objects.filter(status=StayStatus.ACTIVE, consultation__in=base).values_list('consultation_id', flat=True))
            # unpaid bedside bills (any age) and today's bills
            cand = (PharmacyBill.objects.filter(consultation__in=base, bill_kind__in=NURSE_LINE_KINDS)
                    .filter(Q(bill_status__in=UNPAID_STATUSES) | Q(bill_date=timezone.localdate())))
            cand_bill_ids = list(cand.values_list('bill_id', flat=True))
            live_ids = _live_line_bill_ids(cand_bill_ids)
            ids |= set(PharmacyBill.objects.filter(bill_id__in=live_ids).values_list('consultation_id', flat=True))
            ids.discard(None)
            rows += self._build(base, ids, flt, q, in_list=True)
            if q:                                                               # search-to-add: other open visits that match
                extra = set(base.filter(status__in=ACTIVE_CONSULTATION_STATES).filter(self._search_q(q)).values_list('pk', flat=True)) - ids
                rows += self._build(base, extra, 'all', '', in_list=False)
        if flt in ('all', 'walkin'):
            rows += _walkin_rows(request, q)
        order = {'IP': 0, 'OBSERVATION': 1, 'OP': 2, 'WALKIN': 3}
        rows.sort(key=lambda r: (not r['in_list'], order.get(r['kind'], 9), not r['has_unpaid'] if 'has_unpaid' in r else 0, r['name'].lower()))
        return Response({'count': len(rows), 'filter': flt, 'results': rows[:LIST_CAP]})

    @staticmethod
    def _search_q(q):
        return (Q(patient__first_name__icontains=q) | Q(patient__last_name__icontains=q) | Q(patient__mrd_number__icontains=q)
                | Q(consultation_bill__op_number__icontains=q) | Q(stays__stay_number__icontains=q))

    def _build(self, base, ids, flt, q, in_list):
        if not ids:
            return []
        cons = base.filter(pk__in=ids)
        if q and in_list:
            cons = cons.filter(self._search_q(q)).distinct()
        cons = list(cons)
        cids = [c.pk for c in cons]
        bills = _bills_by_consultation(cids)
        live = _live_line_bill_ids([b.bill_id for bs in bills.values() for b in bs])
        today_ids = _today_consultation_ids(cids)
        stays = {}
        for s in Stay.objects.filter(consultation_id__in=cids).order_by('stay_id'):
            if s.consultation_id not in stays or s.status == StayStatus.ACTIVE:
                stays[s.consultation_id] = s
        out = []
        for c in cons:
            stay = stays.get(c.pk)
            row = _consultation_row(c, stay, bills.get(c.pk, []), live, today_ids, in_list=in_list)
            if flt == 'today' and not row['usage_today']:
                continue
            if flt == 'observation' and row['kind'] != 'OBSERVATION':
                continue
            if flt == 'ip' and row['kind'] != 'IP':
                continue
            if flt == 'op' and row['kind'] != 'OP':
                continue
            out.append(row)
        return out


# ───────────────────────── one patient ─────────────────────────

def _load_consultation(request, consultation_id):
    c = _consultations(request).filter(pk=consultation_id).first()
    if c is None:
        raise ClinicalError("Patient not found.", 'not_found', 404)
    return c


class UsagePatientDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrPharmacist]

    @api
    def get(self, request, consultation_id):
        c = _load_consultation(request, consultation_id)
        stay = _stay_of(c.pk)
        bills = list(PharmacyBill.objects.filter(consultation=c, bill_kind__in=NURSE_LINE_KINDS).order_by('bill_id'))
        summaries, total, paid, balance = _bill_summaries(bills)
        lines = _collect_lines(consultation_id=c.pk)
        live = [l for l in lines if not l['voided'] and l['bill_status'] != 'CANCELLED']
        subtotal = sum((Decimal(l['amount']) for l in live), ZERO)
        pending = [b for b in summaries if b['bill_status'] not in ('PAID', 'CANCELLED')]
        header = {
            'consultation_id': c.pk, 'patient_id': c.patient_id, 'name': _patient_name(c.patient), 'mrd_number': c.patient.mrd_number or '',
            'age': c.patient.age, 'gender': c.patient.gender, 'phone': c.patient.phone,
            'op_number': _op_number(c), 'visit_type': _visit_type(stay), 'stay_id': stay.pk if stay else None,
            'stay_number': stay.stay_number if stay else '', 'stay_status': stay.status if stay else None,
            'consultation_status': c.status, 'can_add': c.status in ACTIVE_CONSULTATION_STATES,
            'bill_status': (pending[-1]['bill_status'] if pending else (summaries[-1]['bill_status'] if summaries else 'NO_BILL')),
            'total': str(total), 'paid': str(paid), 'balance': str(balance),
            'lines_subtotal': str(subtotal), 'settlement_consultation_id': c.pk,
        }
        if stay:                                                                    # H4: held charges beside the running balance
            from pharmacist import stay_billing
            acc = stay_billing.account_summary(c)
            header['held_charges'] = str(_q2(acc['held']))
        return Response({'header': header, 'bills': summaries, 'lines': lines})


class UsageAddItemView(APIView):
    """The pharmacist adds a SUPPLY item for a patient: same deduction service, same bill resolution as the nurse's
    'Use item' (so a settled bill gets a top-up and an issued day becomes a late entry), tagged source=PHARMACIST."""
    permission_classes = [IsAuthenticated, IsAdminOrPharmacist]

    @api
    def post(self, request, consultation_id):
        if _get_role(request.user) != 'pharmacist':
            raise ClinicalError("Only a pharmacist can add an item for a patient.", 'forbidden', 403)
        c = _load_consultation(request, consultation_id)
        d = request.data
        note = _text(d.get('note'), 'note', 300)
        reason = _text(d.get('reason'), 'reason', 300)
        used_at = d.get('used_at')
        from clinical.services import _parse_dt
        when = _parse_dt(used_at, 'used_at')
        backdated = False
        if when is not None:
            from django.conf import settings
            if when < timezone.now() - timedelta(hours=settings.MAX_BACKDATE_HOURS):
                if not reason:
                    raise ClinicalError(f"That time is more than {settings.MAX_BACKDATE_HOURS} hours ago. Enter a reason to record it.", 'reason_required')
                backdated = True
        full_note = f"{note}{' | ' if note and backdated else ''}{'Backdated: ' + reason if backdated else ''}"[:300]
        result, created = deduction.run_with_deadlock_retry(lambda: bedside.use_supply(
            request.user, c.pk, d.get('item_id'), d.get('quantity'), used_at, None, d.get('client_key'), full_note,
            source='PHARMACIST', allow_backdate=backdated))
        return Response(result, status=201 if created else 200)


# ───────────────────────── by item ─────────────────────────

class UsageByItemView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrPharmacist]

    @api
    def get(self, request):
        item_id = request.query_params.get('item')
        if not item_id:
            raise ClinicalError("Choose an item.", 'invalid', 400)
        qs = SupplyUsageLog.objects.filter(supply_item_id=item_id).select_related(
            'supply_item', 'batch', 'used_by', 'voided_by', 'patient', 'stay', 'bill_line__bill')
        qs = scope_queryset_to_branch(qs, request.user, branch_field='supply_item__branch', branch_id=request.query_params.get('branch'))
        try:
            limit = max(1, min(int(request.query_params.get('limit', 200)), 500))
        except ValueError:
            limit = 200
        rows = []
        for u in qs.order_by('-log_id')[:limit]:
            line = getattr(u, 'bill_line', None)
            rows.append({
                'log_id': u.pk, 'at': _iso(u.effective_at or u.used_at), 'quantity': u.quantity_used,
                'patient': _patient_name(u.patient) if u.patient_id else None, 'consultation_id': u.consultation_id,
                'stay_number': u.stay.stay_number if u.stay_id else '', 'department': u.department or '',
                'source': u.source or 'DEPARTMENT', 'used_by': _name(u.used_by), 'batch_number': u.batch.batch_number if u.batch_id else '',
                'billable': u.billable, 'unit_mrp': str(_q2(u.mrp_snapshot)) if u.mrp_snapshot is not None else None,
                'bill_id': line.bill_id if line else None, 'bill_number': line.bill.bill_number if line else None,
                'bill_status': line.bill.bill_status if line else None, 'line_id': line.pk if line else None,
                'voided': u.voided, 'void_reason': u.void_reason, 'void_action': u.void_action,
                'voided_by': _name(u.voided_by), 'voided_at': _iso(u.voided_at), 'notes': u.notes or '',
            })
        return Response({'count': len(rows), 'results': rows})
