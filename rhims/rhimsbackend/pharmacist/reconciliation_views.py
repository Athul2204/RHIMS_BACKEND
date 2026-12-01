# pharmacist/reconciliation_views.py — Stage 9: read the latest/history of reconciliation runs, and run one now.
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from clinical.permissions import IsPharmacistManagerOrAdmin
from pharmacist import reconciliation as rec
from pharmacist.models import ReconciliationRun
from authentication.utils import get_user_branch_any, is_group_admin_user
from pharmacist.bedside_views import api


def _branch(request):
    """The user's branch. A group admin (no single branch) may pick one with ?branch=<id> / body {branch}."""
    if is_group_admin_user(request.user):
        from administration.models import Branch
        raw = request.query_params.get('branch') or (request.data.get('branch') if hasattr(request.data, 'get') else None)
        return Branch.objects.filter(pk=raw).first() if raw else None
    return get_user_branch_any(request.user)


class ReconciliationLatestView(APIView):
    """GET reconciliation/ — the newest run per kind for the user's branch, plus when the nightly job last ran."""
    permission_classes = [IsAuthenticated, IsPharmacistManagerOrAdmin]

    @api
    def get(self, request):
        branch = _branch(request)
        if branch is None:
            return Response({'kinds': {k: None for k in rec.KINDS}, 'last_scheduled_run_at': None})
        runs = rec.latest(branch)
        last = rec.last_scheduled_run_at(branch)
        return Response({'kinds': {k: (rec.run_dict(r) if r else None) for k, r in runs.items()},
                         'last_scheduled_run_at': last.isoformat() if last else None})


class ReconciliationHistoryView(APIView):
    """GET reconciliation/history/?kind=&limit= — newest first, no problem lists (open a run's kind for those)."""
    permission_classes = [IsAuthenticated, IsPharmacistManagerOrAdmin]

    @api
    def get(self, request):
        branch = _branch(request)
        if branch is None:
            return Response({'results': []})
        qs = ReconciliationRun.objects.filter(branch=branch).select_related('run_by')
        kind = request.query_params.get('kind')
        if kind in rec.KINDS:
            qs = qs.filter(kind=kind)
        try:
            limit = max(1, min(int(request.query_params.get('limit', 30)), 100))
        except (TypeError, ValueError):
            limit = 30
        return Response({'results': [rec.run_dict(r, with_problems=False) for r in qs[:limit]]})


class ReconciliationRunNowView(APIView):
    """POST reconciliation/run-now/ {kind?} — run one kind (or all three) for the user's branch now. Records a MANUAL run."""
    permission_classes = [IsAuthenticated, IsPharmacistManagerOrAdmin]

    @api
    def post(self, request):
        branch = _branch(request)
        if branch is None:
            return Response({'error': 'No branch is assigned to your account.'}, status=400)
        kind = request.data.get('kind')
        if kind not in (None, '') and kind not in rec.KINDS:
            return Response({'error': 'Unknown kind.'}, status=400)
        kinds = (kind,) if kind else rec.KINDS
        runs = rec.run_branch(branch, user=request.user, trigger='MANUAL', kinds=kinds)
        return Response({'kinds': {r.kind: rec.run_dict(r) for r in runs}}, status=201)
