# clinical/service_charges.py
"""
Stage 5B — doctor-visit and nursing charges reported by the nursing module (D54, D56).

* Tariffs are set by the admin per branch (doctor-visit fee per doctor with a branch default, daily nursing
  charge per stay type, optional extra nursing services). Each tariff has a GST % (default 0).
* Nurses log doctor visits and extra services; the nightly job adds ONE daily nursing line per consultation
  per day (the nurse can confirm, adjust or void it).
* Every line SNAPSHOTS price + GST when it is created. Nothing here is ever added to an interim/treatment bill:
  lines stay HELD on the stay account (`billed_ref IS NULL`) until Stage 6A pulls them onto the DISCHARGE bill with
  `mark_billed()`. A billed line is locked (R10).
* Corrections are voids with a reason (R9/D15/D69): a nurse voids her own entry (or the auto daily line, any nurse
  of the branch) until it is billed; the pharmacist may void any entry. Every change writes an AuditLog entry (R8).
* Nothing a nurse receives from this module contains a money value (R7) — see `visit_dict` / `nursing_dict`.

Views stay thin; every rule is enforced HERE so it holds server-side whatever the client sends.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Min
from django.utils import timezone

from authentication.permissions import _get_role
from authentication.utils import (
    get_manager_accessible_branches, get_user_branch, get_user_branch_any, is_group_admin_user,
)
from clinical import safety
from clinical.models import (
    ChargeJobRun, DoctorVisitChargeSetting, DoctorVisitLog, DoctorVisitTariff, NursingChargeLog, NursingService, NursingTariff,
    SafetyEvent, SafetyEventKind, ServiceKind,
)
from clinical.services import ClinicalError, _audit, _name, _now, _parse_dt, _text, active_stay_for
from doctor.models import Stay, StayStatus, StayType
from pharmacist.pricing import PricingError, money

JOB_NAME = 'daily_nursing'
MAX_QTY = Decimal('100')
MAX_DAILY_ADJUST = Decimal('5')
FUTURE_GRACE = timedelta(minutes=5)
MONEY_CAP = Decimal('1000000')

PRICE_ROLES = ('doctor', 'pharmacist', 'receptionist', 'manager', 'admin')     # nurses are deliberately absent (R7)
VIEW_ROLES = PRICE_ROLES + ('nurse',)


# ───────────────────────── money ─────────────────────────

def _money(value, field):
    try:
        return money(value, field)
    except PricingError as exc:
        raise ClinicalError(str(exc))


def _gst(value):
    g = _money(value if value not in (None, '') else 0, 'gst_percentage')
    if not (Decimal('0') <= g <= Decimal('100')):
        raise ClinicalError("GST percentage must be between 0 and 100.")
    return g


def _price(value, field):
    p = _money(value, field)
    if p < 0 or p > MONEY_CAP:
        raise ClinicalError(f"{field} must be between 0 and {MONEY_CAP}.")
    return p


def price_line(unit_price, quantity, gst_percentage):
    """Single place that prices one line: item_total EXCLUDES GST, GST is computed separately (R5)."""
    amount = money(Decimal(unit_price) * Decimal(quantity), 'amount')
    gst_amount = money(amount * Decimal(gst_percentage) / Decimal('100'), 'gst_amount')
    return amount, gst_amount, amount + gst_amount


# ───────────────────────── access ─────────────────────────

def stay_for_user(user, stay_id):
    """The stay if `user` may see it (branch / ownership scoping on every read), else a 404."""
    stay = (Stay.objects.select_related('branch', 'consultation__patient').filter(pk=stay_id).first()
            if str(stay_id).isdigit() else None)
    if stay is None or not _can_see_stay(user, stay):
        raise ClinicalError("Stay not found.", 'not_found', 404)
    return stay


def _can_see_stay(user, stay):
    role = _get_role(user)
    if role not in VIEW_ROLES:
        return False
    if is_group_admin_user(user):
        return True
    if role == 'doctor':
        from doctor.views import _can_access_consultation
        return bool(_can_access_consultation(user, stay.consultation))
    if role == 'manager':
        allowed = {b.pk for b in get_manager_accessible_branches(user)}
        own = get_user_branch_any(user)
        if own:
            allowed.add(own.pk)
        return stay.branch_id in allowed
    branch = get_user_branch_any(user)
    return branch is not None and branch.pk == stay.branch_id


def _own_branch_or_404(user, branch_id):
    if is_group_admin_user(user):
        return
    branch = get_user_branch_any(user)
    if branch is None or branch.pk != branch_id:
        raise ClinicalError("Entry not found.", 'not_found', 404)


def _chain_start(consultation):
    """When the stay account of this consultation began (Observation -> IP keeps the same account)."""
    return Stay.objects.filter(consultation=consultation).aggregate(m=Min('started_at'))['m']


def _active_stay_or_error(consultation):
    stay = active_stay_for(consultation)
    if stay is None:
        raise ClinicalError("Doctor-visit and nursing charges are recorded only for a patient under observation or admitted.",
                            'no_active_stay', 409)
    return stay


# ───────────────────────── tariff lookup ─────────────────────────

def doctor_visit_fee(branch, doctor=None):
    """Doctor's own fee, else the branch default (D54). Returns (tariff, source). No tariff -> 409."""
    base = DoctorVisitTariff.objects.filter(branch=branch, is_active=True)
    if doctor is not None:
        t = base.filter(doctor=doctor).first()
        if t:
            return t, 'DOCTOR'
    t = base.filter(doctor__isnull=True).first()
    if t:
        return t, 'BRANCH_DEFAULT'
    raise ClinicalError("No doctor-visit fee is set for this doctor or for the branch. Please ask the admin to set the tariff.",
                        'no_tariff', 409)


