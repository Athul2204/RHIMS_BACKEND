# clinical/models.py
"""
Stage 2 — doctor orders -> generated tasks -> nurse completion, plus vitals
and progress notes. RECORDING ONLY: nothing here deducts stock or creates a
bill (Stage 4 attaches to services.on_task_completed).

Orders hang off the CONSULTATION (always set); `stay` is the stay that was
active when the order was written. Because Observation -> IP conversion keeps
the same consultation, orders carry over automatically.

Nothing in this module stores or exposes prices.
"""
from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class OrderKind(models.TextChoices):
    MEDICINE = 'MEDICINE', 'Medicine'
    PROCEDURE = 'PROCEDURE', 'Procedure'
    VITALS = 'VITALS', 'Vitals'
    LAB = 'LAB', 'Lab'
    INSTRUCTION = 'INSTRUCTION', 'Instruction'


class OrderFrequency(models.TextChoices):
    # Prescription vocabulary (doctor.FrequencyChoices) …
    OD = 'OD', 'Once daily'
    BD = 'BD', 'Twice daily'
    TDS = 'TDS', 'Three times daily'
    QID = 'QID', 'Four times daily'
    HS = 'HS', 'At bedtime'
    SOS = 'SOS', 'As needed (PRN)'
    STAT = 'STAT', 'Stat (immediately, once)'
    # … plus the ward schedules.
    ONCE = 'ONCE', 'Once at a set time'
    Q1H = 'Q1H', 'Every 1 hour'
    Q4H = 'Q4H', 'Every 4 hours'
    Q6H = 'Q6H', 'Every 6 hours'
    Q8H = 'Q8H', 'Every 8 hours'
    Q12H = 'Q12H', 'Every 12 hours'


class OrderStatus(models.TextChoices):
    ACTIVE = 'ACTIVE', 'Active'
    STOPPED = 'STOPPED', 'Stopped'


class TaskStatus(models.TextChoices):
    PENDING = 'PENDING', 'Pending'
    DONE = 'DONE', 'Done / Given'
    MISSED = 'MISSED', 'Missed'
    HELD = 'HELD', 'Held'
    REFUSED = 'REFUSED', 'Refused'
    CANCELLED = 'CANCELLED', 'Cancelled'


class Order(models.Model):
    order_id = models.AutoField(primary_key=True)

    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='clinical_orders')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='orders')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')

    kind = models.CharField(max_length=12, choices=OrderKind.choices, db_index=True)
    title = models.CharField(max_length=300, help_text='Display name snapshot (medicine/procedure/test names).')

    # MEDICINE (vocabulary shared with PrescriptionItem)
    medicine = models.ForeignKey('pharmacist.Medicine', on_delete=models.PROTECT, null=True, blank=True, related_name='clinical_orders')
    dose_quantity = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    route = models.CharField(max_length=30, blank=True, default='')
    meal_timing = models.CharField(max_length=20, blank=True, default='')
    prn_reason = models.CharField(max_length=20, blank=True, default='')
    prn_reason_other = models.CharField(max_length=200, blank=True, default='')

    # PROCEDURE
    procedure = models.ForeignKey('administration.Procedure', on_delete=models.PROTECT, null=True, blank=True, related_name='clinical_orders')

    # LAB
    lab_test_ids = models.JSONField(null=True, blank=True)
    lab_group_ids = models.JSONField(null=True, blank=True)

    # VITALS (per-stay alert override; None = branch default)
    vitals_thresholds = models.JSONField(null=True, blank=True)

    details = models.TextField(blank=True, default='')

    # Stage 2B — PRN per-day maximum (when the doctor sets one)
    max_doses_per_day = models.PositiveSmallIntegerField(null=True, blank=True)

    # Stage 2B (D57) — a doctor who orders over an allergy warning records why. The nurse is blocked
    # unless every matching ACTIVE allergy is covered here (a newly recorded allergy blocks again).
    allergy_override_reason = models.TextField(blank=True, default='')
    allergy_override_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='allergy_overrides')
    allergy_override_at = models.DateTimeField(null=True, blank=True)
    allergy_override_ids = models.JSONField(null=True, blank=True)

    frequency = models.CharField(max_length=6, choices=OrderFrequency.choices, default=OrderFrequency.STAT)
    is_prn = models.BooleanField(default=False)
    start_at = models.DateTimeField(default=timezone.now)
    stop_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=8, choices=OrderStatus.choices, default=OrderStatus.ACTIVE, db_index=True)

    ordered_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='clinical_orders_made')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    stopped_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='clinical_orders_stopped')
    stopped_at = models.DateTimeField(null=True, blank=True)
    stop_reason = models.CharField(max_length=300, blank=True, default='')

    # D36 — nurse-added procedure, acknowledged (not approved) by the doctor.
    is_nurse_added = models.BooleanField(default=False)
    acknowledged_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='clinical_orders_acknowledged')
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    # H11 — safe retry: the same key never creates a second row.
    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-order_id']
        indexes = [
            models.Index(fields=['consultation', 'status']),
            models.Index(fields=['branch', 'status', 'kind']),
        ]

    def __str__(self):
        return f"Order #{self.pk} {self.kind} {self.title}"


