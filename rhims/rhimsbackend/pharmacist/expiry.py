"""
ONE expiry rule for every place stock is sold, billed, dispensed or deducted.

A batch is EXPIRED on its expiry date and after it (expiry_date <= today). Expired stock can never be sold, billed, given
by a nurse, allocated, or paid for — it stays in the system only so it can be seen and written off. A batch with no expiry
date (allowed for some general items) never expires.
"""
from django.db.models import Q
from django.utils import timezone


def today():
    return timezone.localdate()


def is_expired(expiry_date):
    return bool(expiry_date) and expiry_date <= today()


def not_expired_q(prefix=''):
    """Q() keeping only sellable batches. `prefix` e.g. 'batch__' when filtering through a relation."""
    return Q(**{f'{prefix}expiry_date__isnull': True}) | Q(**{f'{prefix}expiry_date__gt': today()})


def expired_message(batch_number, name, expiry_date):
    return (f"Batch {batch_number} of '{name}' expired on {expiry_date} and cannot be sold. "
            "Remove it from the bill and choose another batch.")
