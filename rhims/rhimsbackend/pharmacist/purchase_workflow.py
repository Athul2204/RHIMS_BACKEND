"""
State transitions + ALL stock movement for PurchaseBill / PurchaseReturnBill.
Every function runs inside transaction.atomic and raises WorkflowError (-> HTTP 400) on a bad request.

A bill can mix three kinds of line (item_type):
  MEDICINE -> MedicineBatch      (+ MedicineStockLog,  MedicineReturnToProvider on return)
  GENERAL  -> GeneralItemBatch   (+ GeneralItemStockLog, GeneralItemReturn on return)
  SUPPLY   -> SupplyBatch        (+ SupplyReturn on return; supplies keep no stock log of their own)
The side effects deliberately mirror what the old one-batch-at-a-time endpoints did, so alerts, reports and
the finance dashboard keep working unchanged.
"""
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from .models import (
    GeneralItemBatch, GeneralItemReturn, GeneralItemStockLog, MedicineBatch, MedicineReturnToProvider,
    MedicineStockLog, SupplyBatch, SupplyReturn,
    _check_general_item_alerts, _check_stock_alerts, _check_supply_alerts,
)
from .purchase_models import BillStatus, PurchaseBill, PurchaseReturnBill

BATCH_MODEL = {'MEDICINE': MedicineBatch, 'SUPPLY': SupplyBatch, 'GENERAL': GeneralItemBatch}


class WorkflowError(Exception):
    pass


def _require_status(bill, *allowed):
    if bill.status not in allowed:
        raise WorkflowError(f'Not allowed: this bill is {bill.get_status_display()}.')


def _lock(model, pk):
    return model.objects.select_for_update().get(pk=pk)


def _ledger_entry(*, dealer, kind, amount, source_model, source_id, user, settlement, reference, notes):
    """Create the dealer-ledger row and confirm it straight away (the manager's approval of the bill IS the
    confirmation) through the Dealers page's own finalize logic, so PAID/REFUND still auto-pairs a payment leg."""
    from manager.models import create_dealer_transaction
    from manager.views import _finalize_dealer_transaction
    txn = create_dealer_transaction(
        dealer=dealer, transaction_type=kind, amount=amount, source_model=source_model, source_id=source_id,
        created_by=user, settlement_method=settlement, reference_number=reference or None, notes=notes,
    )
    if txn is None:                       # zero-value bill: nothing to put on the ledger
        return None
    data = {'action': 'CONFIRM', 'settlement_method': settlement}
    _finalize_dealer_transaction(txn, data, user)
    return txn


# ─────────────────────────── PURCHASE BILL ───────────────────────────
def batch_number_exists(item_type, item, batch_number):
    """Batch numbers are unique per item (case-insensitive check, friendlier than the DB constraint)."""
    if item_type == 'MEDICINE':
        return MedicineBatch.objects.filter(medicine=item, batch_number__iexact=batch_number).exists()
    if item_type == 'SUPPLY':
        return SupplyBatch.objects.filter(supply_item=item, batch_number__iexact=batch_number).exists()
    return GeneralItemBatch.objects.filter(general_item=item, batch_number__iexact=batch_number).exists()


