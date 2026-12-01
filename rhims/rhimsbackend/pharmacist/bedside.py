# pharmacist/bedside.py — Stage 4: nurse-recorded work -> stock deduction + TREATMENT-bill lines.
"""
Entry points
  bill_completion(completion)         called from clinical.services.on_task_completed (same transaction as the completion)
  use_supply(...)                     nurse "Use item"
  void_line(...) / void_for_completion(...)    pharmacist void, nurse undo (R9, D15, D69)
  is_completion_locked(completion)    True once any of its lines sits on a bill that is no longer OPEN
  finish_container / close_open_containers     D52
  reconcile(branch)                   stock logs <-> bill lines <-> task completions

Rules kept here
  D5/D34  a Given dose is deducted NOW; payment later deducts nothing (these lines are not dispensable lines).
  D6      only Done/Given is billed; Held/Missed/Refused create nothing.
  D50     charges go on a TREATMENT bill, never on a prescribed-medicines bill; a settled bill is never edited —
          a new top-up bill is opened instead (R10).
  R5      Decimal only; item_total EXCLUDES GST; GST is computed in _recalculate_bill_totals.
  R8/R9   every action writes an AuditLog entry naming BOTH people when they differ; corrections are voids.
"""
import logging
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from administration.audit import log_audit
from clinical import shortage as shortage_rules
from clinical.services import ClinicalError, _parse_dt, _text, active_stay_for, user_can_see_consultation_branch
from doctor.models import Consultation
from pharmacist import deduction
from pharmacist.models import (
    BillingModeChoices, IdempotencyKey, Medicine, MedicineStockLog, PatientContainer, PatientContainerDose,
    NURSE_LINE_KINDS, PharmacyBill, PharmacyBillAdministeredItem, PharmacyBillProcedureItem, PharmacyBillSupplyItem,
    StayAccount, SupplyItem, SupplyUsageLog, VoidAction, _recalculate_bill_totals, default_billing_mode,
)

logger = logging.getLogger(__name__)

TREATMENT = 'TREATMENT'
WHOLE_UNIT_TYPES = ('TABLET', 'CAPSULE')          # D52: stocked and sold one unit at a time


def _audit(user, action, obj, label, extra, branch):
    log_audit(user, 'Pharmacy', action, obj, label=label, extra=extra, branch=branch)


def _who(user):
    return getattr(user, 'username', None) or 'system'


def _shortage_error(exc, user=None):
    """StockShortage -> ClinicalError that carries (kind, item) so the OUTER request can raise ONE shortage flag
    after this transaction has rolled back."""
    if exc.available > 0:
        msg = f"Only {exc.available} of {exc.item.name} available (need {exc.needed}). Ask the pharmacy for stock."
    else:
        msg = f"{exc.item.name} is out of stock. Ask the pharmacy for stock before using it."
    err = ClinicalError(msg, 'out_of_stock', 409)
    err.shortage = (exc.kind, exc.item)
    return err


# ───────────────────────── treatment bill resolution (D50, R10) ─────────────────────────

def _next_treatment_number(branch, code='TRT'):
    """TRT = treatment / OP / top-up bills (unchanged style), INT = daily interim bill, DIS = discharge bill (D59)."""
    prefix = f"{branch.code}-{code}-"
    last = (PharmacyBill.objects.select_for_update()
            .filter(branch_id=branch.pk, bill_number__startswith=prefix).order_by('-bill_id').first())
    n = 1
    if last and last.bill_number:
        try:
            n = int(last.bill_number.split('-')[-1]) + 1
        except (ValueError, IndexError):
            pass
    return f"{prefix}{str(n).zfill(4)}"


def _create_bill(consultation, user, *, kind, code, bill_date, previous=None, stay=None, period=None,
                 interim_key=None, note='', label='Treatment bill'):
    """One creation path for every nurse-line bill. Retries when a concurrent creator took the same bill number."""
    branch = consultation.patient.branch
    try:
        consultation_bill = consultation.consultation_bill
    except (ObjectDoesNotExist, AttributeError):
        consultation_bill = None
    last_error = None
    for _ in range(5):
        try:
            with transaction.atomic():
                bill = PharmacyBill(
                    branch=branch, patient=consultation.patient, consultation=consultation,
                    consultation_bill=consultation_bill, stay=stay, bill_kind=kind, bill_status='OPEN',
                    bill_date=bill_date, bill_number=_next_treatment_number(branch, code), topup_of=previous,
                    period_start=period[0] if period else None, period_end=period[1] if period else None,
                    interim_key=interim_key, notes=note)
                bill.save()
            _audit(user, 'CREATE', bill, f"{label} {bill.bill_number} opened",
                   f"consultation #{consultation.pk}; patient {bill.get_patient_name()}"
                   f"{'; top-up of ' + previous.bill_number if previous else ''}"
                   f"{'; period ' + str(period[0]) if period else ''}", branch)
            return bill
        except (IntegrityError, ValidationError) as exc:
            last_error = exc
            if interim_key:                                          # somebody else may already have made THIS day's bill
                existing = PharmacyBill.objects.filter(interim_key=interim_key).first()
                if existing:
                    return existing
    raise ClinicalError("Could not open the treatment bill. Please try again.", 'bill_busy', 409) from last_error


def daily_billing_on(consultation):
    """Stage 6A switch + D60 cutover: a stay that already holds a Stage-4 TREATMENT bill finishes on the old process."""
    if not getattr(settings, 'STAY_DAILY_BILLING_ENABLED', False):
        return False
    return not PharmacyBill.objects.filter(consultation=consultation, bill_kind=TREATMENT, stay__isnull=False).exists()


def resolve_treatment_bill(consultation_id, user, when=None):
    """Compatibility wrapper: the bill a charge belongs on (see resolve_bill_for_line for the late-entry tag)."""
    return resolve_bill_for_line(consultation_id, user, when)[0]


