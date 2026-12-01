# clinical/services.py
"""
Stage 2 business rules. Views stay thin; every rule is enforced HERE so it
holds server-side whatever the client sends.

Stage 2 recorded only. Stage 4 plugs stock deduction + billing into
`on_task_completed` and `is_completion_locked` (behind NURSE_ADMINISTRATION_BILLING_ENABLED).
"""
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from administration.audit import log_audit
from authentication.permissions import _get_role
from authentication.utils import get_user_branch, get_user_branch_any, is_group_admin_user
from clinical import allergy as allergy_rules
from clinical import safety, shortage
from clinical import vitals as vitals_rules
from clinical.availability import is_out_of_stock, medicine_availability
from clinical.models import (
    AllergySeverity, AllergyStatus, BackdateApproval, BackdateApprovalStatus, ControlledDrugRegister, Order,
    OrderFrequency, OrderKind, OrderStatus, PatientAllergy, ProgressNote, SafetyEventKind, Task, TaskCompletion,
    TaskStatus, VitalsReading, OrderAssociatedItem, AssociatedItemKind,
)
from doctor.models import (
    Consultation, ConsultationStatus, MealTimingChoices, PRNReasonChoices, Stay, StayStatus,
)
from pharmacist.models import Medicine, RouteChoices

MAX_ASSOCIATED_ITEMS = 30


def _save_associated_items(order, items_data, user, branch, patient):
    """
    Validate and save OrderAssociatedItem rows for a PROCEDURE order.
    items_data: list of dicts with keys: kind, medicine|supply_item, ordered_quantity, instructions,
                allergy_override_reason (optional for medicine items).
    Raises ClinicalError on any violation. Returns (saved_items, allergy_warnings_list).
    """
    from pharmacist.models import SupplyItem
    if not items_data:
        return [], []
    if len(items_data) > MAX_ASSOCIATED_ITEMS:
        raise ClinicalError(f"An order can have at most {MAX_ASSOCIATED_ITEMS} associated items.")

    seen = set()  # (kind, item_id) dedup
    rows = []
    all_allergy_warnings = []

    for idx, raw in enumerate(items_data):
        kind = raw.get('kind', '').upper()
        if kind not in AssociatedItemKind.values:
            raise ClinicalError(f"Item {idx+1}: kind must be MEDICINE or SUPPLY.")

        try:
            qty = int(raw.get('ordered_quantity', 0))
        except (TypeError, ValueError):
            raise ClinicalError(f"Item {idx+1}: ordered_quantity must be a whole number.")
        if not (1 <= qty <= 1000):
            raise ClinicalError(f"Item {idx+1}: ordered_quantity must be between 1 and 1000.")

        instructions = _text(raw.get('instructions', ''), 'instructions', 300)
        medicine = supply = None

        if kind == AssociatedItemKind.MEDICINE:
            try:
                medicine = Medicine.objects.get(pk=raw.get('medicine'), is_active=True, branch_id=branch.pk)
            except (Medicine.DoesNotExist, ValueError, TypeError):
                raise ClinicalError(f"Item {idx+1}: choose a medicine from this branch's catalogue.")
            if medicine.is_controlled:
                raise ClinicalError(
                    f"Item {idx+1}: {medicine.name} is a controlled drug. Order it as a Medicine order "
                    "so the register and co-sign rules apply.")
            key = ('MEDICINE', medicine.pk)
            if key in seen:
                raise ClinicalError(f"Item {idx+1}: {medicine.name} appears more than once.")
            seen.add(key)

            # Allergy check
            allergy_matches = allergy_rules.check(medicine, patient)
            allergy_reason = _text(raw.get('allergy_override_reason', ''), 'allergy_override_reason', 500)
            if allergy_matches and not allergy_reason:
                raise ClinicalError(
                    f"Item {idx+1}: {medicine.name} matches a recorded allergy. Provide allergy_override_reason.",
                    'allergy_override_required', 409,
                    extra={'allergy_warnings': allergy_matches, 'item_index': idx})
            rows.append(dict(kind=kind, medicine=medicine, supply_item=None, ordered_quantity=qty,
                             instructions=instructions, allergy_override_reason=allergy_reason,
                             allergy_matches=allergy_matches))
            if allergy_matches:
                all_allergy_warnings.extend(allergy_matches)

        else:  # SUPPLY
            try:
                supply = SupplyItem.objects.get(pk=raw.get('supply_item'), is_active=True, branch_id=branch.pk)
            except (SupplyItem.DoesNotExist, ValueError, TypeError):
                raise ClinicalError(f"Item {idx+1}: choose a supply item from this branch's catalogue.")
            key = ('SUPPLY', supply.pk)
            if key in seen:
                raise ClinicalError(f"Item {idx+1}: {supply.name} appears more than once.")
            seen.add(key)
            rows.append(dict(kind=kind, medicine=None, supply_item=supply, ordered_quantity=qty,
                             instructions=instructions, allergy_override_reason='', allergy_matches=[]))

    saved = []
    now = timezone.now()
    for r in rows:
        matches = r.pop('allergy_matches')
        obj = OrderAssociatedItem.objects.create(order=order, created_by=user, **r,
                                                 **({'allergy_override_by': user, 'allergy_override_at': now,
                                                     'allergy_override_ids': [m['allergy_id'] for m in matches]}
                                                    if matches else {}))
        saved.append(obj)
    return saved, all_allergy_warnings

ACTIVE_CONSULTATION_STATES = (
    ConsultationStatus.STARTED, ConsultationStatus.LAB_REQUESTED, ConsultationStatus.WAITING_FOR_LAB,
    ConsultationStatus.LAB_COMPLETED, ConsultationStatus.FOLLOWUP_REQUIRED,
    ConsultationStatus.UNDER_OBSERVATION, ConsultationStatus.ADMITTED,
)

F = OrderFrequency
INTERVAL_HOURS = {F.Q1H: 1, F.Q4H: 4, F.Q6H: 6, F.Q8H: 8, F.Q12H: 12, F.OD: 24, F.BD: 12, F.TDS: 8, F.QID: 6}
SINGLE_SHOT = (F.STAT, F.ONCE)
HS_HOUR = 21
REASON_REQUIRED = (TaskStatus.HELD, TaskStatus.MISSED, TaskStatus.REFUSED)
NURSE_OUTCOMES = (TaskStatus.DONE, TaskStatus.HELD, TaskStatus.MISSED, TaskStatus.REFUSED)


class ClinicalError(Exception):
    """Rule violation with a message that is safe to show. `code` lets clients react."""
    def __init__(self, message, code='invalid', status=400, extra=None):
        super().__init__(message)
        self.code, self.status, self.extra = code, status, (extra or {})


# ───────────────────────── helpers ─────────────────────────

def _now():
    return timezone.now()


def _text(value, field, max_len=None, required=False):
    value = (value or '').strip() if isinstance(value, str) or value is None else str(value).strip()
    if required and not value:
        raise ClinicalError(f"{field} is required.")
    if max_len and len(value) > max_len:
        raise ClinicalError(f"{field} must be at most {max_len} characters.")
    return value


def _dec(value, field, required=False, minimum=None):
    if value in (None, ''):
        if required:
            raise ClinicalError(f"{field} is required.")
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ClinicalError(f"{field} must be a number.")
    if minimum is not None and d <= minimum:
        raise ClinicalError(f"{field} must be greater than {minimum}.")
    return d


def _int_or_none(value, field, lo=None, hi=None):
    if value in (None, ''):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ClinicalError(f"{field} must be a whole number.")
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        raise ClinicalError(f"{field} is out of range.")
    return n


def _parse_dt(value, field):
    if value in (None, ''):
        return None
    if hasattr(value, 'tzinfo'):
        dt = value
    else:
        from django.utils.dateparse import parse_datetime
        dt = parse_datetime(str(value))
        if dt is None:
            raise ClinicalError(f"{field} is not a valid date/time.")
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _name(user):
    return (user.get_full_name() or user.username).strip() if user else ''


def active_stay_for(consultation):
    return Stay.objects.filter(consultation=consultation, status=StayStatus.ACTIVE).first()


