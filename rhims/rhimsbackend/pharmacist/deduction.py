# pharmacist/deduction.py — Stage 4 (R6): the ONE place patient-usage stock leaves or returns to a batch.
"""
Used ONLY by the nurse / pharmacist patient-usage paths (bedside medicines, "Use item", voids).
It is deliberately NOT used by the prescription path (finalize_dispense) or the pharmacist department-issue supply
`use/` view (that flow may still use price-pending stock). Both were hardened in Stage 9 (D27) to lock in the SAME
order as this module, so the three paths cannot deadlock each other.

How a deduction stays correct under concurrency (everything inside the caller's transaction.atomic):
  1. lock EVERY candidate batch row of the item with SELECT … FOR UPDATE, in one fixed order
     (expiry ascending, batches with no expiry last, then batch_id);
  2. only AFTER the locks are held, re-read availability — a read taken before locking proves nothing;
  3. take stock oldest-expiry-first (FEFO) across batches; if the total is short, raise and change nothing
     (all-or-nothing, no partial deduction);
  4. each batch is changed with a guarded UPDATE (… WHERE quantity >= needed) and the affected-row count is
     checked, so a negative balance is impossible even if a lock were ever bypassed;
  5. write the stock log in the same transaction.

Medicines can only use `quantity − allocated_quantity` (D17): stock reserved for a READY pharmacy bill is never
touched. Supplies can only use ACTIVE, non-expired batches of an active item and — for a billable item —
only PRICED batches (D8/D22), the same rule `clinical.availability.supply_availability` shows to the nurse.

Deadlocks: root fix done in Stage 9 (D27) — this service, the supply `use/` view and finalize_dispense now all lock
batches in the same order (expiry ascending, nulls last, then batch_id / primary key). InnoDB can still pick a
deadlock victim when one request touches several items or bills, and rolls the whole transaction back, which cannot
be retried from in here — so the request-level callers keep wrapping the whole action in `run_with_deadlock_retry`.
"""
import logging
import time
from collections import namedtuple

from django.db import OperationalError, models, transaction
from django.db.models import F, Q
from django.utils import timezone

logger = logging.getLogger(__name__)

Slice = namedtuple('Slice', 'batch quantity')

MEDICINE = 'MEDICINE'
SUPPLY = 'SUPPLY'

# MySQL / MariaDB: 1213 = deadlock victim, 1205 = lock wait timeout.
_RETRYABLE = (1213, 1205)


class StockShortage(Exception):
    """Not enough usable stock. Nothing was changed. `kind` / `item` let the caller raise ONE shortage flag."""

    def __init__(self, kind, item, needed, available, reason=''):
        self.kind, self.item, self.needed, self.available = kind, item, needed, available
        name = getattr(item, 'name', 'item')
        super().__init__(reason or f"{name} is out of stock (needed {needed}, available {available}).")


class DeductionError(Exception):
    """A rule violation (wrong branch, bad quantity, …) — not a shortage."""


def run_with_deadlock_retry(fn, attempts=3):
    """
    Run a whole action again when MySQL picked it as a deadlock victim. Actions are idempotent by key.
    A retry is only possible when NO transaction is open around the call (the victim has already rolled back);
    inside an outer transaction (e.g. a test case) the error is simply re-raised.
    """
    from django.db import connection
    can_retry = not connection.in_atomic_block
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except OperationalError as exc:
            code = exc.args[0] if exc.args else None
            if code in _RETRYABLE and can_retry and attempt < attempts:
                logger.warning("Stock action hit a database lock conflict (%s); retrying %s/%s", code, attempt, attempts)
                time.sleep(0.05 * attempt)
                continue
            raise


def _order_by_expiry():
    return (F('expiry_date').asc(nulls_last=True), 'batch_id')


# ───────────────────────── medicines ─────────────────────────

def _usable_medicine_batches(medicine):
    today = timezone.localdate()
    from pharmacist.models import MedicineBatch
    return (MedicineBatch.objects.select_for_update()
            .select_related('medicine')
            .filter(medicine=medicine, status='ACTIVE')
            .filter(Q(expiry_date__isnull=True) | Q(expiry_date__gt=today))      # expired on/after its date
            .order_by(*_order_by_expiry()))


def _usable_supply_batches(item):
    today = timezone.localdate()
    from pharmacist.models import SupplyBatch
    qs = (SupplyBatch.objects.select_for_update()
          .select_related('supply_item')
          .filter(supply_item=item, status='ACTIVE', quantity__gt=0)
          .filter(Q(expiry_date__isnull=True) | Q(expiry_date__gt=today))      # expired on/after its date
          .order_by(*_order_by_expiry()))
    if item.is_billable:
        qs = qs.filter(price_pending=False, mrp__isnull=False, mrp__gt=0)
    return qs


