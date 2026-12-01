
# clinical/discharge.py — Stage 8: the discharge flow (gate, summary, completion).
"""
FLOW (D66 — every outcome DISCHARGED / LAMA / REFERRED / DECEASED follows the same payment gate)
  1. initiate   the consultation's doctor chooses the outcome. Consultation -> DISCHARGE_INITIATED, which is not an "active" state,
                so new orders / usage / charges are frozen (H1). Future pending tasks are cancelled ("patient discharged on <date>").
  2. resolve    nurses resolve every task that is due now / overdue (still allowed while initiated).
  3. summary    diagnosis + course (mandatory), advice, follow-up date, optional discharge medicines (a normal FINAL prescription).
  4. prepare    the existing generate_final + issue_final build the discharge bill (needs 2 and 3 first).
  5. settle     the patient pays at the pharmacy (cash / deposit) or a manager approves credit (6D) / a waiver (Stage 8).
  6. complete   the gate (pharmacist/clearance.py) must be fully clear; then the stay ends with the chosen outcome, orders stop,
                the account closes and the follow-up reminder is created. Nothing can be ordered or recorded afterwards.
  cancel        before completion the doctor may cancel: the earlier status and the cancelled tasks come back; an issued discharge
                bill is left alone (later charges go on a top-up bill, R10).
Only the consultation's DOCTOR initiates / cancels / completes. Everything is one transaction and audited.
"""

from datetime import date

from django.db import transaction
from django.utils import timezone

from clinical import services
from clinical.models import Order, OrderStatus, Task, TaskStatus
from clinical.services import ACTIVE_CONSULTATION_STATES, ClinicalError
from doctor.models import (
    Consultation,
    ConsultationStatus,
    ConsultationTimeline,
    DischargeOutcome,
    DischargeRequest,
    DischargeSummary,
    Prescription,
    Stay,
    StayStatus,
)

OUTCOMES = {c: label for c, label in DischargeOutcome.choices}


# ───────────────────────── helpers ─────────────────────────

def _lock(stay_id):
    """
    Lock the stay and its consultation.

    IMPORTANT:
    This function must only be called inside transaction.atomic().
    """
    stay = (
        Stay.objects
        .select_for_update()
        .select_related('consultation__patient__branch')
        .filter(pk=stay_id)
        .first()
    )

    if stay is None:
        raise ClinicalError("Stay not found.", 'not_found', 404)

    consultation = (
        Consultation.objects
        .select_for_update()
        .select_related('patient__branch')
        .get(pk=stay.consultation_id)
    )

    return stay, consultation


def require_owner(user, consultation):
    """Only the consultation's own doctor (Q5). Same ownership rule as the rest of the doctor module."""
    from authentication.permissions import _get_role
    from doctor.views import _can_access_consultation

    if (
        _get_role(user) != 'doctor'
        or not _can_access_consultation(user, consultation)
    ):
        raise ClinicalError(
            "Only the doctor of this consultation can do this.",
            'forbidden',
            403
        )


def _open_request(stay):
    return (
        DischargeRequest.objects
        .select_for_update()
        .filter(stay=stay, status='INITIATED')
        .first()
    )


def due_tasks(consultation):
    """Pending tasks that are due now or overdue: these must be resolved by a nurse before the discharge bill (H1)."""
    return (
        Task.objects
        .filter(
            order__consultation=consultation,
            status=TaskStatus.PENDING,
            due_at__lte=timezone.now()
        )
        .select_related('order')
        .order_by('due_at')
    )


def _timeline(consultation, user, event, text):
    ConsultationTimeline.objects.create(
        consultation=consultation,
        actor=user,
        event=event,
        description=text
    )


def _audit(user, action, obj, label, extra, branch):
    services._audit(user, action, obj, label, extra, branch)


# ───────────────────────── 1. initiate / cancel ─────────────────────────

def require_owner_or_reception(user, consultation):
    """
    The doctor DECLARES the discharge (initiate / summary).
    Billing it and letting the patient leave is reception's job —
    so the generate-and-issue bill step and the final release accept
    the consultation's doctor OR a receptionist of that branch.
    """
    from authentication.permissions import _get_role

    if _get_role(user) == 'receptionist':
        if not services.user_can_see_consultation_branch(
            user, consultation
        ):
            raise ClinicalError("Stay not found.", 'not_found', 404)

        return

    require_owner(user, consultation)


