"""
REST API for the bill-based stock workflow.

  Purchase bills (stock in)                       Return bills (stock out, back to provider)
  GET/POST   purchase-bills/                      GET/POST   purchase-returns/
  GET/PATCH/DELETE purchase-bills/<id>/           GET/PATCH/DELETE purchase-returns/<id>/
  POST       purchase-bills/<id>/items/           POST       purchase-returns/<id>/items/
  PATCH/DEL  purchase-bills/<id>/items/<item>/    PATCH/DEL  purchase-returns/<id>/items/<item>/
  POST       purchase-bills/<id>/submit|withdraw|reopen/     (pharmacist / admin)
  POST       purchase-bills/<id>/approve|reject/             (manager / group admin)
                                                  GET purchase-returns/eligible-batches/

Pharmacist builds + submits. Manager reviews the whole bill. Stock changes ONLY on approval.
"""
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from administration.audit import log_audit
from authentication.permissions import (
    IsManagerOrGroupAdmin, _get_role, _resolve_manager_branch_if_manager,
)
from authentication.utils import resolve_branch_for_write, scope_queryset_to_branch

from . import purchase_workflow as wf
from .models import GeneralItemBatch, MedicineBatch, SupplyBatch
from .purchase_models import (
    ITEM_TYPE_KEYS, BillStatus, PurchaseBill, PurchaseBillItem, PurchaseReturnBill, PurchaseReturnItem,
)


# ───────────────────────── permissions ─────────────────────────
class CanReadBills(BasePermission):
    message = 'Access denied. Pharmacist, Manager or Admin role required.'

    def has_permission(self, request, view):
        role = _get_role(request.user)
        _resolve_manager_branch_if_manager(request, role)
        return role in ('admin', 'manager', 'pharmacist')


class CanPrepareBills(BasePermission):
    """Create / edit / submit — the pharmacy side. (Admin allowed, same as the old stock screens.)"""
    message = 'Access denied. Pharmacist or Admin role required.'

    def has_permission(self, request, view):
        role = _get_role(request.user)
        _resolve_manager_branch_if_manager(request, role)
        return role in ('admin', 'pharmacist')


# ───────────────────────── helpers ─────────────────────────
def _err(exc):
    """Django ValidationError -> {'errors': {...}} (same shape the existing screens already parse)."""
    if hasattr(exc, 'message_dict'):
        return Response({'errors': exc.message_dict}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'error': '; '.join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)


def _guard(fn):
    try:
        return fn()
    except wf.WorkflowError as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    except DjangoValidationError as e:
        return _err(e)


def _name(u):
    return (u.get_full_name() or u.get_username()) if u else None


# ───────────────────────── serializers (output) ─────────────────────────
class PurchaseItemOut(serializers.ModelSerializer):
    # NB: item_id is this LINE's own primary key; target_id is the medicine / supply item / general item it is for.
    target_id = serializers.SerializerMethodField()
    item_name = serializers.CharField(read_only=True)
    strength = serializers.CharField(read_only=True)
    line_total = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    gst_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    total_units = serializers.IntegerField(read_only=True)
    effective_unit_cost = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    unit_mrp = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    batch_id = serializers.SerializerMethodField()

    def get_target_id(self, o):
        return o.item.pk if o.item else None

    def get_batch_id(self, o):
        return o.created_batch.pk if o.created_batch else None

    class Meta:
        model = PurchaseBillItem
        fields = ['item_id', 'item_type', 'target_id', 'item_name', 'strength', 'batch_number', 'pack_size', 'quantity',
                  'free_quantity', 'total_units', 'effective_unit_cost', 'unit_mrp', 'cost_price', 'mrp', 'gst_percentage',
                  'gst_amount', 'expiry_date', 'low_stock_threshold', 'line_total', 'batch_id']