def deduct_stock(kind, item, quantity, *, branch_id, remark='', batch_id=None):
    """
    Take `quantity` units of `item` (a Medicine or a SupplyItem) from usable stock, oldest expiry first.
    `batch_id` (medicines only, optional): take only from that batch — the nurse picked it.

    MUST be called inside transaction.atomic. Returns [Slice(batch, quantity), …] — one per batch touched; each
    `batch` is the freshly-updated, locked row (use its mrp / gst_percentage for the bill-line snapshot).
    Raises StockShortage (nothing changed) or DeductionError.
    """
    if not transaction.get_connection().in_atomic_block:
        raise DeductionError("deduct_stock must run inside transaction.atomic.")
    quantity = int(quantity)
    if quantity < 1:
        raise DeductionError("Quantity must be at least 1.")
    if item.branch_id != branch_id:
        raise DeductionError("That item belongs to a different branch's stock.")
    if kind == SUPPLY and not item.is_active:
        raise StockShortage(kind, item, quantity, 0, f"{item.name} is not active.")

    if kind == MEDICINE:
        qs = _usable_medicine_batches(item)
        if batch_id is not None:                                    # the nurse chose a batch: take ONLY from it
            qs = qs.filter(pk=batch_id)
        batches = list(qs)                                          # ← row locks taken here
        if batch_id is not None and not batches:
            raise DeductionError("That batch cannot be used: it is expired, not active, or belongs to another medicine.")
    else:
        batches = list(_usable_supply_batches(item))                # ← row locks taken here

    def free(b):                                                    # re-read AFTER locking
        return max(b.quantity - b.allocated_quantity, 0) if kind == MEDICINE else b.quantity

    available = sum(free(b) for b in batches)
    if available < quantity:
        raise StockShortage(kind, item, quantity, available)

    out, remaining = [], quantity
    for b in batches:
        if remaining <= 0:
            break
        take = min(free(b), remaining)
        if take <= 0:
            continue
        if kind == MEDICINE:
            rows = type(b).objects.filter(pk=b.pk, quantity__gte=F('allocated_quantity') + take).update(quantity=F('quantity') - take)
        else:
            rows = type(b).objects.filter(pk=b.pk, quantity__gte=take).update(quantity=F('quantity') - take)
        if rows != 1:                                               # cannot happen while the lock is held — fail loudly if it does
            raise StockShortage(kind, item, quantity, available, "Stock changed while it was being used. Please try again.")
        b.refresh_from_db()
        out.append(Slice(b, take))
        remaining -= take

    if kind == MEDICINE:
        _log_medicine_out(out, remark)
    else:
        _after_supply_deduct(item, out)
    return out


def _log_medicine_out(slices, remark):
    from pharmacist.models import MedicineBatch, MedicineStockLog, _check_stock_alerts
    for i, s in enumerate(slices):
        b = s.batch
        if b.quantity == 0 and b.status == 'ACTIVE':                # mirror MedicineBatch.save() for the guarded update
            MedicineBatch.objects.filter(pk=b.pk).update(status='DEPLETED')
            b.status = 'DEPLETED'
        log = MedicineStockLog.objects.create(batch=b, change_type='OUT', quantity_changed=-s.quantity, remarks=remark or 'Bedside use')
        slices[i] = Slice(b, s.quantity)
        b._stock_log = log                                          # caller links the bill line to this exact log row
        _check_stock_alerts(b)


def _after_supply_deduct(item, slices):
    from pharmacist.models import _check_supply_alerts
    _check_supply_alerts(item)


# ───────────────────────── returning stock (voids) ─────────────────────────

def restore_stock(kind, batch_id, quantity, *, remark=''):
    """
    Put EXACTLY `quantity` back into EXACTLY this batch (R9 / D15 'return to stock'). Inside transaction.atomic.
    Returns the stock-log row for medicines (None for supplies, whose usage log is the record).
    """
    if not transaction.get_connection().in_atomic_block:
        raise DeductionError("restore_stock must run inside transaction.atomic.")
    quantity = int(quantity)
    if quantity < 1:
        raise DeductionError("Quantity must be at least 1.")
    from pharmacist.models import MedicineBatch, MedicineStockLog, SupplyBatch
    Model = MedicineBatch if kind == MEDICINE else SupplyBatch
    batch = Model.objects.select_for_update().get(pk=batch_id)
    Model.objects.filter(pk=batch.pk).update(quantity=F('quantity') + quantity)
    batch.refresh_from_db()
    if batch.status == 'DEPLETED' and not (batch.expiry_date and batch.expiry_date < timezone.localdate()):
        Model.objects.filter(pk=batch.pk).update(status='ACTIVE')       # it has stock again
        batch.status = 'ACTIVE'
    log = None
    if kind == MEDICINE:
        log = MedicineStockLog.objects.create(batch=batch, change_type='RETURN', quantity_changed=quantity, remarks=remark or 'Bedside entry voided — returned to stock')
        item_id = batch.medicine_id
    else:
        item_id = batch.supply_item_id
    # the guarded UPDATE above bypasses post_save, so resolve any open shortage flag explicitly
    try:
        from clinical import shortage
        shortage.resolve_if_available(kind, item_id)
    except Exception:                                               # shortage bookkeeping must never break a stock return
        logger.exception("Could not resolve shortage after returning stock")
    return log