def resolve_bill_for_line(consultation_id, user, when=None):
    """
    Where a nurse-recorded line goes. Returns (bill, late_for_date); late_for_date is set only for a late entry.

    Never touches the prescribed-medicines bill and is NOT subject to CreateBillView's "one active bill" guard.
    A bill that is issued / PAID / CANCELLED is never given a new line (R10). Must run inside transaction.atomic;
    the consultation row lock serialises concurrent creators.

      switch off / legacy stay : Stage-4 behaviour — one OPEN TREATMENT bill, top-up when it was settled.
      OP (no active stay)      : one OP_TREATMENT bill; after it is issued/paid the next charge opens a TOPUP bill.
      stay                     : the INTERIM bill of the hospital-time day of `when` (D11). If that day's bill is already
                                 issued the line goes on today's bill tagged "late entry for <date>"; once the discharge bill
                                 is issued, later usage goes on a TOPUP bill.
    """
    consultation = Consultation.objects.select_for_update().select_related('patient__branch').get(pk=consultation_id)
    stay = active_stay_for(consultation)
    if stay is None:                                   # OP: always the pharmacy bill, whatever STAY_DAILY_BILLING_ENABLED says
        return _resolve_op(consultation, user), None
    if not daily_billing_on(consultation):
        return _resolve_legacy(consultation, user, stay), None
    return _resolve_stay(consultation, stay, user, when or timezone.now())


def _resolve_legacy(consultation, user, stay):
    bill = (PharmacyBill.objects.select_for_update()
            .filter(consultation=consultation, bill_kind=TREATMENT, bill_status='OPEN').order_by('-bill_id').first())
    if bill:
        return bill
    previous = PharmacyBill.objects.filter(consultation=consultation, bill_kind=TREATMENT).order_by('-bill_id').first()
    return _create_bill(consultation, user, kind=TREATMENT, code='TRT', bill_date=timezone.localdate(), previous=previous,
                        stay=stay, note='Top-up treatment bill (the previous one was already settled).' if previous else '')


def _resolve_op(consultation, user):
    """
    OP (no active stay) bill resolution.
    When OP_NURSE_CHARGES_ON_PHARMACY_BILL=True (default): nurse lines join the existing open STANDARD
    bill (the pharmacist's prescribed-medicines bill), or a new STANDARD bill is opened if none exists.
    The pharmacist's CreateBillView already opens the STANDARD bill; if the nurse opens one first the
    pharmacist reuses it (the view must check for an open STANDARD bill before creating a new one).
    Legacy path (flag=False): one OP_TREATMENT bill per consultation, then TOPUP.
    """
    if getattr(settings, 'OP_NURSE_CHARGES_ON_PHARMACY_BILL', True):
        # The consultation's PRESCRIPTION bill comes first. The pharmacist's bill starts as DRAFT (not OPEN), so without
        # this the nurse's lines landed on a separate hidden bill and never showed against the prescription.
        # DRAFT/OPEN are the editable states (see is_completion_locked); READY/COMPLETED/PAID are never touched (R10).
        rx_bill = (PharmacyBill.objects.select_for_update()
                   .filter(consultation=consultation, prescription__isnull=False, bill_kind='STANDARD',
                           stay__isnull=True, bill_status__in=('DRAFT', 'OPEN')).order_by('-bill_id').first())
        if rx_bill:
            return rx_bill
        # Route nurse charges onto the normal pharmacy bill (STANDARD or TOPUP of one)
        bill = (PharmacyBill.objects.select_for_update()
                .filter(consultation=consultation, bill_kind__in=('STANDARD', 'TOPUP'),
                        stay__isnull=True, bill_status='OPEN').order_by('-bill_id').first())
        if bill:
            return bill
        # Also accept any still-open legacy OP treatment bill for this consultation (backward compat)
        legacy = (PharmacyBill.objects.select_for_update()
                  .filter(consultation=consultation, bill_kind__in=('TREATMENT', 'OP_TREATMENT'),
                          stay__isnull=True, bill_status='OPEN').order_by('-bill_id').first())
        if legacy:
            return legacy
        # No open bill at all — open a STANDARD bill (the pharmacist will reuse it)
        previous = (PharmacyBill.objects.filter(consultation=consultation,
                                                bill_kind__in=('STANDARD', 'TOPUP', 'TREATMENT', 'OP_TREATMENT'),
                                                stay__isnull=True).order_by('-bill_id').first())
        if previous and previous.bill_kind in ('STANDARD', 'TOPUP', 'TREATMENT', 'OP_TREATMENT'):
            if previous.bill_status == 'PAID':
                # Previous bill paid — open a new STANDARD top-up
                return _create_bill(consultation, user, kind='STANDARD', code='PH', bill_date=timezone.localdate(),
                                    previous=previous, note='Top-up pharmacy bill (nurse charges, previous paid).',
                                    label='Pharmacy bill')
        return _create_bill(consultation, user, kind='STANDARD', code='PH', bill_date=timezone.localdate(),
                            note='', label='Pharmacy bill')
    # Legacy path: OP_TREATMENT -> TOPUP
    kinds = ('TREATMENT', 'OP_TREATMENT', 'TOPUP')              # a Stage-4 OP bill that is still open keeps collecting
    bill = (PharmacyBill.objects.select_for_update()
            .filter(consultation=consultation, bill_kind__in=kinds, stay__isnull=True, bill_status='OPEN').order_by('-bill_id').first())
    if bill:
        return bill
    previous = (PharmacyBill.objects.filter(consultation=consultation, bill_kind__in=kinds, stay__isnull=True)
                .order_by('-bill_id').first())
    kind = 'TOPUP' if previous else 'OP_TREATMENT'
    return _create_bill(consultation, user, kind=kind, code='TRT', bill_date=timezone.localdate(), previous=previous,
                        note='Top-up treatment bill (the previous one was already settled).' if previous else '',
                        label='Treatment bill')


def _open_topup(consultation, stay, user, previous):
    bill = (PharmacyBill.objects.select_for_update()
            .filter(consultation=consultation, bill_kind='TOPUP', stay=stay, bill_status='OPEN').order_by('-bill_id').first())
    if bill:
        return bill
    return _create_bill(consultation, user, kind='TOPUP', code='TRT', bill_date=timezone.localdate(), previous=previous,
                        stay=stay, note='Top-up bill: usage recorded after the previous bill was issued.', label='Top-up bill')


def _interim_for(consultation, stay, day, user):
    key = f"{consultation.pk}:{day.isoformat()}"
    bill = PharmacyBill.objects.select_for_update().filter(interim_key=key).first()
    if bill:
        return bill
    return _create_bill(consultation, user, kind='INTERIM', code='INT', bill_date=day, stay=stay, period=(day, day),
                        interim_key=key, label='Interim bill')