class _BillOutBase(serializers.ModelSerializer):
    dealer_name = serializers.CharField(source='dealer.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)
    created_by_name = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()
    total_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    gst_total = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    grand_total = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    ledger_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    item_count = serializers.SerializerMethodField()
    is_editable = serializers.BooleanField(read_only=True)

    def get_created_by_name(self, o):
        return _name(o.created_by)

    def get_reviewed_by_name(self, o):
        return _name(o.reviewed_by)

    def get_item_count(self, o):
        return len(o.items.all())


class PurchaseBillOut(_BillOutBase):
    items = PurchaseItemOut(many=True, read_only=True)

    class Meta:
        model = PurchaseBill
        fields = ['purchase_id', 'branch', 'branch_name', 'bill_number', 'dealer', 'dealer_name', 'agent_name',
                  'agent_phone', 'bill_date', 'settlement_method', 'notes', 'status', 'status_label', 'is_editable',
                  'created_by_name', 'created_at', 'submitted_at', 'reviewed_by_name', 'reviewed_at', 'review_notes',
                  'total_amount', 'gst_total', 'grand_total', 'ledger_amount', 'item_count', 'dealer_transaction_id', 'items']


class PurchaseBillRow(PurchaseBillOut):
    """List row — same fields minus the item payload."""
    class Meta(PurchaseBillOut.Meta):
        fields = [f for f in PurchaseBillOut.Meta.fields if f != 'items']


class ReturnItemOut(serializers.ModelSerializer):
    batch_id = serializers.SerializerMethodField()
    batch_number = serializers.CharField(read_only=True)
    item_name = serializers.CharField(read_only=True)
    strength = serializers.CharField(read_only=True)
    expiry_date = serializers.DateField(read_only=True)
    reason_label = serializers.CharField(source='get_reason_display', read_only=True)
    refund_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    gst_percentage = serializers.DecimalField(max_digits=5, decimal_places=2, read_only=True)
    gst_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)

    def get_batch_id(self, o):
        return o.batch_obj.pk

    class Meta:
        model = PurchaseReturnItem
        fields = ['item_id', 'item_type', 'batch_id', 'batch_number', 'item_name', 'strength', 'expiry_date',
                  'quantity', 'reason', 'reason_label', 'reason_details', 'unit_cost', 'refund_amount',
                  'gst_percentage', 'gst_amount']


class PurchaseReturnOut(_BillOutBase):
    items = ReturnItemOut(many=True, read_only=True)

    class Meta:
        model = PurchaseReturnBill
        fields = ['return_id', 'return_number', 'branch', 'branch_name', 'dealer', 'dealer_name', 'agent_name',
                  'agent_phone', 'credit_note_number', 'return_date', 'settlement_method', 'notes', 'status',
                  'status_label', 'is_editable', 'created_by_name', 'created_at', 'submitted_at',
                  'reviewed_by_name', 'reviewed_at', 'review_notes', 'total_amount', 'gst_total', 'grand_total',
                  'ledger_amount', 'item_count', 'dealer_transaction_id', 'items']


class PurchaseReturnRow(PurchaseReturnOut):
    class Meta(PurchaseReturnOut.Meta):
        fields = [f for f in PurchaseReturnOut.Meta.fields if f != 'items']


# ───────────────────────── serializers (input) ─────────────────────────
class PurchaseHeaderIn(serializers.ModelSerializer):
    class Meta:
        model = PurchaseBill
        fields = ['bill_number', 'dealer', 'agent_name', 'agent_phone', 'bill_date', 'settlement_method', 'notes']
        # unique (dealer, bill_number) is enforced in the view with a friendlier message
        validators = []


class PurchaseItemIn(serializers.ModelSerializer):
    class Meta:
        model = PurchaseBillItem
        fields = ['item_type', 'medicine', 'supply_item', 'general_item', 'batch_number', 'pack_size', 'quantity',
                  'free_quantity', 'cost_price', 'mrp', 'gst_percentage', 'expiry_date', 'low_stock_threshold']


class ReturnHeaderIn(serializers.ModelSerializer):
    class Meta:
        model = PurchaseReturnBill
        fields = ['dealer', 'agent_name', 'agent_phone', 'credit_note_number', 'return_date', 'settlement_method',
                  'notes']


class ReturnItemIn(serializers.Serializer):
    item_type = serializers.ChoiceField(choices=ITEM_TYPE_KEYS, required=False, default='MEDICINE')
    batch_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(min_value=1)
    reason = serializers.ChoiceField(choices=[c[0] for c in PurchaseReturnItem.REASON_CHOICES])
    reason_details = serializers.CharField(required=False, allow_blank=True, default='')


