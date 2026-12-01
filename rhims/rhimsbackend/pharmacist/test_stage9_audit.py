"""
Stage 9 (commit 9) — audit coverage. One row per action: the action is performed through the real API and the AuditLog is read.
The table is printed with -v 2 and written to docs/SECURITY_REVIEW.md by the review. GAPS ARE REPORTED, NOT FIXED (they need approval).
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from administration.models import AuditLog
from clinical.models import NursingChargeLog, Order, Task, TaskCompletion
from pharmacist import demo_seed
from pharmacist.models import (
    CreditRequest, PharmacyBill, PharmacyBillAdministeredItem, PharmacyBillMedicineItem, RefundRequest, SupplyBatch, SupplyItem, WaiverRequest, _recalculate_bill_totals,
)
from reception.models import ChangeDue

P = '/api/pharmacist/'
# Actions that leave NO AuditLog row today. Reported in docs/SECURITY_REVIEW.md; fixing one needs approval (R13).
KNOWN_GAPS = set()


class AuditCoverage(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()
        cls.branch = cls.s['branch']
        cls.cons = cls.s['consultation']

    def setUp(self):
        cache.clear()
        self.table = []

    def user(self, role):
        return User.objects.get(username=self.s['users'][role])

    def do(self, role, method, url, body=None):
        cache.clear()
        c = APIClient()
        c.force_authenticate(self.user(role))
        return c.get(url, body or {}) if method == 'get' else getattr(c, method)(url, body or {}, format='json')

    def record(self, name, role, method, url, body=None, ok=(200, 201)):
        before = AuditLog.objects.count()
        mark = AuditLog.objects.order_by('-pk').values_list('pk', flat=True).first() or 0
        r = self.do(role, method, url, body)
        new = list(AuditLog.objects.filter(pk__gt=mark).values_list('module', 'action', 'description'))
        actors = set(AuditLog.objects.filter(pk__gt=mark).values_list('user_id', flat=True))
        self.table.append({'msg': (getattr(r, 'data', None) if r.status_code >= 400 else None), 'action': name, 'status': r.status_code, 'ok': r.status_code in ok, 'rows': len(new), 'actor_ok': actors <= {self.user(role).pk}, 'sample': (new[0] if new else None)})
        return r

    def paid_med_bill(self, age_minutes):
        b = PharmacyBill.objects.create(patient=self.s['patient'], branch=self.branch, bill_status='DRAFT')
        PharmacyBillMedicineItem.objects.create(bill=b, batch=self.s['medicine_batch'], quantity=1)
        _recalculate_bill_totals(b)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='COMPLETED')
        b.refresh_from_db()
        r = self.do('Pharmacist', 'post', P + 'payments/pay/', {'bill_id': b.pk, 'amount': str(b.total_amount), 'method': 'CASH'})
        assert r.status_code == 201, r.data
        PharmacyBill.objects.filter(pk=b.pk).update(created_at=timezone.now() - timedelta(minutes=age_minutes))
        return b

    def test_audit_table(self):
        s, c = self.s, self.cons.pk
        open_bill = s['stay_bills'][1]
        # ── money ──
        self.record('payment collected', 'Pharmacist', 'post', P + 'payments/pay/', {'bill_id': open_bill.pk, 'amount': '1.00', 'method': 'CASH'})
        self.record('settlement (several bills)', 'Pharmacist', 'post', P + 'payments/settle/', {'bill_ids': [open_bill.pk], 'amount': '1.00', 'method': 'CASH'})
        self.record('advance deposit taken', 'Receptionist', 'post', '/api/reception/deposits/', {'consultation_id': c, 'amount': '100', 'method': 'CASH'})
        self.record('deposit refunded', 'Pharmacist', 'post', P + 'payments/refund-deposit/', {'consultation_id': c, 'amount': '10', 'method': 'CASH', 'reason': 'patient asked'})
        self.record('deposit applied to a bill', 'Pharmacist', 'post', P + 'payments/apply-deposit/', {'bill_id': open_bill.pk, 'amount': '20'})
        inside = self.paid_med_bill(0)
        self.record('cancel + refund inside the window', 'Pharmacist', 'post', P + f'bills/{inside.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'})
        late = self.paid_med_bill(10)
        self.record('refund asked after the window', 'Pharmacist', 'post', P + f'bills/{late.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'}, ok=(200, 201, 202))
        req = RefundRequest.objects.filter(bill=late).first()
        if req:
            self.record('refund request rejected (manager)', 'Manager', 'post', P + f'refund-requests/{req.pk}/reject/', {'note': 'no'})
        late2 = self.paid_med_bill(10)
        self.do('Pharmacist', 'post', P + f'bills/{late2.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'})
        req2 = RefundRequest.objects.filter(bill=late2).first()
        if req2:
            self.record('refund request approved (manager)', 'Manager', 'post', P + f'refund-requests/{req2.pk}/approve/', {'note': 'ok'})
        # ── waiver / credit ──
        bill = s['stay_bills'][0]
        self.record('credit asked', 'Pharmacist', 'post', P + 'credit/requests/', {'bill_ids': [bill.pk], 'reason': 'x', 'responsible_name': 'A', 'responsible_phone': '9', 'responsible_relation': 'wife'})
        cr = CreditRequest.objects.first()
        if cr:
            self.record('credit approved (manager)', 'Manager', 'post', P + f'credit/requests/{cr.pk}/approve/', {})
            from pharmacist.models import CreditAccount
            acc = CreditAccount.objects.first()
            if acc:
                self.record('credit payment collected', 'Pharmacist', 'post', P + f'credit/accounts/{acc.pk}/pay/', {'amount': '1.00', 'method': 'CASH'})
        # ── change due ──
        cd = ChangeDue.objects.filter(status='PENDING').first()
        self.record('change due returned', 'Receptionist', 'post', f'/api/reception/change-due/{cd.pk}/return/', {'amount': '50'})
        self.record('change due written off', 'Manager', 'post', f'/api/reception/change-due/{cd.pk}/write-off/', {'amount': '10', 'reason': 'x', 'note': 'x'})
        # ── stock-affecting ──
        self.record('supply used on a patient (nurse)', 'Nurse', 'post', '/api/nurse/supplies/use/',
                    {'consultation': c, 'item_id': s['supply_item'].pk, 'quantity': 1, 'used_at': timezone.now().isoformat(), 'client_key': 'audit-1'})
        self.record('department supply issue (pharmacist)', 'Pharmacist', 'post', P + f"supplies/items/{s['supply_item'].pk}/use/", {'quantity_used': 1, 'department': 'Ward'})
        from django.test.utils import override_settings

        def give(tag):
            o = self.do('Doctor', 'post', '/api/clinical/orders/', {'consultation': c, 'kind': 'MEDICINE', 'medicine': s['medicine'].pk, 'dose_quantity': '1', 'frequency': 'STAT'})
            task = Task.objects.filter(order_id=o.data['order_id']).first()
            body = {'outcome': 'DONE', 'checks': demo_seed.ALL_CHECKS, 'done_at': (timezone.now() - timedelta(minutes=5)).isoformat(), 'timing_reason': 'x'}
            return task, body

        with override_settings(**demo_seed.FLAGS):
            task, body = give('a')
            self.record('dose given (stock deducted, nurse)', 'Nurse', 'post', f'/api/nurse/tasks/{task.pk}/complete/', body)
            comp = TaskCompletion.objects.filter(task=task).first()
            line = PharmacyBillAdministeredItem.objects.filter(task_completion=comp).first()
            if line:
                self.record('billed line voided (pharmacist)', 'Pharmacist', 'post', P + f'treatment-lines/administered/{line.pk}/void/', {'reason': 'given twice', 'action': 'RETURN_TO_STOCK'})
            task2, body2 = give('b')
            self.do('Nurse', 'post', f'/api/nurse/tasks/{task2.pk}/complete/', body2)
            comp2 = TaskCompletion.objects.filter(task=task2).first()
            if comp2:
                self.record('dose entry undone (void, nurse)', 'Nurse', 'post', f'/api/nurse/completions/{comp2.pk}/undo/', {'reason': 'wrong patient'})
        # ── corrections ──
        n = NursingChargeLog.objects.create(branch=self.branch, stay=s['stay'], consultation=self.cons, recorded_by=self.user('Nurse'), amount=10, gst_percentage=0, gst_amount=0, line_total=10,
                                            kind='SERVICE', description='dressing', quantity=1, unit_price=10, charge_date=timezone.localdate())
        self.record('nursing charge voided', 'Nurse', 'post', f'/api/nurse/service-charges/nursing/{n.pk}/void/', {'reason': 'entered twice'})
        o3 = self.do('Doctor', 'post', '/api/clinical/orders/', {'consultation': c, 'kind': 'MEDICINE', 'medicine': s['medicine'].pk, 'dose_quantity': '1', 'frequency': 'STAT'})
        t2 = Task.objects.get(order_id=o3.data['order_id'])                                  # a PENDING task: only those can be back-dated
        self.record('backdate asked (nurse)', 'Nurse', 'post', '/api/nurse/backdate-requests/', {'task': t2.pk, 'done_at': (timezone.now() - timedelta(hours=20)).isoformat(), 'reason': 'phone died'})
        from clinical.models import BackdateApproval
        ap = BackdateApproval.objects.first()
        if ap:
            self.record('backdate approved (manager)', 'Manager', 'post', f'/api/clinical/backdate-requests/{ap.pk}/decide/', {'decision': 'approve'})
        base = f"/api/clinical/stays/{s['stay'].pk}/discharge/"
        self.do('Doctor', 'post', base + 'initiate/', {'outcome': 'DISCHARGED', 'note': 'doing well'})
        self.record('waiver asked', 'Pharmacist', 'post', P + 'waivers/', {'consultation_id': c, 'amount': '5.00', 'category': 'GOODWILL', 'reason': 'x'})
        w = WaiverRequest.objects.first()
        if w:
            self.record('waiver rejected (manager)', 'Manager', 'post', P + f'waivers/{w.pk}/reject/', {'note': 'no'})
        # ── Stage 9 ──
        self.record('reconciliation run now', 'Manager', 'post', P + 'reconciliation/run-now/', {'kind': 'DATA'})
        self.record('exception report downloaded', 'Manager', 'get', '/api/clinical/exception-report/', {'download': 'csv'})

        width = max(len(r['action']) for r in self.table)
        print('\nAUDIT COVERAGE')
        for r in self.table:
            sample = f"{r['sample'][0]}/{r['sample'][1]}: {r['sample'][2][:70]}" if r['sample'] else (str(r['msg'])[:120] if r['msg'] else '—')
            print(f"  {'OK ' if r['rows'] else 'GAP'} {'' if r['ok'] else '[request failed] '}{r['action'].ljust(width)}  http {r['status']}  rows {r['rows']}  {sample}")

        failed = [r['action'] for r in self.table if not r['ok']]
        self.assertEqual(failed, [], 'a probe could not perform its action, so its audit row was not tested')
        self.assertGreaterEqual(len(self.table), 26)      # 28 before procedure kits were removed
        self.assertEqual({r['action'] for r in self.table if r['rows'] == 0}, KNOWN_GAPS)
        self.assertEqual([r['action'] for r in self.table if not r['actor_ok']], [], 'an audit row names someone other than the person who acted')