def _create_stock(bill, i, user):
    """Create the sellable batch for one bill line and return it."""
    units, cost = i.total_units, i.effective_unit_cost
    pack_note = f'{i.quantity} x {i.pack_size}' if i.pack_size > 1 else f'{i.quantity}'
    free_part = f' + {i.free_quantity} free' if i.free_quantity else ''
    free_note = f' [{pack_note}{free_part} = {units} units]' if (i.pack_size > 1 or i.free_quantity) else ''
    remarks = (f'Purchase bill {bill.bill_number} ({bill.dealer.name}), agent {bill.agent_name}{free_note}'
               f' — approved by {user.get_username()}')

    if i.item_type == 'MEDICINE':
        batch = MedicineBatch(
            medicine=i.medicine, batch_number=i.batch_number, quantity=units, cost_price=cost, mrp=i.unit_mrp,
            gst_percentage=i.gst_percentage, expiry_date=i.expiry_date, low_stock_threshold=i.low_stock_threshold,
            dealer=bill.dealer, settlement_method=bill.settlement_method, status='ACTIVE',
        )
        batch.save()
        MedicineStockLog.objects.create(batch=batch, change_type='IN', quantity_changed=units, remarks=remarks)
        i.batch = batch
        i.save(update_fields=['batch'])

    elif i.item_type == 'GENERAL':
        batch = GeneralItemBatch(
            general_item=i.general_item, batch_number=i.batch_number, quantity=units, cost_price=cost, mrp=i.unit_mrp,
            gst_percentage=i.gst_percentage, expiry_date=i.expiry_date, low_stock_threshold=i.low_stock_threshold,
            dealer=bill.dealer, settlement_method=bill.settlement_method, status='ACTIVE',
        )
        batch.save()
        GeneralItemStockLog.objects.create(batch=batch, change_type='IN', quantity_changed=units, remarks=remarks)
        _check_general_item_alerts(batch)
        i.general_batch = batch
        i.save(update_fields=['general_batch'])

    else:  # SUPPLY
        batch = SupplyBatch(
            supply_item=i.supply_item, batch_number=i.batch_number, quantity=units, original_quantity=units,
            unit_cost=cost, mrp=i.unit_mrp, gst_percentage=i.gst_percentage,
            price_pending=False,                      # priced at receipt, same rule as the old add-stock screen
            supplier_name=bill.dealer.name[:200],
            supplier_contact=(bill.agent_phone or getattr(bill.dealer, 'phone', '') or '')[:100],
            invoice_number=bill.bill_number, dealer=bill.dealer, settlement_method=bill.settlement_method,
            purchase_date=bill.bill_date, expiry_date=i.expiry_date,
            notes=f'Purchase bill {bill.bill_number}, agent {bill.agent_name}{free_note}',
            received_by=bill.created_by, status='ACTIVE',
        )
        batch.save()
        i.supply_batch = batch
        i.save(update_fields=['supply_batch'])
    return batch


@transaction.atomic
def submit_purchase_bill(bill, user):
    bill = _lock(PurchaseBill, bill.pk)
    _require_status(bill, BillStatus.DRAFT)
    if not bill.items.exists():
        raise WorkflowError('Add at least one item to the bill before submitting.')
    bill.status = BillStatus.SUBMITTED
    bill.submitted_at = timezone.now()
    bill.save(update_fields=['status', 'submitted_at', 'updated_at'])
    return bill


@transaction.atomic
def approve_purchase_bill(bill, user, notes=''):
    bill = _lock(PurchaseBill, bill.pk)
    _require_status(bill, BillStatus.SUBMITTED)
    items = list(bill.items.select_related('medicine', 'supply_item', 'general_item').order_by('item_id'))
    if not items:
        raise WorkflowError('This bill has no items.')

    # batch numbers are unique per item — check everything first so a bad line never leaves a half-approved bill
    clashes = [f'{i.item_name} / batch {i.batch_number}' for i in items
               if batch_number_exists(i.item_type, i.item, i.batch_number)]
    if clashes:
        raise WorkflowError('These batch numbers already exist in stock — ask the pharmacist to correct the bill: '
                            + '; '.join(clashes))

    supply_items = {}
    for i in items:
        try:
            _create_stock(bill, i, user)
        except IntegrityError:
            raise WorkflowError(f'{i.item_name} / batch {i.batch_number} already exists in stock.')
        if i.item_type == 'SUPPLY':
            supply_items[i.supply_item_id] = i.supply_item
    for item in supply_items.values():
        _check_supply_alerts(item)

    txn = _ledger_entry(
        dealer=bill.dealer, kind='PURCHASE', amount=bill.ledger_amount, source_model='PURCHASE_BILL',
        source_id=bill.pk, user=user, settlement=bill.settlement_method, reference=bill.bill_number,
        notes=f'Purchase bill {bill.bill_number}: {len(items)} item(s), agent {bill.agent_name}.',
    )
    bill.status = BillStatus.APPROVED
    bill.reviewed_by, bill.reviewed_at, bill.review_notes = user, timezone.now(), (notes or '').strip()
    bill.dealer_transaction_id = txn.pk if txn else None
    bill.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes',
                             'dealer_transaction_id', 'updated_at'])
    return bill


@transaction.atomic
def reject_purchase_bill(bill, user, notes):
    bill = _lock(PurchaseBill, bill.pk)
    _require_status(bill, BillStatus.SUBMITTED)
    if not (notes or '').strip():
        raise WorkflowError('Please give a reason for rejecting the bill.')
    bill.status = BillStatus.REJECTED
    bill.reviewed_by, bill.reviewed_at, bill.review_notes = user, timezone.now(), notes.strip()
    bill.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes', 'updated_at'])
    return bill


@transaction.atomic
def reopen_purchase_bill(bill, user):
    """Rejected -> back to DRAFT so the pharmacist can correct and resubmit the SAME bill."""
    bill = _lock(PurchaseBill, bill.pk)
    _require_status(bill, BillStatus.REJECTED)
    bill.status = BillStatus.DRAFT
    bill.save(update_fields=['status', 'updated_at'])
    return bill