def _resolve_stay(consultation, stay, user, when):
    account = StayAccount.ensure(consultation, stay)
    today = timezone.localdate()
    day = timezone.localdate(when)
    final = account.final_bill if account.final_bill_id else None
    if final is not None and final.bill_status in ('COMPLETED', 'PAID'):
        return _open_topup(consultation, stay, user, final), (day if day != today else None)
    bill = _interim_for(consultation, stay, day, user)
    if bill.bill_status in ('OPEN', 'DRAFT'):
        return bill, None
    current = _interim_for(consultation, stay, today, user)             # that day is issued: late entry on today's bill
    if current.bill_status in ('OPEN', 'DRAFT'):
        return current, day
    return _open_topup(consultation, stay, user, current), day


# ───────────────────────── billing a completed task ─────────────────────────

def _per_unit_quantity(medicine, dose_quantity):
    """D52: tablets/capsules are sold per unit; a fractional dose rounds UP to whole units. Every other PER_UNIT
    form (injection, powder, suppository, other) is ONE full piece per dose."""
    if medicine.medicine_type in WHOLE_UNIT_TYPES:
        dose = Decimal(str(dose_quantity)) if dose_quantity not in (None, '') else Decimal('1')
        return max(int(dose.to_integral_value(rounding=ROUND_CEILING)), 1)
    return 1


def bill_completion(completion, equipment=None, batch_id=None, consumed_medicines=None):
    """
    Deduct stock and add the bill line for ONE task completion. Held / Missed / Refused / non-billable orders: nothing.
    `batch_id`  (medicine tasks, and procedures that give a medicine): the batch the nurse picked; blank = oldest expiry first.
    `equipment` [(SupplyItem, qty), ...]: the equipment the nurse used for this injection / procedure. Billable items are
                billed, non-billable ones are deducted and logged only. Same transaction: all-or-nothing.
    `consumed_medicines` [{medicine_id, quantity, batch_id?}, ...]: actual medicines consumed for a PROCEDURE task
                (doctor's associated items). Only actual quantities are deducted/billed (not ordered quantities).
    """
    from clinical.models import OrderKind, TaskStatus
    if completion.outcome != TaskStatus.DONE:
        return None
    task = completion.task
    order = task.order
    if order.kind == OrderKind.MEDICINE and order.medicine_id:
        result = _bill_medicine(completion, order, batch_id)
    elif order.kind == OrderKind.PROCEDURE and order.procedure_id:
        result = _bill_procedure(completion, order)
        proc = order.procedure
        if proc.medicine_id:                                    # the drug this procedure gives: batch, stock and a bill line
            drug = _bill_medicine(completion, order, batch_id, medicine=proc.medicine, quantity=proc.medicine_quantity)
            result = list(result or []) + list(drug or [])
        # Bill actual consumed medicines from associated items (nurse records what was actually used)
        if consumed_medicines:
            result = list(result or [])
            result += _bill_consumed_medicines(completion, order, consumed_medicines)
    else:
        return None
    if equipment:
        _use_equipment(completion, order, equipment)
    return result


def _validate_consumed_medicine_entry(raw, order, branch, idx):
    """Validate one entry in consumed_medicines. Returns (medicine, qty, batch_id_or_None)."""
    from clinical.models import AssociatedItemKind
    try:
        medicine = Medicine.objects.get(pk=raw.get('medicine'), is_active=True, branch_id=branch.pk)
    except (Medicine.DoesNotExist, ValueError, TypeError):
        raise ClinicalError(f"consumed_medicines[{idx}]: unknown medicine.")
    # Must be on the order's associated items
    if not order.associated_items.filter(kind=AssociatedItemKind.MEDICINE, medicine=medicine).exists():
        raise ClinicalError(
            f"consumed_medicines[{idx}]: {medicine.name} was not on the doctor's associated items for this order.")
    try:
        qty = int(raw.get('quantity', 0))
    except (TypeError, ValueError):
        raise ClinicalError(f"consumed_medicines[{idx}]: quantity must be a whole number.")
    if qty < 0:
        raise ClinicalError(f"consumed_medicines[{idx}]: quantity cannot be negative.")
    if qty == 0:
        return medicine, 0, None, None
    # Warn (not block) if qty > ordered_quantity; store reason
    assoc = order.associated_items.filter(kind=AssociatedItemKind.MEDICINE, medicine=medicine).first()
    over_reason = None
    if qty > assoc.ordered_quantity:
        over_reason = _text(raw.get('over_quantity_reason', ''), 'over_quantity_reason', 300)
        if not over_reason:
            raise ClinicalError(
                f"consumed_medicines[{idx}]: {medicine.name}: consumed quantity ({qty}) exceeds ordered quantity "
                f"({assoc.ordered_quantity}). Provide over_quantity_reason.",
                'over_quantity_reason_required')
    batch_id = raw.get('batch_id') or None
    return medicine, qty, batch_id, over_reason


def _bill_consumed_medicines(completion, order, consumed_medicines_data):
    """Bill each actual consumed medicine from a PROCEDURE task's associated items."""
    if not consumed_medicines_data:
        return []
    branch = order.branch
    seen = set()
    results = []
    for idx, raw in enumerate(consumed_medicines_data):
        medicine, qty, batch_id, over_reason = _validate_consumed_medicine_entry(raw, order, branch, idx)
        if medicine.pk in seen:
            raise ClinicalError(f"consumed_medicines[{idx}]: {medicine.name} appears more than once.")
        seen.add(medicine.pk)
        if qty == 0:
            continue
        lines = _bill_medicine(completion, order, batch_id, medicine=medicine, quantity=qty)
        if lines:
            results.extend(lines)
        if over_reason:
            note_text = f"Over-ordered quantity used for {medicine.name}: {over_reason}"
            _audit(completion.done_by, 'UPDATE', completion, f"Over-quantity note",
                   note_text, branch)
    return results


