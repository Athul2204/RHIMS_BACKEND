# clinical/views.py — Stage 2 endpoints (doctor + nurse + approver)
import functools
import logging
import traceback
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from rest_framework import status as http
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from authentication.permissions import IsAdminOrDoctor, IsNurse, _get_role
from authentication.utils import get_user_branch, get_user_branch_any, is_group_admin_user
from clinical import services
from clinical.instructions import instructions_for_consultation
from clinical.availability import drug_ids, medicine_availability
from clinical import allergy as allergy_rules
from clinical.models import (
    AllergyStatus, BackdateApproval, ControlledDrugRegister, Order, OrderKind, OrderStatus, PatientAllergy,
    ProgressNote, SafetyEvent, SafetyEventKind, ShortageKind, ShortageStatus, StockShortageFlag, Task, TaskCompletion,
    TaskStatus, VitalsReading,
)
from clinical.permissions import (
    IsAdminDoctorOrNurse, IsClinicalAlertViewer, IsDoctorOrNurse, IsManagerOrAdmin, IsPharmacistManagerOrAdmin, IsPharmacistOrManager,
)
from clinical.presenters import (
    allergy_dict, backdate_dict, note_dict, order_dict, order_execution_history, prime_completion_locks, register_dict, safety_map, task_dict, task_state, vitals_dict,
)
from clinical.services import ACTIVE_CONSULTATION_STATES, ClinicalError
from clinical.vitals import resolve_thresholds
from doctor.models import Consultation, Stay, StayStatus
from doctor.views import _can_access_consultation

logger = logging.getLogger(__name__)


def api(fn):
    """Map ClinicalError -> clean JSON error; log anything unexpected."""
    @functools.wraps(fn)
    def wrapper(self, request, *args, **kwargs):
        try:
            return fn(self, request, *args, **kwargs)
        except ClinicalError as exc:
            return Response({'error': str(exc), 'code': exc.code, **exc.extra}, status=exc.status)
        except Exception as exc:  # pragma: no cover
            logger.error(f"[clinical] {exc}\n{traceback.format_exc()}")
            return Response({'error': 'Something went wrong. Please try again.'}, status=http.HTTP_500_INTERNAL_SERVER_ERROR)
    return wrapper


def load_consultation(request, consultation_id):
    """Fetch a consultation the caller may see (doctor: own; nurse/admin: own branch). Raises 404 otherwise."""
    try:
        c = Consultation.objects.select_related('patient', 'consultation_bill').get(pk=int(consultation_id))
    except (Consultation.DoesNotExist, ValueError, TypeError):
        raise ClinicalError('Consultation not found.', 'not_found', 404)
    role = _get_role(request.user)
    if role == 'doctor':
        ok = _can_access_consultation(request.user, c)
    else:
        ok = services.user_can_see_consultation_branch(request.user, c)
    if not ok:
        raise ClinicalError('Consultation not found.', 'not_found', 404)
    return c


def _stay_map(consultation_ids):
    return {s.consultation_id: s for s in Stay.objects.filter(consultation_id__in=consultation_ids, status=StayStatus.ACTIVE)}


def _attach_stays(orders):
    m = _stay_map({o.consultation_id for o in orders})
    for o in orders:
        o._active_stay = m.get(o.consultation_id)


def _dt(request, name):
    raw = request.query_params.get(name)
    if not raw:
        return None
    from django.utils.dateparse import parse_datetime
    dt = parse_datetime(raw)
    if dt is None:
        raise ClinicalError(f'{name} is not a valid date/time.')
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


# ───────────────────────── orders (doctor) ─────────────────────────

class OrderListCreateView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request):
        c = load_consultation(request, request.query_params.get('consultation'))
        qs = Order.objects.filter(consultation=c).select_related('ordered_by', 'acknowledged_by', 'medicine', 'procedure__medicine')
        st = (request.query_params.get('status') or '').upper()
        if st in OrderStatus.values:
            qs = qs.filter(status=st)
        kind = (request.query_params.get('kind') or '').upper()
        if kind in OrderKind.values:
            qs = qs.filter(kind=kind)
        if request.query_params.get('needs_ack') == '1':
            qs = qs.filter(is_nurse_added=True, acknowledged_at__isnull=True)
        orders = list(qs)
        avail = medicine_availability(drug_ids(orders))
        allergies = allergy_rules.active_allergies(c.patient)
        return Response({'results': [order_dict(o, avail, allergies) for o in orders]})

    @api
    def post(self, request):
        if _get_role(request.user) != 'doctor':
            raise ClinicalError('Only a doctor can create orders.', 'forbidden', 403)
        c = load_consultation(request, request.data.get('consultation'))
        order, created, warnings = services.create_order(request.user, c, request.data)
        return Response({**order_dict(order), 'warnings': warnings,
                         'allergy_warnings': getattr(order, '_allergy_warnings', []),
                         'assoc_allergy_warnings': getattr(order, '_assoc_allergy_warnings', [])},
                        status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class OrderDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    def _order(self, request, order_id):
        o = Order.objects.select_related('consultation__patient', 'ordered_by', 'acknowledged_by', 'medicine').filter(pk=order_id).first()
        if not o:
            raise ClinicalError('Order not found.', 'not_found', 404)
        load_consultation(request, o.consultation_id)       # same visibility rules
        return o

    @api
    def get(self, request, order_id):
        return Response(order_dict(self._order(request, order_id)))

    @api
    def patch(self, request, order_id):
        self._order(request, order_id)
        return Response(order_dict(services.edit_order(request.user, order_id, request.data)))


class OrderStopView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrDoctor]

    @api
    def post(self, request, order_id):
        o = Order.objects.filter(pk=order_id).first()
        if not o:
            raise ClinicalError('Order not found.', 'not_found', 404)
        load_consultation(request, o.consultation_id)
        return Response(order_dict(services.stop_order(request.user, order_id, request.data.get('reason', ''))))