# ───────────────────────── shared list/filter logic ─────────────────────────
def _list_response(request, model, row_ser, number_fields):
    qs = scope_queryset_to_branch(
        model.objects.select_related('dealer', 'branch', 'created_by', 'reviewed_by').prefetch_related('items'),
        request.user, branch_field='branch', branch_id=request.query_params.get('branch'))
    counts = dict(qs.order_by().values_list('status').annotate(n=Count('pk')))
    st = (request.query_params.get('status') or '').strip().upper()
    if st:
        qs = qs.filter(status__in=[s for s in st.split(',') if s])
    if request.query_params.get('dealer'):
        qs = qs.filter(dealer_id=request.query_params['dealer'])
    s = (request.query_params.get('search') or '').strip()
    if s:
        cond = Q(dealer__name__icontains=s) | Q(agent_name__icontains=s)
        for f in number_fields:
            cond |= Q(**{f'{f}__icontains': s})
        qs = qs.filter(cond).distinct()
    return Response({'count': qs.count(), 'counts': {k: counts.get(k, 0) for k in BillStatus.values},
                     'results': row_ser(qs[:300], many=True).data})


def _get_bill(request, model, pk, write=False):
    qs = scope_queryset_to_branch(
        model.objects.select_related('dealer', 'branch', 'created_by', 'reviewed_by').prefetch_related('items'),
        request.user, branch_field='branch')
    return get_object_or_404(qs, pk=pk)


def _fresh(model, pk):
    return model.objects.select_related('dealer', 'branch', 'created_by', 'reviewed_by').prefetch_related('items').get(pk=pk)


def _check_dealer_branch(dealer, branch):
    if dealer.branch_id != branch.pk:
        raise DjangoValidationError({'dealer': 'Provider does not belong to this branch.'})


def _require_editable(bill):
    if not bill.is_editable:
        raise wf.WorkflowError(f'This bill is {bill.get_status_display()} and can no longer be edited.')


