# clinical/availability.py
"""
Shared MEDICINE availability helper (D16 / D17 / D37).

available = sum over approved, non-expired batches of (quantity - allocated_quantity),
never counting stock reserved for a READY pharmacy bill. Returns NO prices.
"""
from django.utils import timezone

from pharmacist.models import MedicineBatch


def medicine_availability(medicine_ids):
    """{medicine_id: {'available_quantity': int, 'out_of_stock': bool}} for every id asked."""
    ids = {int(i) for i in medicine_ids}
    out = {i: {'available_quantity': 0, 'out_of_stock': True} for i in ids}
    if not ids:
        return out
    today = timezone.localdate()
    rows = MedicineBatch.objects.filter(medicine_id__in=ids, status='ACTIVE').values(
        'medicine_id', 'quantity', 'allocated_quantity', 'expiry_date')
    totals = {}
    for r in rows:
        if r['expiry_date'] and r['expiry_date'] <= today:
            continue
        totals[r['medicine_id']] = totals.get(r['medicine_id'], 0) + max(r['quantity'] - r['allocated_quantity'], 0)
    for mid, qty in totals.items():
        out[mid] = {'available_quantity': qty, 'out_of_stock': qty <= 0}
    return out


def supply_availability(item_ids):
    """
    Stage 3 (D16, D22, D37): {supply_item_id: {'available_quantity', 'out_of_stock'}} — NO prices.

    What counts as usable stock for a nurse: ACTIVE, non-expired batches of an ACTIVE item, and
      * for a BILLABLE item only PRICED batches (price_pending=False with an MRP) — old stock is blocked until priced;
      * for a NON-billable item every such batch (it is never billed, so it needs no price).
    """
    from pharmacist.models import SupplyBatch, SupplyItem
    ids = {int(i) for i in item_ids}
    out = {i: {'available_quantity': 0, 'out_of_stock': True} for i in ids}
    if not ids:
        return out
    today = timezone.localdate()
    items = {i.pk: i for i in SupplyItem.objects.filter(pk__in=ids, is_active=True)}
    totals = {}
    for b in SupplyBatch.objects.filter(supply_item_id__in=items, status='ACTIVE', quantity__gt=0):
        if b.expiry_date and b.expiry_date <= today:
            continue
        item = items[b.supply_item_id]
        if item.is_billable and (b.price_pending or not b.mrp or b.mrp <= 0):
            continue
        totals[b.supply_item_id] = totals.get(b.supply_item_id, 0) + b.quantity
    for iid, qty in totals.items():
        out[iid] = {'available_quantity': qty, 'out_of_stock': qty <= 0}
    return out


def is_out_of_stock(medicine_id):
    return medicine_availability([medicine_id])[int(medicine_id)]['out_of_stock']


def drug_ids(orders):
    """Medicine ids an order list depends on: a medicine order's own drug, or the drug a PROCEDURE gives (e.g. one Pantop vial)."""
    ids = set()
    for o in orders:
        if o.medicine_id:
            ids.add(o.medicine_id)
        elif o.kind == 'PROCEDURE' and o.procedure_id and o.procedure.medicine_id:
            ids.add(o.procedure.medicine_id)
    return list(ids)