class OrderAcknowledgeView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrDoctor]

    @api
    def post(self, request, order_id):
        o = Order.objects.filter(pk=order_id).first()
        if not o:
            raise ClinicalError('Order not found.', 'not_found', 404)
        load_consultation(request, o.consultation_id)
        return Response(order_dict(services.acknowledge_order(request.user, order_id)))


class OrderAssociatedItemsView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request, order_id):
        o = Order.objects.filter(pk=order_id).first()
        if not o:
            raise ClinicalError('Order not found.', 'not_found', 404)
        load_consultation(request, o.consultation_id)
        return Response({'results': services.get_associated_items(o)})

    @api
    def put(self, request, order_id):
        o = Order.objects.filter(pk=order_id).first()
        if not o:
            raise ClinicalError('Order not found.', 'not_found', 404)
        load_consultation(request, o.consultation_id)
        items_data = request.data if isinstance(request.data, list) else (
            request.data.get('associated_items') if 'associated_items' in request.data else request.data.get('items', [])
        )
        _, allergy_warnings = services.update_associated_items(request.user, order_id, items_data)
        o.refresh_from_db()
        return Response({'results': services.get_associated_items(o), 'allergy_warnings': allergy_warnings})


class OrderExecutionHistoryView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request, order_id):
        o = Order.objects.filter(pk=order_id).first()
        if not o:
            raise ClinicalError('Order not found.', 'not_found', 404)
        load_consultation(request, o.consultation_id)
        return Response(order_execution_history(o))


# ───────────────────────── nurse task actions ─────────────────────────

class NurseTaskListView(APIView):
    """GET nurse/tasks/?state=due|overdue|upcoming|done|all&consultation="""
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def get(self, request):
        branch = get_user_branch(request.user)
        if branch is None:
            return Response({'tasks': [], 'counts': {'overdue': 0, 'due': 0, 'upcoming': 0}})
        now = timezone.now()
        # Safety net for a late/missed nightly job — at most once every 5 minutes per branch.
        if cache.add(f'clinical:topup:{branch.pk}', 1, 300):
            services.extend_tasks_for(branch=branch, now=now)
        base = (Task.objects.filter(order__consultation__patient__branch=branch,
                                    order__consultation__status__in=ACTIVE_CONSULTATION_STATES)
                .select_related('order__consultation__patient', 'order__medicine', 'order__procedure__medicine')
                .prefetch_related('completions__done_by'))
        cid = request.query_params.get('consultation')
        if cid:
            if not str(cid).isdigit():
                raise ClinicalError('Invalid consultation id.')
            base = base.filter(order__consultation_id=cid)

        grace = timedelta(minutes=settings.NURSE_TASK_OVERDUE_GRACE_MINUTES)
        horizon = now + timedelta(hours=settings.ORDER_TASK_HORIZON_HOURS)
        pending = base.filter(status=TaskStatus.PENDING, due_at__lte=horizon)
        counts = {
            'overdue': pending.filter(due_at__lt=now - grace).count(),
            'due': pending.filter(due_at__gte=now - grace, due_at__lte=now + timedelta(minutes=60)).count(),
            'upcoming': pending.filter(due_at__gt=now + timedelta(minutes=60)).count(),
        }
        state = (request.query_params.get('state') or 'due').lower()
        if state == 'due':
            qs = pending.filter(due_at__lte=now + timedelta(minutes=60))        # overdue + due now
        elif state == 'overdue':
            qs = pending.filter(due_at__lt=now - grace)
        elif state == 'upcoming':
            qs = pending.filter(due_at__gt=now + timedelta(minutes=60))
        elif state == 'done':
            qs = base.exclude(status__in=[TaskStatus.PENDING, TaskStatus.CANCELLED]).filter(due_at__gte=now - timedelta(hours=24))
        elif state == 'all':
            qs = base.exclude(status=TaskStatus.CANCELLED).filter(due_at__gte=now - timedelta(hours=24), due_at__lte=horizon)
        else:
            raise ClinicalError('Unknown state filter.')
        tasks = list(qs.order_by('due_at', 'task_id')[:300])
        _attach_stays([t.order for t in tasks])
        avail = medicine_availability(drug_ids([t.order for t in tasks]))
        safe = safety_map(tasks)
        prime_completion_locks(tasks, request.user)
        return Response({'tasks': [task_dict(t, request.user, avail, now, safe) for t in tasks], 'counts': counts})


class NurseTaskCompleteView(APIView):
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request, task_id):
        d = request.data
        c, created = services.complete_task(
            request.user, task_id, (d.get('outcome') or '').upper(), d.get('done_at'), d.get('note', ''),
            d.get('client_key'), d.get('vitals'), d.get('approval_id'),
            checks=d.get('checks'), allergy_confirm=bool(d.get('allergy_confirm')), cosign=d.get('cosign'),
            wastage_note=d.get('wastage_note', ''), timing_reason=d.get('timing_reason', ''),
            equipment=d.get('equipment'), batch_id=d.get('batch_id'),
            consumed_medicines=d.get('consumed_medicines'))
        t = Task.objects.select_related('order__consultation__patient', 'order__medicine', 'order__procedure__medicine').prefetch_related('completions__done_by').get(pk=c.task_id)
        _attach_stays([t.order])
        return Response(task_dict(t, request.user, safety=safety_map([t])), status=http.HTTP_200_OK)