def visit_charge_enabled(branch, doctor=None, guest=None):
    """CR-1 / D54a: has the admin switched visit charging ON for this doctor (or guest doctor)? No row = OFF."""
    return DoctorVisitChargeSetting.objects.filter(
        branch=branch, doctor_key=(doctor.pk if doctor else 0), guest_key=(guest.pk if guest else 0),
        visit_charge_enabled=True).exists()


def daily_nursing_tariff(branch, stay_type):
    return NursingTariff.objects.filter(branch=branch, stay_type=stay_type, is_active=True).first()


# ───────────────────────── nurse: doctor visits ─────────────────────────

def _resolve_doctor(stay, data):
    from administration.models import GuestDoctorProfile
    from doctor.models import DoctorProfile
    if data.get('guest_doctor') not in (None, ''):
        g = GuestDoctorProfile.objects.filter(pk=data['guest_doctor'], is_active=True).first() if str(data['guest_doctor']).isdigit() else None
        if g is None or (g.branch_id and g.branch_id != stay.branch_id):
            raise ClinicalError("Choose a doctor from the list.")
        return None, g, g.full_name.strip()
    if data.get('doctor') in (None, ''):
        raise ClinicalError("Choose the doctor who visited.")
    d = (DoctorProfile.objects.select_related('staff__user').filter(pk=data['doctor'], staff__branch_id=stay.branch_id).first()
         if str(data['doctor']).isdigit() else None)
    if d is None:
        raise ClinicalError("Choose a doctor from the list.")
    return d, None, f"Dr. {d.staff.user.get_full_name() or d.staff.user.username}".strip()


def doctor_choices(consultation):
    """Doctors a nurse may pick for a visit (names only, no fees). The treating doctor comes first."""
    from administration.models import GuestDoctorProfile
    from doctor.models import DoctorProfile
    branch_id = consultation.patient.branch_id
    out = []
    for d in DoctorProfile.objects.select_related('staff__user').filter(staff__branch_id=branch_id, staff__is_active=True):
        out.append({'type': 'doctor', 'id': d.pk, 'name': f"Dr. {d.staff.user.get_full_name() or d.staff.user.username}".strip(),
                    'is_treating': d.pk == consultation.doctor_id})
    from django.db.models import Q
    for g in GuestDoctorProfile.objects.filter(Q(branch_id=branch_id) | Q(branch__isnull=True), is_active=True):
        out.append({'type': 'guest', 'id': g.pk, 'name': g.full_name.strip(), 'is_treating': g.pk == consultation.guest_doctor_id})
    out.sort(key=lambda r: (not r['is_treating'], r['name'].lower()))
    return out


@transaction.atomic
def log_doctor_visit(user, consultation, data):
    """A nurse logs that a doctor visited the patient. Returns (visit, created). Idempotent on client_key."""
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can log a doctor visit.", 'forbidden', 403)
    key = _text(data.get('client_key'), 'client_key', 64) or None
    if key:
        prior = DoctorVisitLog.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    from doctor.models import Consultation
    consultation = Consultation.objects.select_for_update().select_related('patient').get(pk=consultation.pk)
    stay = _active_stay_or_error(consultation)
    doctor, guest, doctor_name = _resolve_doctor(stay, data)
    now = _now()
    visited_at = _parse_dt(data.get('visited_at'), 'visited_at') or now
    if visited_at > now + FUTURE_GRACE:
        raise ClinicalError("The visit time cannot be in the future.")
    if visited_at < _chain_start(consultation):
        raise ClinicalError("The visit time is before this stay started.")
    # CR-1 / D54a: the visit is ALWAYS recorded; a charge exists only if the admin enabled this doctor, decided right now
    # and snapshotted on the row. The branch-default fee is a fallback for ENABLED doctors only.
    charged = visit_charge_enabled(stay.branch, doctor, guest)
    if charged:
        tariff, source = doctor_visit_fee(stay.branch, doctor)
        amount, gst_amount, total = price_line(tariff.fee, 1, tariff.gst_percentage)
        gst_pct = tariff.gst_percentage
    else:
        source, amount, gst_amount, total, gst_pct = 'NOT_CHARGED', Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), Decimal('0')
    visit = DoctorVisitLog.objects.create(
        branch=stay.branch, stay=stay, consultation=consultation, recorded_by=user, doctor=doctor, guest_doctor=guest,
        doctor_name=doctor_name, visited_at=visited_at, note=_text(data.get('note'), 'note', 500),
        tariff_source=source, is_charged=charged, amount=amount, gst_percentage=gst_pct, gst_amount=gst_amount,
        line_total=total, client_key=key)
    when = timezone.localtime(visited_at)
    if charged:
        detail = (f"stay {stay.stay_number}; visited {when:%Y-%m-%d %H:%M}; fee ₹{amount} + GST ₹{gst_amount} "
                  f"({source.lower().replace('_', ' ')}); held for the discharge bill")
    else:
        detail = f"stay {stay.stay_number}; visited {when:%Y-%m-%d %H:%M}; visit recorded, no charge (visit charging is off for this doctor)"
    _audit(user, 'CREATE', visit, f"Doctor visit #{visit.pk}: {doctor_name}", detail, stay.branch)
    return visit, True


