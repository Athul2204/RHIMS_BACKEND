# clinical/signals.py — resolve a shortage flag as soon as usable stock is added (D16)
"""
These receivers run on EVERY MedicineBatch / SupplyBatch save, including the pharmacy's existing stock-use, return and
dispense paths. So they must be cheap and must never be able to break a stock save:

  * the normal case (no open shortage for this item) is ONE plain, non-locking query and nothing else;
  * anything that goes wrong is logged and swallowed — a stock update is never rolled back by shortage bookkeeping.
"""
import logging

from django.db.models.signals import post_save
from django.dispatch import receiver

from clinical import shortage
from clinical.models import ShortageKind, ShortageStatus, StockShortageFlag
from pharmacist.models import MedicineBatch, SupplyBatch

logger = logging.getLogger(__name__)


def _try_resolve(kind, item_id, filter_kwargs):
    try:
        if not StockShortageFlag.objects.filter(status=ShortageStatus.OPEN, **filter_kwargs).exists():
            return
        shortage.resolve_if_available(kind, item_id)
    except Exception:
        logger.exception("Could not resolve stock shortage for %s #%s", kind, item_id)


@receiver(post_save, sender=MedicineBatch)
def _medicine_stock_changed(sender, instance, **kwargs):
    if instance.status == 'ACTIVE' and instance.quantity > 0:
        _try_resolve(ShortageKind.MEDICINE, instance.medicine_id, {'medicine_id': instance.medicine_id})


@receiver(post_save, sender=SupplyBatch)
def _supply_stock_changed(sender, instance, **kwargs):
    if instance.status == 'ACTIVE' and instance.quantity > 0:
        _try_resolve(ShortageKind.SUPPLY, instance.supply_item_id, {'supply_item_id': instance.supply_item_id})