class NurseCompletionUndoView(APIView):
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request, completion_id):
        c = services.undo_completion(request.user, completion_id, request.data.get('reason'))
        t = Task.objects.select_related('order__consultation__patient', 'order__medicine', 'order__procedure__medicine').prefetch_related('completions__done_by').get(pk=c.task_id)
        _attach_stays([t.order])
        return Response(task_dict(t, request.user))


class NurseGivePRNView(APIView):
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request, order_id):
        d = request.data
        c, created = services.give_prn(
            request.user, order_id, d.get('done_at'), d.get('note', ''), d.get('client_key'), d.get('approval_id'),
            checks=d.get('checks'), allergy_confirm=bool(d.get('allergy_confirm')), cosign=d.get('cosign'),
            wastage_note=d.get('wastage_note', ''), timing_reason=d.get('timing_reason', ''),
            equipment=d.get('equipment'), batch_id=d.get('batch_id'))
        t = Task.objects.select_related('order__consultation__patient', 'order__medicine', 'order__procedure__medicine').prefetch_related('completions__done_by').get(pk=c.task_id)
        _attach_stays([t.order])
        return Response(task_dict(t, request.user), status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class NurseProcedureView(APIView):
    """D36 — nurse-added procedure. There is deliberately no medicine equivalent."""
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request):
        c = load_consultation(request, request.data.get('consultation'))
        order, created = services.nurse_add_procedure(
            request.user, c, request.data.get('procedure'), request.data.get('details', ''), request.data.get('client_key'))
        return Response(order_dict(order), status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class NurseBackdateRequestView(APIView):
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request):
        d = request.data
        ap = services.request_backdate(request.user, d.get('task'), d.get('done_at'), (d.get('outcome') or 'DONE').upper(), d.get('reason'))
        return Response(backdate_dict(ap), status=http.HTTP_201_CREATED)

    @api
    def get(self, request):
        qs = BackdateApproval.objects.filter(requested_by=request.user).select_related('task__order', 'requested_by', 'decided_by')[:50]
        return Response({'results': [backdate_dict(a) for a in qs]})


class BackdateApprovalListView(APIView):
    """Pharmacist / manager: list and decide backdate requests (H6)."""
    permission_classes = [IsAuthenticated, IsPharmacistOrManager]

    @api
    def get(self, request):
        branch = get_user_branch_any(request.user)
        qs = BackdateApproval.objects.select_related('task__order', 'requested_by', 'decided_by')
        if not is_group_admin_user(request.user):
            if branch is None:
                return Response({'results': []})
            qs = qs.filter(task__order__consultation__patient__branch=branch)
        st = (request.query_params.get('status') or 'PENDING').upper()
        return Response({'results': [backdate_dict(a) for a in qs.filter(status=st)[:100]]})


class BackdateApprovalDecideView(APIView):
    permission_classes = [IsAuthenticated, IsPharmacistOrManager]

    @api
    def post(self, request, approval_id):
        approve = request.data.get('decision') == 'approve'
        if request.data.get('decision') not in ('approve', 'reject'):
            raise ClinicalError("decision must be 'approve' or 'reject'.")
        return Response(backdate_dict(services.decide_backdate(request.user, approval_id, approve, request.data.get('note', ''))))


# ───────────────────────── vitals / notes ─────────────────────────

class VitalsView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request):
        c = load_consultation(request, request.query_params.get('consultation'))
        rows = VitalsReading.objects.filter(consultation=c).select_related('recorded_by')[:100]
        return Response({'results': [vitals_dict(v) for v in rows], 'thresholds': resolve_thresholds(c)})

    @api
    def post(self, request):
        if _get_role(request.user) not in ('doctor', 'nurse'):
            raise ClinicalError('Not allowed.', 'forbidden', 403)
        c = load_consultation(request, request.data.get('consultation'))
        r, created = services.record_vitals(request.user, c, request.data, recorded_at=request.data.get('recorded_at'),
                                            client_key=request.data.get('client_key'))
        return Response(vitals_dict(r), status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class NotesView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request):
        c = load_consultation(request, request.query_params.get('consultation'))
        rows = ProgressNote.objects.filter(consultation=c).select_related('author')[:200]
        return Response({'results': [note_dict(n) for n in rows]})

    @api
    def post(self, request):
        if _get_role(request.user) not in ('doctor', 'nurse'):
            raise ClinicalError('Not allowed.', 'forbidden', 403)
        c = load_consultation(request, request.data.get('consultation'))
        n, created = services.add_note(request.user, c, request.data.get('text'), request.data.get('noted_at'), request.data.get('client_key'))
        return Response(note_dict(n), status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


# ───────────────────────── catalogs (no prices) ─────────────────────────

class ProcedureCatalogView(APIView):
    """Names only — no charges — so a nurse can use it too (R7)."""
    permission_classes = [IsAuthenticated, IsDoctorOrNurse]

    @api
    def get(self, request):
        from administration.models import Procedure
        branch = get_user_branch_any(request.user)
        if branch is None:
            return Response({'results': []})
        qs = Procedure.objects.filter(branch=branch, is_active=True, created_by_pharmacist=False).order_by('name')
        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(name__icontains=q)
        procs = list(qs.select_related('medicine')[:100])
        avail = medicine_availability([p.medicine_id for p in procs if p.medicine_id])
        rows = []
        for p in procs:                                  # availability of the drug a procedure gives; names and counts only, never a price
            a = avail.get(p.medicine_id, {}) if p.medicine_id else {}
            rows.append({'procedure_id': p.procedure_id, 'name': p.name, 'description': p.description or '',
                         'medicine_name': p.medicine.name if p.medicine_id else None,
                         'medicine_quantity': p.medicine_quantity if p.medicine_id else None,
                         'out_of_stock': bool(p.medicine_id) and (a.get('out_of_stock', True) or a.get('available_quantity', 0) < p.medicine_quantity)})
        return Response({'results': rows})


class MedicineListView(APIView):
    """Doctor + nurse medicine list with availability only (D16). Nurse: out-of-stock items stay listed but unselectable."""
    permission_classes = [IsAuthenticated, IsDoctorOrNurse]

    @api
    def get(self, request):
        from pharmacist.models import Medicine
        branch = get_user_branch_any(request.user)
        if branch is None and _get_role(request.user) == 'doctor':
            # guest doctors have no staff branch — fall back to the consultation's branch
            cid = request.query_params.get('consultation')
            if cid:
                branch = load_consultation(request, cid).patient.branch
        if branch is None:
            return Response({'results': []})
        qs = Medicine.objects.filter(branch=branch, is_active=True).order_by('name')
        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(generic_name__icontains=q))
        meds = list(qs[:50])
        avail = medicine_availability([m.pk for m in meds])
        is_nurse = _get_role(request.user) == 'nurse'
        out = []
        for m in meds:
            a = avail[m.pk]
            out.append({
                'medicine_id': m.pk, 'name': m.name, 'generic_name': m.generic_name or '', 'strength': m.strength or '',
                'medicine_type': m.medicine_type, 'route': m.default_route, 'is_controlled': m.is_controlled,
                'available_quantity': a['available_quantity'], 'out_of_stock': a['out_of_stock'],
                'selectable': not (is_nurse and a['out_of_stock']),
            })
        return Response({'results': out})