# ───────────────────────── nurse: nursing services, daily line ─────────────────────────

def service_choices(branch_id):
    """Extra services a nurse may pick (names only, no prices)."""
    return [{'id': s.pk, 'name': s.name} for s in NursingService.objects.filter(branch_id=branch_id, is_active=True)]


@transaction.atomic
def add_nursing_service(user, consultation, data):
    """A nurse adds an extra nursing service from the tariff list. Returns (entry, created)."""
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can add a nursing service.", 'forbidden', 403)
    key = _text(data.get('client_key'), 'client_key', 64) or None
    if key:
        prior = NursingChargeLog.objects.filter(client_key=key).first()
        if prior:
            return prior, False
    from doctor.models import Consultation
    consultation = Consultation.objects.select_for_update().select_related('patient').get(pk=consultation.pk)
    stay = _active_stay_or_error(consultation)
    service = (NursingService.objects.filter(pk=data.get('service'), branch_id=stay.branch_id, is_active=True).first()
               if str(data.get('service') or '').isdigit() else None)
    if service is None:
        raise ClinicalError("Choose a nursing service from the list.")
    qty = _quantity(data.get('quantity', 1), MAX_QTY)
    today = timezone.localdate()
    when = data.get('service_date')
    if when in (None, ''):
        when = today
    else:
        from django.utils.dateparse import parse_date
        when = parse_date(str(when))
        if when is None:
            raise ClinicalError("service_date is not a valid date.")
    if when > today:
        raise ClinicalError("The service date cannot be in the future.")
    if when < timezone.localtime(_chain_start(consultation)).date():
        raise ClinicalError("The service date is before this stay started.")
    amount, gst_amount, total = price_line(service.price, qty, service.gst_percentage)
    entry = NursingChargeLog.objects.create(
        branch=stay.branch, stay=stay, consultation=consultation, recorded_by=user, kind=ServiceKind.SERVICE,
        service=service, description=service.name, quantity=qty, unit_price=service.price, charge_date=when,
        amount=amount, gst_percentage=service.gst_percentage, gst_amount=gst_amount, line_total=total, client_key=key)
    _audit(user, 'CREATE', entry, f"Nursing service #{entry.pk}: {service.name}",
           f"stay {stay.stay_number}; qty {qty}; ₹{amount} + GST ₹{gst_amount}; held for the discharge bill", stay.branch)
    return entry, True


def _quantity(value, cap):
    try:
        q = Decimal(str(value))
    except Exception:
        raise ClinicalError("quantity must be a number.")
    q = q.quantize(Decimal('0.01'))
    if q <= 0 or q > cap:
        raise ClinicalError(f"quantity must be greater than 0 and at most {cap}.")
    return q


def ensure_daily_lines(stay, upto=None):
    """
    Make sure the stay's consultation has ONE daily nursing line for every day from the stay start through `upto`
    (default today). Idempotent: a day that already has a line — even a voided one — is never created again.
    Returns (created_count, skipped_for_missing_tariff).
    """
    today = upto or timezone.localdate()
    tariff = daily_nursing_tariff(stay.branch, stay.stay_type)
    if tariff is None:
        return 0, True
    cid = stay.consultation_id
    have = set(NursingChargeLog.objects.filter(consultation_id=cid, kind=ServiceKind.DAILY).values_list('daily_key', flat=True))
    created, day = 0, timezone.localtime(stay.started_at).date()
    amount, gst_amount, total = price_line(tariff.daily_charge, 1, tariff.gst_percentage)
    while day <= today:
        dkey = f"{cid}:{day.isoformat()}"
        if dkey not in have:
            try:
                with transaction.atomic():
                    entry = NursingChargeLog.objects.create(
                        branch=stay.branch, stay=stay, consultation_id=cid, recorded_by=None, kind=ServiceKind.DAILY,
                        description='Daily nursing care', quantity=Decimal('1.00'), unit_price=tariff.daily_charge,
                        charge_date=day, auto_generated=True, daily_key=dkey, amount=amount,
                        gst_percentage=tariff.gst_percentage, gst_amount=gst_amount, line_total=total)
                created += 1
                _audit(None, 'CREATE', entry, f"Daily nursing line #{entry.pk} ({day})",
                       f"stay {stay.stay_number}; auto-generated; ₹{amount} + GST ₹{gst_amount}; awaiting nurse confirmation",
                       stay.branch)
            except IntegrityError:           # another run created it first — fine
                pass
        day += timedelta(days=1)
    return created, False


