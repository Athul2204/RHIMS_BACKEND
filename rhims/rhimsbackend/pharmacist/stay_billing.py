# pharmacist/stay_billing.py — Stage 6A: stay account, daily interim bills, discharge bill, Detailed / Summary documents.
"""
Entry points
  account_summary(consultation)        running account: billed / held / paid / balance            (read-only)
  run_interim_job(now)                 00:00 job: closes every finished day's bill (OPEN -> DRAFT); idempotent, catches up
  issue_bill(user, bill_id)            pharmacist issues a DRAFT interim / OP / top-up bill (DRAFT|OPEN -> COMPLETED)
  generate_final(user, consultation)   manual "Generate discharge bill" (a DRAFT FINAL bill; H2)
  issue_final(user, bill_id)           issue it: issues leftover day bills, pulls held lines, locks them (R10)
  build_document(bill, fmt)            DETAILED / SUMMARY print data (D12) — both from ONE set of numbers
  register_section_provider(...)       plug-in extra discharge-bill sections (Stage 8 registers Lab) (H2)

THE CALCULATION RULES (R5)
  * Every line stores item_total = unit price x quantity, 2 dp half-up, EXCLUDING GST.
  * A bill's subtotal / gst_amount / total_amount are computed in exactly ONE place: _recalculate_bill_totals.
  * A document NEVER recomputes a bill total. It shows the stored figures and splits the stored GST between sections
    with the "largest remainder" method, so the section GSTs always add up to the bill's GST to the paisa.
  * Each charge lives on exactly ONE bill, so summing bills can never count a charge twice (H5). The discharge bill holds
    only charges that were not on an issued day bill (held doctor visits / nursing / lab); its printed statement shows
    the WHOLE stay and then subtracts what was billed earlier and what was paid (D13).
"""
from administration.print_utils import branch_print_header
import logging
from datetime import timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from administration.audit import log_audit
from clinical import safety, service_charges
from clinical.models import ChargeJobRun, SafetyEventKind
from clinical.services import ClinicalError
from doctor.models import Consultation, Stay, StayStatus
from pharmacist import bedside
from pharmacist.models import (
    NURSE_LINE_KINDS, STAY_ACCOUNT_KINDS, PharmacyBill, PharmacyBillAdministeredItem, PharmacyBillProcedureItem,
    PharmacyBillSupplyItem, StayAccount, StayBillServiceLine, _recalculate_bill_totals,
)
from pharmacist.pricing import money

logger = logging.getLogger(__name__)

JOB_NAME = 'interim_bills'
CENT = Decimal('0.01')
ZERO = Decimal('0.00')
ISSUED = ('COMPLETED', 'PAID')
EDITABLE = ('OPEN', 'DRAFT')

SECTIONS = [  # key, label  — the order of every Summary (D12 / D56)
    ('MEDICINES', 'Medicines'), ('PROCEDURES', 'Procedures'), ('SURGICALS', 'Surgicals'),
    ('VISITS', 'Doctor visits'), ('NURSING', 'Nursing charges'), ('LAB', 'Lab'),
]
SECTION_LABEL = dict(SECTIONS)
CATEGORIES = [
    ('PROCEDURE', 'Procedure'),
    ('PROCEDURE_MEDICINE', 'Procedure medicine'),
    ('PROCEDURE_SUPPLY', 'Procedure supply'),
    ('SURGICAL_SUPPLY', 'Surgical supply'),
    ('OTHER_MEDICINE', 'Other medicine'),
    ('OTHER_SUPPLY', 'Other supply'),
    ('VISITS', 'Doctor visits'),
    ('NURSING', 'Nursing'),
    ('LAB', 'Lab'),
]
CATEGORY_LABEL = dict(CATEGORIES)
KIND_LABEL = {
    'TREATMENT': 'Treatment Bill', 'OP_TREATMENT': 'Treatment Bill', 'INTERIM': 'Interim Bill',
    'FINAL': 'Discharge Bill', 'TOPUP': 'Top-up Bill',
}


def _audit(user, action, obj, label, extra, branch):
    bedside._audit(user, action, obj, label, extra, branch)


def _who(user):
    return bedside._who(user)


def _d(v):
    return Decimal(str(v if v is not None else 0))


def _fmt(v):
    return str(_d(v).quantize(CENT, rounding=ROUND_HALF_UP))


# ───────────────────────── the payment seam (read from the ledger, Stage 6B) ─────────────────────────

def paid_amount(bill):
    """Amount received against ONE bill: the payment-ledger sum (Stage 6B, D28); legacy single-payment bills are read as before."""
    from pharmacist import payments
    return payments.paid_amount(bill)


# ───────────────────────── account ─────────────────────────

def account_bills(consultation_id):
    """Every live bill of the stay account (cancelled bills are listed elsewhere; they carry no charge)."""
    return (PharmacyBill.objects.filter(consultation_id=consultation_id)
            .filter(Q(bill_kind__in=STAY_ACCOUNT_KINDS) | Q(bill_kind='TREATMENT', stay__isnull=False))
            .exclude(bill_status='CANCELLED').order_by('bill_date', 'bill_id'))


