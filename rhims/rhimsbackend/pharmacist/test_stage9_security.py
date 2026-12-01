"""
Stage 9 (commit 9) — security review as tests.
  A. nurse price sweep      every URL under /api/nurse/ (+ the clinical endpoints a nurse may use) — no price/cost keys anywhere in the JSON
  B. permission matrix      roles x money/approval endpoints (payments, settlement, deposits, refund, waiver, credit, change due, discharge,
                            reconciliation, exception report), incl. self-approval and "reception never collects bill payments"
  C. refund window          4:59 vs 5:01, and a client cannot influence it
  D. change-due data        never inside a receipt / bill / document endpoint (R15)
  E. branch scoping         a user of branch B gets nothing of branch A from any list/detail endpoint
"""
import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import get_resolver
from django.utils import timezone
from rest_framework.test import APIClient

from clinical.models import Order, Task, TaskCompletion
from doctor.stay_test_support import make_branch, make_staff
from pharmacist import demo_seed
from pharmacist.models import (
    Cancellation, CreditRequest, Payment, PharmacyBill, RefundRequest, WaiverRequest,
)
from reception.models import ChangeDue

ROLES = ('Doctor', 'Nurse', 'Pharmacist', 'Receptionist', 'Manager', 'Admin', 'Lab Technician')
PRICE_TOKENS = ('mrp', 'mop', 'cost', 'price', 'unit_charge', 'item_total', 'gst', 'total_amount', 'balance')
CHANGE_DUE_KEYS = ('change_due', 'amount_received', 'amount_to_return')
# Allow-listed price-like keys in a NURSE response, each with its justification. Empty on purpose: none is needed.
NURSE_PRICE_ALLOWLIST = {}


def walk_keys(obj, path=''):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield f'{path}.{k}', str(k)
            yield from walk_keys(v, f'{path}.{k}')
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from walk_keys(v, f'{path}[]')


def as_json(data):
    return json.loads(json.dumps(data, default=str))


class SecBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.s = demo_seed.seed()
        cls.branch = cls.s['branch']
        cls.cons = cls.s['consultation']

    def setUp(self):
        cache.clear()

    def user(self, role):
        return User.objects.get(username=self.s['users'][role])

    def call(self, who, method, url, body=None):
        """`who` is a role name, 'anonymous', or a User. The throttle cache is cleared first so a role sweep is never throttled."""
        cache.clear()
        c = APIClient()
        if who != 'anonymous':
            c.force_authenticate(self.user(who) if isinstance(who, str) else who)
        if method == 'get':
            return c.get(url, body or {})
        return getattr(c, method)(url, body or {}, format='json')


# ───────────────────────── A. nurse sweep ─────────────────────────