# ═════════════════════════ PURCHASE BILLS ═════════════════════════
class PurchaseBillListCreateView(APIView):
    def get_permissions(self):
        return [IsAuthenticated(), (CanPrepareBills() if self.request.method == 'POST' else CanReadBills())]

    def get(self, request):
        return _list_response(request, PurchaseBill, PurchaseBillRow, ['bill_number', 'items__medicine__name', 'items__supply_item__name', 'items__general_item__name'])

    @transaction.atomic
    def post(self, request):
        """Step 1 — create the bill header. `items` (list) may be sent too, to enter the whole bill in one go."""
        branch, err = resolve_branch_for_write(request)
        if err:
            return err
        ser = PurchaseHeaderIn(data=request.data)
        if not ser.is_valid():
            return Response({'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        def run():
            d = ser.validated_data
            _check_dealer_branch(d['dealer'], branch)
            if PurchaseBill.objects.filter(dealer=d['dealer'], bill_number__iexact=d['bill_number'].strip()).exists():
                raise DjangoValidationError({'bill_number': f'Bill {d["bill_number"].strip()} from '
                                                            f'{d["dealer"].name} is already entered.'})
            bill = PurchaseBill(branch=branch, created_by=request.user, **d)
            bill.save()
            for raw in (request.data.get('items') or []):
                _add_purchase_line(bill, raw, branch)
            log_audit(request.user, 'Pharmacy', 'CREATE', bill,
                      label=f'Purchase bill {bill.bill_number} ({bill.dealer.name})',
                      extra=f'agent {bill.agent_name}, {bill.items.count()} item(s)', branch=branch)
            return Response({'message': 'Purchase bill created.', 'bill': PurchaseBillOut(_fresh(PurchaseBill, bill.pk)).data},
                            status=status.HTTP_201_CREATED)

        sid = transaction.savepoint()
        resp = _guard(run)
        if resp.status_code >= 400:
            transaction.savepoint_rollback(sid)
        return resp


_ITEM_FIELD = {'MEDICINE': 'medicine', 'SUPPLY': 'supply_item', 'GENERAL': 'general_item'}


def _check_line_unique(bill, line_type, item, batch_number, exclude_pk=None):
    """Same item + batch number twice on one bill, or a batch number that already exists in stock."""
    field = _ITEM_FIELD[line_type]
    dup = bill.items.filter(item_type=line_type, batch_number__iexact=batch_number, **{field: item})
    if exclude_pk:
        dup = dup.exclude(pk=exclude_pk)
    if dup.exists():
        raise DjangoValidationError({'batch_number': f'{item.name} batch {batch_number} is already on this bill.'})
    if wf.batch_number_exists(line_type, item, batch_number):
        raise DjangoValidationError({'batch_number': f'Batch {batch_number} already exists in stock for {item.name}.'})


def _add_purchase_line(bill, raw, branch):
    ser = PurchaseItemIn(data=raw)
    if not ser.is_valid():
        raise DjangoValidationError(ser.errors)
    d = ser.validated_data
    t = d.get('item_type', 'MEDICINE')
    field = _ITEM_FIELD[t]
    item = d.get(field)
    if item is None:
        raise DjangoValidationError({field: 'Choose the item.'})
    if item.branch_id != branch.pk:
        raise DjangoValidationError({field: 'This item does not belong to this branch.'})
    _check_line_unique(bill, t, item, d['batch_number'].strip())
    line = PurchaseBillItem(bill=bill, **d)
    line.save()
    return line


class PurchaseBillDetailView(APIView):
    def get_permissions(self):
        return [IsAuthenticated(), (CanReadBills() if self.request.method == 'GET' else CanPrepareBills())]

    def get(self, request, pk):
        return Response(PurchaseBillOut(_get_bill(request, PurchaseBill, pk)).data)

    @transaction.atomic
    def patch(self, request, pk):
        bill = _get_bill(request, PurchaseBill, pk)

        def run():
            _require_editable(bill)
            ser = PurchaseHeaderIn(bill, data=request.data, partial=True)
            if not ser.is_valid():
                return Response({'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)
            d = ser.validated_data
            if 'dealer' in d:
                _check_dealer_branch(d['dealer'], bill.branch)
            dealer, no = d.get('dealer', bill.dealer), d.get('bill_number', bill.bill_number).strip()
            if PurchaseBill.objects.filter(dealer=dealer, bill_number__iexact=no).exclude(pk=bill.pk).exists():
                raise DjangoValidationError({'bill_number': f'Bill {no} from {dealer.name} is already entered.'})
            for k, v in d.items():
                setattr(bill, k, v)
            bill.save()
            return Response({'message': 'Bill updated.', 'bill': PurchaseBillOut(_fresh(PurchaseBill, bill.pk)).data})
        return _guard(run)

    @transaction.atomic
    def delete(self, request, pk):
        bill = _get_bill(request, PurchaseBill, pk)

        def run():
            _require_editable(bill)
            log_audit(request.user, 'Pharmacy', 'DELETE', bill, label=f'Purchase bill {bill.bill_number} (draft deleted)',
                      branch=bill.branch)
            bill.delete()
            return Response({'message': 'Draft bill deleted.'})
        return _guard(run)


class PurchaseBillItemView(APIView):
    permission_classes = [IsAuthenticated, CanPrepareBills]

    @transaction.atomic
    def post(self, request, pk):
        bill = _get_bill(request, PurchaseBill, pk)

        def run():
            _require_editable(bill)
            line = _add_purchase_line(bill, request.data, bill.branch)
            return Response({'message': 'Item added.', 'item': PurchaseItemOut(line).data,
                             'bill': PurchaseBillOut(_fresh(PurchaseBill, bill.pk)).data},
                            status=status.HTTP_201_CREATED)
        sid = transaction.savepoint()
        resp = _guard(run)
        if resp.status_code >= 400:
            transaction.savepoint_rollback(sid)
        return resp

    @transaction.atomic
    def patch(self, request, pk, item_id):
        bill = _get_bill(request, PurchaseBill, pk)
        line = get_object_or_404(bill.items, pk=item_id)

        def run():
            _require_editable(bill)
            ser = PurchaseItemIn(line, data=request.data, partial=True)
            if not ser.is_valid():
                raise DjangoValidationError(ser.errors)
            for k, v in ser.validated_data.items():
                setattr(line, k, v)
            if line.item is None:
                raise DjangoValidationError({_ITEM_FIELD[line.item_type]: 'Choose the item.'})
            if line.item.branch_id != bill.branch_id:
                raise DjangoValidationError({_ITEM_FIELD[line.item_type]: 'This item does not belong to this branch.'})
            _check_line_unique(bill, line.item_type, line.item, line.batch_number.strip(), exclude_pk=line.pk)
            line.save()
            return Response({'message': 'Item updated.', 'bill': PurchaseBillOut(_fresh(PurchaseBill, bill.pk)).data})
        return _guard(run)

    @transaction.atomic
    def delete(self, request, pk, item_id):
        bill = _get_bill(request, PurchaseBill, pk)
        line = get_object_or_404(bill.items, pk=item_id)

        def run():
            _require_editable(bill)
            line.delete()
            return Response({'message': 'Item removed.', 'bill': PurchaseBillOut(_fresh(PurchaseBill, bill.pk)).data})
        return _guard(run)


def _transition_view(model, out_ser, fn_name, label, perm, needs_notes=False, audit_word=None):
    """Factory for the one-button POST endpoints (submit / withdraw / reopen / approve / reject)."""
    fn = getattr(wf, fn_name)

    class _V(APIView):
        permission_classes = [IsAuthenticated, perm]

        def post(self, request, pk):
            bill = _get_bill(request, model, pk)
            notes = (request.data.get('notes') or '').strip()

            def run():
                result = fn(bill, request.user, notes) if needs_notes else fn(bill, request.user)
                log_audit(request.user, 'Pharmacy', 'UPDATE', result,
                          label=f'{label}: {result}', extra=notes or '', branch=result.branch)
                return Response({'message': f'{label} — done.', 'bill': out_ser(_fresh(model, result.pk)).data})
            return _guard(run)
    _V.__name__ = f'{model.__name__}_{fn_name}'
    return _V.as_view()


PurchaseBillSubmitView = _transition_view(PurchaseBill, PurchaseBillOut, 'submit_purchase_bill', 'Bill submitted', CanPrepareBills)
PurchaseBillWithdrawView = _transition_view(PurchaseBill, PurchaseBillOut, 'withdraw_purchase_bill', 'Bill withdrawn to draft', CanPrepareBills)
PurchaseBillReopenView = _transition_view(PurchaseBill, PurchaseBillOut, 'reopen_purchase_bill', 'Bill reopened', CanPrepareBills)
PurchaseBillApproveView = _transition_view(PurchaseBill, PurchaseBillOut, 'approve_purchase_bill', 'Bill approved — stock added', IsManagerOrGroupAdmin, needs_notes=True)
PurchaseBillRejectView = _transition_view(PurchaseBill, PurchaseBillOut, 'reject_purchase_bill', 'Bill rejected', IsManagerOrGroupAdmin, needs_notes=True)


# ═════════════════════════ RETURN BILLS ═════════════════════════
# item_type -> (batch model, FK name on PurchaseReturnItem, path to the item's branch, statuses that can be returned)
_RETURN_KIND = {
    'MEDICINE': (MedicineBatch, 'batch', 'medicine__branch', ('ACTIVE', 'EXPIRED')),
    'GENERAL': (GeneralItemBatch, 'general_batch', 'general_item__branch', ('ACTIVE', 'EXPIRED')),
    'SUPPLY': (SupplyBatch, 'supply_batch', 'supply_item__branch', ('ACTIVE',)),
}


def _add_return_line(bill, raw):
    ser = ReturnItemIn(data=raw)
    if not ser.is_valid():
        raise DjangoValidationError(ser.errors)
    d = ser.validated_data
    t = d['item_type']
    model, fk, branch_path, ok_status = _RETURN_KIND[t]
    batch = model.objects.filter(pk=d['batch_id'], **{branch_path: bill.branch}).first()
    if not batch:
        raise DjangoValidationError({'batch_id': 'Batch not found.'})
    probe = PurchaseReturnItem(item_type=t, **{fk: batch})
    name = f'{probe.item_name} batch {batch.batch_number}'
    if batch.status not in ok_status:
        raise DjangoValidationError({'batch_id': f'{name} is {batch.get_status_display()} and cannot be returned.'})
    if bill.items.filter(item_type=t, **{fk: batch}).exists():
        raise DjangoValidationError({'batch_id': f'Batch {batch.batch_number} is already on this return bill.'})
    avail = probe.available_quantity
    if d['quantity'] > avail:
        raise DjangoValidationError({'quantity': f'Only {avail} unit(s) available to return from this batch.'})
    line = PurchaseReturnItem(return_bill=bill, item_type=t, quantity=d['quantity'], reason=d['reason'],
                              reason_details=d.get('reason_details', ''), **{fk: batch})
    line.save()
    return line


class PurchaseReturnListCreateView(APIView):
    def get_permissions(self):
        return [IsAuthenticated(), (CanPrepareBills() if self.request.method == 'POST' else CanReadBills())]

    def get(self, request):
        return _list_response(request, PurchaseReturnBill, PurchaseReturnRow,
                              ['return_number', 'credit_note_number', 'items__batch__medicine__name',
                               'items__supply_batch__supply_item__name', 'items__general_batch__general_item__name'])

    @transaction.atomic
    def post(self, request):
        branch, err = resolve_branch_for_write(request)
        if err:
            return err
        ser = ReturnHeaderIn(data=request.data)
        if not ser.is_valid():
            return Response({'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)

        def run():
            d = ser.validated_data
            _check_dealer_branch(d['dealer'], branch)
            bill = PurchaseReturnBill(branch=branch, created_by=request.user, **d)
            bill.save()
            for raw in (request.data.get('items') or []):
                _add_return_line(bill, raw)
            log_audit(request.user, 'Pharmacy', 'CREATE', bill, label=f'Return bill {bill.return_number} ({bill.dealer.name})',
                      extra=f'agent {bill.agent_name}, {bill.items.count()} item(s)', branch=branch)
            return Response({'message': 'Return bill created.', 'bill': PurchaseReturnOut(_fresh(PurchaseReturnBill, bill.pk)).data},
                            status=status.HTTP_201_CREATED)
        sid = transaction.savepoint()
        resp = _guard(run)
        if resp.status_code >= 400:
            transaction.savepoint_rollback(sid)
        return resp


class PurchaseReturnDetailView(APIView):
    def get_permissions(self):
        return [IsAuthenticated(), (CanReadBills() if self.request.method == 'GET' else CanPrepareBills())]

    def get(self, request, pk):
        return Response(PurchaseReturnOut(_get_bill(request, PurchaseReturnBill, pk)).data)

    @transaction.atomic
    def patch(self, request, pk):
        bill = _get_bill(request, PurchaseReturnBill, pk)

        def run():
            _require_editable(bill)
            ser = ReturnHeaderIn(bill, data=request.data, partial=True)
            if not ser.is_valid():
                return Response({'errors': ser.errors}, status=status.HTTP_400_BAD_REQUEST)
            d = ser.validated_data
            if 'dealer' in d:
                _check_dealer_branch(d['dealer'], bill.branch)
                if d['dealer'].pk != bill.dealer_id and bill.items.exists():
                    raise DjangoValidationError({'dealer': 'Remove the items first to change the provider.'})
            for k, v in d.items():
                setattr(bill, k, v)
            bill.save()
            return Response({'message': 'Return bill updated.', 'bill': PurchaseReturnOut(_fresh(PurchaseReturnBill, bill.pk)).data})
        return _guard(run)

    @transaction.atomic
    def delete(self, request, pk):
        bill = _get_bill(request, PurchaseReturnBill, pk)

        def run():
            _require_editable(bill)
            log_audit(request.user, 'Pharmacy', 'DELETE', bill, label=f'Return bill {bill.return_number} (draft deleted)',
                      branch=bill.branch)
            bill.delete()
            return Response({'message': 'Draft return bill deleted.'})
        return _guard(run)


class PurchaseReturnItemView(APIView):
    permission_classes = [IsAuthenticated, CanPrepareBills]

    @transaction.atomic
    def post(self, request, pk):
        bill = _get_bill(request, PurchaseReturnBill, pk)

        def run():
            _require_editable(bill)
            line = _add_return_line(bill, request.data)
            return Response({'message': 'Item added.', 'item': ReturnItemOut(line).data,
                             'bill': PurchaseReturnOut(_fresh(PurchaseReturnBill, bill.pk)).data},
                            status=status.HTTP_201_CREATED)
        sid = transaction.savepoint()
        resp = _guard(run)
        if resp.status_code >= 400:
            transaction.savepoint_rollback(sid)
        return resp

    @transaction.atomic
    def patch(self, request, pk, item_id):
        bill = _get_bill(request, PurchaseReturnBill, pk)
        line = get_object_or_404(bill.items, pk=item_id)

        def run():
            _require_editable(bill)
            qty = request.data.get('quantity', line.quantity)
            try:
                qty = int(qty)
            except (TypeError, ValueError):
                raise DjangoValidationError({'quantity': 'Enter a whole number.'})
            if qty < 1:
                raise DjangoValidationError({'quantity': 'Quantity must be at least 1.'})
            avail = line.available_quantity
            if qty > avail:
                raise DjangoValidationError({'quantity': f'Only {avail} unit(s) available to return from this batch.'})
            reason = request.data.get('reason', line.reason)
            if reason not in dict(PurchaseReturnItem.REASON_CHOICES):
                raise DjangoValidationError({'reason': 'Invalid reason.'})
            line.quantity, line.reason = qty, reason
            line.reason_details = request.data.get('reason_details', line.reason_details) or ''
            line.save()
            return Response({'message': 'Item updated.', 'bill': PurchaseReturnOut(_fresh(PurchaseReturnBill, bill.pk)).data})
        return _guard(run)

    @transaction.atomic
    def delete(self, request, pk, item_id):
        bill = _get_bill(request, PurchaseReturnBill, pk)
        line = get_object_or_404(bill.items, pk=item_id)

        def run():
            _require_editable(bill)
            line.delete()
            return Response({'message': 'Item removed.', 'bill': PurchaseReturnOut(_fresh(PurchaseReturnBill, bill.pk)).data})
        return _guard(run)


class ReturnEligibleBatchesView(APIView):
    """Batches the pharmacist can pick from when building a return bill (scoped to the chosen provider).
    Covers medicines, general items and supply items; ?item_type=MEDICINE|GENERAL|SUPPLY narrows it."""
    permission_classes = [IsAuthenticated, CanPrepareBills]

    def get(self, request):
        want = (request.query_params.get('item_type') or '').upper()
        dealer = request.query_params.get('dealer')
        s_ = (request.query_params.get('search') or '').strip()
        rows = []
        for t, (model, fk, branch_path, ok_status) in _RETURN_KIND.items():
            if want and want != t:
                continue
            item_path = branch_path.split('__')[0]
            qs = scope_queryset_to_branch(
                model.objects.select_related(item_path, 'dealer').filter(status__in=ok_status, quantity__gt=0),
                request.user, branch_field=branch_path, branch_id=request.query_params.get('branch'))
            if dealer:
                qs = qs.filter(Q(dealer_id=dealer) | Q(dealer__isnull=True))
            if s_:
                qs = qs.filter(Q(**{f'{item_path}__name__icontains': s_}) | Q(batch_number__icontains=s_))
            batch_list = list(qs.order_by(f'{item_path}__name', 'expiry_date')[:200])
            # the strip / pack size each batch was bought in (batches that came in through a bill remember it)
            line_fk = {'MEDICINE': 'batch', 'SUPPLY': 'supply_batch', 'GENERAL': 'general_batch'}[t]
            packs = dict(PurchaseBillItem.objects.filter(**{f'{line_fk}__in': batch_list})
                         .values_list(f'{line_fk}_id', 'pack_size'))
            for b in batch_list:
                probe = PurchaseReturnItem(item_type=t, **{fk: b})
                avail = probe.available_quantity
                if avail <= 0:
                    continue
                rows.append({'item_type': t, 'batch_id': b.pk, 'item_name': probe.item_name, 'strength': probe.strength,
                             'batch_number': b.batch_number, 'expiry_date': b.expiry_date, 'quantity': b.quantity,
                             'available_quantity': avail, 'cost_price': probe.batch_cost, 'status': b.status,
                             'gst_percentage': probe.gst_percentage, 'pack_size': packs.get(b.pk, 1),
                             'dealer_id': b.dealer_id, 'dealer_name': b.dealer.name if b.dealer_id else None})
        rows.sort(key=lambda r: (r['item_name'].lower(), str(r['expiry_date'] or '')))
        return Response({'count': len(rows), 'results': rows[:300]})


PurchaseReturnSubmitView = _transition_view(PurchaseReturnBill, PurchaseReturnOut, 'submit_return_bill', 'Return submitted', CanPrepareBills)
PurchaseReturnWithdrawView = _transition_view(PurchaseReturnBill, PurchaseReturnOut, 'withdraw_return_bill', 'Return withdrawn to draft', CanPrepareBills)
PurchaseReturnReopenView = _transition_view(PurchaseReturnBill, PurchaseReturnOut, 'reopen_return_bill', 'Return reopened', CanPrepareBills)
PurchaseReturnApproveView = _transition_view(PurchaseReturnBill, PurchaseReturnOut, 'approve_return_bill', 'Return approved — stock deducted', IsManagerOrGroupAdmin, needs_notes=True)
PurchaseReturnRejectView = _transition_view(PurchaseReturnBill, PurchaseReturnOut, 'reject_return_bill', 'Return rejected', IsManagerOrGroupAdmin, needs_notes=True)
