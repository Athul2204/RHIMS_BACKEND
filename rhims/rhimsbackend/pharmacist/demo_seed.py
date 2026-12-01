# pharmacist/demo_seed.py — Stage 9: demo / staging data built through the REAL services (never raw inserts of money or stock).
"""
seed() builds, in this order:
  one branch · one user per role · priced medicine + supply stock · an OP visit paid at reception with excess cash (a change due) ·
  an in-patient stay with two daily interim bills (a medicine dose, a procedure, a supply item) issued by the pharmacist ·
  a partial payment on one stay bill · a prescribed-medicines bill that is paid (stock dispensed) and then refunded inside the
  refund window.

Everything that moves stock or money goes through the API views / service modules exactly as a user would. Only master data
(branch, staff, patient, catalogue, stock batches) and the prescribed-medicines bill header are created directly — the same
way the existing test builders do.

Callers (the management command) are responsible for the DEBUG / --staging / empty-database guard.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test.utils import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

IST = ZoneInfo('Asia/Kolkata')
D = Decimal
PASSWORD = 'Pass#12345'
ALL_CHECKS = {k: True for k in ('patient', 'medicine', 'dose', 'route', 'time')}
FLAGS = dict(NURSE_ADMINISTRATION_BILLING_ENABLED=True, STAY_DAILY_BILLING_ENABLED=True)


class SeedError(Exception):
    pass


def _ist(day, hh=0, mm=0):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST)


def _host():
    """A host the real settings accept (the test runner whitelists 'testserver', a staging server does not)."""
    from django.conf import settings
    return next((h for h in settings.ALLOWED_HOSTS if h and h != '*' and not h.startswith('.')), 'localhost')


def _client(user):
    cache.clear()                                # the API throttles by user; a seed makes many calls
    # https so a SECURE_SSL_REDIRECT setting does not turn the in-process calls into redirects
    c = APIClient(SERVER_NAME=_host(), **{'wsgi.url_scheme': 'https'})
    c.force_authenticate(user)
    return c


def _ok(resp, what, codes=(200, 201)):
    if resp.status_code not in codes:
        raise SeedError(f"{what} failed ({resp.status_code}): {getattr(resp, 'data', None)}")
    return resp


def seed(log=lambda msg: None, code='DEMO'):
    from administration.models import Branch, Procedure
    from clinical.models import Task
    from doctor.services import stay_engine
    from doctor.stay_test_support import make_consultation, make_doctor, make_patient, make_staff
    from pharmacist import stay_billing as sb
    from pharmacist.models import (
        Medicine, MedicineBatch, PharmacyBill, PharmacyBillMedicineItem, SupplyBatch, SupplyItem, _recalculate_bill_totals,
    )
    from reception.models import ConsultationBill

    out = {}
    today = timezone.localdate()

    # ── branch, staff, catalogue, priced stock ────────────────────────────────────────────────
    branch = Branch.objects.create(name=f"Demo Branch {code}", code=code)
    doc_user, doc = make_doctor(branch)
    users = {'Doctor': doc_user}
    for role in ('Admin', 'Nurse', 'Pharmacist', 'Receptionist', 'Manager', 'Lab Technician'):
        users[role], _ = make_staff(branch, role)
    out['branch'] = branch
    out['users'] = {role: u.username for role, u in users.items()}
    out['password'] = PASSWORD

    med = Medicine.objects.create(branch=branch, name='Paracetamol 500', medicine_type='TABLET', strength='500mg', default_route='ORAL')
    batch = MedicineBatch.objects.create(medicine=med, batch_number='DEMO-M1', quantity=200, cost_price=D('1.00'), mrp=D('2.00'),
                                         expiry_date=today + timedelta(days=400), status='ACTIVE')
    med2 = Medicine.objects.create(branch=branch, name='Amoxicillin 250', medicine_type='CAPSULE', strength='250mg', default_route='ORAL')
    batch2 = MedicineBatch.objects.create(medicine=med2, batch_number='DEMO-M2', quantity=100, cost_price=D('3.00'), mrp=D('5.00'),
                                          expiry_date=today + timedelta(days=400), status='ACTIVE')
    proc = Procedure.objects.create(branch=branch, name='Dressing', charge=100)
    item = SupplyItem.objects.create(branch=branch, name='IV Cannula', category='PPE', unit='PIECES', is_billable=True, is_active=True)
    sbatch = SupplyBatch.objects.create(supply_item=item, batch_number='DEMO-S1', quantity=50, original_quantity=50, unit_cost=D('10.00'), mrp=D('20.00'),
                                        gst_percentage=D('12'), price_pending=False, purchase_date=today, expiry_date=today + timedelta(days=300))
    out.update(medicine=med, medicine_batch=batch, supply_item=item, supply_batch=sbatch, procedure=proc)
    log('branch, staff and priced stock created')

    with override_settings(**FLAGS):
        # ── OP visit at reception with excess cash -> a change due ────────────────────────────
        op_patient = make_patient(branch, 'Opal')
        op_patient.registration_fee_paid = True
        op_patient.save(update_fields=['registration_fee_paid'])
        cbill = ConsultationBill.objects.create(branch=branch, patient=op_patient, doctor=doc, doctor_name='Dr. Demo', consultation_type='NEW',
                                                consultation_fee=D('300'), payment_method='CASH')
        r = _ok(_client(users['Receptionist']).post(f'/api/reception/bills/{cbill.pk}/pay/', {'payment_method': 'CASH', 'amount_received': '500'}, format='json'),
                'OP bill payment with excess cash')
        out['op_bill'] = cbill
        log('OP visit paid at reception with ₹500 for ₹300 -> change due created')

        # ── in-patient stay ──────────────────────────────────────────────────────────────────
        patient = make_patient(branch, 'Ivy')
        cons = make_consultation(patient, doc_user, doc, branch)
        stay = stay_engine.admit(cons.pk, doc_user, 'Demo admission', 'Bed 1')
        out.update(patient=patient, consultation=cons, stay=stay)
        doctor, nurse, pharm = _client(users['Doctor']), _client(users['Nurse']), _client(users['Pharmacist'])

        def give(day, hh, kind):
            """One order + its completion, booked on `day` (the request clock is mocked to 14:00 that day, like the stay-billing tests)."""
            nonlocal doctor, nurse
            with mock.patch('django.utils.timezone.now', return_value=_ist(day, 14, 0)):
                body = {'consultation': cons.pk, 'frequency': 'STAT'}
                if kind == 'MEDICINE':
                    body.update(kind='MEDICINE', medicine=med.pk, dose_quantity='1')
                else:
                    body.update(kind='PROCEDURE', procedure=proc.pk)
                o = _ok(_client(users['Doctor']).post('/api/clinical/orders/', body, format='json'), f'{kind} order')
                task = Task.objects.filter(order_id=o.data['order_id']).order_by('due_at').first()
                payload = {'outcome': 'DONE', 'checks': ALL_CHECKS, 'done_at': _ist(day, hh, 0).isoformat(), 'timing_reason': 'demo seed'}
                _ok(_client(users['Nurse']).post(f'/api/nurse/tasks/{task.pk}/complete/', payload, format='json'), f'{kind} completion')

        def use_supply(day, hh):
            with mock.patch('django.utils.timezone.now', return_value=_ist(day, 14, 0)):
                body = {'consultation': cons.pk, 'item_id': item.pk, 'quantity': 2, 'used_at': _ist(day, hh, 0).isoformat(), 'client_key': f'seed-{day}'}
                _ok(_client(users['Nurse']).post('/api/nurse/supplies/use/', body, format='json'), 'supply use')

        d2, d1 = today - timedelta(days=2), today - timedelta(days=1)
        give(d2, 13, 'PROCEDURE')
        give(d2, 12, 'MEDICINE')
        use_supply(d2, 12)
        give(d1, 13, 'PROCEDURE')
        give(d1, 12, 'MEDICINE')
        for run_day in (d1, today):                                          # the midnight job closes the previous day
            at = _ist(run_day, 0, 5)
            with mock.patch('django.utils.timezone.now', return_value=at):
                sb.run_interim_job(at)
        bills = list(PharmacyBill.objects.filter(consultation=cons, bill_kind='INTERIM').order_by('bill_date'))
        if len(bills) < 2:
            raise SeedError(f"expected 2 interim bills, found {len(bills)}")
        for b in bills:
            _ok(_client(users['Pharmacist']).post(f'/api/pharmacist/stay-bills/{b.pk}/issue/'), f'issue bill {b.bill_number}')
        bills = [PharmacyBill.objects.get(pk=b.pk) for b in bills]
        out['stay_bills'] = bills
        log(f'{len(bills)} interim bills generated and issued')

        # ── a partial payment on the first stay bill ─────────────────────────────────────────
        first = bills[0]
        part = (D(first.total_amount) / 2).quantize(D('0.01'))
        _ok(_client(users['Pharmacist']).post('/api/pharmacist/payments/pay/', {'bill_id': first.pk, 'amount': str(part), 'method': 'CASH'}, format='json'),
            'partial payment')
        out['partial_bill'] = first
        log(f'partial payment of ₹{part} taken on {first.bill_number}')

        # ── a prescribed-medicines bill: paid (stock dispensed) then refunded inside the window ──
        rx_patient = make_patient(branch, 'Rex')
        rx = PharmacyBill.objects.create(patient=rx_patient, branch=branch, bill_status='DRAFT')
        PharmacyBillMedicineItem.objects.create(bill=rx, batch=batch2, quantity=4)
        _recalculate_bill_totals(rx)
        PharmacyBill.objects.filter(pk=rx.pk).update(bill_status='COMPLETED')
        rx.refresh_from_db()
        _ok(_client(users['Pharmacist']).post('/api/pharmacist/payments/pay/', {'bill_id': rx.pk, 'amount': str(rx.total_amount), 'method': 'CASH'}, format='json'),
            'medicines bill payment')
        _ok(_client(users['Pharmacist']).post(f'/api/pharmacist/bills/{rx.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'Demo: patient changed mind'}, format='json'),
            'refund inside the window')
        rx.refresh_from_db()
        out['refunded_bill'] = rx
        log(f'medicines bill {rx.bill_number} paid, dispensed and refunded inside the window')

    cache.clear()
    return out