def account_summary(consultation):
    """
    The running account (H4). Nothing is stored: every figure is derived from the bills, so it cannot drift.
      billed_issued   bills already issued (COMPLETED / PAID)      billed_open  day bills still OPEN / DRAFT
      held            doctor-visit + nursing charges not yet billed (held until discharge, D54)
      paid            received so far (payment seam)               balance      = billed_issued - paid  (what can be collected now)
      projected       = billed_issued + billed_open + held - paid   (what the discharge bill will clear)
    """
    bills = list(account_bills(consultation.pk))
    issued = [b for b in bills if b.bill_status in ISSUED]
    open_ = [b for b in bills if b.bill_status in EDITABLE]
    billed_issued = sum((_d(b.total_amount) for b in issued), ZERO)
    billed_open = sum((_d(b.total_amount) for b in open_), ZERO)
    held = service_charges.held_totals(consultation.pk)
    held_total = money(held['grand_total'], 'held')
    from pharmacist import payments
    dep_total, dep_free = payments.account_deposits(consultation.pk)
    paid = sum((paid_amount(b) for b in bills), ZERO) + dep_free            # an unapplied deposit already reduces the stay balance (D32)
    account = StayAccount.objects.filter(consultation=consultation).select_related('final_bill').first()
    return {
        'billed_issued': billed_issued, 'billed_open': billed_open, 'held': held_total,
        'held_doctor_visits': money(held['doctor_visits']['total'], 'held'), 'held_nursing': money(held['nursing']['total'], 'held'),
        'total_charges': billed_issued + billed_open + held_total,
        'paid': paid, 'balance': max(billed_issued - paid, ZERO), 'projected': max(billed_issued + billed_open + held_total - paid, ZERO),
        'deposits_total': dep_total, 'deposits_unapplied': dep_free,
        'draft_count': sum(1 for b in open_ if b.bill_status == 'DRAFT' and b.bill_kind != 'FINAL'),
        'open_count': sum(1 for b in open_ if b.bill_status == 'OPEN'),
        'final_bill_id': account.final_bill_id if account else None,
        'final_status': account.final_bill.bill_status if account and account.final_bill_id else None,
        'account_status': account.status if account else 'OPEN',
    }


def account_summaries_bulk(consultations):
    """Stage 9: account_summary() for MANY stays (the pharmacist / reception stay list) in a fixed number of queries.
    Same arithmetic, same keys, same numbers — a test pins equality with account_summary(); account_summary() itself is untouched."""
    from collections import defaultdict
    from pharmacist import payments
    cons = list(consultations)
    cids = [c.pk for c in cons]
    by_c = defaultdict(list)
    if cids:
        qs = (PharmacyBill.objects.filter(consultation_id__in=cids)
              .filter(Q(bill_kind__in=STAY_ACCOUNT_KINDS) | Q(bill_kind='TREATMENT', stay__isnull=False))
              .exclude(bill_status='CANCELLED').order_by('bill_date', 'bill_id'))
        for b in qs:
            by_c[b.consultation_id].append(b)
    paid_map = payments.paid_amounts_bulk([b for bl in by_c.values() for b in bl])
    held_map = service_charges.held_totals_bulk(cids)
    dep_map = payments.account_deposits_bulk(cids)
    accounts = {}
    for a in StayAccount.objects.filter(consultation_id__in=cids).select_related('final_bill').order_by('pk'):
        accounts.setdefault(a.consultation_id, a)
    out = {}
    for c in cons:
        bills = by_c[c.pk]
        issued = [b for b in bills if b.bill_status in ISSUED]
        open_ = [b for b in bills if b.bill_status in EDITABLE]
        billed_issued = sum((_d(b.total_amount) for b in issued), ZERO)
        billed_open = sum((_d(b.total_amount) for b in open_), ZERO)
        held = held_map[c.pk]
        held_total = money(held['grand_total'], 'held')
        dep_total, dep_free = dep_map[c.pk]
        paid = sum((paid_map[b.pk] for b in bills), ZERO) + dep_free
        account = accounts.get(c.pk)
        out[c.pk] = {
            'billed_issued': billed_issued, 'billed_open': billed_open, 'held': held_total,
            'held_doctor_visits': money(held['doctor_visits']['total'], 'held'), 'held_nursing': money(held['nursing']['total'], 'held'),
            'total_charges': billed_issued + billed_open + held_total,
            'paid': paid, 'balance': max(billed_issued - paid, ZERO), 'projected': max(billed_issued + billed_open + held_total - paid, ZERO),
            'deposits_total': dep_total, 'deposits_unapplied': dep_free,
            'draft_count': sum(1 for b in open_ if b.bill_status == 'DRAFT' and b.bill_kind != 'FINAL'),
            'open_count': sum(1 for b in open_ if b.bill_status == 'OPEN'),
            'final_bill_id': account.final_bill_id if account else None,
            'final_status': account.final_bill.bill_status if account and account.final_bill_id else None,
            'account_status': account.status if account else 'OPEN',
        }
    return out


# ───────────────────────── 00:00 job ─────────────────────────

def _live_lines_exist(bill):
    return (PharmacyBillAdministeredItem.objects.filter(bill=bill, voided=False).exists()
            or PharmacyBillProcedureItem.objects.filter(bill=bill, voided=False).exists()
            or PharmacyBillSupplyItem.objects.filter(bill=bill, voided=False).exists())