def user_can_see_consultation_branch(user, consultation):
    """Branch scoping for nurses and branch admins (doctors are scoped by ownership in the view)."""
    if is_group_admin_user(user):
        return True
    branch = get_user_branch_any(user)
    return branch is not None and consultation.patient.branch_id == branch.pk


def _require_task_resolvable(consultation):
    """Stage 8 (H1): while a discharge is INITIATED nothing new can be ordered or recorded, but the nurse must still be able
    to resolve the tasks that are due (Given / Held / Missed / Refused) so the discharge bill is complete."""
    if consultation.status not in ACTIVE_CONSULTATION_STATES and consultation.status != ConsultationStatus.DISCHARGE_INITIATED:
        raise ClinicalError("This consultation is closed; nothing more can be ordered or recorded on it.", 'consultation_closed')


def _require_active_consultation(consultation):
    if consultation.status not in ACTIVE_CONSULTATION_STATES:
        raise ClinicalError("This consultation is closed; nothing more can be ordered or recorded on it.", 'consultation_closed')


def _audit(user, action, obj, label, extra, branch):
    log_audit(user, 'Clinical', action, obj, label=label, extra=extra, branch=branch)


# ───────────────────────── schedule generation (D23) ─────────────────────────

def _occurrences(order, upto):
    """All due times from order.start_at through `upto` (inclusive), honouring stop_at."""
    if order.is_prn or order.frequency == F.SOS:
        return []
    end = min(upto, order.stop_at) if order.stop_at else upto
    start = order.start_at
    if order.frequency in SINGLE_SHOT:
        return [start] if start <= end else []
    times = []
    if order.frequency == F.HS:
        local = timezone.localtime(start)
        day = local.replace(hour=HS_HOUR, minute=0, second=0, microsecond=0)
        if day < start:
            day += timedelta(days=1)
        while day <= end:
            times.append(day)
            day += timedelta(days=1)
        return times
    step = timedelta(hours=INTERVAL_HOURS[order.frequency])
    t = start
    while t <= end:
        times.append(t)
        t += step
    return times


def generate_tasks(order, now=None, existing=None):
    """
    Create the tasks that fall inside the rolling horizon. Idempotent (unique order+due_at).
    `existing` ({due_at: status} for THIS order) may be passed by a caller that already loaded the tasks of many orders in one query
    (Stage 9: removes one query per order from the nurse task list and the chart); otherwise it is read here, as before.
    """
    if order.status != OrderStatus.ACTIVE or order.kind == OrderKind.INSTRUCTION:
        return 0          # Task 5: instruction orders no longer create tasks (nursing instructions are manual)
    now = now or _now()
    horizon = now + timedelta(hours=settings.ORDER_TASK_HORIZON_HOURS)
    if existing is None:
        existing = dict(order.tasks.values_list('due_at', 'status'))
    wanted = _occurrences(order, horizon)
    new = [Task(order=order, due_at=t) for t in wanted if t not in existing]
    if new:
        Task.objects.bulk_create(new, ignore_conflicts=True)
    # An edit cancels future slots; a slot that is still wanted under the new schedule is re-opened (never deleted).
    revive = [t for t in wanted if existing.get(t) == TaskStatus.CANCELLED and t > now]
    if revive:
        order.tasks.filter(due_at__in=revive, status=TaskStatus.CANCELLED).update(status=TaskStatus.PENDING)
    return len(new) + len(revive)


def extend_tasks_for(branch=None, consultation=None, now=None):
    """
    Safety net (not a second scheduler): top up the horizon for the ACTIVE orders a user is about to look at.
    The nightly `extend_order_tasks` job remains the primary mechanism; this makes the nurse list and the
    chart self-healing if that job is late, missed, or not set up yet. Idempotent.
    """
    now = now or _now()
    qs = Order.objects.filter(status=OrderStatus.ACTIVE, is_prn=False).exclude(frequency__in=SINGLE_SHOT).exclude(kind=OrderKind.INSTRUCTION)
    if consultation is not None:
        qs = qs.filter(consultation=consultation)
    elif branch is not None:
        qs = qs.filter(branch=branch, consultation__status__in=ACTIVE_CONSULTATION_STATES)
    else:
        return 0
    orders = list(qs.select_related('consultation'))
    if not orders:
        return 0
    # Stage 9: ONE query for every order's existing tasks instead of one per order (same data generate_tasks would have read).
    existing = {}
    for order_id, due_at, status in Task.objects.filter(order__in=orders).values_list('order_id', 'due_at', 'status'):
        existing.setdefault(order_id, {})[due_at] = status
    return sum(generate_tasks(o, now, existing.get(o.pk, {})) for o in orders)


def extend_all_tasks(now=None):
    """Nightly job: top up the 24h horizon for every ACTIVE order. Idempotent; catches up missed days."""
    now = now or _now()
    total = 0
    for order in Order.objects.filter(status=OrderStatus.ACTIVE).exclude(frequency__in=SINGLE_SHOT).exclude(is_prn=True):
        total += generate_tasks(order, now)
    return total


def _cancel_future_pending(order, now):
    return order.tasks.filter(status=TaskStatus.PENDING, due_at__gt=now).update(status=TaskStatus.CANCELLED)


# ───────────────────────── orders ─────────────────────────

def _validate_vocab(order_fields):
    if order_fields['route'] and order_fields['route'] not in RouteChoices.values:
        raise ClinicalError("Unknown route.")
    if order_fields['meal_timing'] and order_fields['meal_timing'] not in MealTimingChoices.values:
        raise ClinicalError("Unknown meal timing.")
    if order_fields['prn_reason'] and order_fields['prn_reason'] not in PRNReasonChoices.values:
        raise ClinicalError("Unknown PRN reason.")


def _lab_titles(user, consultation, test_ids, group_ids):
    from lab.models import LabTest, TestGroup
    names = []
    if test_ids:
        found = {t.pk: t.name for t in LabTest.objects.filter(pk__in=test_ids, is_active=True, branch_id=consultation.patient.branch_id)}
        missing = set(test_ids) - set(found)
        if missing:
            raise ClinicalError(f"Invalid or inactive test IDs: {sorted(missing)}")
        names += list(found.values())
    if group_ids:
        found = {g.pk: g.name for g in TestGroup.objects.filter(pk__in=group_ids, is_active=True, branch_id=consultation.patient.branch_id)}
        missing = set(group_ids) - set(found)
        if missing:
            raise ClinicalError(f"Invalid or inactive group IDs: {sorted(missing)}")
        names += list(found.values())
    return names


def create_lab_request(order, requester, task=None):
    """Raise a request through the EXISTING lab flow (same serializer the doctor's lab page uses)."""
    from lab.serializers import LabRequestWriteSerializer
    note = f"Ordered via {'stay' if order.stay_id else 'consultation'} order #{order.pk}"
    if task is not None:
        note += f" — serial test due {timezone.localtime(task.due_at):%d %b %H:%M}"
    ser = LabRequestWriteSerializer(
        data={'consultation': order.consultation_id, 'requested_by': order.ordered_by_id, 'notes': note,
              'test_ids': order.lab_test_ids or [], 'group_ids': order.lab_group_ids or []},
        context={'request': SimpleNamespace(user=requester)},
    )
    if not ser.is_valid():
        raise ClinicalError(f"Lab request could not be created: {ser.errors}")
    req = ser.save()
    from lab.billing import ensure_lab_bill       # Task 2: every lab request gets a bill, linked to the stay
    ensure_lab_bill(req, requester, notes=note[:200])
    return req