class Task(models.Model):
    task_id = models.AutoField(primary_key=True)
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='tasks')
    due_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=10, choices=TaskStatus.choices, default=TaskStatus.PENDING, db_index=True)
    # LAB tasks: the lab request raised for this occurrence (serial tests).
    lab_request = models.ForeignKey('lab.LabRequest', on_delete=models.SET_NULL, null=True, blank=True, related_name='nursing_tasks')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    # Stage 8: set when a discharge starts and this FUTURE task is cancelled ("Cancelled — patient discharged ...").
    # `cancelled_by_discharge` holds the DischargeRequest id so cancelling the discharge restores exactly these tasks.
    cancel_reason = models.CharField(max_length=200, blank=True, default='')
    cancelled_by_discharge = models.PositiveIntegerField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ['due_at', 'task_id']
        unique_together = [('order', 'due_at')]
        indexes = [models.Index(fields=['status', 'due_at'])]

    def __str__(self):
        return f"Task #{self.pk} {self.order_id} @ {self.due_at:%Y-%m-%d %H:%M} {self.status}"


class TaskCompletion(models.Model):
    completion_id = models.AutoField(primary_key=True)
    task = models.ForeignKey(Task, on_delete=models.PROTECT, related_name='completions')
    outcome = models.CharField(max_length=10, choices=TaskStatus.choices)
    done_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='task_completions')
    done_at = models.DateTimeField(default=timezone.now, help_text='Nurse-set time the work was actually done.')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    note = models.TextField(blank=True, default='')
    was_backdated = models.BooleanField(default=False)
    backdate_approval = models.ForeignKey('BackdateApproval', on_delete=models.SET_NULL, null=True, blank=True, related_name='completions')

    # Stage 2B (D57/D58): safety record stored with the completion
    five_checks = models.JSONField(null=True, blank=True)            # right patient/medicine/dose/route/time
    allergy_confirmed = models.BooleanField(default=False)           # nurse proceeded on a doctor's allergy override
    cosigned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='task_cosigns')
    cosigned_at = models.DateTimeField(null=True, blank=True)
    wastage_note = models.CharField(max_length=300, blank=True, default='')
    timing_warnings = models.JSONField(null=True, blank=True)
    timing_reason = models.CharField(max_length=300, blank=True, default='')

    voided = models.BooleanField(default=False)
    void_reason = models.CharField(max_length=300, blank=True, default='')
    voided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='task_completions_voided')
    voided_at = models.DateTimeField(null=True, blank=True)

    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-completion_id']