class NurseSweepTests(SecBase):
    def route_params(self):
        task = Task.objects.filter(order__consultation=self.cons).order_by('pk').first()
        comp = TaskCompletion.objects.filter(task__order__consultation=self.cons).first()
        return {'consultation_id': self.cons.pk, 'task_id': task.pk, 'order_id': task.order_id, 'completion_id': comp.pk, 'entry_id': 1,
                'stay_id': self.s['stay'].pk, 'procedure_id': self.s['procedure'].pk, 'container_id': 1, 'kind': 'doctor-visit', 'approval_id': 1}

    def urls(self, module):
        import importlib, re
        mod = importlib.import_module(f'{module}.urls')
        prefix = '/api/nurse/' if module == 'nurse' else '/api/clinical/'
        params = self.route_params()
        out = []
        for p in mod.urlpatterns:
            route = str(p.pattern)
            url = prefix + re.sub(r'<(?:int|str):(\w+)>', lambda m: str(params.get(m.group(1), 1)), route)
            out.append((p.name, url))
        return out

    def scan(self, label, data):
        bad = [(path, key) for path, key in walk_keys(as_json(data)) if any(t in key.lower() for t in PRICE_TOKENS)
               and not NURSE_PRICE_ALLOWLIST.get(f'{label}{path}')]
        return bad

    def test_every_nurse_url_returns_no_price_or_cost_key(self):
        scanned, leaks, denied = 0, [], 0
        for module in ('nurse', 'clinical'):
            for name, url in self.urls(module):
                r = self.call('Nurse', 'get', url)
                if r.status_code == 200 and hasattr(r, 'data'):
                    scanned += 1
                    leaks += [(url, *b) for b in self.scan(url, r.data)]
                elif r.status_code in (401, 403):
                    denied += 1
        self.assertGreaterEqual(scanned, 15, f'sweep too thin: only {scanned} endpoints answered 200')
        self.assertEqual(leaks, [], 'a nurse response carries a price/cost key')

    def test_the_nurse_write_responses_carry_no_price_either(self):
        nurse = self.user('Nurse')
        now = timezone.now()
        calls = [
            ('post', '/api/nurse/vitals/', {'consultation': self.cons.pk, 'pulse': 80}),
            ('post', '/api/nurse/notes/', {'consultation': self.cons.pk, 'text': 'comfortable'}),
            ('post', '/api/nurse/supplies/use/', {'consultation': self.cons.pk, 'item_id': self.s['supply_item'].pk, 'quantity': 1, 'used_at': now.isoformat(), 'client_key': 'sweep-1'}),
            ('post', '/api/nurse/orders/procedure/', {'consultation': self.cons.pk, 'procedure': self.s['procedure'].pk}),
        ]
        answered = 0
        for method, url, body in calls:
            r = self.call(nurse, method, url, body)
            if r.status_code in (200, 201):
                answered += 1
                self.assertEqual(self.scan(url, r.data), [], url)
        self.assertGreaterEqual(answered, 3)

    def test_the_allow_list_is_empty_so_no_exception_needs_justifying(self):
        self.assertEqual(NURSE_PRICE_ALLOWLIST, {})


# ───────────────────────── B. permission matrix ─────────────────────────

P = '/api/pharmacist/'