@transaction.atomic
def withdraw_purchase_bill(bill, user):
    bill = _lock(PurchaseBill, bill.pk)
    _require_status(bill, BillStatus.SUBMITTED)
    bill.status = BillStatus.DRAFT
    bill.save(update_fields=['status', 'updated_at'])
    return bill


# ─────────────────────────── RETURN BILL ───────────────────────────
RETURN_RELATED = ('batch__medicine', 'supply_batch__supply_item', 'general_batch__general_item')


def _batches_locked(items):
    """Lock every batch on the bill (per kind, ordered by pk to avoid deadlocks). Keyed by (item_type, pk)."""
    locked = {}
    for t, model in BATCH_MODEL.items():
        ids = sorted({i.batch_obj.pk for i in items if i.item_type == t})
        if ids:
            for b in model.objects.select_for_update().filter(pk__in=ids).order_by('pk'):
                locked[(t, b.pk)] = b
    return locked


def _key(i):
    return (i.item_type, i.batch_obj.pk)


def _item_of(i, b):
    return {'MEDICINE': lambda: b.medicine, 'SUPPLY': lambda: b.supply_item, 'GENERAL': lambda: b.general_item}[i.item_type]()


def _avail(i, b):
    return b.quantity if i.item_type == 'SUPPLY' else b.get_available_quantity()


@transaction.atomic
def submit_return_bill(bill, user):
    """Reserve the stock (allocated_quantity) so it cannot be sold while the manager decides.
    Supply batches have no reservation field, so they are only checked now and checked again on approval."""
    bill = _lock(PurchaseReturnBill, bill.pk)
    _require_status(bill, BillStatus.DRAFT)
    items = list(bill.items.select_related(*RETURN_RELATED))
    if not items:
        raise WorkflowError('Add at least one batch to the return bill before submitting.')
    batches = _batches_locked(items)
    for i in items:
        b = batches[_key(i)]
        name = f'{_item_of(i, b).name} / batch {b.batch_number}'
        allowed = ('ACTIVE',) if i.item_type == 'SUPPLY' else ('ACTIVE', 'EXPIRED')
        if b.status not in allowed:
            raise WorkflowError(f'{name} is {b.get_status_display()} and cannot be returned.')
        if i.quantity > _avail(i, b):
            raise WorkflowError(f'{name}: only {_avail(i, b)} unit(s) available to return, requested {i.quantity}.')
    for i in items:
        if i.supports_reservation:
            BATCH_MODEL[i.item_type].objects.filter(pk=i.batch_obj.pk).update(
                allocated_quantity=F('allocated_quantity') + i.quantity)
            i.reserved = True
            i.save(update_fields=['reserved'])
    bill.status = BillStatus.SUBMITTED
    bill.submitted_at = timezone.now()
    bill.save(update_fields=['status', 'submitted_at', 'updated_at'])
    return bill


def _release(items):
    for i in items:
        if i.reserved and i.supports_reservation:
            BATCH_MODEL[i.item_type].objects.filter(pk=i.batch_obj.pk).update(
                allocated_quantity=F('allocated_quantity') - i.quantity)
            i.reserved = False
            i.save(update_fields=['reserved'])