class VitalsReading(models.Model):
    reading_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='vitals_readings')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='vitals_readings')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.SET_NULL, null=True, blank=True, related_name='vitals_readings')
    task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True, related_name='vitals_readings')

    bp_systolic = models.PositiveSmallIntegerField(null=True, blank=True)
    bp_diastolic = models.PositiveSmallIntegerField(null=True, blank=True)
    pulse = models.PositiveSmallIntegerField(null=True, blank=True)
    temperature = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True, help_text='°C')
    resp_rate = models.PositiveSmallIntegerField(null=True, blank=True)
    spo2 = models.PositiveSmallIntegerField(null=True, blank=True)
    blood_sugar = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True, help_text='mg/dL')
    pain_score = models.PositiveSmallIntegerField(null=True, blank=True)

    abnormal = models.BooleanField(default=False, db_index=True)
    abnormal_fields = models.JSONField(default=list, blank=True)

    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='vitals_recorded')
    recorded_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-recorded_at', '-reading_id']


class ProgressNote(models.Model):
    note_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='progress_notes')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='progress_notes')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.SET_NULL, null=True, blank=True, related_name='progress_notes')
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='progress_notes')
    author_role = models.CharField(max_length=10)       # 'doctor' | 'nurse'
    text = models.TextField()
    noted_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-noted_at', '-note_id']


class BackdateApprovalStatus(models.TextChoices):
    PENDING = 'PENDING', 'Pending'
    APPROVED = 'APPROVED', 'Approved'
    REJECTED = 'REJECTED', 'Rejected'
    USED = 'USED', 'Used'


class BackdateApproval(models.Model):
    """H6 — a nurse asks to record work further back than MAX_BACKDATE_HOURS;
    a pharmacist or manager approves with the reason on record."""
    approval_id = models.AutoField(primary_key=True)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='backdate_approvals')
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='backdate_requests')
    requested_done_at = models.DateTimeField()
    outcome = models.CharField(max_length=10, choices=TaskStatus.choices, default=TaskStatus.DONE)
    reason = models.CharField(max_length=300)
    status = models.CharField(max_length=10, choices=BackdateApprovalStatus.choices, default=BackdateApprovalStatus.PENDING)
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='backdate_decisions')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['-approval_id']


# ============================================================
# Stage 2B — allergies, safety events, controlled-drug register
# ============================================================

class AllergySeverity(models.TextChoices):
    MILD = 'MILD', 'Mild'
    MODERATE = 'MODERATE', 'Moderate'
    SEVERE = 'SEVERE', 'Severe'


class AllergyStatus(models.TextChoices):
    ACTIVE = 'ACTIVE', 'Active'
    INACTIVE = 'INACTIVE', 'Inactive'


class PatientAllergy(models.Model):
    """Belongs to the PATIENT (it outlives any one visit). Doctors and nurses add; only a doctor deactivates."""
    allergy_id = models.AutoField(primary_key=True)
    patient = models.ForeignKey('reception.Patient', on_delete=models.CASCADE, related_name='allergies')
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='patient_allergies')
    substance = models.CharField(max_length=200)
    medicine = models.ForeignKey('pharmacist.Medicine', on_delete=models.SET_NULL, null=True, blank=True, related_name='patient_allergies')
    reaction = models.CharField(max_length=300, blank=True, default='')
    severity = models.CharField(max_length=10, choices=AllergySeverity.choices, default=AllergySeverity.MODERATE)
    status = models.CharField(max_length=10, choices=AllergyStatus.choices, default=AllergyStatus.ACTIVE, db_index=True)
    note = models.CharField(max_length=500, blank=True, default='')
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='allergies_recorded')
    recorded_by_role = models.CharField(max_length=10, blank=True, default='')
    recorded_at = models.DateTimeField(default=timezone.now)
    deactivated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='allergies_deactivated')
    deactivated_at = models.DateTimeField(null=True, blank=True)
    deactivate_reason = models.CharField(max_length=300, blank=True, default='')
    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-allergy_id']
        indexes = [models.Index(fields=['patient', 'status'])]