class PermissionMatrixTests(SecBase):
    def matrix(self):
        b, c = self.s['partial_bill'], self.cons.pk
        pharm_admin = {'Pharmacist', 'Admin'}
        collect_stay = {'Pharmacist', 'Admin', 'Receptionist'}               # reception collects STAY bills (not medicine bills, refunds or credit repayments)
        view = {'Pharmacist', 'Manager', 'Admin', 'Receptionist'}
        pm = {'Pharmacist', 'Manager', 'Admin'}
        return [
            # (label, method, url, body, roles that are ALLOWED through the permission check)
            ('collect a bill payment', 'post', P + 'payments/pay/', {'bill_id': b.pk, 'amount': '1', 'method': 'CASH'}, collect_stay),
            ('settle bills', 'post', P + 'payments/settle/', {'bill_ids': [b.pk], 'amount': '1', 'method': 'CASH'}, collect_stay),
            ('settlement page', 'get', P + f'payments/settlement/{c}/', None, view),
            ('bill payments', 'get', P + f'payments/bill/{b.pk}/', None, pm),
            ('apply deposit', 'post', P + 'payments/apply-deposit/', {'consultation_id': c}, collect_stay),
            ('refund a deposit', 'post', P + 'payments/refund-deposit/', {'consultation_id': c, 'amount': '1'}, pharm_admin),
            ('cancel and refund', 'post', P + f'bills/{b.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'}, pharm_admin),
            ('collections report', 'get', P + 'payments/collections/', None, {'Manager', 'Admin'}),
            ('payments reconcile', 'get', P + 'payments/reconcile/', None, {'Manager', 'Admin'}),
            ('list refund requests', 'get', P + 'refund-requests/', None, pm),
            ('decide a refund request', 'post', P + 'refund-requests/999999/approve/', {}, {'Manager', 'Admin'}),
            ('take an advance deposit', 'post', '/api/reception/deposits/', {'consultation_id': c, 'amount': '1', 'method': 'CASH'}, {'Receptionist', 'Admin'}),
            ('ask for a waiver', 'post', P + 'waivers/', {'consultation_id': c, 'amount': '1', 'category': 'GOODWILL', 'reason': 'x'}, {'Doctor', 'Pharmacist', 'Receptionist'}),
            ('list waivers', 'get', P + 'waivers/', None, {'Doctor', 'Pharmacist', 'Receptionist', 'Manager', 'Admin'}),
            ('decide a waiver', 'post', P + 'waivers/999999/approve/', {}, {'Manager'}),
            ('discharge board', 'get', P + 'discharge/pending/', None, {'Pharmacist', 'Receptionist', 'Manager', 'Admin'}),
            ('ask for credit', 'post', P + 'credit/requests/', {'bill_ids': [b.pk], 'reason': 'x', 'responsible_name': 'A', 'responsible_phone': '9', 'responsible_relation': 'w'}, {'Pharmacist', 'Receptionist', 'Admin'}),
            ('decide credit', 'post', P + 'credit/requests/999999/approve/', {}, {'Manager'}),
            ('credit accounts', 'get', P + 'credit/accounts/', None, view),
            ('collect credit', 'post', P + 'credit/accounts/999999/pay/', {'amount': '1', 'method': 'CASH'}, pharm_admin),
            ('change due: pending', 'get', '/api/reception/change-due/pending/', None, {'Receptionist', 'Pharmacist', 'Manager', 'Admin'}),
            ('change due: write off', 'post', '/api/reception/change-due/999999/write-off/', {'reason': 'x'}, {'Manager', 'Admin'}),
            ('reconciliation: latest', 'get', P + 'reconciliation/', None, pm),
            ('reconciliation: run now', 'post', P + 'reconciliation/run-now/', {'kind': 'DATA'}, pm),
            ('exception report', 'get', '/api/clinical/exception-report/', None, {'Manager', 'Admin'}),
        ]

    def test_roles_by_endpoint(self):
        wrong = []
        for label, method, url, body, allowed in self.matrix():
            for role in ROLES:
                r = self.call(role, method, url, body)
                denied = r.status_code == 403
                if (role in allowed) == denied:
                    wrong.append(f"{label}: {role} got {r.status_code} (should be {'allowed' if role in allowed else 'denied'})")
            anon = self.call('anonymous', method, url, body)
            if anon.status_code not in (401, 403):
                wrong.append(f"{label}: anonymous got {anon.status_code}")
        self.assertEqual(wrong, [])

    def test_a_user_of_another_branch_never_reaches_this_branchs_bill(self):
        other = make_branch('OTH')
        pharm, _ = make_staff(other, 'Pharmacist')
        b = self.s['partial_bill']
        for method, url, body in (('post', P + 'payments/pay/', {'bill_id': b.pk, 'amount': '1', 'method': 'CASH'}),
                                  ('get', P + f'payments/bill/{b.pk}/', None),
                                  ('post', P + f'bills/{b.pk}/cancel-refund/', {'scope': 'BILL', 'reason': 'x'}),
                                  ('get', P + f'payments/settlement/{self.cons.pk}/', None)):
            r = self.call(pharm, method, url, body)
            self.assertIn(r.status_code, (403, 404), (url, r.status_code))
        self.assertEqual(Payment.objects.filter(bill=b, kind='PAYMENT').count(), 1)                # the one partial payment from the seed, untouched

    def test_reception_collects_only_stay_bills_never_medicine_bills_or_credit_repayments(self):
        from pharmacist.models import PharmacyBill
        b = self.s['partial_bill']
        before = Payment.objects.count()
        self.assertEqual(self.call('Receptionist', 'post', P + 'credit/accounts/1/pay/', {'amount': '1', 'method': 'CASH'}).status_code, 403)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_kind='STANDARD')                       # a prescribed-medicines bill
        for url, body in ((P + 'payments/pay/', {'bill_id': b.pk, 'amount': '1', 'method': 'CASH'}),
                          (P + 'payments/settle/', {'bill_ids': [b.pk], 'amount': '1', 'method': 'CASH'})):
            self.assertEqual(self.call('Receptionist', 'post', url, body).status_code, 403, url)
        self.assertEqual(Payment.objects.count(), before)

    def test_requester_cannot_approve_their_own_waiver_refund_or_credit(self):
        mgr, pharm = self.user('Manager'), self.user('Pharmacist')
        admin = self.user('Admin')
        # refund: the admin may both ask (collect) and decide (CanDecide includes admin) — the guard must stop a self-decision
        rr = RefundRequest.objects.create(branch=self.branch, bill=self.s['partial_bill'], scope='BILL', reason='r', amount=5, method='CASH', requested_by=admin)
        r = self.call(admin, 'post', P + f'refund-requests/{rr.pk}/approve/', {})
        self.assertEqual((r.status_code, r.data.get('code')), (403, 'self_approval'))
        self.assertEqual(self.call(admin, 'post', P + f'refund-requests/{rr.pk}/reject/', {}).data.get('code'), 'self_approval')
        # credit
        cr = CreditRequest.objects.create(branch=self.branch, patient=self.s['patient'], amount=10, reason='r', responsible_name='A', responsible_phone='9', responsible_relation='w',
                                          requested_by=mgr)
        r = self.call(mgr, 'post', P + f'credit/requests/{cr.pk}/approve/', {})
        self.assertEqual((r.status_code, r.data.get('code')), (403, 'self_approval'))
        # waiver
        wr = WaiverRequest.objects.create(branch=self.branch, consultation=self.cons, stay=self.s['stay'], patient=self.s['patient'], amount=5, category='GOODWILL', reason='r',
                                          requested_by=mgr, requested_role='manager')
        r = self.call(mgr, 'post', P + f'waivers/{wr.pk}/approve/', {})
        self.assertEqual(r.status_code, 403, r.data)
        self.assertEqual(WaiverRequest.objects.get(pk=wr.pk).status, 'REQUESTED')
        self.assertEqual(RefundRequest.objects.get(pk=rr.pk).status, 'PENDING')

    def test_the_rule_gap_admin_can_decide_refunds_and_write_off(self):
        """
        REPORTED, NOT CHANGED (R13): the stage rule says only a manager approves / waives / writes off. In the code, refund decisions, change-due
        write-off, the collections report and the payments reconcile are open to 'manager' AND 'admin'; waivers and credit are manager-only.
        This test pins the current behaviour so a change is a conscious one.
        """
        rr = RefundRequest.objects.create(branch=self.branch, bill=self.s['partial_bill'], scope='BILL', reason='r', amount=5, method='CASH', requested_by=self.user('Pharmacist'))
        self.assertNotEqual(self.call('Admin', 'post', P + f'refund-requests/{rr.pk}/reject/', {'note': 'no'}).status_code, 403)
        self.assertEqual(self.call('Admin', 'post', P + 'waivers/999999/approve/', {}).status_code, 403)
        self.assertEqual(self.call('Admin', 'post', P + 'credit/requests/999999/approve/', {}).status_code, 403)


