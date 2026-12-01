"""
Stage 8D tests — Lab Money (one lab per branch: hospital-run "Lab profit" / third-party "Lab collections").

    python manage.py test manager.test_lab_money
"""
import csv
import io
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.utils import timezone

from administration.models import Branch, HospitalSettings
from clinical.test_support import make_branch, make_lab_test, make_staff
from clinical.tests import client
from lab.models import LabBill, LabRequest, LabRequestItem, LabTest, TestGroup
from manager import lab_money, views as manager_views
from manager.models import HospitalExpense, OtherIncome, SalaryRecord
from pharmacist import credit, payments, stay_lab
from pharmacist.models import LabStayLink, StayBillServiceLine
from pharmacist.test_stage8_discharge import DischargeBase, make_lab_bill, set_lab_operator

URL = '/api/manager/lab-money/'
D = Decimal


def today():
    return timezone.localdate()


class LabMoneyBase(DischargeBase):
    """DischargeBase already gives: one branch, a manager, an admitted patient, a pharmacist, a nurse, a doctor."""

    def setUp(self):
        super().setUp()
        self.branch = self.w.branch
        self.n = 0

    # ----- fixtures
    def walkin_bill(self, price='100.00', paid=True, method='CASH', discount='0', names=None, branch=None):
        """A walk-in lab bill at the lab counter. `names` = list of test names (the price is split as list price)."""
        branch = branch or self.branch
        self.n += 1
        names = names or [f'Test{self.n}']
        req = LabRequest.objects.create(branch=branch, is_walkin=True, walkin_name=f'Walkin {self.n}', walkin_phone='9876543210',
                                        requested_by=self.w.doc_user)
        each = (D(price) / len(names)).quantize(D('0.01'))
        for nm in names:
            t, _ = LabTest.objects.get_or_create(branch=branch, name=nm, defaults={'code': f'W{LabTest.objects.count() + 1}', 'price': each})
            LabTest.objects.filter(pk=t.pk).update(price=each)
            LabRequestItem.objects.create(lab_request=req, test=t)
        subtotal = D(price) + D(discount)
        total = D(price)
        return LabBill.objects.create(lab_request=req, branch=branch, subtotal=subtotal, discount=D(discount),
                                      paid_amount=total if paid else D('0'), payment_method=method if paid else 'NONE',
                                      billed_by=self.w.doc_user)

    def set_operator(self, value, branch=None):
        set_lab_operator(branch or self.branch, value)

    def get(self, who=None, **params):
        params.setdefault('period', 'today')
        return (who or self.mgr).get(URL, params)

    def report(self, who=None, **params):
        r = self.get(who, **params)
        self.assertEqual(r.status_code, 200, getattr(r, 'data', r.content))
        return r.data

    def finance(self, **params):
        params.setdefault('period', 'today')
        r = self.mgr.get('/api/manager/finance/', params)
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def lab_user_with_salary(self, amount='5000.00', role='Lab Technician', branch=None, paid=True):
        user, staff = make_staff(branch or self.branch, role)
        now = timezone.now()
        SalaryRecord.objects.create(staff_profile=staff, month=now.month, year=now.year, net_salary=D(amount), is_paid=paid,
                                    paid_at=now if paid else None)
        return staff

    # stay-settled lab: a patient is on a stay, a lab bill is raised (linked), the discharge bill carries it
    def stay_lab_bill(self, price='100.00'):
        bill = make_lab_bill(self.w, price)
        stay_lab.link_if_stay(bill)
        return bill

    def settle_stay(self):
        """Pay everything, complete the discharge: the LabStayLink becomes SETTLED."""
        self.pay_everything()
        self.assertEqual(self.complete().status_code, 200)

    def final_lab_line(self):
        return StayBillServiceLine.objects.get(section='LAB')


# ───────────────────────── third-party lab: "Lab collections" ─────────────────────────