def _bill_medicine(completion, order, batch_id=None, medicine=None, quantity=None):
    """A medicine order's dose, or (medicine + quantity given) the drug a procedure gives, e.g. one Pantop vial."""
    user = completion.done_by
    medicine = medicine or Medicine.objects.get(pk=order.medicine_id)
    mode = medicine.billing_mode or default_billing_mode(medicine.medicine_type)
    consultation_id = order.consultation_id
    patient = order.consultation.patient

    container = None
    if mode == BillingModeChoices.WHOLE_CONTAINER:
        Consultation.objects.select_for_update().get(pk=consultation_id)         # same lock the opener takes
        container = PatientContainer.objects.select_for_update().filter(
            consultation_id=consultation_id, medicine=medicine, status='OPEN').first()
        if container:                                                            # a later dose from an open bottle: no stock, no bill
            PatientContainerDose.objects.create(container=container, completion=completion)
            _audit(user, 'CREATE', container, f"Dose from open container #{container.pk}",
                   f"{medicine.name} for {patient.first_name}; completion #{completion.pk}; nothing deducted or billed", order.branch)
            return None
        qty = 1
    else:
        qty = quantity if quantity is not None else _per_unit_quantity(medicine, order.dose_quantity)

    try:
        slices = deduction.deduct_stock(
            deduction.MEDICINE, medicine, qty, branch_id=order.branch_id, batch_id=batch_id,
            remark=f"Bedside — {patient.first_name} {patient.last_name}, consultation #{consultation_id}, completion #{completion.pk}")
    except deduction.StockShortage as exc:
        raise _shortage_error(exc, user)
    except deduction.DeductionError as exc:
        raise ClinicalError(str(exc), 'stock_error', 409)

    bill, late_for = resolve_bill_for_line(consultation_id, user, completion.done_at)
    if mode == BillingModeChoices.WHOLE_CONTAINER:
        container = PatientContainer.objects.create(
            consultation_id=consultation_id, stay=active_stay_for(order.consultation), medicine=medicine,
            batch=slices[0].batch, opened_by=user, opened_at=completion.done_at)
        _audit(user, 'CREATE', container, f"Container #{container.pk} opened",
               f"{medicine.name} for {patient.first_name}; one {medicine.get_medicine_type_display().lower()} deducted and billed", order.branch)

    lines = []
    for s in slices:
        line = PharmacyBillAdministeredItem(
            bill=bill, medicine=medicine, batch=s.batch, task_completion=completion, container=container,
            quantity=s.quantity, unit_mrp=s.batch.mrp, gst_percentage=s.batch.gst_percentage,
            source='NURSE_PRN' if order.is_prn else 'NURSE_TASK', given_at=completion.done_at,
            stock_log=getattr(s.batch, '_stock_log', None), is_late_entry=bool(late_for), late_for_date=late_for)
        line.save()
        lines.append(line)
        _audit(user, 'CREATE', line, f"Bedside medicine on {bill.bill_number}",
               f"{medicine.name} x{s.quantity} batch {s.batch.batch_number}; consultation #{consultation_id}; "
               f"given by {_who(user)} at {completion.done_at:%Y-%m-%d %H:%M}; stock deducted now (not at payment)", order.branch)
    _recalculate_bill_totals(bill)

    if medicine.is_controlled:                                                   # Stage 2B left `batch` empty "until Stage 4"
        from clinical.models import ControlledDrugRegister
        ControlledDrugRegister.objects.filter(completion=completion).update(batch=slices[0].batch)
    return lines


def _bill_procedure(completion, order):
    """Procedure line only. The equipment the nurse used is posted by _use_equipment in the same transaction."""
    user = completion.done_by
    procedure = order.procedure
    bill, late_for = resolve_bill_for_line(order.consultation_id, user, completion.done_at)
    line = PharmacyBillProcedureItem(
        bill=bill, procedure=procedure, quantity=1, unit_charge=procedure.charge,
        gst_percentage=procedure.gst_percentage or 0, task_completion=completion,
        source='NURSE_ADDED' if order.is_nurse_added else 'NURSE_ORDERED', given_at=completion.done_at,
        is_late_entry=bool(late_for), late_for_date=late_for)
    line.save()
    _recalculate_bill_totals(bill)
    _audit(user, 'CREATE', line, f"Bedside procedure on {bill.bill_number}",
           f"{procedure.name}{' (nurse-added)' if order.is_nurse_added else ''}; consultation #{order.consultation_id}; "
           f"done by {_who(user)} at {completion.done_at:%Y-%m-%d %H:%M}", order.branch)
    return [line]


def _use_equipment(completion, order, equipment):
    """
    The equipment the nurse used while giving an injection / doing a procedure (syringe, cannula, gloves, swabs ...).
    Each item goes through _use_item — the one place a supply is deducted for a patient — so billable items land on the
    treatment bill and non-billable ones are deducted and logged only. All in the caller's transaction: if ANY item is
    short nothing at all is recorded and the nurse is told every short item at once.
    """
    user = completion.done_by
    consultation = order.consultation
    short, posted = [], []
    for item, qty in equipment:
        try:
            logs, bill = _use_item(user, consultation, item, qty, completion.done_at, order, 'Equipment used', completion)
            posted.append((item, qty, logs, bill))
        except deduction.StockShortage as exc:
            short.append(exc)
        except deduction.DeductionError as exc:
            raise ClinicalError(str(exc), 'stock_error', 409)
    if short:
        names = ', '.join(e.item.name for e in short)
        err = ClinicalError(
            f"Not enough stock for: {names}. Nothing was recorded. Remove those items or ask the pharmacy for stock.",
            'equipment_short', 409,
            extra={'short_items': [{'item_id': e.item.pk, 'name': e.item.name, 'needed': e.needed, 'available': e.available} for e in short]})
        err.shortages = [(e.kind, e.item) for e in short]
        raise err
    for item, qty, logs, bill in posted:
        _audit(user, 'CREATE', logs[0], f"Equipment used: {item.name} x{qty}",
               f"for {order.title}; consultation #{consultation.pk}; "
               f"{'billed on ' + bill.bill_number if bill else 'non-billable, logged only'}; recorded by {_who(user)}", order.branch)


# ───────────────────────── nurse "Use item" ─────────────────────────