def run_interim_job(now=None):
    """
    Close every finished day's INTERIM bill: OPEN -> DRAFT (awaiting the pharmacist, D11). A day with no live line
    (everything voided) is auto-cancelled so the pharmacist is not asked to review nothing.

    Idempotent (a bill that is no longer OPEN is skipped — running twice never creates or changes anything twice) and
    catches up EVERY missed day (H7): the selection is "period_end before today", not "yesterday". A failing bill raises an
    in-app alert and does not stop the others.
    Returns {'closed', 'cancelled', 'failed', 'status', 'summary'}.
    """
    now = now or timezone.now()
    today = timezone.localdate(now)
    closed = cancelled = failed = 0
    due = list(PharmacyBill.objects.filter(bill_kind='INTERIM', bill_status='OPEN', period_end__lt=today)
               .values_list('bill_id', 'consultation_id'))
    for bill_id, consultation_id in due:
        try:
            with transaction.atomic():
                Consultation.objects.select_for_update().get(pk=consultation_id)     # same lock order as bedside.resolve_*
                bill = PharmacyBill.objects.select_for_update().select_related('branch').get(pk=bill_id)
                if bill.bill_status != 'OPEN':
                    continue
                _recalculate_bill_totals(bill)
                if _live_lines_exist(bill):
                    PharmacyBill.objects.filter(pk=bill.pk).update(bill_status='DRAFT')
                    _audit(None, 'UPDATE', bill, f"Interim bill {bill.bill_number} drafted",
                           f"day {bill.period_start}; closed by the midnight job; awaiting pharmacist review", bill.branch)
                    closed += 1
                else:
                    PharmacyBill.objects.filter(pk=bill.pk).update(
                        bill_status='CANCELLED', notes='Auto-cancelled: no billable entries remained for this day.')
                    _audit(None, 'UPDATE', bill, f"Interim bill {bill.bill_number} auto-cancelled",
                           f"day {bill.period_start}; every entry was voided", bill.branch)
                    cancelled += 1
        except Exception as exc:                                    # noqa: BLE001 — one bad bill must not stop the others
            failed += 1
            logger.error(f"[interim job] bill {bill_id}: {exc}")
            _raise_job_alert(bill_id, consultation_id, exc, now)
    status = 'FAILED' if failed else 'OK'
    summary = f"{closed} day bill(s) drafted, {cancelled} auto-cancelled, {failed} failed (up to {today - timedelta(days=1)})"
    run, _ = ChargeJobRun.objects.get_or_create(job=JOB_NAME)
    run.last_run_at, run.last_status, run.last_summary = now, status, summary[:500]
    if not failed:
        run.last_success_at = now
    run.save()
    return {'closed': closed, 'cancelled': cancelled, 'failed': failed, 'status': status, 'summary': summary}


def record_job_failure(message, now=None):
    run, _ = ChargeJobRun.objects.get_or_create(job=JOB_NAME)
    run.last_run_at, run.last_status, run.last_summary = now or timezone.now(), 'FAILED', message[:500]
    run.save()


def _raise_job_alert(bill_id, consultation_id, exc, now):
    from clinical.models import SafetyEvent
    since = now - timedelta(hours=6)
    try:
        consultation = Consultation.objects.select_related('patient__branch').get(pk=consultation_id)
        if SafetyEvent.objects.filter(kind=SafetyEventKind.INTERIM_JOB_FAILED, consultation=consultation, created_at__gte=since).exists():
            return
        safety.record_event(consultation.patient.branch, SafetyEventKind.INTERIM_JOB_FAILED,
                            f"Daily interim bill #{bill_id} could not be drafted: {type(exc).__name__}. Check the midnight job.",
                            'danger', consultation)
    except Exception:                                               # noqa: BLE001 — alerting must never break the job
        pass


def job_status():
    run = ChargeJobRun.objects.filter(job=JOB_NAME).first()
    if not run:
        return {'last_run_at': None, 'last_success_at': None, 'status': 'NEVER_RUN', 'summary': ''}
    return {'last_run_at': run.last_run_at, 'last_success_at': run.last_success_at, 'status': run.last_status, 'summary': run.last_summary}


# ───────────────────────── issuing ─────────────────────────

def _locked_bill(bill_id):
    probe = PharmacyBill.objects.filter(pk=bill_id).values('consultation_id').first()
    if probe is None:
        raise ClinicalError("Bill not found.", 'not_found', 404)
    if probe['consultation_id']:
        Consultation.objects.select_for_update().get(pk=probe['consultation_id'])
    return PharmacyBill.objects.select_for_update().select_related('branch', 'patient').get(pk=bill_id)


