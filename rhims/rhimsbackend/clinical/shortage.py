# clinical/shortage.py — stock-shortage flags (D16)
"""
Raise ONE flag per item per branch and alert the pharmacist; resolve it when usable stock arrives.

  raise_shortage(...)       called when a doctor orders, or a nurse is stopped by, an out-of-stock item, or when staff tap
                            "Tell pharmacy". It only ever creates ONE open flag; later calls raise `times_requested`.
  resolve_if_available(...) called from the stock signals; resolves the open flag once the item is usable again.
"""
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from administration.audit import log_audit
from clinical.availability import medicine_availability, supply_availability
from clinical.models import ShortageKind, ShortageStatus, StockShortageFlag


logger = logging.getLogger(__name__)


def _is_out(kind, item_id):
    if kind == ShortageKind.MEDICINE:
        return medicine_availability([item_id])[int(item_id)]['out_of_stock']
    return supply_availability([item_id])[int(item_id)]['out_of_stock']


def _item(kind, item_id):
    from pharmacist.models import Medicine, SupplyItem
    return (Medicine if kind == ShortageKind.MEDICINE else SupplyItem).objects.select_related('branch').filter(pk=item_id).first()


def raise_shortage(kind, item, user, context=''):
    """`item` is a Medicine or SupplyItem. Returns (flag, created). Safe to call repeatedly and concurrently."""
    branch = item.branch
    context = (context or '')[:200]
    now = timezone.now()
    key = f"{branch.pk}:{'M' if kind == ShortageKind.MEDICINE else 'S'}:{item.pk}"
    with transaction.atomic():
        # A plain read first: a locking read on a key that does not exist yet takes a gap lock on MySQL, and two requests
        # doing that at once can deadlock. The unique open_key already guarantees ONE open flag, so a lost race is simply
        # an IntegrityError that we turn into "bump the existing flag".
        existing_id = StockShortageFlag.objects.filter(open_key=key).values_list('pk', flat=True).first()
        if existing_id is None:
            try:
                with transaction.atomic():
                    flag = StockShortageFlag.objects.create(
                        branch=branch, kind=kind, item_name=item.name, first_raised_by=user, last_raised_by=user,
                        first_raised_at=now, last_raised_at=now, last_context=context,
                        **({'medicine': item} if kind == ShortageKind.MEDICINE else {'supply_item': item}))
                log_audit(user, 'Clinical', 'CREATE', flag, label=f"Stock shortage: {item.name}",
                          extra=f"first requested by {getattr(user, 'username', '-')}; {context or 'no context'}", branch=branch)
                return flag, True
            except IntegrityError:                                # lost a race with another request: it is the same flag
                existing_id = StockShortageFlag.objects.filter(open_key=key).values_list('pk', flat=True).first()
                if existing_id is None:
                    raise
        flag = StockShortageFlag.objects.select_for_update().get(pk=existing_id)       # row lock by primary key only
        flag.times_requested += 1
        flag.last_raised_by, flag.last_raised_at = user, now
        if context:
            flag.last_context = context
        flag.save(update_fields=['times_requested', 'last_raised_by', 'last_raised_at', 'last_context'])
        return flag, False


def safe_raise_shortage(kind, item, user, context=''):
    """For use inside ordering and nursing flows: shortage bookkeeping must NEVER make an order or a dose fail."""
    try:
        return raise_shortage(kind, item, user, context)[0]
    except Exception:                                              # pragma: no cover - defensive
        logger.exception("Could not record a stock shortage for %s", getattr(item, 'name', item))
        return None


def safe_raise_if_out(kind, item, user, context=''):
    try:
        return raise_if_out(kind, item, user, context)
    except Exception:                                              # pragma: no cover - defensive
        logger.exception("Could not record a stock shortage for %s", getattr(item, 'name', item))
        return None


def raise_if_out(kind, item, user, context=''):
    """Raise only when the item really is unavailable (so a stale screen cannot create noise). Returns the flag or None."""
    if not _is_out(kind, item.pk):
        return None
    return raise_shortage(kind, item, user, context)[0]


def resolve_if_available(kind, item_id):
    """Resolve the OPEN flag for this item (every branch has its own) once it is usable again. Returns how many were resolved."""
    ids = list(StockShortageFlag.objects.filter(status=ShortageStatus.OPEN, **(
        {'medicine_id': item_id} if kind == ShortageKind.MEDICINE else {'supply_item_id': item_id})).values_list('pk', flat=True))
    if not ids:
        return 0                                   # the normal case: nothing open, nothing locked
    n = 0
    with transaction.atomic():
        for flag in StockShortageFlag.objects.select_for_update().filter(pk__in=ids):
            if _is_out(kind, item_id):
                continue
            flag.status, flag.resolved_at, flag.resolved_note = ShortageStatus.RESOLVED, timezone.now(), 'Stock added'
            flag.save()
            log_audit(None, 'Clinical', 'UPDATE', flag, label=f"Stock shortage resolved: {flag.item_name}",
                      extra=f"requested {flag.times_requested} time(s); stock is available again", branch=flag.branch)
            n += 1
    return n