@transaction.atomic
def create_order(user, consultation, data):
    """Doctor-only (D4). Returns (order, created, warnings)."""
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can create orders.", 'forbidden', 403)
    key = _text(data.get('client_key'), 'client_key', 64) or None
    if key:
        prior = Order.objects.filter(client_key=key).first()
        if prior:
            return prior, False, []

    consultation = Consultation.objects.select_for_update().select_related('patient').get(pk=consultation.pk)
    _require_active_consultation(consultation)
    branch = consultation.patient.branch
    if branch is None:
        raise ClinicalError("The patient has no branch.")

    kind = data.get('kind')
    if kind not in OrderKind.values:
        raise ClinicalError("Unknown order kind.")
    frequency = data.get('frequency') or (F.STAT if kind != OrderKind.VITALS else F.Q6H)
    if frequency not in OrderFrequency.values:
        raise ClinicalError("Unknown frequency.")
    is_prn = frequency == F.SOS or bool(data.get('is_prn'))
    if is_prn:
        frequency = F.SOS
    if is_prn and kind != OrderKind.MEDICINE:
        raise ClinicalError("Only medicine orders can be PRN.")

    start_at = _parse_dt(data.get('start_at'), 'start_at') or _now()
    if start_at < _now() - timedelta(hours=settings.MAX_BACKDATE_HOURS):
        raise ClinicalError("An order cannot start that far in the past.")

    f = dict(
        route=_text(data.get('route'), 'route', 30), meal_timing=_text(data.get('meal_timing'), 'meal_timing', 20),
        prn_reason=_text(data.get('prn_reason'), 'prn_reason', 20),
    )
    _validate_vocab(f)
    details = _text(data.get('details'), 'details', 2000)
    warnings = []
    medicine = procedure = None
    test_ids = group_ids = thresholds = None
    dose = None
    allergy_matches, allergy_reason, max_doses = [], '', None

    if kind == OrderKind.MEDICINE:
        try:
            medicine = Medicine.objects.get(pk=data.get('medicine'), is_active=True, branch_id=branch.pk)
        except (Medicine.DoesNotExist, ValueError, TypeError):
            raise ClinicalError("Choose a medicine from the medicine list.")      # D37 — no free text
        dose = _dec(data.get('dose_quantity'), 'dose_quantity', required=True, minimum=Decimal('0'))
        f['route'] = f['route'] or medicine.default_route
        if is_prn and not f['prn_reason']:
            raise ClinicalError("A PRN order needs a PRN reason.")
        title = f"{medicine.name}{' ' + medicine.strength if medicine.strength else ''}"
        if medicine_availability([medicine.pk])[medicine.pk]['out_of_stock']:
            warnings.append('out_of_stock')                                   # D16 — doctor is warned, not blocked
            shortage.safe_raise_shortage('MEDICINE', medicine, user, f"Ordered for consultation #{consultation.pk}")   # one flag per item
        # D57: a matching ACTIVE allergy warns the doctor; ordering anyway needs a recorded reason.
        allergy_matches = allergy_rules.check(medicine, consultation.patient)
        allergy_reason = _text(data.get('allergy_override_reason'), 'allergy_override_reason', 500)
        if allergy_matches and not allergy_reason:
            raise ClinicalError(
                "This medicine matches an allergy recorded for this patient. Give a reason to order it anyway.",
                'allergy_override_required', 409, extra={'allergy_warnings': allergy_matches})
        if is_prn and data.get('max_doses_per_day') not in (None, ''):
            max_doses = _int_or_none(data.get('max_doses_per_day'), 'max_doses_per_day', 1, 50)
    elif kind == OrderKind.PROCEDURE:
        from administration.models import Procedure
        try:
            procedure = Procedure.objects.get(pk=data.get('procedure'), is_active=True, branch_id=branch.pk, created_by_pharmacist=False)
        except (Procedure.DoesNotExist, ValueError, TypeError):
            raise ClinicalError("Choose a procedure from the procedure catalog.")
        title = procedure.name
        if procedure.medicine_id:                                                  # the drug this procedure gives needs pharmacy stock
            a = medicine_availability([procedure.medicine_id])[procedure.medicine_id]
            if a['out_of_stock'] or a['available_quantity'] < procedure.medicine_quantity:
                warnings.append('out_of_stock')                                   # the doctor is warned, not blocked (same as a medicine order)
                shortage.safe_raise_shortage('MEDICINE', procedure.medicine, user, f"Needed by procedure {procedure.name}, consultation #{consultation.pk}")
    elif kind == OrderKind.LAB:
        test_ids = [int(i) for i in (data.get('lab_test_ids') or [])]
        group_ids = [int(i) for i in (data.get('lab_group_ids') or [])]
        if not test_ids and not group_ids:
            raise ClinicalError("Choose at least one lab test or panel.")
        names = _lab_titles(user, consultation, test_ids, group_ids)
        title = 'Lab: ' + ', '.join(names)[:280]
    elif kind == OrderKind.VITALS:
        if is_prn:
            raise ClinicalError("Vitals cannot be PRN.")
        title = 'Vitals'
        try:
            thresholds = vitals_rules.clean_thresholds(data.get('vitals_thresholds'))
        except ValueError as exc:
            raise ClinicalError(str(exc))
    else:  # INSTRUCTION
        if not details:
            raise ClinicalError("Write the instruction in the details box.")
        title = details[:80]

    order = Order.objects.create(
        branch=branch, consultation=consultation, stay=active_stay_for(consultation), kind=kind, title=title[:300],
        medicine=medicine, dose_quantity=dose, route=f['route'], meal_timing=f['meal_timing'],
        prn_reason=f['prn_reason'], prn_reason_other=_text(data.get('prn_reason_other'), 'prn_reason_other', 200),
        procedure=procedure, lab_test_ids=test_ids, lab_group_ids=group_ids, vitals_thresholds=thresholds,
        details=details, frequency=frequency, is_prn=is_prn, start_at=start_at,
        ordered_by=user, client_key=key, max_doses_per_day=max_doses,
        **({'allergy_override_reason': allergy_reason, 'allergy_override_by': user, 'allergy_override_at': _now(),
            'allergy_override_ids': [m['allergy_id'] for m in allergy_matches]} if allergy_matches else {}),
    )
    order._allergy_warnings = allergy_matches
    generate_tasks(order)
    if allergy_matches:
        safety.record_event(
            branch, SafetyEventKind.ALLERGY_OVERRIDE,
            f"Dr. {_name(user)} ordered {order.title} despite allergy ({', '.join(m['substance'] for m in allergy_matches)}). Reason: {allergy_reason}",
            'warning', consultation, order, None, user)
        _audit(user, 'UPDATE', order, f"Order #{order.pk} ALLERGY OVERRIDE",
               f"{order.title}; allergies {[m['substance'] for m in allergy_matches]}; reason: {allergy_reason}", branch)

    # LAB: one-off orders raise the request now; serial orders raise one per occurrence when collected.
    if kind == OrderKind.LAB and frequency in SINGLE_SHOT:
        task = order.tasks.first()
        req = create_lab_request(order, user, None)
        if task is not None:
            task.lab_request = req
            task.save(update_fields=['lab_request'])

    # Associated items (PROCEDURE orders only — ordered quantities; no stock touched here)
    assoc_warnings = []
    if data.get('associated_items'):
        if kind != OrderKind.PROCEDURE:
            raise ClinicalError("Associated items are only supported on PROCEDURE orders.")
        _, assoc_warnings = _save_associated_items(order, data['associated_items'], user, branch, consultation.patient)
        if assoc_warnings:
            safety.record_event(
                branch, SafetyEventKind.ALLERGY_OVERRIDE,
                f"Dr. {_name(user)} specified associated medicine(s) for {order.title} despite allergy matches.",
                'warning', consultation, order, None, user)
    order._assoc_allergy_warnings = assoc_warnings

    _audit(user, 'CREATE', order, f"Order #{order.pk} {order.kind}",
           f"{order.title}; frequency {order.frequency}; consultation #{consultation.pk}"
           f"{'; stay ' + order.stay.stay_number if order.stay_id else ''}"
           f"{'; ' + str(len(order._assoc_allergy_warnings)) + ' assoc allergy warning(s)' if order._assoc_allergy_warnings else ''}", branch)
    return order, True, warnings


