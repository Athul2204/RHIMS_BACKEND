# clinical/safety.py — bedside safety helpers (D57 timing + five checks, D58 co-sign) and alert events
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from authentication.permissions import _get_role
from authentication.utils import get_user_branch
from clinical.models import (
    OrderFrequency as F, SafetyEvent, TaskCompletion, TaskStatus,
)

FIVE_CHECKS = ('patient', 'medicine', 'dose', 'route', 'time')
INTERVAL_MINUTES = {F.Q1H: 60, F.Q4H: 240, F.Q6H: 360, F.Q8H: 480, F.Q12H: 720, F.OD: 1440, F.BD: 720, F.TDS: 480, F.QID: 360, F.HS: 720}
COSIGN_MAX_FAILS = 5
COSIGN_LOCK_SECONDS = 600


def _minutes(name, default):
    return int(getattr(settings, name, default))


def record_event(branch, kind, message, severity='warning', consultation=None, order=None, task=None, actor=None, dedupe_minutes=0):
    """Create an alert row. `dedupe_minutes` stops a repeated tap from flooding the doctor with the same alert."""
    if dedupe_minutes and task is not None:
        since = timezone.now() - timedelta(minutes=dedupe_minutes)
        if SafetyEvent.objects.filter(kind=kind, task=task, created_at__gte=since).exists():
            return None
    return SafetyEvent.objects.create(
        branch=branch, consultation=consultation, order=order, task=task, kind=kind,
        severity=severity, message=message[:400], actor=actor)


def five_checks_ok(checks):
    return isinstance(checks, dict) and all(checks.get(k) is True for k in FIVE_CHECKS)


def timing_warnings(order, task, when):
    """
    Warnings (each needs a reason to proceed):
      early_dose        a scheduled dose given more than DOSE_EARLY_GRACE_MINUTES before it is due
      too_soon          another dose of the SAME medicine on this consultation closer than the minimum gap
      prn_max_reached   PRN doses in the 24 h to `when` already at the order's per-day maximum
    """
    from clinical.models import Order  # noqa: F401  (kept local to avoid import cycles)
    grace = _minutes('DOSE_EARLY_GRACE_MINUTES', 60)
    dup_minutes = _minutes('DUPLICATE_DOSE_MINUTES', 30)
    warns = []

    scheduled = (not order.is_prn) and order.frequency in INTERVAL_MINUTES
    if scheduled and when < task.due_at - timedelta(minutes=grace):
        warns.append({'code': 'early_dose', 'message':
                      f"This dose is due at {timezone.localtime(task.due_at):%H:%M}; it is being recorded more than {grace} minutes early."})

    min_gap = max(INTERVAL_MINUTES[order.frequency] - grace, dup_minutes) if scheduled else dup_minutes
    prior = (TaskCompletion.objects
             .filter(task__order__consultation=order.consultation_id, task__order__medicine=order.medicine_id,
                     outcome=TaskStatus.DONE, voided=False)
             .exclude(task=task)
             .order_by('-done_at'))
    for c in prior[:20]:
        gap = abs((when - c.done_at).total_seconds()) / 60
        if gap < min_gap:
            warns.append({'code': 'too_soon', 'message':
                          f"The same medicine was given at {timezone.localtime(c.done_at):%H:%M} "
                          f"({int(gap)} min apart; minimum {int(min_gap)} min)."})
            break

    if order.is_prn and order.max_doses_per_day:
        day_start = when - timedelta(hours=24)
        count = TaskCompletion.objects.filter(
            task__order=order, outcome=TaskStatus.DONE, voided=False, done_at__gt=day_start, done_at__lte=when
        ).exclude(task=task).count()
        if count >= order.max_doses_per_day:
            warns.append({'code': 'prn_max_reached', 'message':
                          f"This PRN order allows {order.max_doses_per_day} dose(s) per day and {count} were already given in the last 24 hours."})
    return warns


def verify_cosign(giver, cosign, branch):
    """
    Second-nurse co-sign for a controlled drug. The witness proves presence by entering HER OWN username and
    password on this device; a different, active nurse of the same branch. Failed attempts are throttled so
    the dialog cannot be used to guess a colleague's password.
    Returns the witness User, or raises ClinicalError.
    """
    from clinical.services import ClinicalError
    from django.contrib.auth.models import User

    if not isinstance(cosign, dict) or not (cosign.get('username') or '').strip() or not cosign.get('password'):
        raise ClinicalError("A controlled drug needs a second nurse to co-sign (her username and password).", 'cosign_required', 409)
    username = cosign['username'].strip()
    if username.lower() == giver.username.lower():
        raise ClinicalError("The co-signing nurse must be a different person from the nurse giving the drug.", 'cosign_same_user', 400)

    key = f'clinical:cosign-fail:{giver.pk}'
    fails = cache.get(key, 0)
    if fails >= COSIGN_MAX_FAILS:
        raise ClinicalError("Too many failed co-sign attempts. Please wait 10 minutes.", 'cosign_locked', 429)

    witness = User.objects.filter(username__iexact=username, is_active=True).first()
    if witness is None or not witness.check_password(cosign['password']):
        cache.set(key, fails + 1, COSIGN_LOCK_SECONDS)
        raise ClinicalError("Co-sign failed: wrong username or password.", 'cosign_invalid', 400)
    if witness.pk == giver.pk:
        raise ClinicalError("The co-signing nurse must be a different person from the nurse giving the drug.", 'cosign_same_user', 400)
    wb = get_user_branch(witness)
    if _get_role(witness) != 'nurse' or wb is None or wb.pk != branch.pk:
        raise ClinicalError("The co-signing person must be a nurse of this branch.", 'cosign_not_nurse', 400)
    cache.delete(key)
    return witness