@transaction.atomic
def issue_bill(user, bill_id):
    """
    The pharmacist reviews and ISSUES a bill: from then on it never gets a new line (R10).
      INTERIM  must be DRAFT (the day is over)         TOPUP / OP_TREATMENT / legacy TREATMENT   OPEN or DRAFT
    Nothing is dispensed (D34) — the bill goes straight to COMPLETED, ready to be paid.
    """
    bill = _locked_bill(bill_id)
    if bill.bill_kind == 'FINAL':
        raise ClinicalError("Use the discharge-bill action for this bill.", 'invalid', 400)
    if bill.bill_kind not in NURSE_LINE_KINDS:
        raise ClinicalError("Only treatment, interim and top-up bills are issued here.", 'invalid', 400)
    if bill.bill_status in ISSUED:
        return bill                                                 # idempotent retry
    if bill.bill_kind == 'INTERIM' and bill.bill_status != 'DRAFT':
        raise ClinicalError("Today's bill is still open. It can be issued after midnight, when the day is closed.", 'day_open', 409)
    if bill.bill_status not in EDITABLE:
        raise ClinicalError(f"This bill is {bill.bill_status.lower()} and cannot be issued.", 'locked', 409)
    _recalculate_bill_totals(bill)
    bill.refresh_from_db()
    if not _live_lines_exist(bill) or _d(bill.total_amount) <= 0:
        raise ClinicalError("There is nothing to bill: every entry is voided or free.", 'empty', 409)
    PharmacyBill.objects.filter(pk=bill.pk).update(
        bill_status='COMPLETED', issued_at=timezone.now(), issued_by=user)
    bill.refresh_from_db()
    _audit(user, 'UPDATE', bill, f"{KIND_LABEL.get(bill.bill_kind, 'Bill')} {bill.bill_number} issued",
           f"total {_fmt(bill.total_amount)}; issued by {_who(user)}", bill.branch)
    return bill


# ───────────────────────── discharge bill ─────────────────────────

_PROVIDERS = {}


def register_section_provider(name, fetch, mark=None, enabled=True):
    """
    Plug a section into the discharge bill (H2). `fetch(consultation)` -> list of dicts
    {section, description, quantity, unit_price, gst_percentage, line_date, source_kind, source_id};
    `mark(consultation_id, bill_id, user)` locks the source rows once they are on an issued bill.
    Stage 8 registers the hospital-run Lab section; until then it is a disabled stub.
    """
    _PROVIDERS[name] = {'fetch': fetch, 'mark': mark, 'enabled': enabled}


def _service_charge_lines(consultation):
    rows = []
    for v in service_charges.held_visits(consultation.pk):
        rows.append({'section': 'VISITS', 'description': f"Doctor visit — {v.doctor_name}", 'quantity': Decimal('1'),
                     'unit_price': v.amount, 'gst_percentage': v.gst_percentage,
                     'line_date': timezone.localdate(v.visited_at), 'source_kind': 'VISIT', 'source_id': v.pk})
    for n in service_charges.held_nursing(consultation.pk):
        rows.append({'section': 'NURSING', 'description': n.description, 'quantity': n.quantity, 'unit_price': n.unit_price,
                     'gst_percentage': n.gst_percentage, 'line_date': n.charge_date, 'source_kind': 'NURSING', 'source_id': n.pk})
    return rows


def _mark_service_charges(consultation_id, bill_id, user):
    service_charges.mark_billed(consultation_id, bill_id, user)


def _lab_fetch(consultation):
    from pharmacist import stay_lab
    return stay_lab.fetch(consultation)                              # [] at a THIRD_PARTY-lab branch (D53)


def _lab_mark(consultation_id, bill_id, user):
    from pharmacist import stay_lab
    stay_lab.mark(consultation_id, bill_id, user)


register_section_provider('service_charges', _service_charge_lines, _mark_service_charges)
register_section_provider('lab', _lab_fetch, _lab_mark, enabled=True)    # Stage 8: hospital-run lab branches only (D53)


# ───────────────────────── one bill at discharge: the day / treatment bills are folded into the discharge bill ─────────────────────────

MERGE_KINDS = ('INTERIM', 'TOPUP', 'TREATMENT')
LINE_MODELS = (PharmacyBillAdministeredItem, PharmacyBillProcedureItem, PharmacyBillSupplyItem)


def _can_merge(bill):
    """
    A not-yet-issued day / treatment bill is folded INTO the discharge bill, so the patient gets ONE bill. Only when that
    changes no money: nothing received, no bill-level discount or margin that would be lost. Anything else is issued on its
    own as before and shows in the statement as "billed earlier".
    """
    return (_d(paid_amount(bill)) == ZERO and _d(bill.discount_amount) == ZERO and _d(bill.margin_adjustment) == ZERO)


def mergeable_bills(consultation_id):
    """The editable day / treatment / top-up bills that the discharge bill will absorb (those with live lines)."""
    return [b for b in account_bills(consultation_id).filter(bill_kind__in=MERGE_KINDS, bill_status__in=EDITABLE)
            if _live_lines_exist(b) and _can_merge(b)]


def _final_inputs(final):
    """(held service lines, bills to absorb) for a DRAFT discharge bill; (None, []) once it is issued."""
    if final.bill_kind == 'FINAL' and final.bill_status == 'DRAFT':
        return (held_lines(Consultation.objects.get(pk=final.consultation_id)), mergeable_bills(final.consultation_id))
    return None, []


def _merge_into(final, src, user):
    """Move every nurse-recorded line (medicines, procedures, supplies / equipment) of `src` onto the discharge bill."""
    moved = 0
    for model in LINE_MODELS:
        moved += model.objects.filter(bill=src).update(bill=final)
    _recalculate_bill_totals(src)
    PharmacyBill.objects.filter(pk=src.pk).update(bill_status='CANCELLED', notes=f"Merged into discharge bill {final.bill_number}.")
    _audit(user, 'UPDATE', src, f"{KIND_LABEL.get(src.bill_kind, 'Bill')} {src.bill_number} merged into {final.bill_number}",
           f"{moved} line(s) moved to the discharge bill by {_who(user)}", final.branch)
    return moved


