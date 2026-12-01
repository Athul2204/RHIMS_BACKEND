"""
Task 2 tests — every lab request gets a bill; a delivered request without one blocks discharge.

    python manage.py test pharmacist.test_task2_lab_bills
"""
from decimal import Decimal

from clinical.test_support import make_lab_test
from lab.billing import ensure_lab_bill
from lab.models import LabBill, LabRequest, LabRequestItem, LabRequestStatus
from pharmacist import clearance, stay_lab
from pharmacist.models import LabStayLink
from pharmacist.test_stage8_discharge import DischargeBase, ON, set_lab_operator


@ON
class LabBillTests(DischargeBase):
    def setUp(self):
        super().setUp()
        self.test = make_lab_test(self.w.branch)

    def complete_task(self, task_id):
        from clinical.tests import ALL_CHECKS
        return self.nur.post(f'/api/nurse/tasks/{task_id}/complete/',
                             {'outcome': 'DONE', 'checks': ALL_CHECKS, 'timing_reason': 'test'}, format='json')

    def lab_order(self, **over):
        return self.doc.post('/api/clinical/orders/', {'consultation': self.w.cons.pk, 'kind': 'LAB',
                                                       'lab_test_ids': [self.test.pk], **over}, format='json')

    def bare_request(self):
        """A request made without a bill (how Orders-tab requests used to look)."""
        req = LabRequest.objects.create(branch=self.w.branch, consultation=self.w.cons, patient=self.w.patient,
                                        requested_by=self.w.doc_user)
        LabRequestItem.objects.create(lab_request=req, test=self.test)
        return req

    def lab_check(self):
        return next(c for c in clearance.run(self.w.cons)['checks'] if c['name'] == 'lab')

    # ----- the shared function
    def test_orders_tab_lab_order_gets_a_bill_linked_to_the_stay(self):
        self.assertEqual(self.lab_order(frequency='STAT').status_code, 201)
        req = LabRequest.objects.get(consultation=self.w.cons)
        bill = LabBill.objects.get(lab_request=req)
        self.assertEqual(bill.total_amount, Decimal('50.00'))
        self.assertEqual(LabStayLink.objects.get(lab_bill=bill).status, 'LINKED')

    def test_repeat_test_gets_a_bill_per_request(self):
        r = self.lab_order(frequency='Q8H')
        self.assertEqual(LabBill.objects.count(), 0)                       # nothing raised until a sample is collected
        from clinical.models import Task
        t = Task.objects.filter(order_id=r.data['order_id']).order_by('due_at').first()
        self.assertEqual(self.complete_task(t.pk).status_code, 200)
        self.assertEqual(LabBill.objects.count(), 1)
        self.assertEqual(LabRequest.objects.count(), 1)

    def test_calling_twice_makes_one_bill(self):
        req = self.bare_request()
        b1, c1 = ensure_lab_bill(req, self.w.doc_user)
        b2, c2 = ensure_lab_bill(req, self.w.doc_user)
        self.assertEqual((c1, c2, b1.pk), (True, False, b2.pk))
        self.assertEqual(LabBill.objects.filter(lab_request=req).count(), 1)
        self.assertEqual(LabStayLink.objects.count(), 1)

    def test_lab_page_create_uses_the_same_function_and_makes_one_bill(self):
        doc_client = self.doc
        r = doc_client.post('/api/lab/requests/create/', {'consultation': self.w.cons.pk, 'test_ids': [self.test.pk]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(LabBill.objects.filter(lab_request_id=r.data['request_id']).count(), 1)
        self.assertEqual(LabStayLink.objects.count(), 1)

    # ----- the discharge check
    def test_delivered_request_without_bill_blocks_and_names_the_id(self):
        req = self.bare_request()
        LabRequest.objects.filter(pk=req.pk).update(status=LabRequestStatus.DELIVERED)
        chk = self.lab_check()
        self.assertFalse(chk['ok'])
        self.assertEqual(chk['unbilled_request_ids'], [req.pk])
        self.assertIn(f'#{req.pk}', chk['detail'])
        self.assertTrue(any(f'#{req.pk}' in b for b in clearance.run(self.w.cons)['blockers']))

    def test_undelivered_request_without_bill_does_not_block(self):
        self.bare_request()
        self.assertTrue(self.lab_check()['ok'])

    def test_billing_the_request_clears_the_block(self):
        req = self.bare_request()
        LabRequest.objects.filter(pk=req.pk).update(status=LabRequestStatus.DELIVERED)
        ensure_lab_bill(req, self.w.doc_user)
        self.assertEqual(stay_lab.requests_without_bill(self.w.cons), [])

    def test_order_bill_is_copied_onto_the_discharge_bill_and_settled(self):
        self.lab_order(frequency='STAT')
        from clinical.models import Task
        for t in Task.objects.filter(order__kind='LAB'):
            self.assertEqual(self.complete_task(t.pk).status_code, 200)
        final = self.ready(qty=1)
        self.assertEqual(final.service_lines.filter(section='LAB').count(), 1)
        self.assertEqual(LabStayLink.objects.get().status, 'ON_BILL')
        self.pay_everything()
        self.assertEqual(self.complete().status_code, 200)
        self.assertEqual(LabStayLink.objects.get().status, 'SETTLED')

    # ----- third-party lab works as today
    def test_third_party_lab_bill_is_not_linked_and_never_blocks(self):
        set_lab_operator(self.w.branch, 'THIRD_PARTY')
        self.lab_order(frequency='STAT')
        bill = LabBill.objects.get()
        self.assertFalse(LabStayLink.objects.exists())
        self.assertEqual(bill.payment_status, 'PENDING')                    # paid at the lab counter
        req = bill.lab_request
        LabRequest.objects.filter(pk=req.pk).update(status=LabRequestStatus.DELIVERED)
        LabBill.objects.filter(pk=bill.pk).delete()
        chk = self.lab_check()
        self.assertEqual((chk['ok'], chk['applicable']), (True, False))