def _use_item(user, consultation, item, quantity, when, order=None, note='', completion=None, source='NURSE'):
    """
    THE one place a supply item is deducted for a patient and (when billable) added to the treatment bill. Used by the
    nurse "Use item" action AND by procedure kits (Stage 5), so both follow identical stock and billing rules.
    Runs inside the caller's transaction. Raises deduction.StockShortage (nothing changed for THIS item).
    Returns (usage_logs, bill_or_None); the caller recalculates totals / audits as it needs.
    Stage 7: `source` is 'NURSE' (default, unchanged) or 'PHARMACIST' (pharmacist adds an item for a patient, D18).
    """
    slices = deduction.deduct_stock(deduction.SUPPLY, item, quantity, branch_id=consultation.patient.branch_id,
                                    remark=f"consultation #{consultation.pk}")
    stay = active_stay_for(consultation)
    billable = bool(item.is_billable)
    bill, late_for = resolve_bill_for_line(consultation.pk, user, when) if billable else (None, None)
    logs = []
    for s in slices:
        log = SupplyUsageLog.objects.create(
            supply_item=item, batch=s.batch, quantity_used=s.quantity, department='Pharmacy' if source == 'PHARMACIST' else 'Nursing', used_by=user,
            notes=note or None, balance_after=item.total_stock, patient=consultation.patient, stay=stay,
            consultation=consultation, order=order, source=source, effective_at=when,
            mrp_snapshot=s.batch.mrp if billable else None, gst_snapshot=s.batch.gst_percentage if billable else None,
            billable=billable, task_completion=completion)
        logs.append(log)
        if billable:
            PharmacyBillSupplyItem(
                bill=bill, supply_item=item, batch=s.batch, usage_log=log, quantity=s.quantity,
                unit_mrp=s.batch.mrp, gst_percentage=s.batch.gst_percentage, used_at=when,
                is_late_entry=bool(late_for), late_for_date=late_for).save()
    if billable:
        _recalculate_bill_totals(bill)
    return logs, bill


def use_supply(user, consultation_id, item_id, quantity, used_at=None, order_id=None, client_key=None, note='',
               source='NURSE', allow_backdate=False):
    """
    Returns (result_dict, created). `result_dict` carries NO prices (nurses never see MRP / MOP, D7).
    A retried request with the same key returns the FIRST result and changes nothing.
    """
    from clinical.models import Order
    from clinical.services import _require_active_consultation
    key = _text(client_key, 'client_key', 64) or None
    scope = f"SUPPLY_USE:{user.pk}"
    if key:
        prior = IdempotencyKey.objects.filter(key=key, scope=scope).first()
        if prior and prior.response:
            return prior.response, False
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise ClinicalError("Quantity must be a whole number.")
    if not (1 <= quantity <= 1000):
        raise ClinicalError("Quantity must be between 1 and 1000.")
    note = _text(note, 'note', 300)
    now = timezone.now()
    when = _parse_dt(used_at, 'used_at') or now
    if when > now + timedelta(minutes=5):
        raise ClinicalError("The time cannot be in the future.")
    if when < now - timedelta(hours=settings.MAX_BACKDATE_HOURS) and not allow_backdate:      # Stage 7: the pharmacist may backdate with a reason (H6)
        raise ClinicalError(f"That time is more than {settings.MAX_BACKDATE_HOURS} hours ago. Ask the pharmacy to record it.",
                            'backdate_approval_required')

    shortage_to_raise = None
    try:
        with transaction.atomic():
            if key:
                try:
                    with transaction.atomic():
                        idem = IdempotencyKey.objects.create(key=key, scope=scope)
                except IntegrityError:                                   # a parallel request with this key already ran
                    prior = IdempotencyKey.objects.filter(key=key, scope=scope).first()
                    if prior and prior.response:
                        return prior.response, False
                    raise ClinicalError("This request is already being processed.", 'in_progress', 409)
            consultation = Consultation.objects.select_for_update().select_related('patient__branch').filter(pk=consultation_id).first()
            if consultation is None or not user_can_see_consultation_branch(user, consultation):
                raise ClinicalError("Patient not found.", 'not_found', 404)
            _require_active_consultation(consultation)
            item = SupplyItem.objects.filter(pk=item_id, is_active=True).first()
            if item is None or item.branch_id != consultation.patient.branch_id:
                raise ClinicalError("Choose an item from the supply list.", 'not_found', 404)
            order = None
            if order_id:
                order = Order.objects.filter(pk=order_id, consultation=consultation).first()
                if order is None:
                    raise ClinicalError("That procedure order does not belong to this patient.")
            try:
                logs, bill = _use_item(user, consultation, item, quantity, when, order, note, source=source)
            except deduction.StockShortage as exc:
                raise _shortage_error(exc, user)
            billable = bill is not None
            _audit(user, 'CREATE', logs[0], f"Supply {'added by pharmacist' if source == 'PHARMACIST' else 'used'}: {item.name} x{quantity}",
                   f"consultation #{consultation.pk}; patient {consultation.patient.first_name}; "
                   f"{'billed on ' + bill.bill_number if billable else 'non-billable, logged only'}; used at {when:%Y-%m-%d %H:%M}"
                   f"{'; procedure order #' + str(order.pk) if order else ''}", consultation.patient.branch)
            result = {'ok': True, 'item_id': item.pk, 'item_name': item.name, 'quantity': quantity, 'billable': billable,
                      'usage_ids': [l.pk for l in logs], 'used_at': when.isoformat()}
            if key:
                idem.response = result                                   # by primary key: no index-range locks on the unique key
                idem.save(update_fields=['response'])
            return result, True
    except ClinicalError as exc:
        shortage_to_raise = getattr(exc, 'shortage', None)
        if not shortage_to_raise:
            raise
        err = exc
    # the transaction above has rolled back; record the shortage flag OUTSIDE it so it survives (D16)
    kind, item = shortage_to_raise
    shortage_rules.safe_raise_shortage(kind, item, user, f"Nurse could not use it (consultation #{consultation_id})")
    raise err


# ───────────────────────── containers (D52) ─────────────────────────

def finish_container(user, container_id):
    """Nurse marks the bottle/tube Finished; the next dose opens (and bills) a new one."""
    c = PatientContainer.objects.select_for_update().select_related('consultation__patient__branch', 'medicine').filter(pk=container_id).first()
    if c is None or not user_can_see_consultation_branch(user, c.consultation):
        raise ClinicalError("Container not found.", 'not_found', 404)
    if c.status == 'FINISHED':
        return c
    if c.status != 'OPEN':
        raise ClinicalError("This container is not open.", 'not_open', 409)
    c.status, c.finished_by, c.finished_at, c.close_reason = 'FINISHED', user, timezone.now(), 'NURSE'
    c.save()
    _audit(user, 'UPDATE', c, f"Container #{c.pk} finished", f"{c.medicine.name} for {c.consultation.patient.first_name}", c.consultation.patient.branch)
    return c