def _locked_row(model, entry_id):
    row = model.objects.select_for_update().select_related('recorded_by', 'branch').filter(pk=entry_id).first()
    if row is None:
        raise ClinicalError("Entry not found.", 'not_found', 404)
    return row


def _nurse_daily_line(user, entry_id):
    if _get_role(user) != 'nurse':
        raise ClinicalError("Only a nurse can do this.", 'forbidden', 403)
    row = _locked_row(NursingChargeLog, entry_id)
    _own_branch_or_404(user, row.branch_id)
    if row.kind != ServiceKind.DAILY:
        raise ClinicalError("Only the daily nursing line can be confirmed or adjusted.")
    if row.voided:
        raise ClinicalError("This entry has been voided.")
    if row.billed_ref is not None:
        raise ClinicalError("This entry is on a bill and is locked.", 'locked', 409)
    return row


@transaction.atomic
def confirm_daily_line(user, entry_id):
    row = _nurse_daily_line(user, entry_id)
    if row.confirmed_at:
        return row
    row.confirmed_by, row.confirmed_at = user, _now()
    row.save(update_fields=['confirmed_by', 'confirmed_at'])
    _audit(user, 'UPDATE', row, f"Daily nursing line #{row.pk} confirmed", f"for {row.charge_date}", row.branch)
    return row


@transaction.atomic
def adjust_daily_line(user, entry_id, quantity, reason):
    """The nurse changes the day count of an auto-generated line (e.g. half a day). Price snapshot is kept."""
    row = _nurse_daily_line(user, entry_id)
    reason = _text(reason, 'reason', 300, required=True)
    qty = _quantity(quantity, MAX_DAILY_ADJUST)
    before = f"qty {row.quantity}, ₹{row.amount} + GST ₹{row.gst_amount}"
    row.amount, row.gst_amount, row.line_total = price_line(row.unit_price, qty, row.gst_percentage)
    row.quantity, row.adjusted, row.adjust_reason = qty, True, reason
    row.confirmed_by, row.confirmed_at = user, _now()
    row.save()
    _audit(user, 'UPDATE', row, f"Daily nursing line #{row.pk} adjusted",
           f"for {row.charge_date}; before: {before}; after: qty {qty}, ₹{row.amount} + GST ₹{row.gst_amount}; reason: {reason}", row.branch)
    return row


# ───────────────────────── void (R9, D15, D69) ─────────────────────────

@transaction.atomic
def void_entry(user, kind, entry_id, reason):
    """
    Void a doctor-visit ('visit') or nursing ('nursing') line with a mandatory reason. The row is kept.
      nurse       her own entry, or the auto-generated daily line (any nurse of the branch), until it is billed
      pharmacist  any entry of the branch (the audit entry names both people when it is someone else's)
    """
    model = {'visit': DoctorVisitLog, 'nursing': NursingChargeLog}.get(kind)
    if model is None:
        raise ClinicalError("Entry not found.", 'not_found', 404)
    role = _get_role(user)
    if role not in ('nurse', 'pharmacist'):
        raise ClinicalError("Only a nurse (own entries) or the pharmacist can void this.", 'forbidden', 403)
    row = _locked_row(model, entry_id)
    _own_branch_or_404(user, row.branch_id)
    reason = _text(reason, 'reason', 300, required=True)
    if role == 'nurse':
        own = row.recorded_by_id == user.pk
        daily = kind == 'nursing' and row.auto_generated
        if not (own or daily):
            raise ClinicalError("You can only undo your own entries.", 'forbidden', 403)
    if row.voided:
        raise ClinicalError("This entry is already voided.")
    if row.billed_ref is not None:
        raise ClinicalError("This entry is on a bill and is locked.", 'locked', 409)
    row.voided, row.void_reason, row.voided_by, row.voided_at = True, reason, user, _now()
    row.save(update_fields=['voided', 'void_reason', 'voided_by', 'voided_at'])
    what = row.doctor_name if kind == 'visit' else row.description
    original = _name(row.recorded_by) or ('system (auto-generated)' if kind == 'nursing' and row.auto_generated else 'unknown')
    _audit(user, 'UPDATE', row, f"{'Doctor visit' if kind == 'visit' else 'Nursing line'} #{row.pk} voided",
           f"{what}; was ₹{row.amount} + GST ₹{row.gst_amount}; original entry by {original}; voided by {_name(user)} ({role}); reason: {reason}",
           row.branch)
    return row