class SupplyListView(APIView):
    """
    GET supplies/?q=  — supply items for doctor and nurse (D16, D37). Availability only; NurseSupplySerializer has no
    price fields at all. A price-pending (unpriced, billable) item simply shows as out of stock.
    """
    permission_classes = [IsAuthenticated, IsDoctorOrNurse]

    @api
    def get(self, request):
        from clinical.availability import supply_availability
        from pharmacist.models import SupplyItem
        from pharmacist.serializers import NurseSupplySerializer
        branch = get_user_branch_any(request.user)
        if branch is None and _get_role(request.user) == 'doctor':
            cid = request.query_params.get('consultation')
            if cid:
                branch = load_consultation(request, cid).patient.branch
        if branch is None:
            return Response({'results': []})
        qs = SupplyItem.objects.filter(branch=branch, is_active=True).order_by('category', 'name')
        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(name__icontains=q)
        items = list(qs[:100])
        avail = supply_availability([i.pk for i in items])
        return Response({'results': NurseSupplySerializer(items, many=True, context={'availability': avail}).data})


# ───────────────────────── stock shortages (D16) ─────────────────────────

def _shortage_dict(f):
    return {
        'flag_id': f.flag_id, 'kind': f.kind, 'item_id': f.medicine_id or f.supply_item_id, 'item_name': f.item_name,
        'status': f.status, 'times_requested': f.times_requested,
        'first_raised_by_name': (f.first_raised_by.get_full_name() or f.first_raised_by.username) if f.first_raised_by else '',
        'first_raised_at': f.first_raised_at, 'last_raised_at': f.last_raised_at, 'last_context': f.last_context,
        'resolved_at': f.resolved_at, 'resolved_note': f.resolved_note,
    }


class ShortageRaiseView(APIView):
    """
    POST shortages/raise/ {kind: MEDICINE|SUPPLY, item_id, note?}  — the "Tell the pharmacy" button.
    Only creates/bumps a flag when the item really is unavailable now, so a stale screen cannot create noise.
    """
    permission_classes = [IsAuthenticated, IsDoctorOrNurse]

    @api
    def post(self, request):
        from clinical import shortage
        from pharmacist.models import Medicine, SupplyItem
        kind = (request.data.get('kind') or '').upper()
        if kind not in ShortageKind.values:
            raise ClinicalError("kind must be MEDICINE or SUPPLY.")
        branch = get_user_branch_any(request.user)
        if branch is None:
            raise ClinicalError("You are not attached to a branch.", 'forbidden', 403)
        model = Medicine if kind == ShortageKind.MEDICINE else SupplyItem
        item_id = request.data.get('item_id')
        item = model.objects.select_related('branch').filter(pk=item_id, branch=branch, is_active=True).first() if str(item_id or '').isdigit() else None
        if item is None:
            raise ClinicalError("Item not found.", 'not_found', 404)
        flag = shortage.raise_if_out(kind, item, request.user, (request.data.get('note') or 'Requested by ward staff')[:200])
        if flag is None:
            raise ClinicalError(f"{item.name} is available now — nothing to report.", 'available', 409)
        return Response(_shortage_dict(flag), status=http.HTTP_201_CREATED)


class ShortageListView(APIView):
    """GET shortages/?status=OPEN|RESOLVED|all — for pharmacist, manager and admin (branch-scoped)."""
    permission_classes = [IsAuthenticated, IsPharmacistManagerOrAdmin]

    @api
    def get(self, request):
        qs = StockShortageFlag.objects.select_related('first_raised_by')
        if not is_group_admin_user(request.user):
            branch = get_user_branch_any(request.user)
            qs = qs.filter(branch=branch) if branch else qs.none()
        st = (request.query_params.get('status') or 'OPEN').upper()
        if st in ShortageStatus.values:
            qs = qs.filter(status=st)
        rows = list(qs.order_by('-last_raised_at')[:300])
        return Response({'count': len(rows), 'results': [_shortage_dict(f) for f in rows]})