def close_open_containers(consultation, reason, user=None, medicine_id=None):
    """Order stopped / discharge: close what is still open. Returns how many."""
    qs = PatientContainer.objects.select_for_update().filter(consultation=consultation, status='OPEN')
    if medicine_id:
        qs = qs.filter(medicine_id=medicine_id)
    n = 0
    for c in list(qs):
        c.status, c.finished_by, c.finished_at, c.close_reason = 'FINISHED', user, timezone.now(), reason
        c.save()
        _audit(user, 'UPDATE', c, f"Container #{c.pk} closed ({reason})", f"{c.medicine.name}", consultation.patient.branch)
        n += 1
    return n


# ───────────────────────── void / return (R9, D15, D69) ─────────────────────────

def _line_for(kind, line_id):
    model = {'administered': PharmacyBillAdministeredItem, 'supply': PharmacyBillSupplyItem, 'procedure': PharmacyBillProcedureItem}.get(kind)
    if model is None:
        raise ClinicalError("Unknown line type.", 'invalid', 400)
    line = model.objects.select_for_update().select_related('bill').filter(pk=line_id).first()
    if line is None:
        raise ClinicalError("Entry not found.", 'not_found', 404)
    return line


def _original_actor(kind, line):
    if kind == 'supply':
        return line.usage_log.used_by
    return line.task_completion.done_by if line.task_completion_id else None


def void_line(user, kind, line_id, reason, action='', *, nurse_undo=False):
    """
    Void ONE bill line with a mandatory reason. Original rows are kept and marked voided.

    pharmacist: any entry on a treatment bill that is OPEN or COMPLETED (before payment, R10);
    nurse undo: only while the bill is still OPEN (checked by the caller through is_completion_locked).
    `action` RETURN_TO_STOCK puts the exact quantity back in the exact batch; WRITE_OFF does not (procedures: n/a).
    """
    reason = _text(reason, 'reason', 300, required=True)
    line = _line_for(kind, line_id)
    bill = PharmacyBill.objects.select_for_update().get(pk=line.bill_id)
    if bill.bill_kind not in NURSE_LINE_KINDS + ('STANDARD',):
        raise ClinicalError("Only bedside treatment-bill entries can be voided here.", 'invalid', 400)
    if line.voided:
        raise ClinicalError("This entry is already voided.", 'already_voided', 409)
    allowed = ('OPEN', 'DRAFT') if nurse_undo else ('OPEN', 'DRAFT', 'COMPLETED')      # DRAFT: day closed, not yet issued
    from pharmacist.models import Payment
    if Payment.objects.filter(bill=bill, kind='PAYMENT').exists() or bill.deposit_applications.exists():
        raise ClinicalError("Money has been received on this bill, so it is locked. Use Cancel & refund.", 'locked', 409)
    if bill.bill_status not in allowed:
        raise ClinicalError(
            "This bill is already paid or closed and is locked. A paid bill can only be reversed through the refund flow."
            if bill.bill_status == 'PAID' else f"This bill is {bill.bill_status.lower()} and cannot be changed.",
            'locked', 409)
    if kind != 'procedure':
        action = (action or '').upper()
        if action not in VoidAction.values:
            raise ClinicalError("Choose RETURN_TO_STOCK or WRITE_OFF.", 'action_required')
    else:
        action = ''
    if kind == 'administered' and line.container_id:
        later = PatientContainerDose.objects.filter(container_id=line.container_id, voided=False).exists()
        if later:
            raise ClinicalError("Later doses were given from this container. Undo those first.", 'container_in_use', 409)

    now = timezone.now()
    original = _original_actor(kind, line)
    detail = ''
    if kind == 'administered':
        if action == VoidAction.RETURN_TO_STOCK:
            line.return_stock_log = deduction.restore_stock(
                deduction.MEDICINE, line.batch_id, line.quantity,
                remark=f"Bedside entry voided by {_who(user)} — returned to stock ({line.medicine.name}, batch {line.batch.batch_number})")
        else:
            MedicineStockLog.objects.create(batch=line.batch, change_type='ADJUST', quantity_changed=0,
                                            remarks=f"Bedside entry voided by {_who(user)} — WRITTEN OFF {line.quantity} ({reason})")
        if line.container_id:
            c = PatientContainer.objects.select_for_update().get(pk=line.container_id)
            c.status, c.finished_by, c.finished_at, c.close_reason = 'VOIDED', user, now, 'VOIDED'
            c.save()
        detail = f"{line.medicine.name} x{line.quantity} batch {line.batch.batch_number}"
    elif kind == 'supply':
        log = SupplyUsageLog.objects.select_for_update().get(pk=line.usage_log_id)
        if action == VoidAction.RETURN_TO_STOCK:
            deduction.restore_stock(deduction.SUPPLY, line.batch_id, line.quantity,
                                    remark=f"voided by {_who(user)}")
        log.voided, log.void_reason, log.void_action, log.voided_by, log.voided_at = True, reason, action, user, now
        log.save(update_fields=['voided', 'void_reason', 'void_action', 'voided_by', 'voided_at'])
        detail = f"{line.supply_item.name} x{line.quantity} batch #{line.batch_id}"
    else:
        detail = f"{line.display_name} x{line.quantity}"

    line.voided, line.void_reason, line.void_action, line.voided_by, line.voided_at = True, reason, action, user, now
    # return_stock_log exists on medicine ('administered') lines only. It was set above on a RETURN_TO_STOCK void and MUST be saved, or the
    # nightly STOCK reconciliation reports 'return_missing' for every such void. (A bare one-line add to update_fields would crash supply/procedure voids.)
    fields = ['voided', 'void_reason', 'void_action', 'voided_by', 'voided_at']
    if kind == 'administered':
        fields.append('return_stock_log')
    line.save(update_fields=fields)
    _recalculate_bill_totals(bill)
    if bill.bill_status == 'COMPLETED' and bill.bill_kind in ('INTERIM', 'TOPUP', 'OP_TREATMENT', 'STANDARD'):
        PharmacyBill.objects.filter(pk=bill.pk).update(revised_after_issue=True)      # issued but unpaid: printed as "Revised"

    same = original is not None and original.pk == user.pk
    _audit(user, 'UPDATE', line, f"Bedside entry voided on {bill.bill_number}",
           f"{kind}: {detail}; reason: {reason}; action: {action or 'n/a'}; "
           f"original entry by {_who(original)}; corrected by {_who(user)}{'' if not same else ' (same person)'}",
           bill.branch)
    return line