# ───────────────────────── held charges: what Stage 6A reads ─────────────────────────

def held_visits(consultation_id):
    # CR-1 / D54a: only CHARGED visits are charges. Everything that reads the held list (held totals, 6A balance and
    # clearance preview, the discharge bill, mark_billed) therefore ignores uncharged visits without any other change.
    return DoctorVisitLog.objects.filter(consultation_id=consultation_id, voided=False, billed_ref__isnull=True, is_charged=True)


def held_nursing(consultation_id):
    return NursingChargeLog.objects.filter(consultation_id=consultation_id, voided=False, billed_ref__isnull=True)


def _sum(rows):
    amount = sum((r.amount for r in rows), Decimal('0'))
    gst = sum((r.gst_amount for r in rows), Decimal('0'))
    return {'count': len(rows), 'amount': amount, 'gst': gst, 'total': amount + gst}


def held_totals(consultation_id):
    """H4 / H2: the 'held charges not yet billed' of a stay account, as separate Doctor-visits and Nursing sections."""
    v, n = _sum(list(held_visits(consultation_id))), _sum(list(held_nursing(consultation_id)))
    return {'doctor_visits': v, 'nursing': n, 'grand_total': v['total'] + n['total']}


def held_totals_bulk(consultation_ids):
    """Stage 9: held_totals() for many stays in TWO queries (not two per stay). Same filters, same output per consultation."""
    from collections import defaultdict
    ids = list(consultation_ids)
    visits, nursing = defaultdict(list), defaultdict(list)
    if ids:
        for r in DoctorVisitLog.objects.filter(consultation_id__in=ids, voided=False, billed_ref__isnull=True, is_charged=True):
            visits[r.consultation_id].append(r)
        for r in NursingChargeLog.objects.filter(consultation_id__in=ids, voided=False, billed_ref__isnull=True):
            nursing[r.consultation_id].append(r)
    out = {}
    for cid in ids:
        v, n = _sum(visits[cid]), _sum(nursing[cid])
        out[cid] = {'doctor_visits': v, 'nursing': n, 'grand_total': v['total'] + n['total']}
    return out


@transaction.atomic
def mark_billed(consultation_id, bill_ref, user=None, now=None):
    """
    Stage 6A calls this when it pulls the held lines onto the DISCHARGE bill. Locks them (R10).
    Returns (visit_count, nursing_count). Lines already billed are not touched, so a retry is safe.
    """
    now = now or _now()
    visits = list(held_visits(consultation_id).select_for_update())
    nursing = list(held_nursing(consultation_id).select_for_update())
    for r in visits + nursing:
        r.billed_ref, r.billed_at = bill_ref, now
        r.save(update_fields=['billed_ref', 'billed_at'])
    if visits or nursing:
        stay = Stay.objects.filter(consultation_id=consultation_id).order_by('-stay_id').first()
        _audit(user, 'UPDATE', stay, f"Held service charges moved to bill #{bill_ref}",
               f"{len(visits)} doctor visit(s), {len(nursing)} nursing line(s)", stay.branch if stay else None)
    return len(visits), len(nursing)


# ───────────────────────── nightly job (D26, H7) ─────────────────────────

def run_daily_nursing_job(now=None):
    """
    Add the daily nursing lines for every ACTIVE stay, catching up every day missed since the last run. Idempotent.
    A stay that fails raises an in-app alert (pharmacist/manager) and does not stop the others.
    Returns {'stays', 'created', 'no_tariff', 'failed', 'status'}.
    """
    now = now or _now()
    today = timezone.localdate(now)
    stays = failed = created = no_tariff = 0
    for stay in Stay.objects.filter(status=StayStatus.ACTIVE).select_related('branch', 'consultation'):
        stays += 1
        try:
            with transaction.atomic():
                c, skipped = ensure_daily_lines(stay, today)
            created += c
            no_tariff += 1 if skipped else 0
        except Exception as exc:        # noqa: BLE001 — one bad stay must not stop the rest
            failed += 1
            _raise_job_alert(stay, exc, now)
    status = 'FAILED' if failed else 'OK'
    summary = f"{stays} active stay(s); {created} daily line(s) created; {no_tariff} without a nursing tariff; {failed} failed."
    run, _ = ChargeJobRun.objects.get_or_create(job=JOB_NAME)
    run.last_run_at, run.last_status, run.last_summary = now, status, summary[:500]
    if not failed:
        run.last_success_at = now
    run.save()
    return {'stays': stays, 'created': created, 'no_tariff': no_tariff, 'failed': failed, 'status': status, 'summary': summary}


def record_job_failure(message, now=None):
    """Used by the management command when the job itself cannot run at all."""
    now = now or _now()
    run, _ = ChargeJobRun.objects.get_or_create(job=JOB_NAME)
    run.last_run_at, run.last_status, run.last_summary = now, 'FAILED', message[:500]
    run.save()