@transaction.atomic
def initiate(user, stay_id, outcome, note=''):
    """
    Start the discharge process.

    The complete operation runs inside one transaction:
    - lock the stay and consultation;
    - validate ownership and discharge outcome;
    - create the discharge request;
    - update consultation status;
    - cancel future pending tasks;
    - create timeline and audit records.
    """
    stay, consultation = _lock(stay_id)

    require_owner(user, consultation)

    if outcome not in OUTCOMES:
        raise ClinicalError(
            "Choose an outcome: Discharged, LAMA, Referred or Deceased.",
            'invalid'
        )

    if stay.status != StayStatus.ACTIVE:
        raise ClinicalError(
            "This stay has already ended.",
            'stay_ended',
            409
        )

    if consultation.status not in ACTIVE_CONSULTATION_STATES:
        raise ClinicalError(
            "A discharge is already in progress or this consultation is closed.",
            'not_active',
            409
        )

    if _open_request(stay) is not None:
        raise ClinicalError(
            "A discharge is already in progress for this stay.",
            'already_initiated',
            409
        )

    note = (note or '').strip()[:300]
    now = timezone.now()

    req = DischargeRequest.objects.create(
        branch=stay.branch,
        stay=stay,
        consultation=consultation,
        outcome=outcome,
        previous_consultation_status=consultation.status,
        initiated_by=user,
        note=note
    )

    consultation.status = ConsultationStatus.DISCHARGE_INITIATED
    consultation.save(update_fields=['status', 'updated_at'])

    text = (
        f"Cancelled — patient {OUTCOMES[outcome].lower()} "
        f"on {timezone.localdate(now):%d %b %Y}"
    )

    cancelled = (
        Task.objects
        .filter(
            order__consultation=consultation,
            status=TaskStatus.PENDING,
            due_at__gt=now
        )
        .update(
            status=TaskStatus.CANCELLED,
            cancel_reason=text[:200],
            cancelled_by_discharge=req.pk
        )
    )

    _timeline(
        consultation,
        user,
        'DISCHARGE_INITIATED',
        (
            f"Discharge initiated ({OUTCOMES[outcome]}). "
            f"{cancelled} future task(s) cancelled. {note}"
        ).strip()
    )

    _audit(
        user,
        'UPDATE',
        req,
        f"Discharge initiated for {stay.stay_number}",
        (
            f"outcome {outcome}; consultation "
            f"{req.previous_consultation_status} -> DISCHARGE_INITIATED; "
            f"{cancelled} future task(s) cancelled; {note}"
        ),
        stay.branch
    )

    return req


@transaction.atomic
def cancel(user, stay_id, reason):
    stay, consultation = _lock(stay_id)

    require_owner(user, consultation)

    req = _open_request(stay)

    if req is None:
        raise ClinicalError(
            "There is no discharge in progress for this stay.",
            'no_discharge',
            404
        )

    reason = (reason or '').strip()

    if not reason:
        raise ClinicalError(
            "A reason is required to cancel the discharge.",
            'reason_required'
        )

    from pharmacist.models import WaiverRequest

    WaiverRequest.objects.filter(
        consultation=consultation,
        status='REQUESTED'
    ).update(
        status='REJECTED',
        decision_note='Discharge cancelled by the doctor.',
        decided_at=timezone.now()
    )

    restored = (
        Task.objects
        .filter(
            cancelled_by_discharge=req.pk,
            status=TaskStatus.CANCELLED
        )
        .update(
            status=TaskStatus.PENDING,
            cancel_reason='',
            cancelled_by_discharge=None
        )
    )

    consultation.status = req.previous_consultation_status
    consultation.save(update_fields=['status', 'updated_at'])

    req.status = 'CANCELLED'
    req.cancelled_by = user
    req.cancelled_at = timezone.now()
    req.cancel_reason = reason[:300]
    req.save()

    _timeline(
        consultation,
        user,
        'DISCHARGE_CANCELLED',
        f"Discharge cancelled. {restored} task(s) restored. {reason}"
    )

    _audit(
        user,
        'UPDATE',
        req,
        f"Discharge cancelled for {stay.stay_number}",
        (
            f"{restored} task(s) restored; consultation back to "
            f"{req.previous_consultation_status}; reason: {reason}"
        ),
        stay.branch
    )

    return req, restored


# ───────────────────────── 3. summary ─────────────────────────

