# doctor/services/prescription_locks.py — Task 3: prescription locks.
"""
Once pharmacy has billed a prescription (a live, non-cancelled PharmacyBill points at it) its items can no longer be
added, edited or deleted, and the prescription cannot be deleted. Cancelling that bill unlocks it again.
A completed or cancelled consultation takes no new prescriptions; a discharge prescription (consultation status
DISCHARGE_INITIATED) is still allowed.
"""
from doctor.models import ConsultationStatus

PRESCRIPTION_CLOSED_STATUSES = (ConsultationStatus.COMPLETED, ConsultationStatus.CANCELLED)

LOCKED_MESSAGE = ("This prescription has already been billed by pharmacy, so its medicines can no longer be added, "
                  "changed or deleted. Ask pharmacy to cancel the bill first if it must be corrected.")
CLOSED_MESSAGE = "This consultation is {status}; new prescriptions cannot be created on it."


def live_bill(prescription):
    """The first non-cancelled pharmacy bill of this prescription, or None."""
    return prescription.pharmacy_bills.exclude(bill_status='CANCELLED').order_by('bill_id').first()


def is_locked(prescription):
    return live_bill(prescription) is not None


def lock_message(prescription):
    """Error text if the prescription is locked, else None."""
    bill = live_bill(prescription)
    if bill is None:
        return None
    return f"{LOCKED_MESSAGE} (Bill {bill.bill_number or bill.pk})"


def creation_block_message(consultation):
    """Error text if no prescription may be created on this consultation, else None."""
    if consultation.status in PRESCRIPTION_CLOSED_STATUSES:
        return CLOSED_MESSAGE.format(status=consultation.get_status_display().lower())
    return None