@transaction.atomic
def update_associated_items(user, order_id, items_data):
    """
    PUT /api/clinical/orders/<id>/associated-items/
    Replace all associated items on a PROCEDURE order while no task is completed.
    Doctor-only. No stock is touched.
    """
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can edit associated items.", 'forbidden', 403)
    order = Order.objects.select_for_update().select_related('consultation__patient').get(pk=order_id)
    if order.kind != OrderKind.PROCEDURE:
        raise ClinicalError("Associated items are only supported on PROCEDURE orders.")
    if order.status != OrderStatus.ACTIVE:
        raise ClinicalError("Cannot edit associated items on a stopped order.")
    # Block if any task is already completed (locked)
    if order.tasks.filter(status=TaskStatus.DONE).exists():
        raise ClinicalError("Associated items cannot be changed after a task has been completed.")
    consultation = order.consultation
    branch = order.branch
    patient = consultation.patient

    # Delete existing and replace
    order.associated_items.all().delete()
    saved, allergy_warnings = _save_associated_items(order, items_data, user, branch, patient)
    _audit(user, 'UPDATE', order, f"Order #{order.pk} associated items replaced",
           f"{len(saved)} item(s) set by {user.username}", branch)
    return saved, allergy_warnings


def get_associated_items(order):
    """Return associated items as a list of dicts safe for the wire (no prices)."""
    result = []
    for a in order.associated_items.select_related('medicine', 'supply_item').all():
        d = {
            'assoc_id': a.assoc_id,
            'kind': a.kind,
            'ordered_quantity': a.ordered_quantity,
            'instructions': a.instructions,
            'has_allergy_override': bool(a.allergy_override_reason),
        }
        if a.kind == AssociatedItemKind.MEDICINE and a.medicine_id:
            d.update(medicine=a.medicine_id, medicine_name=a.medicine.name,
                     medicine_strength=a.medicine.strength or '')
        elif a.supply_item_id:
            d.update(supply_item=a.supply_item_id, supply_item_name=a.supply_item.name)
        result.append(d)
    return result


@transaction.atomic
def stop_order(user, order_id, reason=''):
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can stop orders.", 'forbidden', 403)
    order = Order.objects.select_for_update().get(pk=order_id)
    if order.status != OrderStatus.ACTIVE:
        raise ClinicalError("This order is already stopped.")
    now = _now()
    cancelled = _cancel_future_pending(order, now)
    order.status, order.stop_at, order.stopped_at = OrderStatus.STOPPED, now, now
    order.stopped_by, order.stop_reason = user, _text(reason, 'reason', 300)
    order.save()
    if order.kind == OrderKind.MEDICINE and order.medicine_id:      # Stage 4 (D52): stopping the order closes an open bottle/tube
        from pharmacist import bedside
        still_active = Order.objects.filter(consultation=order.consultation, medicine_id=order.medicine_id, status=OrderStatus.ACTIVE).exclude(pk=order.pk).exists()
        if not still_active:
            bedside.close_open_containers(order.consultation, 'ORDER_STOPPED', user, order.medicine_id)
    _audit(user, 'UPDATE', order, f"Order #{order.pk} stopped",
           f"{order.title}; {cancelled} future task(s) cancelled. Reason: {order.stop_reason or '-'}", order.branch)
    return order


EDITABLE = ('dose_quantity', 'route', 'meal_timing', 'prn_reason', 'prn_reason_other', 'details', 'frequency', 'vitals_thresholds')


@transaction.atomic
def edit_order(user, order_id, data):
    """Edit = cancel future pending tasks, update, regenerate (D23). Audited with before/after."""
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can edit orders.", 'forbidden', 403)
    order = Order.objects.select_for_update().select_related('consultation__patient', 'stay').get(pk=order_id)
    if order.status != OrderStatus.ACTIVE:
        raise ClinicalError("A stopped order cannot be edited.")
    _require_active_consultation(order.consultation)
    before = {k: str(getattr(order, k)) for k in EDITABLE}
    if 'frequency' in data:
        if data['frequency'] not in OrderFrequency.values:
            raise ClinicalError("Unknown frequency.")
        if (data['frequency'] == F.SOS) != order.is_prn:
            raise ClinicalError("A PRN order cannot be changed to scheduled (or the reverse); stop it and create a new one.")
        order.frequency = data['frequency']
    for k in ('route', 'meal_timing', 'prn_reason'):
        if k in data:
            setattr(order, k, _text(data[k], k, 30))
    if 'dose_quantity' in data and order.kind == OrderKind.MEDICINE:
        order.dose_quantity = _dec(data['dose_quantity'], 'dose_quantity', required=True, minimum=Decimal('0'))
    if 'details' in data:
        order.details = _text(data['details'], 'details', 2000)
    if 'vitals_thresholds' in data and order.kind == OrderKind.VITALS:
        try:
            order.vitals_thresholds = vitals_rules.clean_thresholds(data['vitals_thresholds'])
        except ValueError as exc:
            raise ClinicalError(str(exc))
    _validate_vocab(dict(route=order.route, meal_timing=order.meal_timing, prn_reason=order.prn_reason))
    now = _now()
    cancelled = _cancel_future_pending(order, now)
    if order.frequency not in SINGLE_SHOT:
        order.start_at = max(order.start_at, now)      # new schedule runs from the edit onwards
    order.save()
    created = generate_tasks(order, now)
    after = {k: str(getattr(order, k)) for k in EDITABLE}
    _audit(user, 'UPDATE', order, f"Order #{order.pk} edited",
           f"before={before}; after={after}; {cancelled} future task(s) cancelled, {created} regenerated", order.branch)
    return order


@transaction.atomic
def acknowledge_order(user, order_id):
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can acknowledge.", 'forbidden', 403)
    order = Order.objects.select_for_update().get(pk=order_id)
    if not order.is_nurse_added:
        raise ClinicalError("Only a nurse-added procedure needs acknowledgement.")
    if order.acknowledged_at:
        raise ClinicalError("Already acknowledged.")
    order.acknowledged_by, order.acknowledged_at = user, _now()
    order.save(update_fields=['acknowledged_by', 'acknowledged_at', 'updated_at'])
    _audit(user, 'UPDATE', order, f"Order #{order.pk} acknowledged", f"Nurse-added procedure {order.title} acknowledged", order.branch)
    return order


@transaction.atomic
def nurse_add_procedure(user, consultation, procedure_id, details='', client_key=None):
    """D36 — nurse adds a procedure the doctor did not order. NEVER a medicine."""
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can add a nurse procedure.", 'forbidden', 403)
    key = _text(client_key, 'client_key', 64) or None
    if key:
        prior = Order.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    consultation = Consultation.objects.select_for_update().select_related('patient').get(pk=consultation.pk)
    _require_active_consultation(consultation)
    from administration.models import Procedure
    try:
        procedure = Procedure.objects.get(pk=procedure_id, is_active=True, branch_id=consultation.patient.branch_id, created_by_pharmacist=False)
    except (Procedure.DoesNotExist, ValueError, TypeError):
        raise ClinicalError("Choose a procedure from the procedure catalog.")
    order = Order.objects.create(
        branch=consultation.patient.branch, consultation=consultation, stay=active_stay_for(consultation),
        kind=OrderKind.PROCEDURE, title=procedure.name, procedure=procedure, details=_text(details, 'details', 2000),
        frequency=F.STAT, start_at=_now(), ordered_by=user, is_nurse_added=True, client_key=key,
    )
    generate_tasks(order)
    _audit(user, 'CREATE', order, f"Nurse-added procedure #{order.pk}",
           f"{order.title}; consultation #{consultation.pk}; needs doctor acknowledgement", order.branch)
    return order, True


# ───────────────────────── task completion ─────────────────────────

def is_completion_locked(completion):
    """Stage 4 (D69 / R10): True once any live bill line of this completion sits on a bill that is no longer OPEN."""
    from pharmacist import bedside
    return bedside.is_completion_locked(completion)