# ───────────────────────── allergies (D57 / D63) ─────────────────────────

class AllergyListCreateView(APIView):
    """GET/POST allergies of the PATIENT behind a consultation (doctor + nurse; nurse is branch-scoped)."""
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request):
        c = load_consultation(request, request.query_params.get('consultation'))
        qs = PatientAllergy.objects.filter(patient=c.patient).select_related('recorded_by', 'deactivated_by', 'medicine')
        st = (request.query_params.get('status') or 'ACTIVE').upper()
        if st in AllergyStatus.values:
            qs = qs.filter(status=st)
        return Response({'results': [allergy_dict(a) for a in qs]})

    @api
    def post(self, request):
        c = load_consultation(request, request.data.get('consultation'))
        a, created = services.add_allergy(request.user, c, request.data)
        return Response(allergy_dict(a), status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


class AllergyDeactivateView(APIView):
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def post(self, request, allergy_id):
        a = PatientAllergy.objects.select_related('patient').filter(pk=allergy_id).first()
        if not a:
            raise ClinicalError('Allergy not found.', 'not_found', 404)
        if _get_role(request.user) != 'doctor':
            raise ClinicalError('Only a doctor can deactivate an allergy.', 'forbidden', 403)
        # the doctor must be able to see a consultation of this patient
        if not any(_can_access_consultation(request.user, c) for c in Consultation.objects.filter(patient=a.patient)[:50]):
            raise ClinicalError('Allergy not found.', 'not_found', 404)
        return Response(allergy_dict(services.deactivate_allergy(request.user, allergy_id, request.data.get('reason'))))


class AllergyCheckView(APIView):
    """GET allergy-check/?consultation=&medicine=  -> matches, so order/prescription forms can warn BEFORE saving."""
    permission_classes = [IsAuthenticated, IsDoctorOrNurse]

    @api
    def get(self, request):
        from pharmacist.models import Medicine
        c = load_consultation(request, request.query_params.get('consultation'))
        med = Medicine.objects.filter(pk=request.query_params.get('medicine'), branch_id=c.patient.branch_id).first() \
            if str(request.query_params.get('medicine') or '').isdigit() else None
        if med is None:
            raise ClinicalError('Medicine not found.', 'not_found', 404)
        return Response({'matches': allergy_rules.check(med, c.patient), 'is_controlled': med.is_controlled})


class OrderAllergyOverrideView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrDoctor]

    @api
    def post(self, request, order_id):
        o = Order.objects.filter(pk=order_id).first()
        if not o:
            raise ClinicalError('Order not found.', 'not_found', 404)
        load_consultation(request, o.consultation_id)
        return Response(order_dict(services.override_order_allergy(request.user, order_id, request.data.get('reason'))))


# ───────────────────────── controlled-drug register (D58) ─────────────────────────

class ControlledRegisterView(APIView):
    """Register report for pharmacist / manager. ?from=&to=&medicine=&q=&include_voided=1&export=csv"""
    permission_classes = [IsAuthenticated, IsPharmacistManagerOrAdmin]

    @api
    def get(self, request):
        qs = ControlledDrugRegister.objects.select_related('patient', 'stay', 'given_by', 'witness', 'batch')
        if not is_group_admin_user(request.user):
            branch = get_user_branch_any(request.user)
            if branch is None:
                qs = qs.none()
            else:
                qs = qs.filter(branch=branch)
        d_from, d_to = _dt(request, 'from'), _dt(request, 'to')
        if d_from:
            qs = qs.filter(given_at__gte=d_from)
        if d_to:
            qs = qs.filter(given_at__lte=d_to)
        mid = request.query_params.get('medicine')
        if mid:
            if not str(mid).isdigit():
                raise ClinicalError('Invalid medicine id.')
            qs = qs.filter(medicine_id=mid)
        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(patient__first_name__icontains=q) | Q(patient__last_name__icontains=q)
                           | Q(patient__mrd_number__icontains=q) | Q(medicine_name__icontains=q))
        if request.query_params.get('include_voided') != '1':
            qs = qs.filter(voided=False)
        rows = list(qs.order_by('given_at', 'entry_id')[:2000])
        data = [register_dict(e) for e in rows]
        if request.query_params.get('export') == 'csv':
            import csv
            from django.http import HttpResponse
            resp = HttpResponse(content_type='text/csv')
            resp['Content-Disposition'] = 'attachment; filename="controlled_drug_register.csv"'
            w = csv.writer(resp)
            cols = ['entry_id', 'given_at', 'patient_name', 'patient_mrd', 'stay_number', 'medicine_name', 'batch_number',
                    'dose_quantity', 'given_by_name', 'witness_name', 'wastage_note', 'voided', 'void_reason']
            w.writerow(cols)
            for r in data:
                w.writerow([r[c] for c in cols])
            return resp
        totals = {}
        for r in data:
            if not r['voided']:
                totals[r['medicine_name']] = totals.get(r['medicine_name'], 0) + 1
        return Response({'count': len(data), 'results': data, 'doses_by_medicine': totals})


# ───────────────────────── chart summary + alerts ─────────────────────────