class ThirdPartyViewTests(LabMoneyBase):
    def setUp(self):
        super().setUp()
        self.set_operator('THIRD_PARTY')

    def seed(self):
        self.walkin_bill('100.00', method='CASH')
        self.walkin_bill('200.00', method='UPI')
        self.walkin_bill('50.00', method='CARD')
        self.walkin_bill('80.00', paid=False)
        self.walkin_bill('100.00', method='CASH', discount='20.00')

    def test_collections_view_shows_billed_discounts_collected_by_method_and_pending(self):
        self.seed()
        d = self.report()
        self.assertEqual((d['view'], d['lab_operator']), ('LAB_COLLECTIONS', 'THIRD_PARTY'))
        c = d['cards']
        self.assertEqual((c['bills_raised'], c['total_billed'], c['discounts']), (5, 530.0, 20.0))
        self.assertEqual(c['collected'], {'total': 450.0, 'cash': 200.0, 'upi': 200.0, 'card': 50.0, 'other': 0.0})
        self.assertEqual((c['pending'], c['pending_count']), (80.0, 1))
        self.assertEqual(d['label'], 'Collected by the third-party lab. Not hospital revenue.')

    def test_day_test_and_bill_tables(self):
        self.seed()
        d = self.report()
        self.assertEqual(len(d['by_day']), 1)
        row = d['by_day'][0]
        self.assertEqual((row['date'], row['bills'], row['billed'], row['collected'], row['pending']), (today().isoformat(), 5, 530.0, 450.0, 80.0))
        self.assertEqual(round(sum(t['amount'] for t in d['by_test']), 2), 530.0)            # test-wise adds up to the money
        self.assertEqual(sum(t['count'] for t in d['by_test']), 5)
        self.assertEqual(len(d['bills']), 5)
        self.assertEqual({'bill_no' if False else 'bill_number', 'patient', 'amount', 'paid_status', 'date'} <= set(d['bills'][0]), True)
        self.assertEqual({b['paid_status'] for b in d['bills']}, {'PAID', 'PENDING'})

    def test_a_panel_is_one_test_row_and_amounts_still_add_up(self):
        grp = TestGroup.objects.create(branch=self.branch, name='Liver panel', code='LFTP', price=D('300.00'))
        t1, t2 = make_lab_test(self.branch, 'SGOT'), make_lab_test(self.branch, 'SGPT')
        req = LabRequest.objects.create(branch=self.branch, is_walkin=True, walkin_name='P', walkin_phone='9876543210', requested_by=self.w.doc_user)
        for t in (t1, t2):
            LabRequestItem.objects.create(lab_request=req, test=t, ordered_as_group=grp)
        LabBill.objects.create(lab_request=req, branch=self.branch, subtotal=D('300.00'), discount=0, paid_amount=D('300.00'),
                               payment_method='CASH', billed_by=self.w.doc_user)
        d = self.report()
        self.assertEqual([(t['name'], t['count'], t['amount']) for t in d['by_test']], [('Liver panel', 1, 300.0)])

    def test_third_party_lab_money_is_not_hospital_revenue(self):
        self.seed()
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), self.branch), (D('0'), 0))
        self.assertEqual(manager_views._lab_revenue_by_day(today(), today(), branch=self.branch), {})
        fin = self.finance()
        self.assertEqual(fin['revenue']['laboratory'], {'amount': 0.0, 'count': 0})
        self.assertEqual(fin['revenue']['other_income']['amount'], 0.0)
        self.assertEqual(self.report()['reconciliation']['difference'], 0.0)

    def test_finance_totals_do_not_move_when_third_party_bills_are_added(self):
        before = self.finance()
        self.seed()
        after = self.finance()
        self.assertEqual((after['revenue']['total'], after['profit_loss']), (before['revenue']['total'], before['profit_loss']))

    def test_partner_payment_is_saved_as_other_income_and_is_the_only_lab_money_that_counts(self):
        self.seed()
        before = self.finance()
        r = self.mgr.post(URL + 'partner-payments/', {'amount': '500.00', 'title': 'November rent'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        inc = OtherIncome.objects.get()
        self.assertEqual((inc.category, inc.amount, inc.branch_id, inc.added_by_id), ('LAB_PARTNER_PAYMENT', D('500.00'), self.branch.pk, self.w.manager.pk))
        d = self.report()
        self.assertEqual((d['partner_payments']['total'], len(d['partner_payments']['rows'])), (500.0, 1))
        fin = self.finance()
        self.assertEqual(fin['revenue']['other_income']['amount'], 500.0)
        self.assertEqual(fin['revenue']['other_income']['by_category'][0]['category'], 'LAB_PARTNER_PAYMENT')
        self.assertEqual(fin['profit_loss'], before['profit_loss'] + 500.0)
        self.assertEqual(fin['revenue']['laboratory']['amount'], 0.0)              # the lab's own collections still not revenue
        self.assertEqual(d['reconciliation']['partner_payments_in_hospital_income'], 500.0)

    def test_partner_payment_validation(self):
        for body in ({}, {'amount': 'abc'}, {'amount': '0'}, {'amount': '-5'}, {'amount': 'NaN'},
                     {'amount': '10', 'date': 'nope'}, {'amount': '10', 'date': str(today() + timedelta(days=2))}):
            self.assertEqual(self.mgr.post(URL + 'partner-payments/', body, format='json').status_code, 400, body)
        self.assertFalse(OtherIncome.objects.exists())

    def test_partner_payment_is_refused_at_a_hospital_run_lab(self):
        self.set_operator('HOSPITAL')
        r = self.mgr.post(URL + 'partner-payments/', {'amount': '100'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(OtherIncome.objects.exists())

    def test_lab_staff_salary_is_not_a_cost_here(self):
        self.lab_user_with_salary()
        d = self.report()
        self.assertNotIn('costs', d)
        self.assertNotIn('profit', d)

    def test_a_stay_patients_lab_bill_is_paid_at_the_counter_and_listed_not_billed_to_the_stay(self):
        bill = make_lab_bill(self.w, '70.00')
        self.assertIsNone(stay_lab.link_if_stay(bill))
        LabBill.objects.filter(pk=bill.pk).update(payment_status='PAID', paid_amount=D('70.00'), payment_method='CASH')
        d = self.report()
        self.assertEqual((d['cards']['bills_raised'], d['cards']['collected']['total']), (1, 70.0))
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), self.branch)[0], D('0'))


# ───────────────────────── hospital-run lab: "Lab profit" ─────────────────────────

class HospitalViewTests(LabMoneyBase):
    def test_default_branch_is_hospital_run(self):
        self.assertEqual(self.report()['view'], 'LAB_PROFIT')

    def test_revenue_costs_profit_and_margin(self):
        self.walkin_bill('100.00')
        self.walkin_bill('60.00', method='UPI', discount='10.00')
        self.walkin_bill('40.00', paid=False)                                       # pending: not revenue
        self.lab_user_with_salary('50.00')
        self.lab_user_with_salary('999.00', role='Nurse')                           # not a lab technician
        self.lab_user_with_salary('999.00', paid=False)                             # not paid yet: not a cost
        HospitalExpense.objects.create(branch=self.branch, title='Reagent', category='Lab', amount=D('30.00'))
        HospitalExpense.objects.create(branch=self.branch, title='Tea', category='Other', amount=D('500.00'))
        d = self.report()
        rv, co = d['revenue'], d['costs']
        self.assertEqual((d['view'], rv['total'], rv['counter']['amount'], rv['counter']['count']), ('LAB_PROFIT', 160.0, 160.0, 2))
        self.assertEqual((rv['discounts'], rv['pending'], rv['pending_count'], rv['waived'], rv['on_credit']), (10.0, 40.0, 1, 0.0, 0.0))
        self.assertEqual((co['total'], co['salaries']['amount'], co['lab_expenses']['amount']), (80.0, 50.0, 30.0))
        self.assertEqual((d['profit'], d['margin_percent']), (80.0, 50.0))
        self.assertFalse(co['consumables_included'])
        self.assertIn('not included', co['consumables_note'])
        self.assertEqual(d['receivables'], {'on_credit': 0.0, 'pending': 40.0, 'total': 40.0})

    def test_a_loss_has_a_negative_profit_and_empty_revenue_has_no_margin(self):
        self.lab_user_with_salary('100.00')
        d = self.report()
        self.assertEqual((d['revenue']['total'], d['profit'], d['margin_percent']), (0.0, -100.0, None))

    def test_trend_and_top_tests(self):
        self.walkin_bill('100.00', names=['CBC'])
        self.walkin_bill('100.00', names=['CBC'])
        self.walkin_bill('30.00', names=['Urine'])
        self.lab_user_with_salary('50.00')
        d = self.report()
        self.assertEqual([(t['name'], t['count'], t['revenue']) for t in d['top_tests']], [('CBC', 2, 200.0), ('Urine', 1, 30.0)])
        self.assertEqual(len(d['trend']), 1)
        self.assertEqual((d['trend'][0]['revenue'], d['trend'][0]['costs'], d['trend'][0]['profit']), (230.0, 50.0, 180.0))

    def test_trend_has_one_row_per_month_of_a_custom_range(self):
        r = self.report(period='custom', start=str(today() - timedelta(days=75)), end=str(today()))
        self.assertGreaterEqual(len(r['trend']), 3)

    def test_empty_branch(self):
        d = self.report()
        self.assertEqual((d['revenue']['total'], d['costs']['total'], d['profit'], d['margin_percent'], d['top_tests']), (0.0, 0.0, 0.0, None, []))
        self.assertEqual(d['reconciliation']['difference'], 0.0)
        self.set_operator('THIRD_PARTY')
        e = self.report()
        self.assertEqual((e['cards']['bills_raised'], e['cards']['total_billed'], e['by_day'], e['bills']), (0, 0.0, [], []))

    def test_reconciles_with_the_finance_dashboard_lab_figure(self):
        self.walkin_bill('100.00')
        self.walkin_bill('55.00', method='CARD')
        d = self.report()
        fin = self.finance()
        self.assertEqual(d['reconciliation']['finance_lab_figure'], fin['revenue']['laboratory']['amount'])
        self.assertEqual((d['reconciliation']['finance_lab_figure'], d['reconciliation']['difference']), (155.0, 0.0))

    def test_finance_dashboard_numbers_for_a_hospital_branch_do_not_change(self):
        before = self.finance()
        self.walkin_bill('100.00')
        self.walkin_bill('60.00', paid=False)
        after = self.finance()
        self.assertEqual(after['revenue']['laboratory'], {'amount': 100.0, 'count': 1})            # as before: paid counter bills
        self.assertEqual((after['revenue']['total'], after['profit_loss'], after['expenses']['total']),
                         (before['revenue']['total'], before['profit_loss'], before['expenses']['total']))

    def test_lab_expense_flows_into_the_finance_expenses_once(self):
        before = self.finance()['expenses']['total']
        HospitalExpense.objects.create(branch=self.branch, title='Reagent', category='Lab', amount=D('30.00'))
        self.assertEqual(self.finance()['expenses']['total'], before + 30.0)


# ───────────────────────── a stay's lab charge, settled on the discharge bill ─────────────────────────

class StaySettledLabTests(LabMoneyBase):
    def test_settled_stay_lab_counts_once_and_the_lab_bill_stays_pending(self):
        bill = self.stay_lab_bill('100.00')
        self.ready(qty=1)
        self.settle_stay()
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'PENDING')                                  # never marked PAID by the stay service
        self.assertEqual(LabStayLink.objects.get().status, 'SETTLED')
        d = self.report()
        rv = d['revenue']
        self.assertEqual((rv['counter']['amount'], rv['discharge_bills']['amount'], rv['discharge_bills']['count'], rv['total']), (0.0, 100.0, 1, 100.0))
        self.assertEqual((rv['waived'], rv['on_credit'], rv['pending']), (0.0, 0.0, 0.0))
        self.assertEqual(d['reconciliation'], {**d['reconciliation'], 'finance_lab_figure': 100.0, 'difference': 0.0})
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), self.branch), (D('100.00'), 1))
        self.assertEqual(self.finance()['revenue']['laboratory'], {'amount': 100.0, 'count': 1})

    def test_counter_bills_and_stay_lab_add_up_exactly_once(self):
        self.stay_lab_bill('100.00')
        self.walkin_bill('40.00')
        self.ready(qty=1)
        self.settle_stay()
        d = self.report()
        self.assertEqual((d['revenue']['total'], d['revenue']['counter']['amount'], d['revenue']['discharge_bills']['amount']), (140.0, 40.0, 100.0))
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), self.branch), (D('140.00'), 2))
        by_day = manager_views._lab_revenue_by_day(today(), today(), branch=self.branch)
        self.assertEqual(by_day, {today(): (D('140.00'), 2)})
        month = manager_views._lab_revenue_by_day(today(), today(), manager_views.TruncMonth, self.branch)
        self.assertEqual(month, {today().replace(day=1): (D('140.00'), 2)})
        self.assertEqual([(t['name'], t['revenue']) for t in d['top_tests']][0][1] + [t['revenue'] for t in d['top_tests']][1], 140.0)

    def test_a_stay_linked_bill_forced_to_paid_is_still_counted_only_once(self):
        bill = self.stay_lab_bill('100.00')
        self.ready(qty=1)
        self.settle_stay()
        LabBill.objects.filter(pk=bill.pk).update(payment_status='PAID', paid_amount=D('100.00'), payment_method='CASH')
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), self.branch), (D('100.00'), 1))
        self.assertEqual(self.report()['revenue']['total'], 100.0)

    def test_an_unsettled_discharge_bill_is_pending_not_revenue(self):
        self.stay_lab_bill('100.00')
        self.ready(qty=1)                                                                 # issued, nothing paid, stay not discharged
        self.assertEqual(LabStayLink.objects.get().status, 'ON_BILL')
        d = self.report()
        self.assertEqual((d['revenue']['total'], d['revenue']['pending'], d['revenue']['pending_count']), (0.0, 100.0, 1))
        self.assertEqual(d['receivables']['total'], 100.0)
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), self.branch), (D('0'), 0))

    def test_part_paid_discharge_bill_is_not_counted_until_fully_settled(self):
        self.stay_lab_bill('100.00')
        self.ready(qty=1)
        bill = self.open_bill()
        self.pay(bill, amount=D('1.00'))
        self.assertNotEqual(self.complete().status_code, 200)                              # gate: not covered
        self.assertEqual(LabStayLink.objects.get().status, 'ON_BILL')
        self.assertEqual(self.report()['revenue']['total'], 0.0)

    def test_a_cancelled_discharge_bill_is_not_counted(self):
        self.stay_lab_bill('100.00')
        self.ready(qty=1)
        self.settle_stay()
        from pharmacist.models import PharmacyBill
        PharmacyBill.objects.filter(pk=LabStayLink.objects.get().final_bill_id).update(bill_status='CANCELLED')
        self.assertEqual(self.report()['revenue']['total'], 0.0)
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), self.branch), (D('0'), 0))

    def test_waived_amount_is_lost_revenue_never_cash(self):
        self.stay_lab_bill('100.00')
        self.ready(qty=1)
        pending = D(self.snap()['gate']['pending_total'])
        rid = self.ph.post('/api/pharmacist/waivers/', {'consultation_id': self.w.cons.pk, 'amount': str(pending), 'category': 'PATIENT_UNABLE',
                                                        'reason': 'family cannot pay'}, format='json').data['request_id']
        self.assertEqual(self.mgr.post(f'/api/pharmacist/waivers/{rid}/approve/', {'note': 'ok'}, format='json').status_code, 200)
        self.assertEqual(self.complete().status_code, 200)
        d = self.report()
        rv = d['revenue']
        self.assertEqual((rv['total'], rv['waived'], rv['on_credit']), (0.0, 100.0, 0.0))
        self.assertEqual((d['reconciliation']['finance_lab_figure'], d['reconciliation']['difference']), (100.0, 0.0))
        self.assertEqual(d['receivables']['on_credit'], 0.0)

    def test_credit_is_a_receivable_and_moves_to_collected_when_paid_back(self):
        self.stay_lab_bill('100.00')
        self.ready(qty=1)
        bills = [b for b in __import__('pharmacist.clearance', fromlist=['x']).pharmacy_bills(self.w.cons) if payments.balance(b) > 0]
        req = credit.request_credit(self.w.pharm, [b.pk for b in bills], 'cannot pay today', 'Ravi', '9876543210', 'Son')
        credit.approve(self.w.manager, req.pk)
        self.assertEqual(self.complete().status_code, 200)
        rv = self.report()['revenue']
        self.assertEqual((rv['total'], rv['on_credit'], rv['waived']), (0.0, 100.0, 0.0))
        self.assertEqual(self.report()['receivables']['on_credit'], 100.0)
        acc = req.__class__.objects.get(pk=req.pk).account
        credit.pay_credit(self.w.pharm, acc.pk, acc.balance, 'CASH')                       # the patient pays everything back
        d = self.report()
        self.assertEqual((d['revenue']['total'], d['revenue']['on_credit']), (100.0, 0.0))
        self.assertEqual((d['reconciliation']['finance_lab_figure'], d['reconciliation']['difference']), (100.0, 0.0))

    def test_collected_waived_and_credit_always_add_up_to_the_lab_line(self):
        self.stay_lab_bill('100.00')
        self.ready(qty=2)
        self.pay(self.open_bill(), amount=D('3.00'))                                      # some cash, the rest waived
        pending = D(self.snap()['gate']['pending_total'])
        rid = self.ph.post('/api/pharmacist/waivers/', {'consultation_id': self.w.cons.pk, 'amount': str(pending), 'category': 'GOODWILL',
                                                        'reason': 'complaint'}, format='json').data['request_id']
        self.assertEqual(self.mgr.post(f'/api/pharmacist/waivers/{rid}/approve/', {}, format='json').status_code, 200)
        self.assertEqual(self.complete().status_code, 200)
        rv = self.report()['revenue']
        self.assertEqual(round(rv['total'] + rv['waived'] + rv['on_credit'], 2), 100.0)
        self.assertGreater(rv['waived'], 0)

    def test_discharge_lab_charge_is_dated_by_the_day_it_was_settled(self):
        self.stay_lab_bill('100.00')
        self.ready(qty=1)
        self.settle_stay()
        yesterday = today() - timedelta(days=1)
        self.assertEqual(self.report(period='custom', start=str(yesterday), end=str(yesterday))['revenue']['total'], 0.0)
        self.assertEqual(self.report()['revenue']['total'], 100.0)

    def test_third_party_branch_never_bills_a_stay(self):
        self.set_operator('THIRD_PARTY')
        bill = self.stay_lab_bill('100.00')
        self.assertFalse(LabStayLink.objects.exists())
        self.assertEqual(self.report()['view'], 'LAB_COLLECTIONS')
        self.assertEqual(self.report()['cards']['pending'], 100.0)
        self.assertEqual(bill.payment_status, 'PENDING')