def on_task_completed(completion, equipment=None, batch_id=None, consumed_medicines=None):
    """
    THE hook for Stage 4: stock deduction + billing attach here (same transaction as the completion).
    Guarded by NURSE_ADMINISTRATION_BILLING_ENABLED (default False): when off, completing a task never touches
    stock or bills. The Stage 2B safety checks have already run, so a blocked dose never reaches this point.
    Medicine Given -> deduct + administered line; Procedure Done -> procedure line; Held/Missed/Refused -> nothing.
    `consumed_medicines`: list of {medicine, quantity, batch_id?} — actual quantities consumed for PROCEDURE tasks.
    """
    if not getattr(settings, 'NURSE_ADMINISTRATION_BILLING_ENABLED', False):
        return None
    from pharmacist import bedside
    return bedside.bill_completion(completion, equipment, batch_id, consumed_medicines)


def _guarded(user, fn, already_flagged=False):
    """
    Run a stock-touching nurse action with (a) a retry when MySQL picked it as a deadlock victim and (b) ONE shortage
    flag raised AFTER a stock shortage has rolled the action back (D16) — a flag written inside the failed
    transaction would be rolled back with it.
    """
    from pharmacist import deduction
    try:
        return deduction.run_with_deadlock_retry(fn)
    except ClinicalError as exc:
        found = getattr(exc, 'shortage', None)
        if found and not already_flagged:                    # the pre-check may already have raised this shortage: never count it twice
            shortage.safe_raise_shortage(found[0], found[1], user, "Nurse could not give it (stock ran out)")
        for kind, item in getattr(exc, 'shortages', None) or []:       # short equipment raises ONE flag per short item
            shortage.safe_raise_shortage(kind, item, user, "Equipment for a procedure / injection blocked (stock short)")
        raise


def _check_backdate(user, task, outcome, done_at, approval_id):
    """Returns (was_backdated, approval|None). Raises when approval is needed but missing."""
    limit = _now() - timedelta(hours=settings.MAX_BACKDATE_HOURS)
    if done_at >= limit:
        return False, None
    approval = None
    if approval_id:
        approval = BackdateApproval.objects.select_for_update().filter(
            pk=approval_id, task=task, requested_by=user, status=BackdateApprovalStatus.APPROVED).first()
    if not approval or approval.outcome != outcome or abs((approval.requested_done_at - done_at).total_seconds()) > 60:
        raise ClinicalError(
            f"That time is more than {settings.MAX_BACKDATE_HOURS} hours ago. A pharmacist or manager must approve it first.",
            'backdate_approval_required')
    return True, approval


def record_vitals(user, consultation, values, task=None, recorded_at=None, client_key=None, _inside=False):
    role = _get_role(user)
    if role not in ('doctor', 'nurse'):
        raise ClinicalError("Not allowed to record vitals.", 'forbidden', 403)
    key = _text(client_key, 'client_key', 64) or None
    if key:
        prior = VitalsReading.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    _require_active_consultation(consultation)
    clean = {
        'bp_systolic': _int_or_none(values.get('bp_systolic'), 'bp_systolic', 30, 300),
        'bp_diastolic': _int_or_none(values.get('bp_diastolic'), 'bp_diastolic', 20, 200),
        'pulse': _int_or_none(values.get('pulse'), 'pulse', 20, 300),
        'temperature': _dec(values.get('temperature'), 'temperature'),
        'resp_rate': _int_or_none(values.get('resp_rate'), 'resp_rate', 3, 80),
        'spo2': _int_or_none(values.get('spo2'), 'spo2', 30, 100),
        'blood_sugar': _dec(values.get('blood_sugar'), 'blood_sugar'),
        'pain_score': _int_or_none(values.get('pain_score'), 'pain_score', 0, 10),
    }
    if clean['temperature'] is not None and not (Decimal('30') <= clean['temperature'] <= Decimal('45')):
        raise ClinicalError("temperature must be between 30 and 45 °C.")
    if all(v is None for v in clean.values()):
        raise ClinicalError("Enter at least one vital sign.")
    when = _parse_dt(recorded_at, 'recorded_at') or _now()
    if when > _now() + timedelta(minutes=5):
        raise ClinicalError("The time cannot be in the future.")
    if when < _now() - timedelta(hours=settings.MAX_BACKDATE_HOURS) and not _inside:
        raise ClinicalError(f"Vitals cannot be recorded more than {settings.MAX_BACKDATE_HOURS} hours back.", 'backdate_limit')
    bad = vitals_rules.evaluate(clean, vitals_rules.resolve_thresholds(consultation))
    reading = VitalsReading.objects.create(
        branch=consultation.patient.branch, consultation=consultation, stay=active_stay_for(consultation), task=task,
        abnormal=bool(bad), abnormal_fields=bad, recorded_by=user, recorded_at=when, client_key=key, **clean)
    _audit(user, 'CREATE', reading, f"Vitals #{reading.pk}",
           f"consultation #{consultation.pk}{'; ABNORMAL: ' + ', '.join(bad) if bad else ''}", reading.branch)
    return reading, True


def _allergy_status(order, patient):
    """(all matches, matches NOT covered by the doctor's override)."""
    matches = allergy_rules.check(order.medicine, patient)
    covered = set(order.allergy_override_ids or [])
    return matches, [m for m in matches if m['allergy_id'] not in covered]


def _assoc_allergy_status(order, patient, consumed_med_ids=None):
    """
    Check associated MEDICINE items on a PROCEDURE order against active patient allergies.
    Returns (all_matches, uncovered_matches, override_reasons).
    """
    assocs = list(order.associated_items.filter(kind=AssociatedItemKind.MEDICINE).select_related('medicine'))
    if consumed_med_ids is not None:
        assocs = [a for a in assocs if a.medicine_id in consumed_med_ids]
    all_matches, uncovered, reasons = [], [], []
    for a in assocs:
        if not a.medicine_id:
            continue
        matches = allergy_rules.check(a.medicine, patient)
        if not matches:
            continue
        covered = set(a.allergy_override_ids or [])
        all_matches.extend(matches)
        for m in matches:
            if m['allergy_id'] not in covered:
                uncovered.append({**m, 'medicine_name': a.medicine.name})
        if a.allergy_override_reason:
            reasons.append(f"{a.medicine.name}: {a.allergy_override_reason}")
    return all_matches, uncovered, '; '.join(reasons)


def _precheck_allergy_block(user, order, task=None, consumed_medicines=None):
    """
    Runs OUTSIDE the completion transaction so the block is recorded (alert + audit) even though the
    dose is rejected and everything inside is rolled back. A blocked dose creates nothing else.
    """
    if order.kind == OrderKind.PROCEDURE:
        consumed_ids = None
        if consumed_medicines is not None:
            consumed_ids = {int(x['medicine']) for x in consumed_medicines if x.get('medicine') and int(x.get('quantity', 0) or 0) > 0}
        _, uncovered, _ = _assoc_allergy_status(order, order.consultation.patient, consumed_ids)
        if not uncovered:
            return
        names = ', '.join(m['substance'] for m in uncovered)
        safety.record_event(
            order.branch, SafetyEventKind.ALLERGY_BLOCKED,
            f"{_name(user)} was stopped from completing {order.title} for {order.consultation.patient.first_name}: associated medicine allergy ({names}). Doctor override needed.",
            'danger', order.consultation, order, task, user, dedupe_minutes=10 if task else 0)
        _audit(user, 'UPDATE', order, f"Order #{order.pk} procedure BLOCKED (associated medicine allergy)",
               f"{order.title}; allergy {names}; no override on associated item; consultation #{order.consultation_id}", order.branch)
        raise ClinicalError(
            f"BLOCKED: an associated medicine matches this patient's recorded allergy ({names}). "
            "The doctor has been alerted and must record an override before this can be given.",
            'allergy_blocked', 409, extra={'allergy_warnings': uncovered})

    if order.kind != OrderKind.MEDICINE or not order.medicine_id:
        return
    matches, uncovered = _allergy_status(order, order.consultation.patient)
    if not uncovered:
        return
    names = ', '.join(m['substance'] for m in uncovered)
    safety.record_event(
        order.branch, SafetyEventKind.ALLERGY_BLOCKED,
        f"{_name(user)} was stopped from giving {order.title} to {order.consultation.patient.first_name}: allergy ({names}). Doctor override needed.",
        'danger', order.consultation, order, task, user, dedupe_minutes=10 if task else 0)
    _audit(user, 'UPDATE', order, f"Order #{order.pk} dose BLOCKED (allergy)",
           f"{order.title}; allergy {names}; no override on the order; consultation #{order.consultation_id}", order.branch)
    raise ClinicalError(
        f"BLOCKED: {order.medicine.name} matches this patient's recorded allergy ({names}). "
        "The doctor has been alerted and must record an override before this can be given.",
        'allergy_blocked', 409, extra={'allergy_warnings': uncovered})