class SafetyEventKind(models.TextChoices):
    ALLERGY_BLOCKED = 'ALLERGY_BLOCKED', 'Dose blocked (allergy)'
    ALLERGY_OVERRIDE = 'ALLERGY_OVERRIDE', 'Doctor allergy override'
    ALLERGY_OVERRIDE_USED = 'ALLERGY_OVERRIDE_USED', 'Dose given on allergy override'
    TIMING_OVERRIDE = 'TIMING_OVERRIDE', 'Timing warning overridden'
    CONTROLLED_GIVEN = 'CONTROLLED_GIVEN', 'Controlled drug given'
    CONTROLLED_VOIDED = 'CONTROLLED_VOIDED', 'Controlled drug entry undone'
    CHARGE_JOB_FAILED = 'CHARGE_JOB_FAILED', 'Daily nursing-charge job failed'
    INTERIM_JOB_FAILED = 'INTERIM_JOB_FAILED', 'Daily interim-bill job failed'
    # Stage 9. Short names on purpose: SafetyEvent.kind is max_length=24, so this migration stays choices-only.
    RECON_MISMATCH = 'RECON_MISMATCH', 'Nightly reconciliation found a mismatch'
    RECON_JOB_FAILED = 'RECON_JOB_FAILED', 'Nightly reconciliation failed to run'


class SafetyEvent(models.Model):
    """Source of the in-app alerts for blocked doses, overrides and register entries (D61)."""
    event_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='safety_events')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.CASCADE, null=True, blank=True, related_name='safety_events')
    order = models.ForeignKey(Order, on_delete=models.SET_NULL, null=True, blank=True, related_name='safety_events')
    task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True, related_name='safety_events')
    kind = models.CharField(max_length=24, choices=SafetyEventKind.choices, db_index=True)
    severity = models.CharField(max_length=8, default='warning')
    message = models.CharField(max_length=400)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='safety_events')
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-created_at', '-event_id']


class ControlledDrugRegister(models.Model):
    """One row per controlled-drug dose given. Never deleted: an undone dose is marked voided with a reason."""
    entry_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='controlled_register')
    patient = models.ForeignKey('reception.Patient', on_delete=models.PROTECT, related_name='controlled_register')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='controlled_register')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.SET_NULL, null=True, blank=True, related_name='controlled_register')
    medicine = models.ForeignKey('pharmacist.Medicine', on_delete=models.PROTECT, related_name='controlled_register')
    medicine_name = models.CharField(max_length=300)
    # Filled when the batch is known (Stage 4's deduction service); empty until then.
    batch = models.ForeignKey('pharmacist.MedicineBatch', on_delete=models.SET_NULL, null=True, blank=True, related_name='controlled_register')
    dose_quantity = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    given_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='controlled_given')
    witness = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='controlled_witnessed')
    wastage_note = models.CharField(max_length=300, blank=True, default='')
    given_at = models.DateTimeField()
    completion = models.OneToOneField(TaskCompletion, on_delete=models.PROTECT, related_name='controlled_entry')
    voided = models.BooleanField(default=False)
    void_reason = models.CharField(max_length=300, blank=True, default='')
    voided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['-given_at', '-entry_id']
        indexes = [models.Index(fields=['branch', 'given_at'])]


# ============================================================
# Stock-shortage flags (D16)
# ============================================================

class ShortageKind(models.TextChoices):
    MEDICINE = 'MEDICINE', 'Medicine'
    SUPPLY = 'SUPPLY', 'Supply item'


class ShortageStatus(models.TextChoices):
    OPEN = 'OPEN', 'Open'
    RESOLVED = 'RESOLVED', 'Resolved'