def held_lines(consultation):
    out = []
    for p in _PROVIDERS.values():
        if p['enabled']:
            out.extend(p['fetch'](consultation))
    return out


def _lab_section_active(bill=None):
    """The Lab section is shown only where the hospital runs the lab (Stage 8, per branch)."""
    if not _PROVIDERS['lab']['enabled']:
        return False
    from pharmacist import stay_lab
    return bill is None or stay_lab.branch_runs_lab(bill.branch)


def _final_for(account):
    return account.final_bill if account.final_bill_id else None


@transaction.atomic
def generate_final(user, consultation_id):
    """Manual "Generate discharge bill" (H2): a DRAFT FINAL bill. Idempotent — a second call returns the same draft."""
    consultation = Consultation.objects.select_for_update().select_related('patient__branch').filter(pk=consultation_id).first()
    if consultation is None:
        raise ClinicalError("Patient not found.", 'not_found', 404)
    stay = Stay.objects.filter(consultation=consultation).order_by('-stay_id').first()
    if stay is None:
        raise ClinicalError("This consultation has no Observation / IP stay.", 'no_stay', 409)
    account = StayAccount.ensure(consultation, stay)
    final = _final_for(account)
    if final is not None:
        if final.bill_status in ISSUED:
            raise ClinicalError("The discharge bill is already issued. Later usage goes on a top-up bill.", 'already_issued', 409)
        if final.bill_status == 'DRAFT':
            return final
    started = timezone.localdate(Stay.objects.filter(consultation=consultation).order_by('stay_id').first().started_at)
    final = bedside._create_bill(consultation, user, kind='FINAL', code='DIS', bill_date=timezone.localdate(), stay=stay,
                                 period=(started, timezone.localdate()), label='Discharge bill')
    PharmacyBill.objects.filter(pk=final.pk).update(bill_status='DRAFT')
    account.final_bill = final
    account.save(update_fields=['final_bill', 'updated_at'])
    final.refresh_from_db()
    return final


@transaction.atomic
def issue_final(user, bill_id):
    """
    Issue the discharge bill (D13/D54/D56), all in ONE transaction:
      1. every day / treatment bill still OPEN / DRAFT is MERGED into this bill (its lines move here and it is cancelled), or
         auto-cancelled when empty, or — if money was already received on it or it carries a discount — issued on its own;
      2. the held doctor-visit / nursing / lab lines are copied as service lines and their sources locked (mark_billed);
      3. totals are computed by the single totals function; the bill becomes COMPLETED and the account FINAL_ISSUED.
    """
    bill = _locked_bill(bill_id)
    if bill.bill_kind != 'FINAL':
        raise ClinicalError("This is not a discharge bill.", 'invalid', 400)
    if bill.bill_status in ISSUED:
        return bill
    if bill.bill_status != 'DRAFT':
        raise ClinicalError(f"This bill is {bill.bill_status.lower()}.", 'locked', 409)
    consultation = Consultation.objects.select_related('patient__branch').get(pk=bill.consultation_id)

    for other in list(account_bills(consultation.pk).filter(bill_kind__in=MERGE_KINDS, bill_status__in=EDITABLE)
                      .select_for_update()):
        if not _live_lines_exist(other):
            PharmacyBill.objects.filter(pk=other.pk).update(bill_status='CANCELLED', notes='Auto-cancelled at discharge: no billable entries.')
            continue
        if _can_merge(other):                                         # ONE bill: its lines move onto the discharge bill
            _merge_into(bill, other, user)
            continue
        if other.bill_kind == 'INTERIM' and other.bill_status == 'OPEN':
            PharmacyBill.objects.filter(pk=other.pk).update(bill_status='DRAFT')      # force the day closed first
        issue_bill(user, other.pk)

    StayBillServiceLine.objects.filter(bill=bill).delete()                           # a retry after a failure rebuilds cleanly
    for row in held_lines(consultation):
        StayBillServiceLine(bill=bill, section=row['section'], description=row['description'][:300], quantity=row['quantity'],
                            unit_price=row['unit_price'], gst_percentage=row['gst_percentage'], line_date=row['line_date'],
                            source_kind=row['source_kind'], source_id=row['source_id']).save()
    for p in _PROVIDERS.values():
        if p['enabled'] and p['mark']:
            p['mark'](consultation.pk, bill.pk, user)
    _recalculate_bill_totals(bill)
    PharmacyBill.objects.filter(pk=bill.pk).update(bill_status='COMPLETED', issued_at=timezone.now(), issued_by=user)
    bill.refresh_from_db()
    account = StayAccount.objects.select_for_update().get(consultation=consultation)
    account.status = 'FINAL_ISSUED'
    account.save(update_fields=['status', 'updated_at'])
    _audit(user, 'UPDATE', bill, f"Discharge bill {bill.bill_number} issued",
           f"total {_fmt(bill.total_amount)}; {bill.service_lines.count()} service line(s); issued by {_who(user)}", bill.branch)
    return bill


# ───────────────────────── document (Detailed / Summary) ─────────────────────────