@transaction.atomic
def approve_return_bill(bill, user, notes=''):
    bill = _lock(PurchaseReturnBill, bill.pk)
    _require_status(bill, BillStatus.SUBMITTED)
    items = list(bill.items.select_related(*RETURN_RELATED))
    batches = _batches_locked(items)

    for i in items:
        b = batches[_key(i)]
        if (i.supports_reservation and not i.reserved) or b.quantity < i.quantity:
            raise WorkflowError(f'{_item_of(i, b).name} / batch {b.batch_number}: stock changed since submission '
                                f'(on hand {b.quantity}, returning {i.quantity}). Reject and ask for a corrected bill.')

    reference = bill.credit_note_number or bill.return_number
    supply_items = {}
    for i in items:
        b = batches[_key(i)]
        item = _item_of(i, b)
        model = BATCH_MODEL[i.item_type]

        # atomic F() updates (bypass each batch model's save() side effects, same approach as the one-step returns)
        updates = {'quantity': F('quantity') - i.quantity}
        if i.supports_reservation:
            updates['allocated_quantity'] = F('allocated_quantity') - i.quantity
        model.objects.filter(pk=b.pk).update(**updates)
        b.refresh_from_db()
        if b.quantity <= 0 and b.status == 'ACTIVE':
            model.objects.filter(pk=b.pk).update(status='DEPLETED')
            b.status = 'DEPLETED'
        i.reserved = False
        i.save(update_fields=['reserved'])

        tag = f'[{bill.return_number}] '
        stock_remark = (f'Return bill {bill.return_number} to {bill.dealer.name} ({i.get_reason_display()}) '
                        f'— approved by {user.get_username()}')
        if i.item_type == 'MEDICINE':
            # keep the existing return register / finance dashboard in step (they read MedicineReturnToProvider,
            # which has no "Excess" reason, so that one is filed under Other with the wording kept in the details)
            reason, details = i.reason, (i.reason_details or '')
            if reason == 'EXCESS':
                reason, details = 'OTHER', ('Excess / over-ordered. ' + details).strip()
            MedicineReturnToProvider.objects.create(
                batch=b, quantity=i.quantity, refund_amount=i.refund_amount, reason=reason,
                reason_details=(tag + details).strip(), dealer=bill.dealer,
                settlement_method=bill.settlement_method, status='COMPLETED',
                requested_by=bill.created_by, approved_by=user,
            )
            MedicineStockLog.objects.create(batch=b, change_type='RETURN', quantity_changed=-i.quantity, remarks=stock_remark)
            _check_stock_alerts(b)
        elif i.item_type == 'GENERAL':
            GeneralItemReturn.objects.create(
                general_item=item, batch=b, quantity_returned=i.quantity, refund_amount=i.refund_amount,
                reason=i.reason, reason_details=(tag + (i.reason_details or ''))[:300], reference_number=reference[:100],
                dealer=bill.dealer, settlement_method=bill.settlement_method, returned_by=bill.created_by,
            )
            GeneralItemStockLog.objects.create(batch=b, change_type='RETURN', quantity_changed=-i.quantity, remarks=stock_remark)
            _check_general_item_alerts(b)
        else:  # SUPPLY
            SupplyReturn.objects.create(
                supply_item=item, batch=b, quantity_returned=i.quantity, refund_amount=i.refund_amount,
                reason=i.reason, reason_details=(tag + (i.reason_details or ''))[:300], reference_number=reference[:100],
                dealer=bill.dealer, settlement_method=bill.settlement_method, returned_by=bill.created_by,
            )
            supply_items[item.pk] = item
    for item in supply_items.values():
        _check_supply_alerts(item)

    txn = _ledger_entry(
        dealer=bill.dealer, kind='CREDIT_NOTE', amount=bill.ledger_amount, source_model='PURCHASE_RETURN_BILL',
        source_id=bill.pk, user=user, settlement=bill.settlement_method, reference=reference,
        notes=f'Return bill {bill.return_number}: {len(items)} item(s), agent {bill.agent_name}.',
    )
    bill.status = BillStatus.APPROVED
    bill.reviewed_by, bill.reviewed_at, bill.review_notes = user, timezone.now(), (notes or '').strip()
    bill.dealer_transaction_id = txn.pk if txn else None
    bill.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes',
                             'dealer_transaction_id', 'updated_at'])
    return bill


@transaction.atomic
def reject_return_bill(bill, user, notes):
    bill = _lock(PurchaseReturnBill, bill.pk)
    _require_status(bill, BillStatus.SUBMITTED)
    if not (notes or '').strip():
        raise WorkflowError('Please give a reason for rejecting the return.')
    items = list(bill.items.select_related(*RETURN_RELATED))
    _batches_locked(items)
    _release(items)
    bill.status = BillStatus.REJECTED
    bill.reviewed_by, bill.reviewed_at, bill.review_notes = user, timezone.now(), notes.strip()
    bill.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes', 'updated_at'])
    return bill


@transaction.atomic
def reopen_return_bill(bill, user):
    bill = _lock(PurchaseReturnBill, bill.pk)
    _require_status(bill, BillStatus.REJECTED)
    bill.status = BillStatus.DRAFT
    bill.save(update_fields=['status', 'updated_at'])
    return bill


@transaction.atomic
def withdraw_return_bill(bill, user):
    """Pharmacist pulls a SUBMITTED return back to DRAFT (releases the reservation)."""
    bill = _lock(PurchaseReturnBill, bill.pk)
    _require_status(bill, BillStatus.SUBMITTED)
    items = list(bill.items.select_related(*RETURN_RELATED))
    _batches_locked(items)
    _release(items)
    bill.status = BillStatus.DRAFT
    bill.save(update_fields=['status', 'updated_at'])
    return bill