# ───────────────────────── scoping, roles, group admin, CSV ─────────────────────────

class ScopeRolesCsvTests(LabMoneyBase):
    def setUp(self):
        super().setUp()
        self.other = make_branch('KOL')
        self.other_mgr_user, _ = make_staff(self.other, 'Manager')
        self.other_mgr = client(self.other_mgr_user)
        self.group = client(User.objects.create_superuser('boss', 'b@x.com', 'Pass#12345'))

    def test_a_manager_sees_only_their_own_branch_even_if_they_ask_for_another(self):
        self.walkin_bill('100.00')
        self.walkin_bill('999.00', branch=self.other)
        d = self.report(branch=self.other.pk)
        self.assertEqual((d['branch']['id'], d['revenue']['total']), (self.branch.pk, 100.0))
        e = self.report(self.other_mgr)
        self.assertEqual((e['branch']['id'], e['revenue']['total']), (self.other.pk, 999.0))

    def test_costs_are_scoped_to_the_branch(self):
        self.lab_user_with_salary('70.00')
        self.lab_user_with_salary('900.00', branch=self.other)
        HospitalExpense.objects.create(branch=self.other, title='Reagent', category='Lab', amount=D('500.00'))
        d = self.report()
        self.assertEqual(d['costs']['total'], 70.0)

    def test_each_branch_follows_its_own_lab_type(self):
        self.set_operator('THIRD_PARTY', self.other)
        self.assertEqual(self.report()['view'], 'LAB_PROFIT')
        self.assertEqual(self.report(self.other_mgr)['view'], 'LAB_COLLECTIONS')

    def test_group_admin_picks_a_branch(self):
        self.set_operator('THIRD_PARTY', self.other)
        self.walkin_bill('100.00')
        self.walkin_bill('300.00', branch=self.other)
        self.assertEqual(self.get(self.group).status_code, 400)                           # no branch chosen
        a = self.report(self.group, branch=self.branch.pk)
        b = self.report(self.group, branch=self.other.pk)
        self.assertEqual((a['view'], a['revenue']['total']), ('LAB_PROFIT', 100.0))
        self.assertEqual((b['view'], b['cards']['collected']['total']), ('LAB_COLLECTIONS', 300.0))

    def test_group_admin_can_record_a_partner_payment_for_a_chosen_branch(self):
        self.set_operator('THIRD_PARTY', self.other)
        self.assertEqual(self.group.post(URL + 'partner-payments/', {'amount': '10'}, format='json').status_code, 400)
        r = self.group.post(URL + 'partner-payments/', {'amount': '10', 'branch': self.other.pk}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(OtherIncome.objects.get().branch_id, self.other.pk)

    def test_a_manager_cannot_record_a_partner_payment_into_another_branch(self):
        self.set_operator('THIRD_PARTY', self.other)
        r = self.mgr.post(URL + 'partner-payments/', {'amount': '10', 'branch': self.other.pk}, format='json')
        self.assertEqual(r.status_code, 400)                                              # the manager's own branch runs its own lab
        self.assertFalse(OtherIncome.objects.exists())

    def test_hospital_revenue_of_all_branches_leaves_out_third_party_branches(self):
        self.set_operator('THIRD_PARTY', self.other)
        self.walkin_bill('100.00')
        self.walkin_bill('300.00', branch=self.other)
        self.assertEqual(manager_views._get_lab_revenue(today(), today(), None), (D('100.00'), 1))
        self.assertEqual(sum(v[0] for v in manager_views._lab_revenue_by_day(today(), today()).values()), D('100.00'))

    def test_only_manager_and_group_admin_may_open_the_page(self):
        adm_user, _ = make_staff(self.branch, 'Admin')                                    # a branch admin, not a group admin
        for who in (client(adm_user), self.ph, self.doc, self.nur, self.rec, client(make_staff(self.branch, 'Lab Technician')[0])):
            self.assertEqual(self.get(who).status_code, 403)
            self.assertEqual(who.get(URL + 'export/', {'period': 'today'}).status_code, 403)
            self.assertEqual(who.post(URL + 'partner-payments/', {'amount': '1'}, format='json').status_code, 403)
        for who in (self.mgr, self.group):
            self.assertEqual(self.get(who, branch=self.branch.pk).status_code, 200)

    def test_anonymous_is_refused(self):
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get(URL).status_code, (401, 403))

    def test_bad_periods(self):
        self.assertEqual(self.get(period='custom').status_code, 400)
        self.assertEqual(self.get(period='custom', start=str(today()), end=str(today() - timedelta(days=1))).status_code, 400)
        for p in ('today', 'week', 'month', 'year'):
            self.assertEqual(self.get(period=p).status_code, 200, p)

    def rows(self, resp):
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp['Content-Type'].startswith('text/csv'))
        self.assertIn('attachment', resp['Content-Disposition'])
        return list(csv.reader(io.StringIO(resp.content.decode())))

    def test_csv_for_a_hospital_lab(self):
        self.walkin_bill('100.00', names=['CBC'])
        self.lab_user_with_salary('40.00')
        rows = self.rows(self.mgr.get(URL + 'export/', {'period': 'today'}))
        flat = {r[0].strip(): r[1:] for r in rows if r}
        self.assertEqual(flat['Revenue'][0], '100.0')
        self.assertEqual(flat['Costs'][0], '40.0')
        self.assertEqual(flat['Profit'][0], '60.0')
        self.assertEqual(flat['Margin %'][0], '60.0')
        self.assertEqual(flat['Difference'][0], '0.0')
        self.assertIn('CBC', flat)

    def test_csv_for_a_third_party_lab(self):
        self.set_operator('THIRD_PARTY')
        self.walkin_bill('100.00', names=['CBC'])
        self.walkin_bill('50.00', paid=False)
        rows = self.rows(self.mgr.get(URL + 'export/', {'period': 'today'}))
        flat = {r[0].strip(): r[1:] for r in rows if r}
        self.assertEqual((flat['Bills raised'][0], flat['Total billed'][0], flat['Collected'][0], flat['Pending'][0]), ('2', '150.0', '100.0', '50.0'))
        self.assertIn('Collected by the third-party lab. Not hospital revenue.', flat)
        self.assertEqual(sum(1 for r in rows if r and r[0].startswith('Walkin') or (len(r) > 1 and r[1].startswith('Walkin'))), 2)

    def test_csv_cells_cannot_run_as_formulas(self):
        self.set_operator('THIRD_PARTY')
        b = self.walkin_bill('10.00')
        LabRequest.objects.filter(pk=b.lab_request_id).update(walkin_name='=HYPERLINK("http://evil")')
        text = self.mgr.get(URL + 'export/', {'period': 'today'}).content.decode()
        self.assertIn("'=HYPERLINK", text)
        self.assertNotIn(',=HYPERLINK', text)

    def test_the_page_does_not_change_anything(self):
        self.walkin_bill('100.00')
        counts = (LabBill.objects.count(), OtherIncome.objects.count(), HospitalExpense.objects.count())
        self.report(); self.mgr.get(URL + 'export/', {'period': 'today'})
        self.assertEqual(counts, (LabBill.objects.count(), OtherIncome.objects.count(), HospitalExpense.objects.count()))


class CategoryTests(LabMoneyBase):
    def test_new_categories_exist_and_old_ones_are_untouched(self):
        from manager.models import HospitalExpense as HE, OtherIncome as OI
        self.assertIn('LAB_PARTNER_PAYMENT', dict(OI.CATEGORY_CHOICES))
        self.assertEqual(dict(OI.CATEGORY_CHOICES)['LAB_PARTNER_PAYMENT'], 'Lab partner payment')
        self.assertIn('LAB_COMMISSION', dict(OI.CATEGORY_CHOICES))
        self.assertIn('Lab', dict(HE.CATEGORY_CHOICES))
        for old in ('Salary', 'Utilities', 'Equipment', 'Supplies', 'Maintenance', 'Rent', 'Other'):
            self.assertIn(old, dict(HE.CATEGORY_CHOICES))

    def test_the_income_and_expense_apis_accept_the_new_categories(self):
        r = self.mgr.post('/api/manager/income/', {'title': 'Rent from lab', 'category': 'LAB_PARTNER_PAYMENT', 'amount': '10', 'date': str(today())}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        r = self.mgr.post('/api/manager/expenses/', {'title': 'Reagent', 'category': 'Lab', 'amount': '10', 'date': str(today())}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