def _split_gst(sections, authoritative_gst):
    """
    Largest-remainder split of `authoritative_gst` (the bill's STORED GST) between sections, so the section GSTs add up to
    the bill GST exactly. `sections` is {key: exact_unrounded_gst}. Returns {key: Decimal 2dp}.
    """
    floors = {k: v.quantize(CENT, rounding=ROUND_FLOOR) for k, v in sections.items()}
    rest = int(((authoritative_gst - sum(floors.values(), ZERO)) / CENT).to_integral_value(rounding=ROUND_HALF_UP))
    order = sorted(sections, key=lambda k: (sections[k] - floors[k], k), reverse=True)
    out = dict(floors)
    i = 0
    while rest > 0 and order:
        out[order[i % len(order)]] += CENT
        rest -= 1
        i += 1
    return out


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def _day(dt):
    return timezone.localtime(dt).date().isoformat() if dt else None


def _bill_lines(bill, include_voided=False, preview_service=None, merge_from=()):
    """Every line of ONE bill as plain dicts: {section, category, key, description, detail, quantity, rate, gst_percentage, amount, ...}."""
    lines = []
    adm = PharmacyBillAdministeredItem.objects.filter(bill=bill).select_related('medicine', 'batch', 'task_completion__done_by', 'task_completion__task__order', 'voided_by')
    for l in adm:
        order = l.task_completion.task.order if l.task_completion_id else None
        cat = 'PROCEDURE_MEDICINE' if (order and order.kind == 'PROCEDURE') else 'OTHER_MEDICINE'
        lines.append(dict(section='MEDICINES', category=cat, source_order_id=order.order_id if order else None,
                          key=f"A{l.pk}", description=f"{l.medicine.name}", detail=f"batch {l.batch.batch_number}",
                          quantity=Decimal(l.quantity), rate=l.unit_mrp, gst_percentage=l.gst_percentage, amount=l.item_total,
                          source='administered', at=l.given_at, by=_name(l.task_completion.done_by if l.task_completion_id else None),
                          late_for=l.late_for_date if l.is_late_entry else None, voided=l.voided, void_reason=l.void_reason))
    for l in PharmacyBillProcedureItem.objects.filter(bill=bill).select_related('procedure', 'task_completion__done_by', 'task_completion__task'):
        order_id = l.task_completion.task.order_id if l.task_completion_id else None
        lines.append(dict(section='PROCEDURES', category='PROCEDURE', source_order_id=order_id,
                          key=f"P{l.pk}", description=l.display_name, detail='nurse-added' if l.source == 'NURSE_ADDED' else '',
                          quantity=Decimal(l.quantity), rate=l.unit_charge, gst_percentage=l.gst_percentage, amount=l.item_total,
                          source='procedure', at=l.given_at, by=_name(l.task_completion.done_by if l.task_completion_id else None),
                          late_for=l.late_for_date if l.is_late_entry else None, voided=l.voided, void_reason=l.void_reason))
    for l in PharmacyBillSupplyItem.objects.filter(bill=bill).select_related('supply_item', 'usage_log__used_by', 'usage_log__order'):
        order = l.usage_log.order if l.usage_log_id else None
        if order and order.kind == 'PROCEDURE':
            cat = 'PROCEDURE_SUPPLY'
        elif l.supply_item.category == 'SURGICAL':
            cat = 'SURGICAL_SUPPLY'
        else:
            cat = 'OTHER_SUPPLY'
        lines.append(dict(section='SURGICALS', category=cat, source_order_id=order.order_id if order else None,
                          key=f"S{l.pk}", description=l.supply_item.name, detail='',
                          quantity=Decimal(l.quantity), rate=l.unit_mrp, gst_percentage=l.gst_percentage, amount=l.item_total,
                          source='used', at=l.used_at, by=_name(l.usage_log.used_by),
                          late_for=l.late_for_date if l.is_late_entry else None, voided=l.voided, void_reason=l.void_reason))
    if preview_service is not None:                                  # draft discharge bill: live preview of the held lines
        rows = [(r, None) for r in preview_service]
    else:
        rows = [({'section': s.section, 'description': s.description, 'quantity': s.quantity, 'unit_price': s.unit_price,
                  'gst_percentage': s.gst_percentage, 'line_date': s.line_date, 'source_id': s.pk,
                  'amount': s.item_total}, s) for s in StayBillServiceLine.objects.filter(bill=bill)]
    for r, _ in rows:
        amount = r.get('amount')
        if amount is None:
            amount = money(Decimal(str(r['unit_price'])) * Decimal(str(r['quantity'])), 'amount')
        lines.append(dict(section=r['section'], category=r['section'], source_order_id=None,
                          key=f"V{r.get('source_id')}", description=r['description'], detail='',
                          quantity=Decimal(str(r['quantity'])), rate=r['unit_price'], gst_percentage=r['gst_percentage'], amount=amount,
                          source='service', at=None, on=r['line_date'], by=None, late_for=None, voided=False, void_reason=''))
    for src in merge_from:                                           # draft discharge bill: preview of the bills it will absorb
        lines.extend(_bill_lines(src, include_voided=True))
    if not include_voided:
        lines = [l for l in lines if not l['voided']]
    return lines