def complete_task(user, task_id, outcome, done_at=None, note='', client_key=None, vitals=None, approval_id=None,
                  checks=None, allergy_confirm=False, cosign=None, wastage_note='', timing_reason='', equipment=None,
                  batch_id=None, consumed_medicines=None):
    """Nurse marks a task Done/Given, Held, Missed or Refused. Returns (completion, created)."""
    flagged = False
    if _get_role(user) == 'nurse' and outcome == TaskStatus.DONE:
        t = (Task.objects.select_related('order__consultation__patient', 'order__medicine', 'order__branch')
             .filter(pk=task_id).first())
        if t and t.status == TaskStatus.PENDING and user_can_see_consultation_branch(user, t.order.consultation) \
                and not (client_key and TaskCompletion.objects.filter(client_key=client_key).exists()):
            _precheck_allergy_block(user, t.order, t, consumed_medicines=consumed_medicines)
            if t.order.kind == OrderKind.MEDICINE and t.order.medicine_id:
                # D16: the nurse is about to be blocked by a shortage — raise the (single) flag OUTSIDE the transaction
                flagged = shortage.safe_raise_if_out('MEDICINE', t.order.medicine, user, f"Nurse could not give it (consultation #{t.order.consultation_id})") is not None
    return _guarded(user, lambda: _complete_task(user, task_id, outcome, done_at, note, client_key, vitals, approval_id,
                                                  checks, allergy_confirm, cosign, wastage_note, timing_reason,
                                                  equipment, batch_id, consumed_medicines), already_flagged=flagged)


@transaction.atomic
def _complete_task(user, task_id, outcome, done_at=None, note='', client_key=None, vitals=None, approval_id=None,
                   checks=None, allergy_confirm=False, cosign=None, wastage_note='', timing_reason='', equipment=None,
                   batch_id=None, consumed_medicines=None):
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can complete tasks.", 'forbidden', 403)
    key = _text(client_key, 'client_key', 64) or None
    if key:
        prior = TaskCompletion.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    if outcome not in NURSE_OUTCOMES:
        raise ClinicalError("Outcome must be DONE, HELD, MISSED or REFUSED.")
    note = _text(note, 'note', 1000)
    if outcome in REASON_REQUIRED and not note:
        raise ClinicalError("A reason is required for Held, Missed or Refused.", 'reason_required')

    try:
        task = Task.objects.select_for_update().select_related('order__consultation__patient', 'order__medicine', 'order__branch').get(pk=task_id)
    except Task.DoesNotExist:
        raise ClinicalError("Task not found.", 'not_found', 404)
    order = task.order
    consultation = order.consultation
    if not user_can_see_consultation_branch(user, consultation):
        raise ClinicalError("Task not found.", 'not_found', 404)
    if key:                                  # Stage 4: a parallel request with this key finished while we waited for the lock
        prior = TaskCompletion.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    _require_task_resolvable(consultation)                  # Stage 8: also allowed while DISCHARGE_INITIATED
    # A stopped order only cancels FUTURE tasks; past-due ones stay pending and must still be resolvable (H1).
    if task.status != TaskStatus.PENDING:
        raise ClinicalError(f"This task is already {task.get_status_display().lower()}.", 'already_done', 409)

    now = _now()
    when = _parse_dt(done_at, 'done_at') or now
    if when > now + timedelta(minutes=5):
        raise ClinicalError("The time cannot be in the future.")
    backdated, approval = _check_backdate(user, task, outcome, when, approval_id)

    giving_medicine = order.kind == OrderKind.MEDICINE and outcome == TaskStatus.DONE
    witness = None
    safety_fields = {}
    timing_found = []
    allergy_used = []
    if (order.kind == OrderKind.PROCEDURE and outcome == TaskStatus.DONE):
        consumed_ids = None
        if consumed_medicines is not None:
            consumed_ids = {int(x['medicine']) for x in consumed_medicines if x.get('medicine') and int(x.get('quantity', 0) or 0) > 0}
        assoc_matches, assoc_uncovered, assoc_override_reason = _assoc_allergy_status(order, consultation.patient, consumed_ids)
        if assoc_uncovered:
            raise ClinicalError(
                f"BLOCKED: associated medicine matches a recorded allergy ({', '.join(m['substance'] for m in assoc_uncovered)}).",
                'allergy_blocked', 409, extra={'allergy_warnings': assoc_uncovered})
        if assoc_matches and not allergy_confirm:
            raise ClinicalError(
                "The doctor has overridden an allergy warning for an associated medicine. Confirm that you have read the override before giving it.",
                'allergy_confirm_required', 409,
                extra={'allergy_warnings': assoc_matches, 'override_reason': assoc_override_reason})
        if assoc_matches:
            allergy_used = assoc_matches

    if (order.kind == OrderKind.PROCEDURE and outcome == TaskStatus.DONE and order.procedure_id and order.procedure.medicine_id
            and getattr(settings, 'NURSE_ADMINISTRATION_BILLING_ENABLED', False)):
        drug = order.procedure.medicine
        a = medicine_availability([drug.pk])[drug.pk]
        if a['out_of_stock'] or a['available_quantity'] < order.procedure.medicine_quantity:
            err = ClinicalError(f"{drug.name} is out of stock ({a['available_quantity']} available, {order.procedure.medicine_quantity} needed). Ask the pharmacy for stock before doing this procedure.", 'out_of_stock', 409)
            err.shortage = ('MEDICINE', drug)
            raise err
    if giving_medicine:
        if is_out_of_stock(order.medicine_id):
            err = ClinicalError(f"{order.medicine.name} is out of stock. Ask the pharmacy for stock before giving it.", 'out_of_stock', 409)
            err.shortage = ('MEDICINE', order.medicine)      # Stage 4: lets the outer request raise the (single) flag after the rollback
            raise err

        # D57 allergy: any match the doctor has not overridden BLOCKS (re-checked here under the lock).
        matches, uncovered = _allergy_status(order, consultation.patient)
        if uncovered:
            raise ClinicalError(
                f"BLOCKED: {order.medicine.name} matches a recorded allergy ({', '.join(m['substance'] for m in uncovered)}).",
                'allergy_blocked', 409, extra={'allergy_warnings': uncovered})
        if matches and not allergy_confirm:
            raise ClinicalError(
                "The doctor has overridden an allergy warning for this medicine. Confirm that you have read the override before giving it.",
                'allergy_confirm_required', 409,
                extra={'allergy_warnings': matches, 'override_reason': order.allergy_override_reason})
        allergy_used = matches

        # D57 five checks — all five, every time.
        if not safety.five_checks_ok(checks):
            raise ClinicalError("Tick all five checks: right patient, medicine, dose, route and time.", 'checks_required', 400)
        safety_fields['five_checks'] = {k: True for k in safety.FIVE_CHECKS}

        # D58 controlled drug: a different nurse of the branch must co-sign.
        if order.medicine.is_controlled:
            witness = safety.verify_cosign(user, cosign, order.branch)
            safety_fields.update(cosigned_by=witness, cosigned_at=now,
                                 wastage_note=_text(wastage_note, 'wastage_note', 300))

        # D57 timing: early / too soon / PRN daily maximum — each needs a reason.
        timing_found = safety.timing_warnings(order, task, when)
        if timing_found:
            reason = _text(timing_reason, 'timing_reason', 300)
            if not reason:
                raise ClinicalError("Check the time of this dose.", 'timing_warning', 409, extra={'timing_warnings': timing_found})
            safety_fields.update(timing_warnings=timing_found, timing_reason=reason)

    if order.kind == OrderKind.VITALS and outcome == TaskStatus.DONE and not vitals:
        raise ClinicalError("Enter the vital signs to complete a vitals task.")

    # The equipment the nurse used (syringe, gloves, ...) and the batch she picked are checked BEFORE anything is saved.
    equipment_selection, chosen_batch = [], None
    if (order.kind in (OrderKind.MEDICINE, OrderKind.PROCEDURE) and outcome == TaskStatus.DONE
            and getattr(settings, 'NURSE_ADMINISTRATION_BILLING_ENABLED', False)):
        from pharmacist import equipment as equipment_mod
        equipment_selection = equipment_mod.resolve_equipment(consultation, equipment)
        gives_drug = ((order.kind == OrderKind.MEDICINE and order.medicine_id)
                      or (order.kind == OrderKind.PROCEDURE and order.procedure_id and order.procedure.medicine_id))
        if gives_drug and batch_id not in (None, ''):
            try:
                chosen_batch = int(batch_id)
            except (TypeError, ValueError):
                raise ClinicalError("The batch is not valid.", 'batch_invalid', 400)

    completion = TaskCompletion.objects.create(
        task=task, outcome=outcome, done_by=user, done_at=when, note=note, client_key=key,
        was_backdated=backdated, backdate_approval=approval,
        allergy_confirmed=bool(allergy_used), **safety_fields)
    task.status = outcome
    if order.kind == OrderKind.LAB and outcome == TaskStatus.DONE and order.frequency not in SINGLE_SHOT and not task.lab_request_id:
        task.lab_request = create_lab_request(order, user, task)      # serial test: raise this occurrence's request
    task.save(update_fields=['status', 'lab_request'])
    if approval:
        approval.status = BackdateApprovalStatus.USED
        approval.save(update_fields=['status'])
    if order.kind == OrderKind.VITALS and outcome == TaskStatus.DONE:
        record_vitals(user, consultation, vitals, task=task, recorded_at=when, _inside=True)

    if giving_medicine:
        if allergy_used:
            safety.record_event(order.branch, SafetyEventKind.ALLERGY_OVERRIDE_USED,
                                f"{_name(user)} gave {order.title} on the doctor's allergy override ({', '.join(m['substance'] for m in allergy_used)}).",
                                'warning', consultation, order, task, user)
        if timing_found:
            safety.record_event(order.branch, SafetyEventKind.TIMING_OVERRIDE,
                                f"{_name(user)} gave {order.title} despite a timing warning: {safety_fields['timing_reason']}",
                                'info', consultation, order, task, user)
        if order.medicine.is_controlled:
            entry = ControlledDrugRegister.objects.create(
                branch=order.branch, patient=consultation.patient, consultation=consultation, stay=active_stay_for(consultation),
                medicine=order.medicine, medicine_name=f"{order.medicine.name} {order.medicine.strength or ''}".strip(),
                dose_quantity=order.dose_quantity, given_by=user, witness=witness,
                wastage_note=safety_fields.get('wastage_note', ''), given_at=when, completion=completion)
            safety.record_event(order.branch, SafetyEventKind.CONTROLLED_GIVEN,
                                f"Controlled drug {entry.medicine_name} given to {consultation.patient.first_name} by {_name(user)}, witnessed by {_name(witness)}.",
                                'info', consultation, order, task, user)
            _audit(user, 'CREATE', entry, f"Controlled-drug register #{entry.pk}",
                   f"{entry.medicine_name}; dose {entry.dose_quantity}; given by {user.username}; witness {witness.username}; "
                   f"wastage: {entry.wastage_note or '-'}; consultation #{consultation.pk}", order.branch)

    _audit(user, 'UPDATE', task, f"Task #{task.pk} {outcome}",
           f"{order.title}; consultation #{consultation.pk}; done_at {when:%Y-%m-%d %H:%M}"
           f"{'; BACKDATED, approved by ' + approval.decided_by.username if approval and approval.decided_by else ''}"
           f"{'; ON ALLERGY OVERRIDE' if allergy_used else ''}"
           f"{'; TIMING OVERRIDE: ' + safety_fields['timing_reason'] if timing_found else ''}"
           f"{'; note: ' + note if note else ''}", order.branch)
    on_task_completed(completion, equipment_selection, chosen_batch, consumed_medicines)
    return completion, True