def void_for_completion(completion, user, reason):
    """Nurse undo of her own completion (D69): void every bedside line it created."""
    from clinical.models import ControlledDrugRegister
    controlled = ControlledDrugRegister.objects.filter(completion=completion).exists()
    n = 0
    for line in list(completion.administered_lines.select_for_update().filter(voided=False)):
        # A controlled drug is never silently put back on the shelf by a nurse: it is written off, and the
        # register entry is voided by the existing Stage 2B undo.
        void_line(user, 'administered', line.pk, reason, VoidAction.WRITE_OFF if controlled else VoidAction.RETURN_TO_STOCK, nurse_undo=True)
        n += 1
    pl = PharmacyBillProcedureItem.objects.filter(task_completion=completion, voided=False).first()
    if pl:
        void_line(user, 'procedure', pl.pk, reason, nurse_undo=True)
        n += 1
    for sl in list(PharmacyBillSupplyItem.objects.select_for_update().filter(usage_log__task_completion=completion, voided=False)):
        void_line(user, 'supply', sl.pk, reason, VoidAction.RETURN_TO_STOCK, nurse_undo=True)      # Stage 5: the procedure's kit items go back too
        n += 1
    for lg in list(SupplyUsageLog.objects.select_for_update().filter(task_completion=completion, voided=False, billable=False)):
        deduction.restore_stock(deduction.SUPPLY, lg.batch_id, lg.quantity_used, remark=f"procedure undone by {_who(user)}")   # non-billable kit item
        lg.voided, lg.void_reason, lg.void_action, lg.voided_by, lg.voided_at = True, reason, VoidAction.RETURN_TO_STOCK, user, timezone.now()
        lg.save(update_fields=['voided', 'void_reason', 'void_action', 'voided_by', 'voided_at'])
        n += 1
    dose = PatientContainerDose.objects.select_for_update().filter(completion=completion, voided=False).first()
    if dose:
        dose.voided = True
        dose.save(update_fields=['voided'])
        _audit(user, 'UPDATE', dose.container, f"Container dose undone (container #{dose.container_id})", f"completion #{completion.pk}; reason: {reason}", completion.task.order.branch)
        n += 1
    return n


def is_completion_locked(completion):
    """True once ANY live line of this completion sits on an ISSUED bill (D69 / R10). OPEN and DRAFT (a closed day that
    the pharmacist has not issued yet) can still be undone by the nurse."""
    editable = ('OPEN', 'DRAFT')
    if PharmacyBillAdministeredItem.objects.filter(task_completion=completion, voided=False).exclude(bill__bill_status__in=editable).exists():
        return True
    if PharmacyBillSupplyItem.objects.filter(usage_log__task_completion=completion, voided=False).exclude(bill__bill_status__in=editable).exists():
        return True
    return PharmacyBillProcedureItem.objects.filter(task_completion=completion, voided=False).exclude(bill__bill_status__in=editable).exists()


def locked_completion_ids(completion_ids):
    """Stage 9: the subset of these completions for which is_completion_locked() is True — three queries for the whole list."""
    ids = list(completion_ids)
    if not ids:
        return set()
    editable = ('OPEN', 'DRAFT')
    out = set(PharmacyBillAdministeredItem.objects.filter(task_completion_id__in=ids, voided=False).exclude(bill__bill_status__in=editable)
              .values_list('task_completion_id', flat=True))
    out |= set(PharmacyBillSupplyItem.objects.filter(usage_log__task_completion_id__in=ids, voided=False).exclude(bill__bill_status__in=editable)
               .values_list('usage_log__task_completion_id', flat=True))
    out |= set(PharmacyBillProcedureItem.objects.filter(task_completion_id__in=ids, voided=False).exclude(bill__bill_status__in=editable)
               .values_list('task_completion_id', flat=True))
    return out


# ───────────────────────── reconciliation ─────────────────────────

