# pharmacist/clearance.py — Stage 8: the discharge payment gate as a PLUG-IN list of checks (H2).
"""
Each check is a function(consultation) -> dict:
    {'ok': bool, 'pending': Decimal, 'detail': str, 'covered': {...optional...}}
and is registered with register_check(name, label, fn). Stage 8 registers `pharmacy` and `lab`; Stage 8B registers `room`
(a disabled stub is kept here so the gate already lists it). The gate passes only when EVERY enabled check is ok.

Money rules (all read from the existing seams, nothing re-computed here):
  * a bill counts as settled when payments.balance(bill) == 0 — cash, applied deposits, an approved credit (6D) and an
    approved manager waiver (Stage 8) are all "covered" inside payments.paid_amount;
  * an UNAPPLIED deposit does not settle a bill: the cashier applies it on the settlement screen (H3), so the gate hints at it.
"""
from decimal import Decimal

from pharmacist import payments, stay_billing, stay_lab
from pharmacist.models import NURSE_BILL_KINDS, PharmacyBill

ZERO = Decimal('0.00')
_CHECKS = {}


def register_check(name, label, fn, enabled=True):
    _CHECKS[name] = {'label': label, 'fn': fn, 'enabled': enabled}


def _q(v):
    return Decimal(str(v or 0)).quantize(Decimal('0.01'))


# ───────────────────────── pharmacy: stay bills + prescribed-medicines bill ─────────────────────────

def pharmacy_bills(consultation):
    """Every live pharmacy bill of this consultation: the stay account's bills AND the prescribed-medicines bills."""
    return list(PharmacyBill.objects.filter(consultation=consultation).exclude(bill_status='CANCELLED').order_by('bill_id'))


def _pharmacy_check(consultation):
    summary = stay_billing.account_summary(consultation)
    bills = pharmacy_bills(consultation)
    final_issued = summary['final_status'] in stay_billing.ISSUED
    pending = ZERO
    unissued = []
    for b in bills:
        bal = payments.balance(b)
        pending += bal
        if b.bill_kind in NURSE_BILL_KINDS and b.bill_status in stay_billing.EDITABLE:
            unissued.append(b.bill_number)
    waived = sum((payments.waived_amount(b) for b in bills), ZERO)
    from pharmacist import credit
    credit_open = credit.covered_amount(consultation)
    reasons = []
    if not final_issued:
        reasons.append('The discharge bill has not been issued yet.')
    if unissued:
        reasons.append(f"Bills not issued yet: {', '.join(unissued)}.")
    if pending > 0:
        reasons.append(f"₹{_q(pending)} is still to be paid on the bills.")
    return {
        'ok': not reasons, 'pending': _q(pending), 'detail': ' '.join(reasons) or 'All bills are settled.',
        'final_issued': final_issued, 'held_charges': _q(summary['held']), 'deposits_unapplied': _q(summary['deposits_unapplied']),
        'covered': {'credit_open': _q(credit_open), 'waived': _q(waived)},
    }


# ───────────────────────── lab (hospital-run lab only, D53) ─────────────────────────

def _lab_check(consultation):
    if not stay_lab.branch_runs_lab(consultation.patient.branch):
        return {'ok': True, 'pending': ZERO, 'applicable': False,
                'detail': 'This branch\'s lab is run by a third party: lab charges are paid at the lab and are not on the discharge bill.'}
    left = stay_lab.pending_unbilled(consultation)
    unbilled = stay_lab.requests_without_bill(consultation)      # Task 2: a delivered request with no bill blocks discharge
    reasons = []
    if unbilled:
        reasons.append(f"Lab request(s) {', '.join('#' + str(i) for i in unbilled)} have no bill. Raise the bill at the lab before discharge.")
    if left > 0:
        reasons.append(f"₹{_q(left)} of lab charges is not on the discharge bill yet.")
    return {'ok': not reasons, 'pending': _q(left), 'applicable': True, 'unbilled_request_ids': unbilled,
            'detail': ' '.join(reasons) or 'Lab charges are on the discharge bill.'}


def _room_check(consultation):                                  # Stage 8B replaces this
    return {'ok': True, 'pending': ZERO, 'detail': 'Room charges are not billed in this version.'}


register_check('pharmacy', 'Pharmacy & stay bills', _pharmacy_check)
register_check('lab', 'Lab charges', _lab_check)
register_check('room', 'Room charges', _room_check, enabled=False)


def run(consultation):
    """Run every enabled check. -> {'ok', 'pending_total', 'checks': [{'name','label','ok','pending','detail',...}], 'blockers': [text]}"""
    checks, blockers, pending_total = [], [], ZERO
    for name, c in _CHECKS.items():
        if not c['enabled']:
            continue
        r = dict(c['fn'](consultation))
        r.update(name=name, label=c['label'])
        checks.append(r)
        pending_total += r.get('pending', ZERO)
        if not r['ok']:
            blockers.append(f"{c['label']}: {r['detail']}")
    return {'ok': not blockers, 'pending_total': _q(pending_total), 'checks': checks, 'blockers': blockers}