class ConsultationChartView(APIView):
    """GET consultations/<id>/chart/ — everything for the stay/OP chart in one call. Shared by doctor and nurse."""
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request, consultation_id):
        from doctor.serializers import safe_get_patient_mrd, safe_get_patient_name
        c = load_consultation(request, consultation_id)
        now = timezone.now()
        if c.status in ACTIVE_CONSULTATION_STATES:
            services.extend_tasks_for(consultation=c, now=now)
        t_from = _dt(request, 'from') or now - timedelta(hours=24)
        t_to = _dt(request, 'to') or now + timedelta(hours=settings.ORDER_TASK_HORIZON_HOURS)
        orders = list(Order.objects.filter(consultation=c).select_related('ordered_by', 'acknowledged_by', 'medicine', 'procedure__medicine'))
        avail = medicine_availability(drug_ids(orders))
        tasks = list(Task.objects.filter(order__consultation=c, due_at__gte=t_from, due_at__lte=t_to)
                     # Stage 8: cancelled tasks stay hidden, EXCEPT those cancelled by a discharge — they show the "patient discharged" note
                     .exclude(status=TaskStatus.CANCELLED, cancelled_by_discharge__isnull=True)
                     .select_related('order__consultation__patient', 'order__medicine', 'order__procedure__medicine').prefetch_related('completions__done_by'))
        stay = Stay.objects.filter(consultation=c, status=StayStatus.ACTIVE).first()
        for t in tasks:
            t.order._active_stay = stay
        safe = safety_map(tasks)
        allergies = list(PatientAllergy.objects.filter(patient=c.patient, status=AllergyStatus.ACTIVE).select_related('recorded_by', 'medicine'))
        vitals = list(VitalsReading.objects.filter(consultation=c).select_related('recorded_by')[:50])
        notes = list(ProgressNote.objects.filter(consultation=c).select_related('author')[:100])
        pend = Task.objects.filter(order__consultation=c, status=TaskStatus.PENDING)
        return Response({
            'consultation': {'consultation_id': c.pk, 'status': c.status, 'patient_name': safe_get_patient_name(c.patient),
                             'patient_mrd': safe_get_patient_mrd(c.patient), 'patient_age': c.patient.age, 'patient_gender': c.patient.gender},
            'stay': ({'stay_id': stay.pk, 'stay_number': stay.stay_number, 'stay_type': stay.stay_type, 'room_bed': stay.room_bed,
                      'started_at': stay.started_at} if stay else None),
            'orders': [order_dict(o, avail, [a for a in allergies]) for o in orders],
            'tasks': (prime_completion_locks(tasks, request.user), [task_dict(t, request.user, avail, now, safe) for t in sorted(tasks, key=lambda x: (x.due_at, x.task_id))])[1],
            'allergies': [allergy_dict(a) for a in allergies],
            'vitals': [vitals_dict(v) for v in vitals],
            'thresholds': resolve_thresholds(c),
            'notes': [note_dict(n) for n in notes],
            'instructions': instructions_for_consultation(c),   # Task 5
            'summary': {
                'active_orders': sum(1 for o in orders if o.status == OrderStatus.ACTIVE),
                'pending_tasks': pend.count(),
                'overdue_tasks': sum(1 for t in pend.filter(due_at__lt=now) if task_state(t, now) == 'OVERDUE'),
                'abnormal_vitals': sum(1 for v in vitals if v.abnormal),
                'needs_acknowledgement': sum(1 for o in orders if o.is_nurse_added and not o.acknowledged_at),
            },
        })


def _event_alert(e):
    return {'type': e.kind, 'severity': e.severity, 'consultation_id': e.consultation_id, 'order_id': e.order_id,
            'task_id': e.task_id, 'message': e.message, 'at': e.created_at, 'key': f"{e.kind}:{e.event_id}"}


_SEVERITY_RANK = {'danger': 0, 'warning': 1, 'info': 2}


def _sort_alerts(alerts):
    """Most severe first, then newest first. (Two stable passes: time descending, then severity ascending.)"""
    alerts.sort(key=lambda a: a['at'], reverse=True)
    alerts.sort(key=lambda a: _SEVERITY_RANK.get(a['severity'], 3))
    return alerts


class ExceptionReportView(APIView):
    """
    GET exception-report/?date=YYYY-MM-DD[&download=csv] — Stage 9 (H10). The manager's daily exception report for ONE branch:
    backdated entries, voids, refunds and cancellations, waivers, credit approvals, nurse-added procedures, allergy overrides and
    controlled-drug entries, with counts per category. Read-only; in-app only (D61). A group admin picks the branch with ?branch=<id>.
    """
    permission_classes = [IsAuthenticated, IsManagerOrAdmin]

    @api
    def get(self, request):
        from datetime import date as _date
        from django.http import HttpResponse
        from authentication.utils import get_user_branch_any, is_group_admin_user
        from clinical import exception_report as er
        raw = request.query_params.get('date')
        try:
            day = _date.fromisoformat(raw) if raw else timezone.localdate()
        except ValueError:
            raise ClinicalError('date must look like 2026-11-17.')
        if is_group_admin_user(request.user):
            from administration.models import Branch
            branch = Branch.objects.filter(pk=request.query_params.get('branch')).first() if request.query_params.get('branch') else None
        else:
            branch = get_user_branch_any(request.user)
        if branch is None:
            raise ClinicalError('Choose a branch.' if is_group_admin_user(request.user) else 'No branch is assigned to your account.')
        report = er.build(branch, day)
        if request.query_params.get('download') == 'csv':
            from administration.audit import log_audit
            log_audit(request.user, 'Clinical', 'EXPORT', None, label=f"Exception report {day.isoformat()} (CSV)", extra=f"{report['total']} row(s)", branch=branch)
            resp = HttpResponse(er.to_csv(report), content_type='text/csv; charset=utf-8')
            resp['Content-Disposition'] = f'attachment; filename="exception-report-{branch.pk}-{day.isoformat()}.csv"'
            return resp
        return Response(report)