# ───────────────────────── C. refund window ─────────────────────────

class RefundWindowTests(SecBase):
    def fresh_paid_bill(self, minutes=0, seconds=0):
        """A paid prescribed-medicines bill whose created_at is `minutes:seconds` in the past of a fixed 'now' (returned)."""
        from decimal import Decimal
        from pharmacist.models import PharmacyBillMedicineItem, _recalculate_bill_totals
        batch = self.s['medicine_batch']
        b = PharmacyBill.objects.create(patient=self.s['patient'], branch=self.branch, bill_status='DRAFT')
        PharmacyBillMedicineItem.objects.create(bill=b, batch=batch, quantity=1)
        _recalculate_bill_totals(b)
        PharmacyBill.objects.filter(pk=b.pk).update(bill_status='COMPLETED')
        b.refresh_from_db()
        r = self.call('Pharmacist', 'post', P + 'payments/pay/', {'bill_id': b.pk, 'amount': str(b.total_amount), 'method': 'CASH'})
        self.assertEqual(r.status_code, 201, r.data)
        now = timezone.now()
        PharmacyBill.objects.filter(pk=b.pk).update(created_at=now - timedelta(minutes=minutes, seconds=seconds))
        return b, now

    def refund(self, bill, now, body=None, headers=None, query=''):
        cache.clear()
        c = APIClient()
        c.force_authenticate(self.user('Pharmacist'))
        with mock.patch('django.utils.timezone.now', return_value=now):
            return c.post(P + f'bills/{bill.pk}/cancel-refund/{query}', {'scope': 'BILL', 'reason': 'test', **(body or {})}, format='json', **(headers or {}))

    def test_at_4_59_the_refund_is_immediate_and_at_5_01_it_needs_a_manager(self):
        inside, now = self.fresh_paid_bill(4, 59)
        r = self.refund(inside, now)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(Cancellation.objects.get(bill=inside).within_window)
        late, now = self.fresh_paid_bill(5, 1)
        n = Cancellation.objects.count()
        r = self.refund(late, now)
        self.assertEqual(Cancellation.objects.count(), n, 'a late refund must not be executed immediately')
        self.assertTrue(RefundRequest.objects.filter(bill=late, status='PENDING').exists(), (r.status_code, r.data))

    def test_a_client_cannot_stretch_the_window(self):
        late, now = self.fresh_paid_bill(6, 0)
        tries = [dict(body={'within_window': True, 'window_minutes': 99, 'force': True, 'created_at': (now - timedelta(seconds=5)).isoformat(),
                            'refund_window_minutes': 999, 'approved_by': self.user('Manager').pk}),
                 dict(headers={'HTTP_X_REFUND_WINDOW': '999', 'HTTP_DATE': 'Mon, 01 Jan 2035 00:00:00 GMT', 'HTTP_X_FORWARDED_FOR': '1.2.3.4'}),
                 dict(query='?window=999&within_window=true&minutes=999')]
        n = Cancellation.objects.count()
        for t in tries:
            self.refund(late, now, **t)
        self.assertEqual(Cancellation.objects.count(), n, 'a client-supplied value let a late refund through')
        self.assertTrue(RefundRequest.objects.filter(bill=late).exists())

    def test_the_server_clock_is_what_counts_not_a_payment_time(self):
        """The window runs from the bill's created_at, so paying late does not restart it."""
        b, now = self.fresh_paid_bill(10, 0)
        Payment.objects.filter(bill=b).update(collected_at=now)                            # payment looks brand new
        n = Cancellation.objects.count()
        self.refund(b, now)
        self.assertEqual(Cancellation.objects.count(), n)