def _bill_numbers(bill, lines):
    """(subtotal, gst, discount, total) of a bill — the STORED figures; a draft discharge bill is computed with the same rule."""
    live = [l for l in lines if not l['voided']]
    exact = sum((_d(l['amount']) * _d(l['gst_percentage']) / 100 for l in live), ZERO)
    if bill.bill_kind == 'FINAL' and bill.bill_status == 'DRAFT':
        subtotal = sum((_d(l['amount']) for l in live), ZERO)
        gst = money(exact, 'gst')
        return subtotal, gst, ZERO, subtotal + gst
    return _d(bill.subtotal), _d(bill.gst_amount), _d(bill.discount_amount), _d(bill.total_amount)


def _sections(lines, gst_total, detailed):
    by = {k: [] for k, _ in SECTIONS}
    for l in lines:
        if not l['voided']:
            by[l['section']].append(l)
    exact = {k: sum((_d(l['amount']) * _d(l['gst_percentage']) / 100 for l in v), ZERO) for k, v in by.items()}
    gst = _split_gst(exact, gst_total)
    out = []
    for key, label in SECTIONS:
        rows = by[key]
        amount = sum((_d(l['amount']) for l in rows), ZERO)
        sec = {'key': key, 'label': label, 'count': len(rows), 'amount': _fmt(amount), 'gst': _fmt(gst[key]),
               'total': _fmt(amount + gst[key]), '_amount': amount, '_gst': gst[key]}
        if detailed:
            sec['lines'] = [_line_out(l) for l in rows]
        out.append(sec)
    return out


def _categories(lines, gst_total, detailed):
    by = {k: [] for k, _ in CATEGORIES}
    for l in lines:
        if not l['voided']:
            cat = l.get('category') or l['section']
            if cat in by:
                by[cat].append(l)
    exact = {k: sum((_d(l['amount']) * _d(l['gst_percentage']) / 100 for l in v), ZERO) for k, v in by.items()}
    gst = _split_gst(exact, gst_total)
    out = []
    for key, label in CATEGORIES:
        rows = by[key]
        amount = sum((_d(l['amount']) for l in rows), ZERO)
        cat = {'key': key, 'label': label, 'count': len(rows), 'amount': _fmt(amount), 'gst': _fmt(gst[key]),
               'total': _fmt(amount + gst[key]), '_amount': amount, '_gst': gst[key]}
        if detailed:
            cat['lines'] = [_line_out(l) for l in rows]
        out.append(cat)
    return out


def _line_out(l):
    gst = money(_d(l['amount']) * _d(l['gst_percentage']) / 100, 'gst')          # informational per-line figure only
    at = l.get('at')
    return {'description': l['description'], 'detail': l['detail'], 'quantity': str(l['quantity'].normalize()) if l['quantity'] == l['quantity'].to_integral() else str(l['quantity']),
            'rate': _fmt(l['rate']), 'unit_price': _fmt(l['rate']),
            'gst_percentage': str(_d(l['gst_percentage']).normalize()), 'gst': _fmt(gst), 'amount': _fmt(l['amount']), 'total': _fmt(l['amount']),
            'source': l['source'], 'source_order_id': l.get('source_order_id'), 'category': l.get('category'),
            'at': at.isoformat() if at else None,
            'date': _day(at) if at else (l.get('on').isoformat() if l.get('on') else None),
            'time': timezone.localtime(at).strftime('%H:%M') if at else None,
            'late_entry': bool(l['late_for']), 'late_for_date': l['late_for'].isoformat() if l['late_for'] else None, 'by': l['by']}


def _patient_block(bill):
    p = bill.patient
    return {'name': bill.get_patient_name(), 'phone': bill.get_patient_phone(),
            'gender': bill.get_patient_gender(), 'age': bill.get_patient_age(),
            'patient_id': getattr(p, 'pk', None)}


def _waiver_info(bill):
    from pharmacist import waiver
    return waiver.waiver_info(bill)