@transaction.atomic
def save_summary(user, stay_id, data):
    stay, consultation = _lock(stay_id)

    require_owner(user, consultation)

    if stay.status != StayStatus.ACTIVE:
        raise ClinicalError(
            "This stay has already ended.",
            'stay_ended',
            409
        )

    diagnosis = (data.get('diagnosis') or '').strip()
    course = (data.get('course') or '').strip()

    if not diagnosis or not course:
        raise ClinicalError(
            "Diagnosis and the course in hospital are required.",
            'invalid'
        )

    advice = (data.get('advice') or '').strip()
    follow_up = data.get('follow_up_date') or None

    if follow_up:
        try:
            follow_up = date.fromisoformat(str(follow_up))
        except ValueError:
            raise ClinicalError(
                "Enter the follow-up date as YYYY-MM-DD.",
                'invalid'
            )

        if follow_up < timezone.localdate():
            raise ClinicalError(
                "The follow-up date cannot be in the past.",
                'invalid'
            )

    prescription = None
    pid = data.get('prescription_id')

    if pid:
        prescription = Prescription.objects.filter(
            pk=pid,
            consultation=consultation
        ).first()

        if prescription is None:
            raise ClinicalError(
                "That prescription does not belong to this patient.",
                'invalid'
            )

        if not prescription.items.exists():
            raise ClinicalError(
                "The discharge prescription has no medicines.",
                'invalid'
            )

    summary, created = DischargeSummary.objects.get_or_create(
        stay=stay,
        defaults={
            'consultation': consultation,
            'diagnosis': diagnosis,
            'course': course,
            'advice': advice,
            'follow_up_date': follow_up,
            'prescription': prescription,
            'created_by': user
        }
    )

    if not created:
        summary.diagnosis = diagnosis
        summary.course = course
        summary.advice = advice
        summary.follow_up_date = follow_up
        summary.prescription = prescription
        summary.updated_by = user
        summary.save()

    _audit(
        user,
        'CREATE' if created else 'UPDATE',
        summary,
        f"Discharge summary for {stay.stay_number}",
        (
            f"follow-up {follow_up or '-'}; medicines prescription "
            f"{prescription.pk if prescription else '-'}"
        ),
        stay.branch
    )

    return summary


# ───────────────────────── 4. prepare the discharge bill ─────────────────────────

def _must_be_ready(consultation, stay):
    due = list(due_tasks(consultation)[:5])

    if due:
        names = ', '.join(t.order.title for t in due[:3])

        raise ClinicalError(
            f"{len(due)}{'+' if len(due) == 5 else ''} "
            f"task(s) due now still need a nurse to resolve them ({names}).",
            'tasks_pending',
            409
        )

    if not DischargeSummary.objects.filter(stay=stay).exists():
        raise ClinicalError(
            "Save the discharge summary first.",
            'summary_required',
            409
        )


@transaction.atomic
def prepare_bill(user, stay_id):
    """
    Generate AND issue the discharge bill with the existing 6A services.
    Idempotent: an issued bill is returned as it is.
    """
    from pharmacist import stay_billing

    stay, consultation = _lock(stay_id)

    require_owner_or_reception(user, consultation)

    if _open_request(stay) is None:
        raise ClinicalError(
            "Start the discharge first.",
            'no_discharge',
            409
        )

    from pharmacist.models import StayAccount

    account = (
        StayAccount.objects
        .filter(consultation=consultation)
        .select_related('final_bill')
        .first()
    )

    if (
        account
        and account.final_bill_id
        and account.final_bill.bill_status in stay_billing.ISSUED
    ):
        return account.final_bill

    _must_be_ready(consultation, stay)

    final = stay_billing.generate_final(user, consultation.pk)

    return stay_billing.issue_final(user, final.pk)


# ───────────────────────── 6. complete ─────────────────────────