class ConsultationVitalsTrendView(APIView):
    """GET consultations/<id>/vitals-trend/?hours= — per-sign series for the chart. Same access rules as the chart; no prices exist here."""
    permission_classes = [IsAuthenticated, IsAdminDoctorOrNurse]

    @api
    def get(self, request, consultation_id):
        from clinical import trends
        c = load_consultation(request, consultation_id)
        return Response(trends.build_trend(c, request.query_params.get('hours')))


class AlertsView(APIView):
    """In-app alerts (D61): overdue tasks, abnormal vitals, un-acknowledged nurse procedures,
    blocked doses, allergy/timing overrides and controlled-drug register entries."""
    permission_classes = [IsAuthenticated, IsClinicalAlertViewer]

    @api
    def get(self, request):
        role = _get_role(request.user)
        now = timezone.now()
        if role in ('pharmacist', 'manager'):
            branch = get_user_branch_any(request.user)
            if branch is None:
                return Response({'alerts': []})
            kinds = [SafetyEventKind.CONTROLLED_GIVEN, SafetyEventKind.CONTROLLED_VOIDED, SafetyEventKind.ALLERGY_BLOCKED,
                     SafetyEventKind.ALLERGY_OVERRIDE, SafetyEventKind.ALLERGY_OVERRIDE_USED,
                     SafetyEventKind.CHARGE_JOB_FAILED,          # Stage 5B (H7): the nightly nursing-charge job failed
                     SafetyEventKind.INTERIM_JOB_FAILED,         # Stage 6A (H7): the nightly interim-bill job failed
                     SafetyEventKind.RECON_MISMATCH,             # Stage 9 (H7): the nightly reconciliation found a mismatch
                     SafetyEventKind.RECON_JOB_FAILED]           # Stage 9 (H7): the nightly reconciliation could not run
            evs = SafetyEvent.objects.filter(branch=branch, kind__in=kinds, created_at__gte=now - timedelta(hours=24))[:50]
            out = [_event_alert(e) for e in evs]
            # D16: open stock shortages — the pharmacist is told while a flag is open
            for f in StockShortageFlag.objects.filter(branch=branch, status=ShortageStatus.OPEN).select_related('first_raised_by')[:50]:
                who = (f.first_raised_by.get_full_name() or f.first_raised_by.username) if f.first_raised_by else 'staff'
                out.append({'type': 'STOCK_SHORTAGE', 'severity': 'warning', 'consultation_id': None, 'order_id': None, 'task_id': None,
                            'message': f"Out of stock: {f.item_name} — needed {f.times_requested}× (first asked by {who})", 'at': f.last_raised_at,
                            'key': f"STOCK_SHORTAGE:{f.pk}:{int(f.last_raised_at.timestamp())}"})       # asked for again = a new key
            return Response({'alerts': _sort_alerts(out)})
        grace = timedelta(minutes=settings.NURSE_TASK_OVERDUE_GRACE_MINUTES)
        if role == 'nurse':
            branch = get_user_branch(request.user)
            if branch is None:
                return Response({'alerts': []})
            scope = Q(patient__branch=branch)
        else:
            from doctor.views import _get_role_extended
            _, is_guest, guest_id, profile_id = _get_role_extended(request.user)
            if is_guest and guest_id:
                scope = Q(guest_doctor_id=guest_id)
            elif profile_id:
                scope = Q(doctor_id=profile_id) | Q(doctor_user=request.user)
            else:
                return Response({'alerts': []})
        cons = Consultation.objects.filter(scope, status__in=ACTIVE_CONSULTATION_STATES)
        cids = list(cons.values_list('pk', flat=True))
        stays = _stay_map(cids)
        names = {c.pk: c for c in cons.select_related('patient')}
        from doctor.serializers import safe_get_patient_name

        def who(cid):
            s = stays.get(cid)
            return f"{safe_get_patient_name(names[cid].patient)}{' (' + s.stay_number + ')' if s else ''}"

        alerts = []
        # Overdue pending tasks. Stage 9: VITALS tasks are reported once per patient below (OVERDUE_VITALS), not once per task.
        if role == 'nurse':
            for t in (Task.objects.filter(order__consultation_id__in=cids, status=TaskStatus.PENDING, due_at__lt=now - grace)
                      .exclude(order__kind=OrderKind.VITALS).select_related('order').order_by('due_at')[:50]):
                alerts.append({'type': 'OVERDUE_TASK', 'severity': 'warning', 'consultation_id': t.order.consultation_id, 'task_id': t.pk,
                               'message': f"{who(t.order.consultation_id)}: {t.order.title} was due {timezone.localtime(t.due_at):%H:%M}", 'at': t.due_at,
                               'key': f"OVERDUE_TASK:{t.pk}"})
        # Stage 9: nurse AND doctor — vitals that should have been taken and were not, ONE alert per patient (the oldest missed one).
        overdue_vitals = {}
        for t in (Task.objects.filter(order__consultation_id__in=cids, order__kind=OrderKind.VITALS, status=TaskStatus.PENDING, due_at__lt=now - grace)
                  .select_related('order').order_by('due_at')[:200]):
            row = overdue_vitals.setdefault(t.order.consultation_id, {'first': t, 'n': 0})
            row['n'] += 1
        for cid, row in overdue_vitals.items():
            t, n = row['first'], row['n']
            alerts.append({'type': 'OVERDUE_VITALS', 'severity': 'warning', 'consultation_id': cid, 'task_id': t.pk,
                           'message': f"{who(cid)}: vitals due {timezone.localtime(t.due_at):%H:%M} not recorded" + (f" ({n} missed)" if n > 1 else ''),
                           'at': t.due_at, 'key': f"OVERDUE_VITALS:{cid}:{t.pk}"})
        # Stage 9: ONE abnormal-vitals alert per patient, from the LATEST reading only. A normal latest reading clears it.
        latest = {}
        for v in (VitalsReading.objects.filter(consultation_id__in=cids, recorded_at__gte=now - timedelta(hours=12))
                  .order_by('-recorded_at', '-reading_id')[:1000]):
            latest.setdefault(v.consultation_id, v)
        for cid, v in latest.items():
            if v.abnormal:
                alerts.append({'type': 'ABNORMAL_VITALS', 'severity': 'danger', 'consultation_id': cid,
                               'message': f"{who(cid)}: abnormal {', '.join(v.abnormal_fields)}", 'at': v.recorded_at,
                               'key': f"ABNORMAL_VITALS:{cid}:{v.reading_id}"})                     # a new reading = a new key
        if role == 'doctor':
            for o in Order.objects.filter(consultation_id__in=cids, is_nurse_added=True, acknowledged_at__isnull=True)[:50]:
                alerts.append({'type': 'NEEDS_ACK', 'severity': 'info', 'consultation_id': o.consultation_id, 'order_id': o.pk,
                               'message': f"{who(o.consultation_id)}: nurse added “{o.title}” — please acknowledge", 'at': o.created_at,
                               'key': f"NEEDS_ACK:{o.pk}"})
        kinds = [SafetyEventKind.ALLERGY_BLOCKED, SafetyEventKind.ALLERGY_OVERRIDE, SafetyEventKind.ALLERGY_OVERRIDE_USED]
        if role == 'nurse':
            kinds = [SafetyEventKind.ALLERGY_BLOCKED, SafetyEventKind.ALLERGY_OVERRIDE]
        for e in SafetyEvent.objects.filter(consultation_id__in=cids, kind__in=kinds, created_at__gte=now - timedelta(hours=12))[:50]:
            alerts.append(_event_alert(e))
        _sort_alerts(alerts)
        return Response({'alerts': alerts})


