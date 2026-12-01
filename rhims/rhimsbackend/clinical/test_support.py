"""Fixtures for the Stage 2 tests."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from administration.models import Procedure
from doctor.services import stay_engine
from doctor.stay_test_support import (
    make_branch, make_consultation, make_doctor, make_patient, make_staff,
)
from lab.models import LabTest
from pharmacist.models import Medicine, MedicineBatch

__all__ = ['make_branch', 'make_consultation', 'make_doctor', 'make_patient', 'make_staff',
           'make_medicine', 'add_batch', 'make_procedure', 'make_lab_test', 'admit', 'World']

_n = {'i': 0}


def _i():
    _n['i'] += 1
    return _n['i']


def make_medicine(branch, name=None, medicine_type='TABLET', route='ORAL', controlled=False):
    """Create a Medicine. Pass ``controlled=True`` to mark as a controlled drug."""
    n = _i()
    m = Medicine.objects.create(branch=branch, name=name or f"Med{n}", medicine_type=medicine_type,
                                strength='500mg', default_route=route)
    if controlled:
        m.is_controlled = True
        m.save(update_fields=['is_controlled'])
    return m


def add_batch(medicine, quantity=100, allocated=0, days_to_expiry=365, status='ACTIVE',
              mrp=None, gst=None):
    """Create a MedicineBatch. ``mrp`` and ``gst`` override the default values when supplied."""
    n = _i()
    batch = MedicineBatch.objects.create(
        medicine=medicine, batch_number=f"B{n}", quantity=quantity, allocated_quantity=allocated,
        cost_price=1, mrp=2, expiry_date=timezone.localdate() + timedelta(days=days_to_expiry),
        status=status)
    if mrp is not None or gst is not None:
        updates = {}
        if mrp is not None:
            updates['mrp'] = Decimal(str(mrp))
        if gst is not None:
            updates['gst_percentage'] = Decimal(str(gst))
        MedicineBatch.objects.filter(pk=batch.pk).update(**updates)
        batch.refresh_from_db()
    return batch


def make_procedure(branch, name='Dressing', charge=None):
    """Create a Procedure. ``charge`` overrides the default 100 when supplied."""
    return Procedure.objects.create(branch=branch, name=name,
                                    charge=Decimal(str(charge)) if charge is not None else 100)


def make_lab_test(branch, name='CBC'):
    n = _i()
    return LabTest.objects.create(branch=branch, name=name, code=f"T{n}", price=50)


def admit(consultation, doctor_user):
    return stay_engine.admit(consultation.pk, doctor_user, 'needs care', 'Bed 1')


class World:
    """One branch, one doctor, two nurses, one admitted patient, one stocked tablet."""
    def __init__(self):
        self.branch = make_branch('TVM')
        self.doc_user, self.doc = make_doctor(self.branch)
        self.nurse, _ = make_staff(self.branch, 'Nurse')
        self.nurse2, _ = make_staff(self.branch, 'Nurse')
        self.pharm, _ = make_staff(self.branch, 'Pharmacist')
        self.manager, _ = make_staff(self.branch, 'Manager')
        self.patient = make_patient(self.branch)
        self.cons = make_consultation(self.patient, self.doc_user, self.doc, self.branch)
        self.stay = admit(self.cons, self.doc_user)
        self.med = make_medicine(self.branch, 'Paracetamol')
        self.batch = add_batch(self.med, 100)
        self.proc = make_procedure(self.branch)
