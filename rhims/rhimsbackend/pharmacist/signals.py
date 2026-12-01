"""
Pharmacist app signals.
Stock alert checks are called directly from model save() methods
via _check_stock_alerts(), so no additional signal wiring is needed here.
This file exists so pharmacist/apps.py ready() can import it without error
if signal-based hooks are added in the future.
"""


# ── Stage 10: every new branch gets its three receipt counters at creation ─────────────────────────────────────────────
# Creating a counter row for the first time while payments race for it deadlocks InnoDB (gap locks + duplicate-key locks), so the rows
# exist before the first payment: the migration seeds the existing branches, this seeds each new one. payments._counter_row() still
# creates a missing row (a branch made with bulk_create) but that path is the exception, not the rule.
from django.db.models.signals import post_save  # noqa: E402
from django.dispatch import receiver  # noqa: E402


@receiver(post_save, sender='administration.Branch', dispatch_uid='pharmacist_receipt_counters')
def create_receipt_counters(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    from pharmacist.models import Payment, ReceiptCounter
    for kind in Payment.PREFIX:
        ReceiptCounter.objects.get_or_create(branch=instance, kind=kind)