def give_prn(user, order_id, done_at=None, note='', client_key=None, approval_id=None,
             checks=None, allergy_confirm=False, cosign=None, wastage_note='', timing_reason='', equipment=None, batch_id=None,
             consumed_medicines=None):
    """PRN doses are given on demand against an ACTIVE PRN order (and nothing else, D36)."""
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can give medicines.", 'forbidden', 403)
    key = _text(client_key, 'client_key', 64) or None
    if key:
        prior = TaskCompletion.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    try:
        order = Order.objects.select_related('consultation__patient', 'medicine', 'branch').get(pk=order_id)
    except Order.DoesNotExist:
        raise ClinicalError("Order not found.", 'not_found', 404)
    if not user_can_see_consultation_branch(user, order.consultation):
        raise ClinicalError("Order not found.", 'not_found', 404)
    if not (order.kind == OrderKind.MEDICINE and order.is_prn and order.status == OrderStatus.ACTIVE):
        raise ClinicalError("Only an active PRN medicine order can be given on demand.", 'not_prn')
    _precheck_allergy_block(user, order)          # outside the transaction: records the alert, creates no task
    flagged = shortage.safe_raise_if_out('MEDICINE', order.medicine, user, f"PRN dose could not be given (consultation #{order.consultation_id})") is not None
    when = _parse_dt(done_at, 'done_at') or _now()

    def _run():
        with transaction.atomic():
            task = Task.objects.create(order=order, due_at=when)
            return _complete_task(user, task.pk, TaskStatus.DONE, when, note, key, None, approval_id,
                                  checks, allergy_confirm, cosign, wastage_note, timing_reason, equipment, batch_id)
    return _guarded(user, _run, already_flagged=flagged)


@transaction.atomic
def undo_completion(user, completion_id, reason):
    """A nurse undoes HER OWN completion until it is billed/locked (D69). Voids with a reason (R9)."""
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only the nurse who recorded it can undo it.", 'forbidden', 403)
    try:
        c = TaskCompletion.objects.select_for_update().select_related('task__order').get(pk=completion_id)
    except TaskCompletion.DoesNotExist:
        raise ClinicalError("Entry not found.", 'not_found', 404)
    reason = _text(reason, 'reason', 300, required=True)
    if c.voided:
        raise ClinicalError("This entry is already undone.")
    if c.done_by_id != user.pk:
        raise ClinicalError("You can only undo your own entries.", 'forbidden', 403)
    if is_completion_locked(c):
        raise ClinicalError("This entry has been billed and is locked.", 'locked', 409)
    c.voided, c.void_reason, c.voided_by, c.voided_at = True, reason, user, _now()
    c.save()
    if getattr(settings, 'NURSE_ADMINISTRATION_BILLING_ENABLED', False) or c.administered_lines.exists() or hasattr(c, 'procedure_line'):
        from pharmacist import bedside
        bedside.void_for_completion(c, user, reason)        # Stage 4: void the bill line(s); stock returned (controlled drugs: written off)
    task = c.task
    task.status = TaskStatus.CANCELLED if task.order.is_prn else TaskStatus.PENDING
    task.save(update_fields=['status'])
    VitalsReading.objects.filter(task=task).update(task=None)       # reading stays on record, detached from the reopened task
    entry = ControlledDrugRegister.objects.filter(completion=c).first()
    if entry and not entry.voided:                                  # the register is never deleted from — only marked
        entry.voided, entry.void_reason, entry.voided_at = True, reason, _now()
        entry.save(update_fields=['voided', 'void_reason', 'voided_at'])
        safety.record_event(task.order.branch, SafetyEventKind.CONTROLLED_VOIDED,
                            f"Controlled-drug entry for {entry.medicine_name} was undone by {_name(user)}: {reason}",
                            'warning', task.order.consultation, task.order, task, user)
    _audit(user, 'UPDATE', c, f"Completion #{c.pk} undone", f"{task.order.title}; reason: {reason}", task.order.branch)
    return c


