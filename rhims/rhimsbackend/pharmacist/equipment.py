# pharmacist/equipment.py — the equipment a nurse uses while giving an injection or doing a procedure.
"""
Replaces procedure kits. There is no preset list: the doctor orders the injection medicine (from pharmacy stock) or the
procedure, and when the nurse completes it she adds whatever equipment she used (syringe, cannula, gloves, swabs ...).

resolve_equipment(consultation, equipment)  validates what the nurse sent BEFORE anything is saved and returns
                                            [(SupplyItem, quantity), ...]. Billing / stock: bedside._use_equipment.
"""
from clinical.services import ClinicalError

MAX_QTY = 1000
MAX_ITEMS = 30


def resolve_equipment(consultation, equipment):
    """equipment = [{item_id, quantity}, ...]. Whole numbers 1..MAX_QTY, no duplicates, only active supply items of the
    patient's own branch. Returns [] when nothing was sent."""
    if equipment in (None, [], ()):
        return []
    if not isinstance(equipment, list) or len(equipment) > MAX_ITEMS:
        raise ClinicalError("The equipment list is not valid.", 'equipment_invalid', 400)
    chosen = {}
    for entry in equipment:
        try:
            item_id, qty = int(entry.get('item_id')), entry.get('quantity')
            qty = int(qty)
            if str(entry.get('quantity')).strip() != str(qty):
                raise ValueError
        except (AttributeError, TypeError, ValueError):
            raise ClinicalError("Each equipment item needs an item and a whole-number quantity.", 'equipment_invalid', 400)
        if item_id in chosen:
            raise ClinicalError("An item appears twice in the equipment list. Add the quantities together.", 'equipment_invalid', 400)
        if not (1 <= qty <= MAX_QTY):
            raise ClinicalError(f"Quantity must be between 1 and {MAX_QTY}.", 'equipment_invalid', 400)
        chosen[item_id] = qty
    from pharmacist.models import SupplyItem
    found = {i.pk: i for i in SupplyItem.objects.filter(pk__in=list(chosen), branch_id=consultation.patient.branch_id, is_active=True)}
    missing = [i for i in chosen if i not in found]
    if missing:
        raise ClinicalError("One of the equipment items is not available in this branch's supplies.", 'equipment_invalid', 400)
    return [(found[i], q) for i, q in chosen.items()]