# ───────────────────────── D. change-due data never in a document ─────────────────────────

class ChangeDueLeakageTests(SecBase):
    def test_no_receipt_bill_or_document_contains_change_due_data(self):
        # a real change due exists (the seed's OP overpayment) and a pharmacy payment receipt
        self.assertEqual(ChangeDue.objects.count(), 1)
        pay_row = Payment.objects.filter(bill=self.s['partial_bill'], kind='PAYMENT').first()
        stay_bill = self.s['stay_bills'][0]
        op_bill = self.s['op_bill']
        urls = [
            ('Pharmacist', P + f'payments/receipt/{pay_row.pk}/'),
            ('Receptionist', P + f'payments/receipt/{pay_row.pk}/'),
            ('Pharmacist', P + f'stay-bills/{stay_bill.pk}/document/'),
            ('Receptionist', f'/api/reception/stay-bills/{stay_bill.pk}/document/'),
            ('Pharmacist', P + f'bills/{stay_bill.pk}/'),
            ('Receptionist', f'/api/reception/bills/{op_bill.pk}/'),
            ('Receptionist', f'/api/reception/pharmacy-bills/{stay_bill.pk}/'),
            ('Pharmacist', P + f'payments/bill/{stay_bill.pk}/'),
            ('Pharmacist', P + f'payments/settlement/{self.cons.pk}/'),
        ]
        scanned, leaks = 0, []
        for who, url in urls:
            r = self.call(who, 'get', url)
            if r.status_code == 200:
                scanned += 1
                leaks += [(url, p) for p, k in walk_keys(as_json(r.data)) if k.lower() in CHANGE_DUE_KEYS]
        self.assertGreaterEqual(scanned, 5, 'too few documents answered 200 to mean anything')
        self.assertEqual(leaks, [], 'change-due data inside a document (R15)')

    def test_the_payment_response_itself_may_show_it_but_the_receipt_fetched_afterwards_does_not(self):
        b = self.s['stay_bills'][1]
        r = self.call('Pharmacist', 'post', P + 'payments/pay/', {'bill_id': b.pk, 'amount': str(b.total_amount), 'method': 'CASH', 'amount_received': str(b.total_amount + 100)})
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIn('change_due', r.data)                                                  # by design: it is the cashier's screen, not a document
        rec = self.call('Pharmacist', 'get', P + f"payments/receipt/{r.data['payment']['payment_id']}/")
        self.assertEqual(rec.status_code, 200, rec.data)
        self.assertEqual([p for p, k in walk_keys(as_json(rec.data)) if k.lower() in CHANGE_DUE_KEYS], [])