# ───────────────────────── Stage 4: supplies used, containers ─────────────────────────

class NurseSupplyUseView(APIView):
    """
    POST supplies/use/ {consultation, item_id, quantity, used_at?, order_id?, note?, client_key?}
    Deducts the item from central stock for THIS patient and (when the item is billable) adds a surgical line to the
    patient's treatment bill. The response carries NO prices (D7). A retried request with the same client_key returns
    the first result and changes nothing.
    """
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request):
        from pharmacist import bedside, deduction
        d = request.data
        result, created = deduction.run_with_deadlock_retry(lambda: bedside.use_supply(
            request.user, d.get('consultation'), d.get('item_id'), d.get('quantity'), d.get('used_at'),
            d.get('order_id'), d.get('client_key'), d.get('note', '')))
        return Response(result, status=http.HTTP_201_CREATED if created else http.HTTP_200_OK)


def _container_dict(c):
    return {'container_id': c.container_id, 'consultation': c.consultation_id, 'medicine_id': c.medicine_id,
            'medicine_name': c.medicine.name, 'status': c.status, 'opened_at': c.opened_at.isoformat(),
            'finished_at': c.finished_at.isoformat() if c.finished_at else None, 'close_reason': c.close_reason}


class NurseContainerListView(APIView):
    """GET containers/?consultation=<id> — the bottles/tubes opened for this patient (no prices)."""
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def get(self, request):
        from pharmacist.models import PatientContainer
        consultation = load_consultation(request, request.query_params.get('consultation'))
        rows = PatientContainer.objects.select_related('medicine').filter(consultation=consultation).exclude(status='VOIDED')
        return Response({'results': [_container_dict(c) for c in rows]})


class NurseContainerFinishView(APIView):
    """POST containers/<id>/finish/ — the nurse marks the bottle/tube Finished; the next dose opens (and bills) a new one."""
    permission_classes = [IsAuthenticated, IsNurse]

    @api
    def post(self, request, container_id):
        from django.db import transaction
        from pharmacist import bedside
        with transaction.atomic():
            c = bedside.finish_container(request.user, container_id)
        c.refresh_from_db()
        return Response(_container_dict(c))


class MedicineBatchListView(APIView):
    """GET medicines/<id>/batches/ — the batches of one medicine the nurse may pick from when giving it (an injection, say).
    Usable stock only (active, not expired, something free), oldest expiry first. Availability only: no price field (R7)."""
    permission_classes = [IsAuthenticated, IsDoctorOrNurse]

    @api
    def get(self, request, medicine_id):
        from django.db.models import F, Q
        from pharmacist.models import Medicine, MedicineBatch
        branch = get_user_branch_any(request.user)
        if branch is None:
            raise ClinicalError("You are not attached to a branch.", 'forbidden', 403)
        med = Medicine.objects.filter(pk=medicine_id, branch=branch).first()
        if med is None:
            raise ClinicalError("Medicine not found.", 'not_found', 404)
        today = timezone.localdate()
        qs = (MedicineBatch.objects.filter(medicine=med, status='ACTIVE', quantity__gt=F('allocated_quantity'))
              .filter(Q(expiry_date__isnull=True) | Q(expiry_date__gt=today))
              .order_by(F('expiry_date').asc(nulls_last=True), 'batch_id'))
        rows = [{'batch_id': b.batch_id, 'batch_number': b.batch_number,
                 'expiry_date': b.expiry_date.isoformat() if b.expiry_date else None,
                 'available_quantity': b.quantity - b.allocated_quantity} for b in qs]
        return Response({'medicine_id': med.pk, 'name': med.name, 'batches': rows})