def _raise_job_alert(stay, exc, now):
    since = now - timedelta(hours=6)
    if SafetyEvent.objects.filter(kind=SafetyEventKind.CHARGE_JOB_FAILED, consultation=stay.consultation, created_at__gte=since).exists():
        return
    try:
        safety.record_event(stay.branch, SafetyEventKind.CHARGE_JOB_FAILED,
                            f"Daily nursing charge could not be added for {stay.stay_number}: {type(exc).__name__}. "
                            f"Check the nightly job.", 'danger', stay.consultation)
    except Exception:                    # noqa: BLE001 — alerting must never break the job
        pass


def job_status():
    run = ChargeJobRun.objects.filter(job=JOB_NAME).first()
    if not run:
        return {'last_run_at': None, 'last_success_at': None, 'status': 'NEVER_RUN', 'summary': ''}
    return {'last_run_at': run.last_run_at, 'last_success_at': run.last_success_at, 'status': run.last_status, 'summary': run.last_summary}


# ───────────────────────── tariffs (admin, per branch) ─────────────────────────

def _tariff_audit(user, action, obj, label, extra):
    _audit(user, action, obj, label, extra, obj.branch)


def _snap(**kw):
    return ', '.join(f"{k} {v}" for k, v in kw.items())


@transaction.atomic
def save_visit_tariff(user, branch, data, instance=None):
    from doctor.models import DoctorProfile
    if instance is None:
        doctor = None
        if data.get('doctor') not in (None, ''):
            doctor = (DoctorProfile.objects.filter(pk=data['doctor'], staff__branch=branch).first()
                      if str(data['doctor']).isdigit() else None)
            if doctor is None:
                raise ClinicalError("Choose a doctor of this branch, or leave it empty for the branch default fee.")
        if DoctorVisitTariff.objects.filter(branch=branch, doctor_key=(doctor.pk if doctor else 0)).exists():
            raise ClinicalError("A fee for this doctor (or the branch default) already exists. Edit it instead.", 'duplicate', 409)
        instance = DoctorVisitTariff(branch=branch, doctor=doctor)
        before = ''
    else:
        before = _snap(fee=instance.fee, gst=instance.gst_percentage, active=instance.is_active)
    if 'fee' in data or instance.pk is None:
        instance.fee = _price(data.get('fee'), 'fee')
    if 'gst_percentage' in data or instance.pk is None:
        instance.gst_percentage = _gst(data.get('gst_percentage'))
    if 'is_active' in data:
        instance.is_active = bool(data['is_active'])
    created = instance.pk is None
    instance.save()
    who = f"Dr. {instance.doctor.staff.user.get_full_name()}" if instance.doctor_id else 'branch default'
    _tariff_audit(user, 'CREATE' if created else 'UPDATE', instance, f"Doctor-visit tariff ({who})",
                  f"after: {_snap(fee=instance.fee, gst=instance.gst_percentage, active=instance.is_active)}" + (f"; before: {before}" if before else ''))
    return instance


# ── CR-1 / D54a: which doctors are charged for visits (admin only) ──

def visit_charging_list(branch):
    """Every active doctor and guest doctor of the branch with the switch and the fee that WOULD apply when it is ON."""
    from django.db.models import Q
    from administration.models import GuestDoctorProfile
    from doctor.models import DoctorProfile
    on = {(r.doctor_key, r.guest_key) for r in DoctorVisitChargeSetting.objects.filter(branch=branch, visit_charge_enabled=True)}
    own = {t.doctor_id: t for t in DoctorVisitTariff.objects.filter(branch=branch, is_active=True, doctor__isnull=False)}
    default = DoctorVisitTariff.objects.filter(branch=branch, is_active=True, doctor__isnull=True).first()

    def fee_of(did):
        t = own.get(did) or default
        return (str(t.fee), 'DOCTOR' if did in own else 'BRANCH_DEFAULT') if t else (None, 'NONE')

    rows = []
    for d in DoctorProfile.objects.select_related('staff__user').filter(staff__branch=branch, staff__is_active=True):
        fee, src = fee_of(d.pk)
        rows.append({'type': 'doctor', 'id': d.pk, 'name': f"Dr. {d.staff.user.get_full_name() or d.staff.user.username}".strip(),
                     'visit_charge_enabled': (d.pk, 0) in on, 'fee': fee, 'fee_source': src})
    for g in GuestDoctorProfile.objects.filter(Q(branch=branch) | Q(branch__isnull=True), is_active=True):
        rows.append({'type': 'guest', 'id': g.pk, 'name': g.full_name.strip(), 'visit_charge_enabled': (0, g.pk) in on,
                     'fee': default and str(default.fee), 'fee_source': 'BRANCH_DEFAULT' if default else 'NONE'})
    rows.sort(key=lambda r: (r['type'], r['name'].lower()))
    return rows