@transaction.atomic
def complete(user, stay_id):
    from pharmacist import clearance, stay_lab
    from pharmacist.models import StayAccount

    stay, consultation = _lock(stay_id)

    require_owner_or_reception(user, consultation)

    req = _open_request(stay)

    if req is None:
        raise ClinicalError(
            "There is no discharge in progress for this stay.",
            'no_discharge',
            409
        )

    _must_be_ready(consultation, stay)

    gate = clearance.run(consultation)

    if not gate['ok']:
        raise ClinicalError(
            "The patient cannot leave yet: " + ' '.join(gate['blockers']),
            'gate_blocked',
            409,
            extra={
                'blockers': gate['blockers'],
                'pending_total': str(gate['pending_total'])
            }
        )

    now = timezone.now()
    summary = DischargeSummary.objects.get(stay=stay)

    # The orders stop in the name of the doctor who declared the discharge.
    # Stopping an order is a doctor action.
    from authentication.permissions import _get_role

    actor = (
        user
        if _get_role(user) == 'doctor'
        else (req.initiated_by or consultation.doctor_user)
    )

    for order in (
        Order.objects
        .select_for_update()
        .filter(
            consultation=consultation,
            status=OrderStatus.ACTIVE
        )
    ):
        services.stop_order(
            actor,
            order.pk,
            f"Patient {OUTCOMES[req.outcome].lower()}"
        )  # also closes open bottles / tubes (D52)

    stay.status = req.outcome
    stay.ended_at = now
    stay.save(update_fields=['status', 'ended_at'])  # Stay.save clears active_key

    consultation.status = ConsultationStatus.COMPLETED

    update = ['status', 'updated_at']

    if summary.follow_up_date:
        consultation.followup_date = summary.follow_up_date
        update.append('followup_date')

    consultation.save(update_fields=update)

    StayAccount.objects.filter(
        consultation=consultation
    ).update(status='CLOSED')

    settled = stay_lab.settle(consultation, user)

    req.status = 'COMPLETED'
    req.completed_by = user
    req.completed_at = now
    req.save()

    _timeline(
        consultation,
        user,
        'DISCHARGED',
        (
            f"{OUTCOMES[req.outcome]} ({stay.stay_number}). "
            f"Follow-up: {summary.follow_up_date or 'none'}."
        )
    )

    _audit(
        user,
        'UPDATE',
        stay,
        f"Stay {stay.stay_number} ended: {req.outcome}",
        (
            f"gate clear (pending ₹{gate['pending_total']}); "
            f"{settled} lab bill(s) settled with the stay; "
            f"follow-up {summary.follow_up_date or '-'}"
        ),
        stay.branch
    )

    return req


# ───────────────────────── the live picture (gate panel) ─────────────────────────

def snapshot(stay, user=None):
    from pharmacist import clearance, stay_billing, stay_lab, waiver
    from pharmacist.models import WaiverRequest

    consultation = stay.consultation

    req = (
        DischargeRequest.objects
        .filter(stay=stay)
        .order_by('-request_id')
        .first()
    )

    summary = (
        DischargeSummary.objects
        .filter(stay=stay)
        .select_related('prescription')
        .first()
    )

    gate = clearance.run(consultation)

    due = [
        {
            'task_id': t.pk,
            'title': t.order.title,
            'due_at': t.due_at.isoformat()
        }
        for t in due_tasks(consultation)[:20]
    ]

    initiated = bool(req and req.status == 'INITIATED')

    blockers = list(gate['blockers'])

    if due:
        blockers.insert(
            0,
            f"{len(due)} task(s) due now need a nurse to resolve them."
        )

    if not summary:
        blockers.append("The discharge summary is not saved yet.")

    summ = stay_billing.account_summary(consultation)

    waivers = [
        waiver.row(w)
        for w in WaiverRequest.objects
        .filter(consultation=consultation)
        .select_related(
            'patient',
            'stay',
            'requested_by',
            'decided_by'
        )[:10]
    ]

    return {
        'stay_id': stay.pk,
        'stay_number': stay.stay_number,
        'stay_status': stay.status,
        'consultation_id': consultation.pk,
        'consultation_status': consultation.status,

        'request': None if req is None else {
            'request_id': req.pk,
            'status': req.status,
            'outcome': req.outcome,
            'outcome_label': OUTCOMES.get(req.outcome, req.outcome),
            'initiated_at': req.initiated_at.isoformat(),
            'cancel_reason': req.cancel_reason
        },

        'summary': None if summary is None else {
            'diagnosis': summary.diagnosis,
            'course': summary.course,
            'advice': summary.advice,
            'follow_up_date': (
                summary.follow_up_date.isoformat()
                if summary.follow_up_date else None
            ),
            'prescription_id': summary.prescription_id
        },

        'gate': gate,
        'tasks_due': due,
        'blockers': blockers,

        'can_initiate': (
            stay.status == StayStatus.ACTIVE
            and consultation.status in ACTIVE_CONSULTATION_STATES
        ),

        'can_prepare_bill': (
            initiated
            and not due
            and bool(summary)
            and not gate['checks'][0].get('final_issued')
        ),

        'can_complete': initiated and not blockers,

        'account': {
            'held': str(summ['held']),
            'balance': str(summ['balance']),
            'projected': str(summ['projected']),
            'final_status': summ['final_status'],
            'final_bill_id': summ['final_bill_id'],
            'deposits_unapplied': str(summ['deposits_unapplied'])
        },

        'waivers': waivers,

        'lab_operator': (
            'HOSPITAL'
            if stay_lab.branch_runs_lab(consultation.patient.branch)
            else 'THIRD_PARTY'
        )
    }
