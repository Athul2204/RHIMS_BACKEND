# pharmacist/pricing.py
"""
Stage 3 — supply pricing rules (D8, D22). One place for "is this batch priced" and "price this batch".

Prices of existing BILL LINES never change: a bill line stores a snapshot of MRP/GST when it is created
(Stage 4+), so repricing a batch only affects future use.

Cost (unit_cost) on an EXISTING batch is only ever set when it was never entered (0) and the batch is not
linked to a dealer purchase — otherwise the dealer ledger and the stored total_cost would stop agreeing.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Q

from administration.audit import log_audit

TWO = Decimal('0.01')


class PricingError(Exception):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def money(value, field):
    """The single rounding helper for prices (R5): Decimal, 2 places, half-up."""
    if value in (None, ''):
        raise PricingError(f"{field} is required.", field)
    try:
        return Decimal(str(value)).quantize(TWO, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        raise PricingError(f"{field} must be a valid number.", field)


def validate_prices(cost, mrp, gst):
    """Shared rule for add-stock and repricing. Returns normalised (cost, mrp, gst)."""
    cost, mrp = money(cost, 'unit_cost'), money(mrp, 'mrp')
    gst = money(gst if gst not in (None, '') else 0, 'gst_percentage')
    if cost <= 0:
        raise PricingError("Cost price is required and must be greater than zero.", 'unit_cost')
    if mrp <= 0:
        raise PricingError("MRP is required and must be greater than zero.", 'mrp')
    if cost > mrp:
        raise PricingError(f"Cost price (₹{cost}) cannot be greater than MRP (₹{mrp}).", 'mrp')
    if not (Decimal('0') <= gst <= Decimal('100')):
        raise PricingError("GST percentage must be between 0 and 100.", 'gst_percentage')
    return cost, mrp, gst


# A batch "needs a price" when it belongs to a BILLABLE item and has no MRP, or it is flagged price_pending
# (the backfilled old stock). Using both keeps stock visible in the pricing list however it ended up unpriced.
NEEDS_PRICE_Q = Q(price_pending=True) | Q(supply_item__is_billable=True, mrp__isnull=True)


def flag_unpriced_batches(user, item):
    """
    An item has just become BILLABLE. Stock it already holds without an MRP (fine while it was non-billable) is flagged
    price_pending so it shows in the pricing list and stays blocked for nurse use until priced. Returns how many.
    """
    qs = item.batches.filter(mrp__isnull=True, price_pending=False).exclude(status='REJECTED')
    ids = list(qs.values_list('pk', flat=True))
    if ids:
        item.batches.filter(pk__in=ids).update(price_pending=True)
        log_audit(user, 'Pharmacy', 'UPDATE', item,
                  label=f"Supply item {item.name}: stock flagged price-pending",
                  extra=f"item became billable; {len(ids)} batch(es) have no MRP and now need pricing", branch=item.branch)
    return len(ids)


def _snapshot(batch):
    return f"cost {batch.unit_cost}, MRP {batch.mrp if batch.mrp is not None else '-'}, GST {batch.gst_percentage}%, price_pending {batch.price_pending}"


def price_batch(user, batch, mrp, gst, unit_cost=None):
    """
    Price ONE batch (caller holds the row lock and is inside a transaction). Writes an AuditLog entry old -> new.
    `unit_cost` is honoured only for a never-priced cost on a non-dealer batch.
    """
    cost = batch.unit_cost
    if unit_cost not in (None, ''):
        new_cost = money(unit_cost, 'unit_cost')
        if new_cost != batch.unit_cost:
            if batch.unit_cost and batch.unit_cost > 0:
                raise PricingError("The cost price of an existing batch cannot be changed here; it is the purchase record.", 'unit_cost')
            if batch.dealer_id:
                raise PricingError("This batch is linked to a dealer purchase, so its cost cannot be changed here.", 'unit_cost')
            cost = new_cost
    cost, mrp, gst = validate_prices(cost, mrp, gst)

    before = _snapshot(batch)
    batch.unit_cost, batch.mrp, batch.gst_percentage, batch.price_pending = cost, mrp, gst, False
    batch.save()                                    # recalculates total_cost, re-validates cost <= MRP
    log_audit(user, 'Pharmacy', 'UPDATE', batch,
              label=f"Supply batch {batch.batch_number} priced ({batch.supply_item.name})",
              extra=f"before: {before}  ->  after: {_snapshot(batch)}", branch=batch.supply_item.branch)
    return batch


@transaction.atomic
def bulk_price(user, batches_by_id, rows):
    """
    All-or-nothing. `rows` = [{batch_id, mrp, gst_percentage, unit_cost?}]. Every row is validated first; any
    problem returns the full list of errors and nothing is saved.
    """
    errors, ready = [], []
    seen = set()
    for r in rows:
        bid = r.get('batch_id')
        batch = batches_by_id.get(bid)
        if batch is None or bid in seen:
            errors.append({'batch_id': bid, 'error': 'Batch not found.' if batch is None else 'Batch listed twice.'})
            continue
        seen.add(bid)
        try:
            cost = r.get('unit_cost')
            c = batch.unit_cost
            if cost not in (None, '') and money(cost, 'unit_cost') != batch.unit_cost:
                if batch.unit_cost and batch.unit_cost > 0:
                    raise PricingError("The cost price of an existing batch cannot be changed here.", 'unit_cost')
                if batch.dealer_id:
                    raise PricingError("This batch is linked to a dealer purchase, so its cost cannot be changed here.", 'unit_cost')
                c = money(cost, 'unit_cost')
            validate_prices(c, r.get('mrp'), r.get('gst_percentage'))
            ready.append((batch, r))
        except PricingError as exc:
            errors.append({'batch_id': bid, 'field': exc.field, 'error': str(exc)})
    if errors:
        return None, errors
    done = [price_batch(user, b, r.get('mrp'), r.get('gst_percentage'), r.get('unit_cost')) for b, r in ready]
    return done, []