class StockShortageFlag(models.Model):
    """
    ONE open flag per item per branch (D16). Every further request only raises `times_requested`. The pharmacist is alerted
    while it is OPEN; it resolves by itself when usable stock is added (see clinical/signals.py).

    MySQL ignores conditional unique constraints, so `open_key` ("<branch>:<M|S>:<item id>") is set while OPEN and NULL once
    resolved — a unique column that allows many NULLs.
    """
    flag_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='shortage_flags')
    kind = models.CharField(max_length=10, choices=ShortageKind.choices)
    medicine = models.ForeignKey('pharmacist.Medicine', on_delete=models.CASCADE, null=True, blank=True, related_name='shortage_flags')
    supply_item = models.ForeignKey('pharmacist.SupplyItem', on_delete=models.CASCADE, null=True, blank=True, related_name='shortage_flags')
    item_name = models.CharField(max_length=300)
    status = models.CharField(max_length=10, choices=ShortageStatus.choices, default=ShortageStatus.OPEN, db_index=True)
    open_key = models.CharField(max_length=60, null=True, blank=True, unique=True, editable=False)
    times_requested = models.PositiveIntegerField(default=1)
    first_raised_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='shortages_raised')
    first_raised_at = models.DateTimeField(default=timezone.now)
    last_raised_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='shortages_reraised')
    last_raised_at = models.DateTimeField(default=timezone.now)
    last_context = models.CharField(max_length=200, blank=True, default='')
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_note = models.CharField(max_length=200, blank=True, default='')

    class Meta:
        ordering = ['-last_raised_at']
        indexes = [models.Index(fields=['branch', 'status'])]

    def save(self, *args, **kwargs):
        if self.status == ShortageStatus.OPEN:
            self.open_key = f"{self.branch_id}:{'M' if self.kind == ShortageKind.MEDICINE else 'S'}:{self.medicine_id or self.supply_item_id}"
        else:
            self.open_key = None
        uf = kwargs.get('update_fields')
        if uf is not None and ('status' in uf) and 'open_key' not in uf:
            kwargs['update_fields'] = list(uf) + ['open_key']
        super().save(*args, **kwargs)


# ═════════════════════════ Stage 5B — doctor-visit and nursing charges ═════════════════════════
# Charges reported by the nursing module (D54). They are HELD on the stay account and pulled onto the
# DISCHARGE bill by Stage 6A — they are never added to interim/treatment bills. Prices live in the tariff
# tables and are SNAPSHOTTED on each log row; nurses never receive any of these amounts (R7).

class ServiceKind(models.TextChoices):
    DAILY = 'DAILY', 'Daily nursing care'
    SERVICE = 'SERVICE', 'Extra nursing service'


class DoctorVisitTariff(models.Model):
    """Doctor-visit fee per doctor, or the branch default (doctor = NULL). Admin-managed (D54)."""
    tariff_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='doctor_visit_tariffs')
    doctor = models.ForeignKey('doctor.DoctorProfile', on_delete=models.CASCADE, null=True, blank=True,
                               related_name='visit_tariffs', help_text='Empty = the branch default fee.')
    # MySQL ignores unique constraints on NULL, so "one default per branch" is enforced through this key (0 = default).
    doctor_key = models.PositiveIntegerField(default=0, editable=False)
    fee = models.DecimalField(max_digits=10, decimal_places=2)
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['doctor_key', 'tariff_id']
        unique_together = [('branch', 'doctor_key')]

    def save(self, *args, **kwargs):
        self.doctor_key = self.doctor_id or 0
        uf = kwargs.get('update_fields')
        if uf is not None:
            kwargs['update_fields'] = list(set(uf) | {'doctor_key'})
        super().save(*args, **kwargs)


class DoctorVisitChargeSetting(models.Model):
    """
    CR-1 / D54a: is a visit by this doctor CHARGED? Admin-managed, per branch, default OFF (no row = OFF).
    The decision is snapshotted on every DoctorVisitLog (`is_charged`) when the nurse logs the visit.
    Guest doctors have their own switch. Nobody but the admin can read or change this table through the API.
    """
    setting_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='visit_charge_settings')
    doctor = models.ForeignKey('doctor.DoctorProfile', on_delete=models.CASCADE, null=True, blank=True, related_name='visit_charge_settings')
    guest_doctor = models.ForeignKey('administration.GuestDoctorProfile', on_delete=models.CASCADE, null=True, blank=True,
                                     related_name='visit_charge_settings')
    # MySQL ignores unique constraints on NULL, so uniqueness runs through these keys (0 = not set).
    doctor_key = models.PositiveIntegerField(default=0, editable=False)
    guest_key = models.PositiveIntegerField(default=0, editable=False)
    visit_charge_enabled = models.BooleanField(default=False)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('branch', 'doctor_key', 'guest_key')]

    def save(self, *args, **kwargs):
        self.doctor_key = self.doctor_id or 0
        self.guest_key = self.guest_doctor_id or 0
        uf = kwargs.get('update_fields')
        if uf is not None:
            kwargs['update_fields'] = list(set(uf) | {'doctor_key', 'guest_key'})
        super().save(*args, **kwargs)