@transaction.atomic
def set_visit_charging(user, branch, data):
    """Turn visit charging ON/OFF for one doctor or guest doctor. Audited with old and new value. Never touches logged visits."""
    from administration.models import GuestDoctorProfile
    from doctor.models import DoctorProfile
    enabled = data.get('enabled')
    if isinstance(enabled, str):
        enabled = {'true': True, 'false': False}.get(enabled.strip().lower())
    if not isinstance(enabled, bool):
        raise ClinicalError("enabled must be true or false.")
    has_doc, has_guest = data.get('doctor') not in (None, ''), data.get('guest_doctor') not in (None, '')
    if has_doc == has_guest:
        raise ClinicalError("Choose exactly one doctor or guest doctor.")
    doctor = guest = None
    if has_doc:
        doctor = (DoctorProfile.objects.select_related('staff__user').filter(pk=data['doctor'], staff__branch=branch).first()
                  if str(data['doctor']).isdigit() else None)
        if doctor is None:
            raise ClinicalError("Choose a doctor of this branch.")
        name = f"Dr. {doctor.staff.user.get_full_name() or doctor.staff.user.username}".strip()
    else:
        from django.db.models import Q
        guest = (GuestDoctorProfile.objects.filter(Q(branch=branch) | Q(branch__isnull=True), pk=data['guest_doctor'], is_active=True).first()
                 if str(data['guest_doctor']).isdigit() else None)
        if guest is None:
            raise ClinicalError("Choose a guest doctor of this branch.")
        name = guest.full_name.strip()
    row = (DoctorVisitChargeSetting.objects.select_for_update()
           .filter(branch=branch, doctor_key=(doctor.pk if doctor else 0), guest_key=(guest.pk if guest else 0)).first())
    old = bool(row and row.visit_charge_enabled)
    if row is None:
        row = DoctorVisitChargeSetting(branch=branch, doctor=doctor, guest_doctor=guest)
    row.visit_charge_enabled, row.updated_by = enabled, user
    row.save()
    if old != enabled:
        _tariff_audit(user, 'UPDATE', row, f"Doctor-visit charging: {name}",
                      f"before: {'ON' if old else 'OFF'}; after: {'ON' if enabled else 'OFF'}; doctor {name}; changed by {_name(user)} (admin). "
                      f"Visits already logged and issued bills are not changed.")
    return {'type': 'doctor' if doctor else 'guest', 'id': (doctor or guest).pk, 'name': name, 'visit_charge_enabled': enabled}


@transaction.atomic
def save_nursing_tariff(user, branch, data, instance=None):
    if instance is None:
        st = (data.get('stay_type') or '').upper()
        if st not in StayType.values:
            raise ClinicalError("stay_type must be OBSERVATION or IP.")
        if NursingTariff.objects.filter(branch=branch, stay_type=st).exists():
            raise ClinicalError("A nursing tariff for this stay type already exists. Edit it instead.", 'duplicate', 409)
        instance = NursingTariff(branch=branch, stay_type=st)
        before = ''
    else:
        before = _snap(daily=instance.daily_charge, gst=instance.gst_percentage, active=instance.is_active)
    if 'daily_charge' in data or instance.pk is None:
        instance.daily_charge = _price(data.get('daily_charge'), 'daily_charge')
    if 'gst_percentage' in data or instance.pk is None:
        instance.gst_percentage = _gst(data.get('gst_percentage'))
    if 'is_active' in data:
        instance.is_active = bool(data['is_active'])
    created = instance.pk is None
    instance.save()
    _tariff_audit(user, 'CREATE' if created else 'UPDATE', instance, f"Nursing tariff ({instance.stay_type})",
                  f"after: {_snap(daily=instance.daily_charge, gst=instance.gst_percentage, active=instance.is_active)}" + (f"; before: {before}" if before else ''))
    return instance


@transaction.atomic
def save_nursing_service(user, branch, data, instance=None):
    if instance is None:
        instance, before = NursingService(branch=branch), ''
    else:
        before = _snap(name=instance.name, price=instance.price, gst=instance.gst_percentage, active=instance.is_active)
    if 'name' in data or instance.pk is None:
        name = _text(data.get('name'), 'name', 150, required=True)
        if NursingService.objects.filter(branch=branch, name__iexact=name).exclude(pk=instance.pk).exists():
            raise ClinicalError("A nursing service with this name already exists.", 'duplicate', 409)
        instance.name = name
    if 'price' in data or instance.pk is None:
        instance.price = _price(data.get('price'), 'price')
    if 'gst_percentage' in data or instance.pk is None:
        instance.gst_percentage = _gst(data.get('gst_percentage'))
    if 'is_active' in data:
        instance.is_active = bool(data['is_active'])
    created = instance.pk is None
    instance.save()
    _tariff_audit(user, 'CREATE' if created else 'UPDATE', instance, f"Nursing service {instance.name}",
                  f"after: {_snap(price=instance.price, gst=instance.gst_percentage, active=instance.is_active)}" + (f"; before: {before}" if before else ''))
    return instance