# ───────────────────────── E. branch scoping ─────────────────────────

class BranchScopingTests(SecBase):
    def markers(self):
        s = self.s
        m = {s['partial_bill'].bill_number, s['refunded_bill'].bill_number, s['op_bill'].bill_number, s['stay'].stay_number, 'Ivy', 'Rex', 'Opal', 'DEMO-M1', 'DEMO-S1', 'IV Cannula', 'Paracetamol 500'}
        m |= {b.bill_number for b in s['stay_bills']}
        return {x for x in m if x}

    def endpoints(self):
        s, c, sid = self.s, self.cons.pk, self.s['stay'].pk
        b = s['partial_bill'].pk
        task = Task.objects.filter(order__consultation=self.cons).first()
        return [
            ('Nurse', f'/api/nurse/patients/'), ('Nurse', f'/api/nurse/patients/{c}/chart/'), ('Nurse', '/api/nurse/tasks/?state=all'), ('Nurse', '/api/nurse/alerts/'),
            ('Nurse', f'/api/nurse/patients/{c}/vitals-trend/'), ('Nurse', f'/api/nurse/stays/{sid}/service-charges/'), ('Nurse', '/api/nurse/supplies/'),
            ('Doctor', f'/api/clinical/consultations/{c}/chart/'), ('Doctor', '/api/clinical/alerts/'),
            ('Pharmacist', P + 'stay-bills/stays/'), ('Pharmacist', P + f'stay-bills/stays/{c}/'), ('Pharmacist', P + f"stay-bills/{s['stay_bills'][0].pk}/document/"),
            ('Pharmacist', P + f'payments/settlement/{c}/'), ('Pharmacist', P + f'payments/bill/{b}/'), ('Pharmacist', P + 'refund-requests/'),
            ('Pharmacist', P + 'credit/accounts/'), ('Pharmacist', P + 'waivers/'), ('Pharmacist', P + 'discharge/pending/'), ('Pharmacist', P + 'reconciliation/'),
            ('Pharmacist', P + 'reconciliation/history/'), ('Pharmacist', P + 'stock-reconciliation/'), ('Pharmacist', P + f'bills/{b}/'),
            ('Pharmacist', '/api/clinical/controlled-register/'), ('Pharmacist', '/api/clinical/shortages/'), ('Pharmacist', '/api/clinical/alerts/'),
            ('Pharmacist', P + 'payments/collections/'),
            ('Manager', '/api/clinical/exception-report/'), ('Manager', '/api/clinical/backdate-requests/'), ('Manager', P + 'payments/collections/'),
            ('Manager', P + 'payments/reconcile/'), ('Manager', P + 'credit/reports/reconcile/'), ('Manager', P + 'credit/reports/outstanding/'),
            ('Receptionist', '/api/reception/change-due/pending/'), ('Receptionist', f"/api/reception/bills/{s['op_bill'].pk}/"),
            ('Receptionist', f"/api/reception/stay-bills/{s['stay_bills'][0].pk}/document/"),
        ]

    def test_branch_b_gets_nothing_of_branch_a_from_any_endpoint(self):
        other = make_branch('OTH')
        users = {r: make_staff(other, r)[0] for r in ('Nurse', 'Doctor', 'Pharmacist', 'Manager', 'Receptionist')}
        markers, leaks, checked = self.markers(), [], 0
        for role, url in self.endpoints():
            r = self.call(users[role], 'get', url)
            self.assertNotEqual(r.status_code, 500, url)
            if r.status_code == 200:
                text = json.dumps(as_json(r.data))
                found = sorted(m for m in markers if m in text)
                if found:
                    leaks.append((url, found[:3]))
            else:
                self.assertIn(r.status_code, (400, 403, 404), (url, r.status_code))
            checked += 1
        self.assertGreaterEqual(checked, 30)
        self.assertEqual(leaks, [], '200 with branch A data for a branch B user')

    def test_the_same_endpoints_do_show_branch_a_data_to_branch_a_so_the_sweep_is_not_vacuous(self):
        markers, hits = self.markers(), 0
        for role, url in self.endpoints():
            r = self.call(role, 'get', url)
            if r.status_code == 200 and any(m in json.dumps(as_json(r.data)) for m in markers):
                hits += 1
        self.assertGreaterEqual(hits, 12)

    # ── Stage 10 commit 1: the two reconcile reads are branch-scoped (was the pinned KNOWN_BUG) ──
    RECONCILE = (('payments/reconcile/', 'Manager'), ('credit/reports/reconcile/', 'Manager'))

    def plant_problems(self):
        """One real problem per ledger in branch A. Returns the marker each endpoint must show only to branch A."""
        from pharmacist.models import CreditAccount
        PharmacyBill.objects.filter(pk=self.s['partial_bill'].pk).update(payment_state='UNPAID')
        acc = CreditAccount.objects.create(branch=self.branch, patient=self.cons.patient, approved_amount=100, balance=100)
        return {'payments/reconcile/': self.s['partial_bill'].bill_number, 'credit/reports/reconcile/': acc.account_id}

    def text(self, r):
        return json.dumps(as_json(r.data))

    def test_reconcile_endpoints_do_not_show_branch_a_problems_to_branch_b(self):
        marks = self.plant_problems()
        other = make_branch('OTH')
        mgr, _ = make_staff(other, 'Manager')
        for url, _role in self.RECONCILE:
            r = self.call(mgr, 'get', P + url)
            self.assertEqual(r.status_code, 200, url)
            self.assertEqual(r.data['problems'], [], url)
            self.assertTrue(r.data['ok'], url)
            r = self.call(mgr, 'get', P + url, {'branch': self.branch.pk})          # naming branch A does not widen a branch user
            self.assertEqual(r.data['problems'], [], url)
        self.assertTrue(marks)

    def test_reconcile_endpoints_still_show_the_users_own_branch_problems_so_the_test_is_not_vacuous(self):
        marks = self.plant_problems()
        for url, role in self.RECONCILE:
            r = self.call(role, 'get', P + url)
            self.assertEqual(r.status_code, 200, url)
            self.assertFalse(r.data['ok'], url)
            self.assertIn(str(marks[url]), self.text(r), url)

    def test_reconcile_credit_reader_pharmacist_is_scoped_too(self):
        marks = self.plant_problems()
        other = make_branch('OTH')
        ph, _ = make_staff(other, 'Pharmacist')
        r = self.call(ph, 'get', P + 'credit/reports/reconcile/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['problems'], [])
        r = self.call('Pharmacist', 'get', P + 'credit/reports/reconcile/')
        self.assertIn(str(marks['credit/reports/reconcile/']), self.text(r))

    def test_group_admin_must_pick_a_branch_and_gets_only_that_branch(self):
        marks = self.plant_problems()
        other = make_branch('OTH')
        gadmin = User.objects.create_superuser('grp_admin_x', 'g@example.com', 'pw-Strong-123')
        for url, _role in self.RECONCILE:
            r = self.call(gadmin, 'get', P + url)
            self.assertEqual(r.status_code, 400, url)
            self.assertEqual(r.data.get('code'), 'branch_required', url)
            for bad in ('abc', '999999', 'null', ''):
                r = self.call(gadmin, 'get', P + url, {'branch': bad})
                self.assertEqual(r.status_code, 400, (url, bad))
            r = self.call(gadmin, 'get', P + url, {'branch': self.branch.pk})
            self.assertEqual(r.status_code, 200, url)
            self.assertIn(str(marks[url]), self.text(r), url)
            r = self.call(gadmin, 'get', P + url, {'branch': other.pk})
            self.assertEqual(r.status_code, 200, url)
            self.assertEqual(r.data['problems'], [], url)

    def test_reconcile_roles_unchanged_by_scoping(self):
        """Same permission result as before for every role, per endpoint: manager + admin may read (pharmacist too on credit); others are refused."""
        expect = {'payments/reconcile/': {'Manager': 200, 'Admin': 200, 'Pharmacist': 403, 'Nurse': 403, 'Doctor': 403, 'Receptionist': 403, 'Lab Technician': 403, 'anonymous': 401},
                  'credit/reports/reconcile/': {'Manager': 200, 'Admin': 200, 'Pharmacist': 200, 'Nurse': 403, 'Doctor': 403, 'Receptionist': 403, 'Lab Technician': 403, 'anonymous': 401}}
        for url, roles in expect.items():
            for role, code in roles.items():
                got = self.call(role, 'get', P + url).status_code
                if role == 'anonymous':
                    self.assertIn(got, (401, 403), (url, role, got))
                else:
                    self.assertEqual(got, code, (url, role, got))

    def test_reconcile_payments_command_can_be_limited_to_one_branch(self):
        from io import StringIO
        from django.core.management import CommandError, call_command
        self.plant_problems()
        other = make_branch('OTH')
        call_command('reconcile_payments', branch=str(other.pk), stdout=StringIO())            # branch B is clean
        call_command('reconcile_payments', branch=other.code, stdout=StringIO())
        for ref in (str(self.branch.pk), self.branch.code, None):                              # A, or all, has the planted problem
            with self.assertRaises(CommandError):
                call_command('reconcile_payments', branch=ref, stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command('reconcile_payments', branch='NOPE-X', stdout=StringIO())

    def test_branchless_non_admin_fails_closed(self):
        from authentication.utils import get_user_branch_any
        mgr = self.user('Manager')
        with mock.patch('pharmacist.payment_views.get_user_branch_any', return_value=None):
            for url, _role in self.RECONCILE:
                r = self.call(mgr, 'get', P + url)
                self.assertEqual(r.status_code, 403, url)
        self.assertIsNotNone(get_user_branch_any(mgr))