class NursingTariff(models.Model):
    """Daily nursing charge per stay type (Observation has its own rate, D64)."""
    tariff_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='nursing_tariffs')
    stay_type = models.CharField(max_length=12)                      # doctor.StayType value: OBSERVATION / IP
    daily_charge = models.DecimalField(max_digits=10, decimal_places=2)
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['stay_type']
        unique_together = [('branch', 'stay_type')]


class NursingService(models.Model):
    """Optional extra nursing service with its own price (e.g. catheter care)."""
    service_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='nursing_services')
    name = models.CharField(max_length=150)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        unique_together = [('branch', 'name')]

    def __str__(self):
        return self.name


class _ChargeLogBase(models.Model):
    """Shared columns of the two log tables: stay linkage, money snapshot, billing marker, void trail."""
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='+')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.PROTECT, related_name='+')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='+')
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    # Snapshot of the price at the time of logging (D46-style): later tariff edits never change an existing line.
    amount = models.DecimalField(max_digits=12, decimal_places=2, help_text='Before GST.')
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    gst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=12, decimal_places=2)
    # Set by Stage 6A when the line is pulled onto a discharge bill. NULL = still HELD on the stay account.
    billed_ref = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    billed_at = models.DateTimeField(null=True, blank=True)
    voided = models.BooleanField(default=False)
    void_reason = models.CharField(max_length=300, blank=True, default='')
    voided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    voided_at = models.DateTimeField(null=True, blank=True)
    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        abstract = True


class DoctorVisitLog(_ChargeLogBase):
    visit_id = models.AutoField(primary_key=True)
    doctor = models.ForeignKey('doctor.DoctorProfile', on_delete=models.PROTECT, null=True, blank=True, related_name='visit_logs')
    guest_doctor = models.ForeignKey('administration.GuestDoctorProfile', on_delete=models.PROTECT, null=True, blank=True, related_name='visit_logs')
    doctor_name = models.CharField(max_length=200)
    visited_at = models.DateTimeField(default=timezone.now)
    note = models.CharField(max_length=500, blank=True, default='')
    tariff_source = models.CharField(max_length=14, default='DOCTOR')       # DOCTOR / BRANCH_DEFAULT / NOT_CHARGED
    # CR-1 (D54a): snapshot of "was this visit charged?" at logging time. Database default TRUE so every visit logged before
    # CR-1 stays exactly as it was (charged); an uncharged visit is stored with 0 amounts and never becomes a held charge.
    is_charged = models.BooleanField(default=True)

    class Meta:
        ordering = ['-visited_at', '-visit_id']
        indexes = [models.Index(fields=['consultation', 'voided'])]


class NursingChargeLog(_ChargeLogBase):
    charge_id = models.AutoField(primary_key=True)
    kind = models.CharField(max_length=8, choices=ServiceKind.choices)
    service = models.ForeignKey(NursingService, on_delete=models.PROTECT, null=True, blank=True, related_name='logs')
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=6, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    charge_date = models.DateField(db_index=True)
    auto_generated = models.BooleanField(default=False)
    confirmed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    adjusted = models.BooleanField(default=False)
    adjust_reason = models.CharField(max_length=300, blank=True, default='')
    # ONE daily line per consultation per date, even if the nurse voided it (so the nightly job never re-creates it).
    # = "<consultation_id>:<date>" for DAILY lines, NULL for extra services. Unique (MySQL allows many NULLs).
    daily_key = models.CharField(max_length=40, null=True, blank=True, unique=True, editable=False)

    class Meta:
        ordering = ['-charge_date', '-charge_id']
        indexes = [models.Index(fields=['consultation', 'voided'])]