# ───────────────────────── notes, backdate approvals ─────────────────────────

def add_note(user, consultation, text, noted_at=None, client_key=None):
    role = _get_role(user)
    if role not in ('doctor', 'nurse'):
        raise ClinicalError("Not allowed to add notes.", 'forbidden', 403)
    key = _text(client_key, 'client_key', 64) or None
    if key:
        prior = ProgressNote.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    _require_active_consultation(consultation)
    text = _text(text, 'text', 4000, required=True)
    note = ProgressNote.objects.create(
        branch=consultation.patient.branch, consultation=consultation, stay=active_stay_for(consultation),
        author=user, author_role=role, text=text, noted_at=_parse_dt(noted_at, 'noted_at') or _now(), client_key=key)
    return note, True


@transaction.atomic
def request_backdate(user, task_id, requested_done_at, outcome, reason):
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can request this.", 'forbidden', 403)
    task = Task.objects.select_related('order__consultation__patient').filter(pk=task_id).first()
    if not task or not user_can_see_consultation_branch(user, task.order.consultation):
        raise ClinicalError("Task not found.", 'not_found', 404)
    if task.status != TaskStatus.PENDING:
        raise ClinicalError("This task is not pending.")
    when = _parse_dt(requested_done_at, 'done_at')
    if when is None or when > _now():
        raise ClinicalError("Enter a valid past time.")
    if outcome not in NURSE_OUTCOMES:
        raise ClinicalError("Outcome must be DONE, HELD, MISSED or REFUSED.")
    ap = BackdateApproval.objects.create(task=task, requested_by=user, requested_done_at=when, outcome=outcome,
                                         reason=_text(reason, 'reason', 300, required=True))
    _audit(user, 'CREATE', ap, f"Backdate request #{ap.pk}", f"task #{task.pk} for {when:%Y-%m-%d %H:%M}: {ap.reason}", task.order.branch)
    return ap


@transaction.atomic
def decide_backdate(user, approval_id, approve, note=''):
    if _get_role(user) not in ('pharmacist', 'manager'):
        raise ClinicalError("Only a pharmacist or manager can decide this.", 'forbidden', 403)
    ap = BackdateApproval.objects.select_for_update().select_related('task__order__consultation__patient').filter(pk=approval_id).first()
    if not ap or not user_can_see_consultation_branch(user, ap.task.order.consultation):
        raise ClinicalError("Request not found.", 'not_found', 404)
    if ap.status != BackdateApprovalStatus.PENDING:
        raise ClinicalError("This request has already been decided.")
    ap.status = BackdateApprovalStatus.APPROVED if approve else BackdateApprovalStatus.REJECTED
    ap.decided_by, ap.decided_at, ap.decision_note = user, _now(), _text(note, 'note', 300)
    ap.save()
    _audit(user, 'UPDATE', ap, f"Backdate request #{ap.pk} {ap.status}",
           f"requested by {ap.requested_by.username if ap.requested_by else '-'}; {ap.reason}; note: {ap.decision_note or '-'}", ap.task.order.branch)
    return ap


# ───────────────────────── allergies (D57 / D63) ─────────────────────────

@transaction.atomic
def add_allergy(user, consultation, data):
    """Doctor or nurse records an allergy for the PATIENT. Returns (allergy, created)."""
    role = _get_role(user)
    if role not in ('doctor', 'nurse'):
        raise ClinicalError("Only a doctor or nurse can record an allergy.", 'forbidden', 403)
    key = _text(data.get('client_key'), 'client_key', 64) or None
    if key:
        prior = PatientAllergy.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    patient = consultation.patient
    if patient.branch is None:
        raise ClinicalError("The patient has no branch.")
    substance = _text(data.get('substance'), 'substance', 200, required=True)
    severity = (data.get('severity') or AllergySeverity.MODERATE).upper()
    if severity not in AllergySeverity.values:
        raise ClinicalError("Severity must be MILD, MODERATE or SEVERE.")
    medicine = None
    if data.get('medicine') not in (None, ''):
        from pharmacist.models import Medicine
        try:
            medicine = Medicine.objects.get(pk=data['medicine'], branch_id=patient.branch_id)
        except (Medicine.DoesNotExist, ValueError, TypeError):
            raise ClinicalError("Choose a medicine from the medicine list.")
    norm = allergy_rules.core(substance) or substance.lower()
    for a in PatientAllergy.objects.filter(patient=patient, status=AllergyStatus.ACTIVE):
        if (allergy_rules.core(a.substance) or a.substance.lower()) == norm and a.medicine_id == (medicine.pk if medicine else None):
            raise ClinicalError(f"“{a.substance}” is already recorded as an active allergy for this patient.", 'duplicate')
    allergy = PatientAllergy.objects.create(
        patient=patient, branch=patient.branch, substance=substance, medicine=medicine,
        reaction=_text(data.get('reaction'), 'reaction', 300), severity=severity,
        note=_text(data.get('note'), 'note', 500), recorded_by=user, recorded_by_role=role, client_key=key)
    _audit(user, 'CREATE', allergy, f"Allergy #{allergy.pk}: {substance}",
           f"patient #{patient.pk}; severity {severity}; reaction {allergy.reaction or '-'}; recorded by {role}", patient.branch)
    return allergy, True


@transaction.atomic
def deactivate_allergy(user, allergy_id, reason):
    """Only a doctor may deactivate (D63). The row stays on record."""
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can deactivate an allergy.", 'forbidden', 403)
    allergy = PatientAllergy.objects.select_for_update().filter(pk=allergy_id).first()
    if not allergy:
        raise ClinicalError("Allergy not found.", 'not_found', 404)
    reason = _text(reason, 'reason', 300, required=True)
    if allergy.status != AllergyStatus.ACTIVE:
        raise ClinicalError("This allergy is already inactive.")
    allergy.status, allergy.deactivated_by, allergy.deactivated_at, allergy.deactivate_reason = \
        AllergyStatus.INACTIVE, user, _now(), reason
    allergy.save()
    _audit(user, 'DEACTIVATE', allergy, f"Allergy #{allergy.pk}: {allergy.substance} deactivated",
           f"patient #{allergy.patient_id}; reason: {reason}", allergy.branch)
    return allergy


@transaction.atomic
def override_order_allergy(user, order_id, reason):
    """A doctor lets an existing medicine order proceed despite the matching allergy(ies); the nurse is then asked to confirm."""
    if _get_role(user) != 'doctor':
        raise ClinicalError("Only a doctor can override an allergy.", 'forbidden', 403)
    order = Order.objects.select_for_update().select_related('consultation__patient', 'medicine', 'branch').filter(pk=order_id).first()
    if not order or order.kind != OrderKind.MEDICINE:
        raise ClinicalError("Medicine order not found.", 'not_found', 404)
    if order.status != OrderStatus.ACTIVE:
        raise ClinicalError("This order is stopped.")
    reason = _text(reason, 'reason', 500, required=True)
    matches = allergy_rules.check(order.medicine, order.consultation.patient)
    if not matches:
        raise ClinicalError("No active allergy matches this medicine, so no override is needed.")
    ids = sorted(set(order.allergy_override_ids or []) | {m['allergy_id'] for m in matches})
    order.allergy_override_ids, order.allergy_override_reason = ids, reason
    order.allergy_override_by, order.allergy_override_at = user, _now()
    order.save(update_fields=['allergy_override_ids', 'allergy_override_reason', 'allergy_override_by', 'allergy_override_at', 'updated_at'])
    safety.record_event(order.branch, SafetyEventKind.ALLERGY_OVERRIDE,
                        f"Dr. {_name(user)} overrode the allergy warning on {order.title} ({', '.join(m['substance'] for m in matches)}). Reason: {reason}",
                        'warning', order.consultation, order, None, user)
    _audit(user, 'UPDATE', order, f"Order #{order.pk} ALLERGY OVERRIDE",
           f"{order.title}; allergies {[m['substance'] for m in matches]}; reason: {reason}", order.branch)
    return order