def reconcile(branch=None):
    """
    Compare stock logs <-> bill lines <-> task completions. Returns a list of {code, message, ref}; empty = consistent.
    Completions older than the first bedside line are ignored (they pre-date go-live, D60).
    """
    from clinical.models import OrderKind, TaskCompletion
    problems = []

    def add(code, message, ref):
        problems.append({'code': code, 'message': message, 'ref': ref})

    adm = PharmacyBillAdministeredItem.objects.select_related('batch', 'medicine', 'bill', 'stock_log', 'return_stock_log', 'task_completion')
    sup = PharmacyBillSupplyItem.objects.select_related('usage_log', 'bill', 'supply_item')
    if branch is not None:
        adm = adm.filter(bill__branch=branch)
        sup = sup.filter(bill__branch=branch)

    for l in adm:
        if l.stock_log_id is None:
            add('line_without_deduction', f"Administered line #{l.pk} ({l.medicine.name}) has no stock deduction.", {'line': l.pk})
        elif l.stock_log.quantity_changed != -l.quantity or l.stock_log.batch_id != l.batch_id:
            add('quantity_mismatch', f"Administered line #{l.pk}: line says {l.quantity} from batch {l.batch_id}, stock log says {l.stock_log.quantity_changed} on batch {l.stock_log.batch_id}.", {'line': l.pk})
        if l.voided and l.void_action == VoidAction.RETURN_TO_STOCK and l.return_stock_log_id is None:
            add('return_missing', f"Administered line #{l.pk} was voided back to stock but no stock return was recorded.", {'line': l.pk})
        if l.voided and l.void_action == VoidAction.WRITE_OFF and l.return_stock_log_id is not None:
            add('return_unexpected', f"Administered line #{l.pk} was written off but stock was also returned.", {'line': l.pk})
        if l.task_completion.voided and not l.voided:
            add('completion_voided_line_live', f"Completion #{l.task_completion_id} was undone but line #{l.pk} is still billed.", {'line': l.pk})

    # deduction without a line: bedside stock logs that no line points to
    logs = MedicineStockLog.objects.filter(remarks__startswith='Bedside —', change_type='OUT')
    if branch is not None:
        logs = logs.filter(batch__medicine__branch=branch)
    linked = set(PharmacyBillAdministeredItem.objects.exclude(stock_log__isnull=True).values_list('stock_log_id', flat=True))
    for lg in logs:
        if lg.pk not in linked:
            add('deduction_without_line', f"Stock log #{lg.pk} ({-lg.quantity_changed} from batch {lg.batch_id}) has no bill line.", {'stock_log': lg.pk})

    for l in sup:
        if l.usage_log.quantity_used != l.quantity or l.usage_log.batch_id != l.batch_id:
            add('quantity_mismatch', f"Supply line #{l.pk}: line {l.quantity} vs usage log {l.usage_log.quantity_used}.", {'line': l.pk})
        if l.usage_log.voided != l.voided:
            add('void_mismatch', f"Supply line #{l.pk} and its usage log disagree about being voided.", {'line': l.pk})
    orphan_use = SupplyUsageLog.objects.filter(source='NURSE', billable=True, bill_line__isnull=True)
    if branch is not None:
        orphan_use = orphan_use.filter(supply_item__branch=branch)
    for u in orphan_use:
        add('usage_without_line', f"Supply usage #{u.pk} ({u.supply_item.name} x{u.quantity_used}) was billable but has no bill line.", {'usage_log': u.pk})

    for pl in PharmacyBillProcedureItem.objects.filter(task_completion__isnull=False, task_completion__voided=True, voided=False):
        if branch is None or pl.bill.branch_id == branch.pk:
            add('completion_voided_line_live', f"Completion #{pl.task_completion_id} was undone but procedure line #{pl.pk} is still billed.", {'line': pl.pk})

    for sl in sup.filter(usage_log__task_completion__voided=True, voided=False):
        add('completion_voided_line_live', f"Completion #{sl.usage_log.task_completion_id} was undone but its kit line #{sl.pk} is still billed.", {'line': sl.pk})

    # completions with no deduction / line (only from the first bedside line onwards)
    first = (PharmacyBillAdministeredItem.objects.order_by('created_at').values_list('created_at', flat=True).first())
    first_p = PharmacyBillProcedureItem.objects.filter(task_completion__isnull=False).order_by('task_completion__created_at').values_list('task_completion__created_at', flat=True).first()
    starts = [t for t in (first, first_p) if t]
    if starts:
        since = min(starts)
        comps = TaskCompletion.objects.filter(outcome='DONE', voided=False, created_at__gte=since).select_related('task__order')
        if branch is not None:
            comps = comps.filter(task__order__branch=branch)
        comps = list(comps)
        ids = [c.pk for c in comps]
        # Stage 9: three queries for ALL completions instead of one or two per completion (output unchanged)
        with_adm = set(PharmacyBillAdministeredItem.objects.filter(task_completion_id__in=ids).values_list('task_completion_id', flat=True))
        with_dose = set(PatientContainerDose.objects.filter(completion_id__in=ids, voided=False).values_list('completion_id', flat=True))
        with_proc = set(PharmacyBillProcedureItem.objects.filter(task_completion_id__in=ids, voided=False).values_list('task_completion_id', flat=True))
        for c in comps:
            o = c.task.order
            if o.kind == OrderKind.MEDICINE and o.medicine_id:
                has = c.pk in with_adm or c.pk in with_dose
                if not has:
                    add('completion_without_line', f"Dose completion #{c.pk} ({o.title}) has no deduction or bill line.", {'completion': c.pk})
            elif o.kind == OrderKind.PROCEDURE and o.procedure_id:
                if c.pk not in with_proc:
                    add('completion_without_line', f"Procedure completion #{c.pk} ({o.title}) has no bill line.", {'completion': c.pk})
    return problems


# ───────────────────────── pharmacist Prescriptions queue: nurse-given work, auto-fetched ─────────────────────────

def treatment_items_by_consultation(consultation_ids):
    """
    What the nurse has actually given / done for each consultation (give-now and scheduled treatment orders), so the
    pharmacist's Prescriptions page shows it next to the doctor's prescribed medicines without anyone re-typing it.
    Returns {consultation_id: [row, ...]}; every row carries `billed` so an un-billed dose is visible, never hidden.
    """
    from clinical.models import OrderKind, TaskCompletion, TaskStatus
    ids = list(consultation_ids)
    out = {i: [] for i in ids}
    if not ids:
        return out

    completions = (TaskCompletion.objects
                   .filter(task__order__consultation_id__in=ids, outcome=TaskStatus.DONE, voided=False,
                           task__order__kind__in=[OrderKind.MEDICINE, OrderKind.PROCEDURE])
                   .select_related('task__order', 'done_by', 'procedure_line', 'container_dose')
                   .prefetch_related('administered_lines__bill')
                   .order_by('done_at', 'completion_id'))
    for c in completions:
        order = c.task.order
        lines = [l for l in c.administered_lines.all() if not l.voided]
        proc = getattr(c, 'procedure_line', None)
        proc = proc if proc is not None and not proc.voided else None
        amount = sum((l.item_total for l in lines), Decimal('0.00')) + (proc.item_total if proc else Decimal('0.00'))
        bill = lines[0].bill if lines else (proc.bill if proc else None)
        from_open_container = hasattr(c, 'container_dose') and not c.container_dose.voided
        qty = (sum(l.quantity for l in lines) if lines
               else (order.dose_quantity if order.kind == OrderKind.MEDICINE else 1))
        out.setdefault(order.consultation_id, []).append({
            'kind': order.kind,
            'completion_id': c.pk,
            'order_id': order.pk,
            'name': order.title,
            'quantity': str(qty) if qty is not None else '',
            'route': order.route or '',
            'frequency': order.get_frequency_display() if order.frequency else '',
            'given_at': c.done_at.isoformat() if c.done_at else None,
            'given_by': (c.done_by.get_full_name() or c.done_by.username).strip() if c.done_by_id else None,
            'amount': str(amount),
            'billed': bool(lines or proc or from_open_container),
            'from_open_container': from_open_container,
            'bill_id': bill.bill_id if bill else None,
            'bill_number': bill.bill_number if bill else None,
        })

    supplies = (PharmacyBillSupplyItem.objects
                .filter(usage_log__consultation_id__in=ids, voided=False)
                .select_related('supply_item', 'bill', 'usage_log__used_by').order_by('usage_log__used_at'))
    for s in supplies:
        u = s.usage_log.used_by
        out.setdefault(s.usage_log.consultation_id, []).append({
            'kind': 'SUPPLY', 'completion_id': None, 'order_id': s.usage_log.order_id, 'name': s.supply_item.name,
            'quantity': str(s.quantity), 'route': '', 'frequency': '',
            'given_at': s.used_at.isoformat() if s.used_at else None,
            'given_by': (u.get_full_name() or u.username).strip() if u else None,
            'amount': str(s.item_total), 'billed': True, 'from_open_container': False,
            'bill_id': s.bill.bill_id, 'bill_number': s.bill.bill_number,
        })
    return out