@transaction.atomic
def delete_tariff(user, instance):
    """Hard delete. Existing lines keep their own price snapshot, so history is unaffected; a service that
    already has lines is protected — deactivate it instead."""
    from django.db.models import ProtectedError
    label = {DoctorVisitTariff: 'Doctor-visit tariff', NursingTariff: 'Nursing tariff', NursingService: 'Nursing service'}[type(instance)]
    _tariff_audit(user, 'DELETE', instance, f"{label} #{instance.pk}", 'removed')
    try:
        instance.delete()
    except ProtectedError:
        transaction.set_rollback(True)
        raise ClinicalError("This service is used by existing entries. Deactivate it instead of deleting it.", 'in_use', 409)


# ───────────────────────── presenters (R7) ─────────────────────────
# Nurse payloads use DIFFERENT keys from the price roles and never read a money column. Key names deliberately avoid
# money words (price/fee/amount/charge/total/gst/bill…) so a test can scan the whole payload.

def _who(u):
    return _name(u)


def _can_void(user, role, kind, row):
    if row.voided or row.billed_ref is not None:
        return False
    if role == 'pharmacist':
        return True
    if role == 'nurse':
        return row.recorded_by_id == user.pk or (kind == 'nursing' and row.auto_generated)
    return False


def visit_dict(v, user, role):
    d = {
        'entry_id': v.pk, 'kind': 'visit', 'doctor_name': v.doctor_name, 'visited_at': v.visited_at, 'note': v.note,
        'recorded_by_name': _who(v.recorded_by), 'voided': v.voided, 'void_reason': v.void_reason,
        'voided_by_name': _who(v.voided_by), 'voided_at': v.voided_at, 'locked': v.billed_ref is not None,
        'can_void': _can_void(user, role, 'visit', v),
    }
    if role in PRICE_ROLES:
        d.update({'fee': str(v.amount), 'gst_percentage': str(v.gst_percentage), 'gst_amount': str(v.gst_amount),
                  'line_total': str(v.line_total), 'tariff_source': v.tariff_source, 'billed_ref': v.billed_ref,
                  'charged': v.is_charged})        # CR-1: never sent to nurses (they get no price keys at all)
    return d


def nursing_dict(n, user, role):
    d = {
        'entry_id': n.pk, 'kind': 'nursing', 'type': n.kind, 'description': n.description, 'quantity': str(n.quantity),
        'service_date': n.charge_date, 'auto_generated': n.auto_generated, 'confirmed': bool(n.confirmed_at),
        'confirmed_by_name': _who(n.confirmed_by), 'adjusted': n.adjusted, 'adjust_reason': n.adjust_reason,
        'recorded_by_name': _who(n.recorded_by), 'voided': n.voided, 'void_reason': n.void_reason,
        'voided_by_name': _who(n.voided_by), 'voided_at': n.voided_at, 'locked': n.billed_ref is not None,
        'can_void': _can_void(user, role, 'nursing', n),
        'can_confirm': n.kind == ServiceKind.DAILY and not n.voided and n.billed_ref is None and role == 'nurse' and not n.confirmed_at,
        'can_adjust': n.kind == ServiceKind.DAILY and not n.voided and n.billed_ref is None and role == 'nurse',
    }
    if role in PRICE_ROLES:
        d.update({'unit_price': str(n.unit_price), 'amount': str(n.amount), 'gst_percentage': str(n.gst_percentage),
                  'gst_amount': str(n.gst_amount), 'line_total': str(n.line_total), 'billed_ref': n.billed_ref})
    return d


def _totals_dict(t):
    f = lambda s: {'count': s['count'], 'amount': str(s['amount']), 'gst': str(s['gst']), 'total': str(s['total'])}   # noqa: E731
    return {'doctor_visits': f(t['doctor_visits']), 'nursing': f(t['nursing']), 'grand_total': str(t['grand_total'])}


def stay_charges_payload(user, stay):
    """Everything one stay account holds (all stays of the consultation: Observation -> IP is one account)."""
    role = _get_role(user)
    visits = list(DoctorVisitLog.objects.filter(consultation_id=stay.consultation_id).select_related('recorded_by', 'voided_by'))
    nursing = list(NursingChargeLog.objects.filter(consultation_id=stay.consultation_id).select_related('recorded_by', 'voided_by', 'confirmed_by'))
    body = {
        'stay': {'stay_id': stay.pk, 'stay_number': stay.stay_number, 'stay_type': stay.stay_type, 'status': stay.status,
                 'consultation_id': stay.consultation_id},
        'doctor_visits': [visit_dict(v, user, role) for v in visits],
        'nursing': [nursing_dict(n, user, role) for n in nursing],
        'held_note': 'These charges are held on the stay account and appear only on the discharge bill.',
    }
    if role in PRICE_ROLES:
        body['held_totals'] = _totals_dict(held_totals(stay.consultation_id))
    return body