def build_document(bill, fmt='summary', include_voided=False):
    """
    The print data of ONE bill. `fmt` = 'detailed' | 'summary' (D12). Both formats come from the same section totals, so the
    numbers can never disagree. Money is returned as strings. Internal-only data (change due) is never part of it (R15).
    """
    fmt = (fmt or 'summary').lower()
    if fmt not in ('detailed', 'summary'):
        raise ClinicalError("format must be 'detailed' or 'summary'.", 'invalid', 400)
    preview, merge_from = _final_inputs(bill)
    lines = _bill_lines(bill, include_voided=False, preview_service=preview, merge_from=merge_from)
    subtotal, gst, discount, total = _bill_numbers(bill, lines)
    sections = _sections(lines, gst, fmt == 'detailed')
    categories = _categories(lines, gst, fmt == 'detailed')
    paid = paid_amount(bill)
    stay = bill.stay or (Stay.objects.filter(consultation_id=bill.consultation_id).order_by('-stay_id').first() if bill.consultation_id else None)
    doc = {
        'format': fmt,
        'branch': branch_print_header(getattr(bill, 'branch', None)),   # masthead: name / address / phone
        'bill': {'bill_id': bill.bill_id, 'bill_number': bill.bill_number, 'kind': bill.bill_kind,
                 'title': KIND_LABEL.get(bill.bill_kind, 'Bill'), 'status': bill.bill_status,
                 'draft': bill.bill_status in EDITABLE, 'cancelled': bill.bill_status == 'CANCELLED',
                 'revised': bill.revised_after_issue, 'date': bill.bill_date.isoformat(),
                 'period_start': bill.period_start.isoformat() if bill.period_start else None,
                 'period_end': bill.period_end.isoformat() if bill.period_end else None,
                 'issued_at': bill.issued_at.isoformat() if bill.issued_at else None, 'issued_by': _name(bill.issued_by),
                 'waiver': _waiver_info(bill)},                       # Stage 8: "Cancelled by manager" marker; items stay as they were
        'patient': _patient_block(bill),
        'stay': {'stay_number': stay.stay_number, 'stay_type': stay.stay_type, 'started_at': stay.started_at.isoformat(),
                 'status': stay.status} if stay else None,
        'sections': [{k: v for k, v in s.items() if not k.startswith('_')} for s in sections
                     if s['count'] or (s['key'] == 'LAB' and bill.bill_kind == 'FINAL' and _lab_section_active(bill))],
        'categories': [{k: v for k, v in c.items() if not k.startswith('_')} for c in categories
                       if c['count'] or (c['key'] == 'LAB' and bill.bill_kind == 'FINAL' and _lab_section_active(bill))],
        'totals': {'subtotal': _fmt(subtotal), 'gst': _fmt(gst), 'discount': _fmt(discount), 'grand_total': _fmt(total)},
        'payment': {'total': _fmt(total), 'paid': _fmt(paid), 'balance': _fmt(total - paid)},
        'late_entry_count': sum(1 for l in lines if l['late_for']),
    }
    if bill.bill_kind == 'FINAL':
        doc['statement'] = statement(bill, sections_detailed=(fmt == 'detailed'))
    if include_voided:
        doc['voided'] = [{'description': l['description'], 'amount': _fmt(l['amount']), 'reason': l['void_reason']}
                         for l in _bill_lines(bill, include_voided=True) if l['voided']]
    return doc


def statement(final, sections_detailed=False):
    """
    The WHOLE-STAY statement printed with the discharge bill (D13): all charges by section, minus what was billed on earlier
    bills and what has been paid. Built from each bill's own stored figures, so a charge is never counted twice.
    """
    bills = list(account_bills(final.consultation_id))
    if final.pk not in {b.pk for b in bills}:
        bills.append(final)
    sec_amount = {k: ZERO for k, _ in SECTIONS}
    sec_gst = {k: ZERO for k, _ in SECTIONS}
    cat_amount = {k: ZERO for k, _ in CATEGORIES}
    cat_gst = {k: ZERO for k, _ in CATEGORIES}
    subtotal = gst = discount = total = paid = ZERO
    earlier = []
    preview_final, merge_from = _final_inputs(final)
    absorbed = {b.pk for b in merge_from}                           # a draft discharge bill counts these as ITS OWN lines
    for b in bills:
        if b.pk in absorbed:
            continue
        preview = preview_final if (b.pk == final.pk and b.bill_status == 'DRAFT') else None
        lines = _bill_lines(b, preview_service=preview, merge_from=merge_from if b.pk == final.pk else ())
        s, g, dsc, t = _bill_numbers(b, lines)
        for sec in _sections(lines, g, False):
            sec_amount[sec['key']] += sec['_amount']
            sec_gst[sec['key']] += sec['_gst']
        for cat in _categories(lines, g, False):
            cat_amount[cat['key']] += cat['_amount']
            cat_gst[cat['key']] += cat['_gst']
        subtotal, gst, discount, total = subtotal + s, gst + g, discount + dsc, total + t
        paid += paid_amount(b)
        if b.pk != final.pk:
            earlier.append({'bill_number': b.bill_number, 'kind': b.bill_kind, 'date': b.bill_date.isoformat(),
                            'status': b.bill_status, 'total': _fmt(t), 'paid': _fmt(paid_amount(b)), 'balance': _fmt(t - paid_amount(b))})
    from pharmacist import payments
    dep_total, dep_free = payments.account_deposits(final.consultation_id)
    paid += dep_free
    own_total = _bill_numbers(final, _bill_lines(final, preview_service=preview_final, merge_from=merge_from))[3]
    return {
        'sections': [{'key': k, 'label': SECTION_LABEL[k], 'amount': _fmt(sec_amount[k]), 'gst': _fmt(sec_gst[k]),
                      'total': _fmt(sec_amount[k] + sec_gst[k])}
                    for k, _ in SECTIONS if sec_amount[k] or (k == 'LAB' and _lab_section_active(final))],
        'categories': [{'key': k, 'label': CATEGORY_LABEL[k], 'amount': _fmt(cat_amount[k]), 'gst': _fmt(cat_gst[k]),
                        'total': _fmt(cat_amount[k] + cat_gst[k])}
                       for k, _ in CATEGORIES if cat_amount[k] or (k == 'LAB' and _lab_section_active(final))],
        'subtotal': _fmt(subtotal), 'gst': _fmt(gst), 'discount': _fmt(discount), 'whole_stay_total': _fmt(total),
        'billed_on_earlier_bills': _fmt(total - own_total), 'this_bill': _fmt(own_total),
        'paid_so_far': _fmt(paid), 'balance': _fmt(max(total - paid, ZERO)), 'earlier_bills': earlier,
        'deposits': {'received': _fmt(dep_total), 'unapplied': _fmt(dep_free), 'applied': _fmt(dep_total - dep_free)},
        'is_preview': final.bill_status == 'DRAFT',
    }