class ChargeJobRun(models.Model):
    """When the nightly nursing-charge job last ran (H7). One row per job name."""
    job = models.CharField(max_length=40, unique=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=10, default='')               # OK / FAILED
    last_summary = models.CharField(max_length=500, blank=True, default='')


# ───────────────────────── Task 5: manual nursing instructions ─────────────────────────

class InstructionStatus(models.TextChoices):
    OPEN = 'OPEN', 'Open'
    CLOSED = 'CLOSED', 'Closed'


class NursingInstruction(models.Model):
    """
    Free-text instruction a doctor gives the nurse for a stay ("Check BP every 2 hours"). Purely manual: no timers,
    no tasks, no overdue alerts, and nothing in the system waits on it. The nurse records what was done as entries.
    """
    instruction_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='nursing_instructions')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='nursing_instructions')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.PROTECT, related_name='nursing_instructions')
    text = models.TextField()
    status = models.CharField(max_length=6, choices=InstructionStatus.choices, default=InstructionStatus.OPEN, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='nursing_instructions_made')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    closed_at = models.DateTimeField(null=True, blank=True)
    # Set when converting observation -> in-patient copies an open instruction onto the new stay.
    copied_from = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='copies')

    class Meta:
        ordering = ['instruction_id']

    def __str__(self):
        return f"Instruction #{self.pk} [{self.status}] {self.text[:40]}"


class NursingInstructionEntry(models.Model):
    """One line the nurse adds by hand under an instruction: when it was done (time) and what (text)."""
    entry_id = models.AutoField(primary_key=True)
    instruction = models.ForeignKey(NursingInstruction, on_delete=models.PROTECT, related_name='entries')
    noted_at = models.DateTimeField(default=timezone.now)
    text = models.TextField()
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='nursing_instruction_entries')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['noted_at', 'entry_id']


class AssociatedItemKind(models.TextChoices):
    MEDICINE = 'MEDICINE', 'Medicine'
    SUPPLY   = 'SUPPLY',   'Supply'


class OrderAssociatedItem(models.Model):
    """
    Doctor-specified medicines and supplies attached to a PROCEDURE order.
    These are ORDERED quantities only — stock is not touched here.
    Actual consumption is recorded at nurse completion time (consumed_medicines / equipment).

    Rules:
      * Max 30 items per order (enforced in services).
      * Quantities are whole numbers 1–1000.
      * No duplicates (order + kind + item) — enforced by unique_together.
      * Controlled drugs are rejected; they must be ordered as a MEDICINE order.
    """
    assoc_id  = models.AutoField(primary_key=True)
    order     = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='associated_items')
    kind      = models.CharField(max_length=8, choices=AssociatedItemKind.choices)

    # Exactly one of these is set depending on `kind`
    medicine     = models.ForeignKey('pharmacist.Medicine', on_delete=models.PROTECT,
                                     null=True, blank=True, related_name='order_associations')
    supply_item  = models.ForeignKey('pharmacist.SupplyItem', on_delete=models.PROTECT,
                                     null=True, blank=True, related_name='order_associations')

    ordered_quantity = models.PositiveSmallIntegerField(default=1)
    instructions     = models.CharField(max_length=300, blank=True, default='')

    # Allergy override for MEDICINE items (mirrors Order.allergy_override_*)
    allergy_override_reason = models.TextField(blank=True, default='')
    allergy_override_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                                related_name='assoc_allergy_overrides')
    allergy_override_at     = models.DateTimeField(null=True, blank=True)
    allergy_override_ids    = models.JSONField(null=True, blank=True)

    created_at  = models.DateTimeField(default=timezone.now, editable=False)
    created_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='assoc_items_created')

    class Meta:
        unique_together = [('order', 'kind', 'medicine'), ('order', 'kind', 'supply_item')]
        ordering = ['assoc_id']

    def __str__(self):
        item = self.medicine or self.supply_item
        return f"AssocItem #{self.pk} {self.kind} {getattr(item, 'name', '?')} x{self.ordered_quantity}"
