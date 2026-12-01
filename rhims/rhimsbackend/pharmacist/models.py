# pharmacist/models.py - COMPLETE FIXED VERSION

from django.db import models, transaction
from django.db.models import Sum, F, DecimalField
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.contrib.auth.models import User
from django.core.validators import RegexValidator
from datetime import timedelta


# ─────────────────────────────────────────────────────────
# Administration Route
# ─────────────────────────────────────────────────────────
class RouteChoices(models.TextChoices):
    ORAL    = 'ORAL',    'Oral'
    IV      = 'IV',      'Intravenous'
    IM      = 'IM',      'Intramuscular'
    SC      = 'SC',      'Subcutaneous'
    TOPICAL = 'TOPICAL', 'Topical'
    NASAL   = 'NASAL',   'Nasal'
    RECTAL  = 'RECTAL',  'Rectal'
    OTHER   = 'OTHER',   'Other'


# ─────────────────────────────────────────────────────────
# Medicine Type
# ─────────────────────────────────────────────────────────
class MedicineTypeChoices(models.TextChoices):
    TABLET      = 'TABLET',      'Tablet'
    CAPSULE     = 'CAPSULE',     'Capsule'
    SYRUP       = 'SYRUP',       'Syrup'
    SUSPENSION  = 'SUSPENSION',  'Suspension'
    CREAM       = 'CREAM',       'Cream'
    OINTMENT    = 'OINTMENT',    'Ointment'
    GEL         = 'GEL',         'Gel'
    LOTION      = 'LOTION',      'Lotion'
    DROPS       = 'DROPS',       'Drops'
    NASAL_SPRAY = 'NASAL_SPRAY', 'Nasal Spray'
    INHALER     = 'INHALER',     'Inhaler'
    SUPPOSITORY = 'SUPPOSITORY', 'Suppository'
    POWDER      = 'POWDER',      'Powder'
    INJECTION   = 'INJECTION',   'Injection'
    OTHER       = 'OTHER',       'Other'


class BillingModeChoices(models.TextChoices):
    PER_UNIT = 'PER_UNIT', 'Per unit (each dose is deducted and billed)'
    WHOLE_CONTAINER = 'WHOLE_CONTAINER', 'Whole container (one bottle/tube per patient)'


# D52 — default billing mode by medicine type. Tablets/capsules are stocked per tablet and sold one at a time;
# injections, powders, suppositories and "other" are one full piece per dose; liquids/creams/etc. are one full container per patient.
_WHOLE_CONTAINER_TYPES = {
    MedicineTypeChoices.SYRUP, MedicineTypeChoices.SUSPENSION, MedicineTypeChoices.CREAM, MedicineTypeChoices.OINTMENT,
    MedicineTypeChoices.GEL, MedicineTypeChoices.LOTION, MedicineTypeChoices.DROPS, MedicineTypeChoices.NASAL_SPRAY,
    MedicineTypeChoices.INHALER,
}


def default_billing_mode(medicine_type):
    return BillingModeChoices.WHOLE_CONTAINER if medicine_type in _WHOLE_CONTAINER_TYPES else BillingModeChoices.PER_UNIT


# ─────────────────────────────────────────────────────────
# Medicine
# ─────────────────────────────────────────────────────────
class Medicine(models.Model):
    medicine_id  = models.AutoField(primary_key=True)

    # ✅ FIX: no branch field at all — Medicine had a global unique=True on
    # name, meaning two branches couldn't each stock a medicine of the same
    # name independently. Matches the Dealer/SupplyItem/GeneralItem
    # treatment: branch FK + branch-scoped unique_together on name.
    branch = models.ForeignKey(
        "administration.Branch",
        on_delete=models.PROTECT,
        related_name="medicines",
        help_text="Each branch pharmacist manages their own medicine catalogue independently.",
    )

    name         = models.CharField(max_length=255)
    generic_name = models.CharField(max_length=300, blank=True, null=True)
    category     = models.CharField(max_length=100, blank=True, null=True)
    unit         = models.CharField(max_length=50,  blank=True, null=True)

    medicine_type = models.CharField(
        max_length=20,
        choices=MedicineTypeChoices.choices,
        default=MedicineTypeChoices.TABLET,
        help_text='Dosage form, e.g. Tablet, Capsule, Syrup, Cream, Nasal Spray.',
    )

    strength = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Standard strength, e.g. '500mg', '250mg/5ml'.",
    )

    default_route = models.CharField(
        max_length=10,
        choices=RouteChoices.choices,
        default=RouteChoices.ORAL,
        help_text='Default administration route. Auto-copied onto prescription items.',
    )

    description = models.TextField(blank=True, null=True)
    is_active   = models.BooleanField(default=True)

    # Stage 2B (D58): controlled / high-risk drug. Set by the pharmacist (audited).
    # Giving one at the bedside needs a second nurse's co-sign and writes a register entry.
    is_controlled = models.BooleanField(default=False)

    # Stage 3 (D52): how a bedside dose is deducted and billed. Blank = derive from medicine_type on save.
    billing_mode = models.CharField(max_length=16, choices=BillingModeChoices.choices, blank=True, default='')

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        if not self.default_route or not str(self.default_route).strip():
            raise ValidationError({'default_route': 'Default route is required and cannot be empty.'})

    def save(self, *args, **kwargs):
        if not self.default_route:
            self.default_route = RouteChoices.ORAL
        if not self.billing_mode:
            self.billing_mode = default_billing_mode(self.medicine_type)
            uf = kwargs.get('update_fields')
            if uf is not None and 'billing_mode' not in uf:
                kwargs['update_fields'] = list(uf) + ['billing_mode']
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ['name']
        unique_together = [('branch', 'name')]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(default_route=''),
                name='medicine_default_route_not_empty',
            ),
        ]


# ─────────────────────────────────────────────────────────
# Medicine Batch - ENHANCED VERSION WITH STOCK MANAGEMENT
# ─────────────────────────────────────────────────────────
class MedicineBatch(models.Model):
    # ✅ NEW: PENDING_APPROVAL / REJECTED — a batch linked to a dealer no
    # longer goes straight to ACTIVE (sellable). It starts PENDING_APPROVAL
    # and stays that way — excluded from every existing `status='ACTIVE'`
    # stock/availability/billing query below, so it's neither dispensable
    # nor counted in stock totals — until the manager reviews the
    # auto-created PURCHASE DealerTransaction on the Dealers page:
    #   • CONFIRM → batch flips to ACTIVE (or DEPLETED if already at 0),
    #     i.e. the manager has "allowed" this stock to be sold.
    #   • REJECT  → batch flips to REJECTED and its remaining
    #     (undispensed) quantity is zeroed out — effectively returned to
    #     the dealer. See manager.views._sync_batch_approval_status.
    # Batches with no dealer link are unaffected and still default straight
    # to ACTIVE, exactly as before this existed.
    BATCH_STATUS_CHOICES = [
        ('ACTIVE',            'Active'),
        ('EXPIRED',           'Expired'),
        ('DEPLETED',          'Depleted'),
        ('PENDING_APPROVAL',  'Pending manager approval'),
        ('REJECTED',          'Rejected — returned to dealer'),
    ]

    batch_id            = models.AutoField(primary_key=True)
    medicine            = models.ForeignKey(Medicine, on_delete=models.CASCADE, related_name='batches')
    batch_number        = models.CharField(max_length=100)

    # OPTIONAL — which dealer this stock was purchased from. Entirely
    # optional: batches with no dealer behave exactly as before this field
    # existed. When set, a manager.DealerTransaction (PURCHASE, PENDING) is
    # auto-created for the manager to review/finalize on the Dealers page.
    dealer = models.ForeignKey(
        'manager.Dealer', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='medicine_batches',
        help_text='Dealer this stock was purchased from (optional).',
    )
    PURCHASE_SETTLEMENT_CHOICES = [
        ('CREDIT', 'Credit — to be paid later'),
        ('PAID',   'Paid in full on receipt'),
    ]
    settlement_method = models.CharField(
        max_length=10, choices=PURCHASE_SETTLEMENT_CHOICES, blank=True, null=True,
        help_text='How this purchase was/will be settled with the dealer (optional).',
    )

    # STOCK MANAGEMENT
    quantity            = models.PositiveIntegerField(
        default=0,
        help_text='Current physical quantity in stock'
    )
    allocated_quantity  = models.PositiveIntegerField(
        default=0,
        help_text='Quantity reserved/allocated to pending bills (not yet dispensed)'
    )
    
    # PRICING INFORMATION
    cost_price          = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text='Cost price per unit (wholesale price)'
    )
    mrp                 = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text='Maximum Retail Price (selling price)'
    )
    
    # STOCK ALERTS
    gst_percentage      = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    low_stock_threshold = models.PositiveIntegerField(default=10)
    
    # EXPIRY
    expiry_date         = models.DateField(null=True, blank=True)
    status              = models.CharField(max_length=17, choices=BATCH_STATUS_CHOICES, default='ACTIVE')

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def get_available_quantity(self):
        """
        Returns the quantity available for new bill allocations.
        Available = Physical quantity - Already allocated
        """
        available = self.quantity - self.allocated_quantity
        return max(0, available)

    def clean(self):
        """Validate pricing and stock levels."""
        errors = {}
        
        # Validate pricing
        if self.cost_price and self.mrp and self.cost_price > self.mrp:
            errors['cost_price'] = (
                f'Cost price (₹{self.cost_price}) cannot be greater than MRP (₹{self.mrp})'
            )
        
        # Validate stock allocation
        if self.allocated_quantity > self.quantity:
            errors['allocated_quantity'] = (
                f'Allocated quantity ({self.allocated_quantity}) cannot exceed available quantity ({self.quantity})'
            )
        
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        # ✅ FIX: normalize before the blank-check and uniqueness validation
        # run, so 'B1' and ' B1 ' aren't treated as different batch numbers
        # and silently bypass unique_batch_number_per_medicine.
        if self.batch_number:
            self.batch_number = self.batch_number.strip()
        if not self.batch_number:
            raise ValidationError("Batch number is required and must be entered manually.")
        if self.quantity == 0 and self.status == 'ACTIVE':
            self.status = 'DEPLETED'
        self.full_clean()
        super().save(*args, **kwargs)
        _check_stock_alerts(self)

    @property
    def margin_per_unit(self):
        """Calculate profit margin per unit in rupees."""
        if self.cost_price:
            return self.mrp - self.cost_price
        return None

    @property
    def margin_percentage(self):
        """Calculate profit margin percentage."""
        if self.cost_price and self.cost_price > 0:
            return ((self.mrp - self.cost_price) / self.cost_price) * 100
        return None

    @property
    def is_low_stock(self):
        """Check if stock is below low_stock_threshold."""
        return self.get_available_quantity() <= self.low_stock_threshold

    @property
    def is_expiring_soon(self):
        """Check if batch expires within 30 days."""
        if not self.expiry_date:
            return False
        from datetime import timedelta
        return self.expiry_date <= timezone.localdate() + timedelta(days=30)

    def __str__(self):
        available = self.get_available_quantity()
        return f"{self.medicine.name} — Batch {self.batch_number} (Available: {available}/{self.quantity})"

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['medicine']),
            models.Index(fields=['status']),
            models.Index(fields=['expiry_date']),
            models.Index(fields=['batch_number']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['medicine', 'batch_number'],
                name='unique_batch_number_per_medicine',
            ),
        ]


# ─────────────────────────────────────────────────────────
# Medicine Stock Log
# ─────────────────────────────────────────────────────────
class MedicineStockLog(models.Model):
    CHANGE_TYPE_CHOICES = [
        ('IN',     'Stock In'),
        ('OUT',    'Dispensed'),
        ('RETURN', 'Return'),
        ('ADJUST', 'Adjustment'),
    ]

    log_id          = models.AutoField(primary_key=True)
    batch           = models.ForeignKey(MedicineBatch, on_delete=models.CASCADE, related_name='stock_logs')
    change_type     = models.CharField(max_length=10, choices=CHANGE_TYPE_CHOICES)
    quantity_changed = models.IntegerField()
    remarks         = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self):
        return f"{self.batch} | {self.change_type} {self.quantity_changed}"

    class Meta:
        ordering = ['-created_at']


# ─────────────────────────────────────────────────────────
# Stock Alert
# ─────────────────────────────────────────────────────────
class StockAlert(models.Model):
    ALERT_TYPE_CHOICES = [
        ('LOW_STOCK', 'Low Stock'),
        ('EXPIRY',    'Near Expiry / Expired'),
    ]

    alert_id    = models.AutoField(primary_key=True)
    batch       = models.ForeignKey(MedicineBatch, on_delete=models.CASCADE, related_name='alerts')
    alert_type  = models.CharField(max_length=15, choices=ALERT_TYPE_CHOICES)
    is_resolved = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self):
        return f"{self.alert_type} — {self.batch}"

    class Meta:
        ordering = ['-created_at']
        # ✅ FIX: uniqueness is on (batch, alert_type) ONLY — one alert row is
        # reused across its whole open→resolved→reopened lifecycle instead of
        # a new row per state. The old ('batch', 'alert_type', 'is_resolved')
        # tuple let a resolved row and an open row coexist for one cycle, but
        # the moment that item went low a 2nd time and was resolved again,
        # the UPDATE tried to set is_resolved=True on a row that collided
        # with the *first* resolved row already sitting at
        # (batch, alert_type, True) — an uncaught IntegrityError (surfaced to
        # the client as a bare 500, or a 409 via the global exception
        # handler) on what should have been an ordinary restock.
        unique_together = [('batch', 'alert_type')]


# ─────────────────────────────────────────────────────────
# Helper: check and create stock alerts
# ─────────────────────────────────────────────────────────
def _check_stock_alerts(batch):
    """Create/reopen or resolve stock/expiry alerts for a given batch.

    Exactly one StockAlert row exists per (batch, alert_type) — its
    is_resolved flag is flipped in place across cycles rather than a new
    row being created per state. This matches the Meta.unique_together
    above and means the resolve path can never hit an IntegrityError, so
    the try/except that used to guard only the create path is no longer
    needed.
    """
    today = timezone.localdate()

    # Low stock alert
    if batch.quantity <= batch.low_stock_threshold and batch.status == 'ACTIVE':
        StockAlert.objects.update_or_create(
            batch=batch, alert_type='LOW_STOCK',
            defaults={'is_resolved': False},
        )
    else:
        StockAlert.objects.filter(
            batch=batch, alert_type='LOW_STOCK', is_resolved=False
        ).update(is_resolved=True)

    # Expiry alert
    # BUG FIX: previously fired purely off the date, with no check on the
    # batch's status/quantity — so a batch fully returned (quantity=0,
    # status auto-flips to DEPLETED in save() above) with a near/past
    # expiry date kept showing "expiring soon" forever, even though
    # there's no physical stock left to act on. DEPLETED is excluded here
    # the same way the LOW_STOCK check above already excludes it. EXPIRED
    # status batches (unsold stock still on the shelf past its date) are
    # deliberately still included — that's a real, actionable alert.
    if batch.expiry_date and batch.status != 'DEPLETED' and batch.expiry_date <= today + __import__('datetime').timedelta(days=30):
        StockAlert.objects.update_or_create(
            batch=batch, alert_type='EXPIRY',
            defaults={'is_resolved': False},
        )
    else:
        StockAlert.objects.filter(
            batch=batch, alert_type='EXPIRY', is_resolved=False
        ).update(is_resolved=True)


# ─────────────────────────────────────────────────────────
# Pharmacy Bill - ENHANCED VERSION
# ─────────────────────────────────────────────────────────
def _generate_pharmacy_bill_number(bill_date, branch):
    """
    Continuous, branch-prefixed pharmacy bill number: TVM-PHARM-0001,
    KOL-PHARM-0001, ... Never resets — keeps incrementing per branch across
    all days, matching the branch-prefixed convention used for consultation
    bills (reception._generate_cons_bill_number) and lab bills
    (lab._generate_lab_bill_number) elsewhere in the system.

    Uses select_for_update() on the last matching row to avoid two
    concurrent bill creations landing on the same number; callers must
    invoke this inside a transaction.atomic() block (see
    PharmacyBill.save() below).
    """
    prefix = f"{branch.code}-PHARM-"
    last = (
        PharmacyBill.objects
        .select_for_update()
        .filter(branch_id=branch.branch_id, bill_number__startswith=prefix)
        .order_by("-bill_id")
        .first()
    )
    new_number = 1
    if last and last.bill_number:
        try:
            new_number = int(last.bill_number.split("-")[-1]) + 1
        except (ValueError, IndexError):
            pass
    return f"{prefix}{str(new_number).zfill(4)}"


class PharmacyBill(models.Model):
    BILL_STATUS_CHOICES = [
        ('DRAFT',     'Draft - Awaiting Review'),
        ('OPEN',      'Open - Items Can Be Added'),
        ('READY',     'Ready - Awaiting Dispensing'),
        ('COMPLETED', 'Completed - Items Dispensed'),
        ('PAID',      'Paid - Invoice Generated'),
        ('CANCELLED', 'Cancelled'),
    ]
    PAYMENT_STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('PAID',    'Paid'),
    ]
    PAYMENT_METHOD_CHOICES = [
        ('CASH',  'Cash'),
        ('CARD',  'Card'),
        ('UPI',   'UPI'),
        ('OTHER', 'Other'),
    ]
    BILL_TYPE_CHOICES = [
        ('MEDICINE',  'Medicine Only'),
        ('GENERAL',   'General Items Only'),
        ('PROCEDURE', 'Procedure Only'),
        ('MIXED',     'Mixed (2 or more of: medicine / general / procedure)'),
        # Stage 4: bills that hold ONLY nurse-recorded bedside lines
        ('BEDSIDE',   'Bedside medicines only'),
        ('SUPPLY',    'Surgicals / supplies only'),
        # Stage 6A: discharge bill holding only doctor-visit / nursing / lab service lines
        ('SERVICE',   'Stay services only'),
    ]
    # Stage 4 (D50): nurse-recorded charges live on a TREATMENT bill and NEVER on a prescribed-medicines (STANDARD) bill.
    BILL_KIND_CHOICES = [
        ('STANDARD',  'Standard (prescription / counter bill)'),
        ('TREATMENT', 'Treatment bill (nurse-recorded charges)'),
        # Stage 6A (D50): TREATMENT stays valid for bills created before this stage and behaves like OP_TREATMENT.
        ('OP_TREATMENT', 'OP treatment bill'),
        ('INTERIM',      'Daily interim bill (stay)'),
        ('FINAL',        'Discharge bill (stay)'),
        ('TOPUP',        'Top-up bill (usage after a settled bill)'),
    ]

    bill_id     = models.AutoField(primary_key=True)
    bill_number = models.CharField(max_length=50, blank=True)

    # ✅ FIX: no branch field — PharmacyBill (like ConsultationBill/LabBill)
    # needs to know which branch it belongs to, for both stock scoping and
    # the branch-prefixed bill number below. Auto-derived from
    # patient.branch on save when a registered patient is set; required
    # explicitly for walk-in bills (is_walkin=True, patient=None), same
    # pattern as ConsultationPreBooking.
    branch = models.ForeignKey(
        "administration.Branch",
        on_delete=models.PROTECT,
        related_name="pharmacy_bills",
        null=True, blank=True,
        help_text="Auto-set from patient.branch on save if not provided. Required for walk-in bills.",
    )

    patient = models.ForeignKey(
        'reception.Patient',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='pharmacy_bills',
    )
    patient_name = models.CharField(max_length=300, blank=True, null=True)

    consultation_bill = models.ForeignKey(
        'reception.ConsultationBill',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='pharmacy_bills',
    )

    prescription = models.ForeignKey(
        'doctor.Prescription',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='pharmacy_bills',
        help_text='The prescription this bill was generated from. Null for walk-in bills.',
    )

    bill_date      = models.DateField(default=timezone.localdate)
    bill_status    = models.CharField(max_length=20, choices=BILL_STATUS_CHOICES, default='DRAFT')
    payment_status = models.CharField(max_length=10, choices=PAYMENT_STATUS_CHOICES, default='PENDING')
    payment_method = models.CharField(max_length=10, choices=PAYMENT_METHOD_CHOICES, default='CASH')
    upi_reference  = models.CharField(max_length=100, blank=True, null=True)
    bill_type      = models.CharField(max_length=10, choices=BILL_TYPE_CHOICES, default='MEDICINE')

    subtotal          = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    gst_amount        = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    margin_adjustment = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    # Flat-amount discount (not a percentage) applied to this bill. Must be
    # >= 0 and cannot exceed subtotal. Applied in _recalculate_bill_totals()
    # below, which is the single place total_amount is (re)computed whenever
    # bill items change.
    discount_amount   = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Flat discount amount applied to this bill (not a percentage).',
    )

    total_amount      = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    notes = models.TextField(blank=True, null=True)

    # ── Walk-in patient fields ─────────────────────────────────────
    is_walkin = models.BooleanField(
        default=False,
        help_text='True if this is a walk-in patient bill (no MRD registration)',
    )
    walkin_name = models.CharField(max_length=300, blank=True, null=True,
                                   help_text='Walk-in patient name (used only if is_walkin=True)')
    walkin_phone = models.CharField(
        max_length=10, blank=True, null=True,
        validators=[RegexValidator(r'^\d{10}$', 'Phone must be exactly 10 digits.')],
        help_text='Walk-in patient phone (optional, used only if is_walkin=True)',
    )
    GENDER_CHOICES = [('Male', 'Male'), ('Female', 'Female'), ('Other', 'Other')]
    walkin_gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True, null=True,
                                     help_text='Walk-in patient gender (optional)')
    walkin_age = models.PositiveIntegerField(blank=True, null=True,
                                             help_text='Walk-in patient age (optional)')

    # ── NEW FIELDS FOR WORKFLOW ────────────────────────────────────
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='pharmacy_bills_reviewed',
        help_text='Pharmacist who reviewed and allocated stock for this bill'
    )
    
    reviewed_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When the bill was reviewed and stock was allocated'
    )

    # ── DISPENSING CONFIRMATION ────────────────────────────────────
    dispensing_confirmed = models.BooleanField(
        default=False,
        help_text='Set to True when pharmacist physically confirms dispensing of items'
    )
    
    dispensing_confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp when dispensing was physically confirmed'
    )
    
    dispensing_confirmed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pharmacy_bills_dispensing_confirmed',
        help_text='Pharmacist who physically confirmed dispensing'
    )

    # ── SEND TO RECEPTION ──────────────────────────────────────────
    # Once a bill is PAID (paid + dispensed — see bill_status choices
    # above), a pharmacist can forward it to the reception module so
    # reception staff can review and print it from their own bills
    # list (filterable by today / this week / this month there).
    sent_to_reception = models.BooleanField(
        default=False,
        help_text='True once a pharmacist has forwarded this (PAID) bill to the reception module for review/printing.',
    )
    sent_to_reception_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When this bill was sent to reception.',
    )
    sent_to_reception_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='pharmacy_bills_sent_to_reception',
        help_text='Pharmacist who sent this bill to reception.',
    )

    # ── Stage 4 (D50): treatment bills ─────────────────────────────
    bill_kind = models.CharField(max_length=12, choices=BILL_KIND_CHOICES, default='STANDARD', db_index=True)
    stay = models.ForeignKey('doctor.Stay', on_delete=models.SET_NULL, null=True, blank=True, related_name='treatment_bills')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.SET_NULL, null=True, blank=True, related_name='treatment_bills')
    topup_of = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='topups',
                                 help_text='Set when this treatment bill was opened because the previous one was already settled/locked.')

    # ── Stage 6A: daily interim / discharge bills ───────────────────
    period_start = models.DateField(null=True, blank=True, help_text='First (hospital-time) day this bill covers.')
    period_end = models.DateField(null=True, blank=True, help_text='Last (hospital-time) day this bill covers.')
    # MySQL ignores conditional unique constraints: "<consultation_id>:<date>" is set ONLY on INTERIM bills, so the
    # midnight job can never create two bills for the same stay day. NULL on every other bill (many NULLs allowed).
    interim_key = models.CharField(max_length=40, null=True, blank=True, unique=True, editable=False)
    issued_at = models.DateTimeField(null=True, blank=True)
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='stay_bills_issued')
    revised_after_issue = models.BooleanField(default=False, help_text='A line was voided after the bill was issued (printed as "Revised").')

    # ── Stage 6B: payment ledger. NULL on every legacy bill (their single payment is payment_status/payment_method). ──
    payment_state = models.CharField(max_length=8, null=True, blank=True, choices=[('UNPAID', 'Unpaid'), ('PARTIAL', 'Partly paid'), ('PAID', 'Paid')],
                                     db_index=True, help_text='Set only once the bill has ledger payments (Stage 6B).')

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        super().clean()

        if self.is_walkin:
            if not self.walkin_name or not self.walkin_name.strip():
                raise ValidationError({'walkin_name': 'Walk-in patient name is required when is_walkin=True'})
            if self.patient is not None:
                raise ValidationError({'patient': 'Patient must be NULL for walk-in bills (is_walkin=True).'})
            if not self.branch_id:
                raise ValidationError({'branch': 'Branch is required for walk-in bills (no patient to derive it from).'})
        else:
            if self.patient is None and (not self.patient_name or not self.patient_name.strip()):
                raise ValidationError({'patient': 'Either patient (FK) or patient_name must be provided.'})
            if (self.walkin_name or self.walkin_phone or
                    self.walkin_gender or self.walkin_age is not None):
                raise ValidationError({
                    'walkin_fields': 'Walk-in patient fields must be empty for registered patient bills.'
                })

        # discount_amount is a flat amount (not a %), same as
        # ConsultationBill and LabBill — must be non-negative and cannot
        # exceed the pre-discount subtotal. Re-validated here server-side
        # regardless of what the frontend sends. subtotal is only
        # authoritative once bill items exist (see _recalculate_bill_totals),
        # so this only rejects a discount that's already provably too large
        # against the subtotal value currently on the instance.
        if self.discount_amount is not None and self.discount_amount < 0:
            raise ValidationError({'discount_amount': 'Discount amount cannot be negative.'})
        if self.discount_amount and self.subtotal is not None and self.discount_amount > self.subtotal:
            raise ValidationError({'discount_amount': 'Discount amount cannot exceed the bill subtotal.'})

    def save(self, *args, **kwargs):
        if not self.branch_id and self.patient_id:
            self.branch = self.patient.branch

        if not self.bill_number:
            with transaction.atomic():
                self.bill_number = _generate_pharmacy_bill_number(
                    self.bill_date or timezone.localdate(), self.branch
                )

        # FIX: Skip full_clean() on partial saves (update_fields=...) — these are
        # already-validated records being updated in place (status transitions, etc.).
        # Running full_clean() on a partial save can raise spurious validation errors.
        if not kwargs.get('update_fields'):
            self.full_clean()

        if not self.is_walkin and self.patient and not self.patient_name:
            self.patient_name = f"{self.patient.first_name} {self.patient.last_name}".strip()

        super().save(*args, **kwargs)

    def get_patient_name(self):
        if self.is_walkin:
            return self.walkin_name or 'Unknown'
        elif self.patient:
            return f"{self.patient.first_name} {self.patient.last_name}".strip()
        return self.patient_name or 'Unknown'

    def get_patient_phone(self):
        if self.is_walkin:
            return self.walkin_phone
        elif self.patient:
            return self.patient.phone
        return None

    def get_patient_gender(self):
        if self.is_walkin:
            return self.walkin_gender
        elif self.patient:
            return self.patient.gender
        return None

    def get_patient_age(self):
        if self.is_walkin:
            return self.walkin_age
        elif self.patient:
            return self.patient.age
        return None

    def get_patient_info_dict(self):
        if self.is_walkin:
            return {
                'type': 'walk-in',
                'name': self.walkin_name,
                'phone': self.walkin_phone,
                'gender': self.walkin_gender,
                'age': self.walkin_age,
            }
        elif self.patient:
            return {
                'type': 'registered',
                'mrd': self.patient.mrd_number,
                'patient_id': self.patient.patient_id,
                'name': f"{self.patient.first_name} {self.patient.last_name}",
                'phone': self.patient.phone,
                'gender': self.patient.gender,
                'age': self.patient.age,
                'place': self.patient.place,
            }
        return {'type': 'unknown', 'name': self.patient_name or 'Unknown'}

    @property
    def is_dispensed(self):
        """True when the bill has been fully paid and medicines dispensed."""
        return self.bill_status == 'PAID'

    def can_add_items(self):
        """Returns True when the bill is DRAFT or OPEN."""
        return self.bill_status in ['DRAFT', 'OPEN']

    def review_and_allocate_stock(self, reviewer, batch_assignments_data):
        """
        Pharmacist reviews bill, assigns batches, and allocates stock.
        
        Args:
            reviewer: User object (the pharmacist reviewing)
            batch_assignments_data: List of dicts with structure:
                [
                    {
                        'medicine_item_id': 123,
                        'batch_id': 456,
                        'selected_quantity': 10
                    },
                    ...
                ]
        
        Raises:
            ValidationError: If validation fails
        """
        if self.bill_status != 'DRAFT':
            raise ValidationError(
                f"Only DRAFT bills can be reviewed. Current status: {self.bill_status}"
            )
        
        if not batch_assignments_data:
            raise ValidationError("batch_assignments_data cannot be empty")
        
        with transaction.atomic():
            # Get all medicine items in this bill that need dispensing
            medicine_items = {
                item.item_id: item 
                for item in self.medicine_items.filter(is_dispensed=False)
            }
            
            if not medicine_items:
                raise ValidationError("No items to dispense in this bill")
            
            # Process each assignment
            for assignment_data in batch_assignments_data:
                medicine_item_id = assignment_data.get('medicine_item_id')
                batch_id = assignment_data.get('batch_id')
                selected_qty = assignment_data.get('selected_quantity')
                
                # Validate required fields
                if not all([medicine_item_id, batch_id, selected_qty]):
                    raise ValidationError(
                        "Each assignment must have medicine_item_id, batch_id, and selected_quantity"
                    )
                
                # Validate item exists in this bill
                if medicine_item_id not in medicine_items:
                    raise ValidationError(f"Medicine item {medicine_item_id} not found in this bill")
                
                medicine_item = medicine_items[medicine_item_id]
                
                # Validate batch exists AND belongs to this bill's own
                # branch — a bill can only ever be dispensed from its own
                # branch's stock, never another branch's.
                try:
                    batch = MedicineBatch.objects.select_related('medicine').get(batch_id=batch_id)
                except MedicineBatch.DoesNotExist:
                    raise ValidationError(f"Batch {batch_id} not found")

                if batch.medicine.branch_id != self.branch_id:
                    raise ValidationError(
                        f"Batch {batch.batch_number} belongs to a different branch's stock "
                        f"and cannot be used for this bill."
                    )
                
                # Validate batch is active
                if batch.status != 'ACTIVE':
                    raise ValidationError(
                        f"Batch {batch.batch_number} is {batch.status}, cannot use for dispensing"
                    )
                from pharmacist.expiry import expired_message, is_expired
                if is_expired(batch.expiry_date):
                    raise ValidationError(expired_message(batch.batch_number, batch.medicine.name, batch.expiry_date))
                
                # Check stock availability (physical - allocated)
                available = batch.get_available_quantity()
                if available < selected_qty:
                    raise ValidationError(
                        f"Insufficient stock in batch '{batch.batch_number}' for '{batch.medicine.name}'. "
                        f"Available: {available} (Physical: {batch.quantity}, "
                        f"Allocated: {batch.allocated_quantity}), Requested: {selected_qty}"
                    )
                
                # Check that selected quantity matches item requirement
                if selected_qty != medicine_item.quantity:
                    raise ValidationError(
                        f"Selected quantity ({selected_qty}) must match bill item quantity ({medicine_item.quantity})"
                    )
                
                # Create or update batch assignment
                PharmacyBillBatchAssignment.objects.update_or_create(
                    bill=self,
                    medicine_item=medicine_item,
                    defaults={
                        'batch': batch,
                        'selected_quantity': selected_qty
                    }
                )
                
                # ALLOCATE STOCK: Reserve this quantity for this bill
                MedicineBatch.objects.filter(batch_id=batch_id).update(
                    allocated_quantity=models.F('allocated_quantity') + selected_qty
                )
            
            # If we got here, all validations passed
            # Transition bill to READY status
            self.bill_status = 'READY'
            self.reviewed_by = reviewer
            self.reviewed_at = timezone.now()
            self.save(update_fields=['bill_status', 'reviewed_by', 'reviewed_at'])

    def deallocate_all_stock(self):
        """
        Deallocate stock for all batch assignments.
        Used when cancelling a READY bill.
        """
        with transaction.atomic():
            for assignment in self.batch_assignments.all():
                batch = assignment.batch
                # Reduce allocated quantity
                MedicineBatch.objects.filter(batch_id=batch.batch_id).update(
                    allocated_quantity=models.F('allocated_quantity') - assignment.selected_quantity
                )

    @transaction.atomic
    def finalize_dispense(self):
        """
        Deduct stock for every pending medicine item and mark them dispensed.
        Called ONLY from MarkBillPaidView after bill_status has been set to 'PAID'.
        """
        # STAGE 9 / D27(b) — lock ALL the batch rows this bill needs in ONE query, in the same order as
        # pharmacist/deduction.py (expiry ascending, nulls last, then pk), BEFORE reading any quantity.
        # Several lines (and several payments) may share one batch: needs are summed per batch, availability
        # is re-checked under the lock, and the UPDATE is guarded (quantity >= need) with its row count verified.
        pending_items = list(self.medicine_items.filter(is_dispensed=False).select_related('batch__medicine').order_by('pk'))
        med_need = {}
        for it in pending_items:
            med_need[it.batch_id] = med_need.get(it.batch_id, 0) + it.quantity
        locked_med = {}
        if med_need:
            locked_med = {b.pk: b.quantity for b in MedicineBatch.objects.select_for_update()
                          .filter(pk__in=list(med_need))
                          .order_by(models.F('expiry_date').asc(nulls_last=True), 'pk')}
        # EXPIRED stock can never be sold: a line added while the batch was valid is refused if it has expired by payment.
        from pharmacist.expiry import expired_message, is_expired
        for it in pending_items:
            if is_expired(it.batch.expiry_date):
                raise ValidationError(expired_message(it.batch.batch_number, it.batch.medicine.name, it.batch.expiry_date)
                                      + " Payment rolled back.")
        for bid, need in med_need.items():
            if locked_med.get(bid) is None or locked_med[bid] < need:
                b0 = next(i.batch for i in pending_items if i.batch_id == bid)
                raise ValidationError(
                    f"Insufficient stock for '{b0.medicine.name}' "
                    f"(batch {b0.batch_number}). "
                    f"Available: {locked_med.get(bid) or 0}, required: {need}. "
                    "Payment rolled back — please review the bill items."
                )

        for item in pending_items:
            batch = item.batch

            if MedicineBatch.objects.filter(pk=batch.pk, quantity__gte=item.quantity).update(
                    quantity=models.F('quantity') - item.quantity) != 1:
                raise ValidationError(
                    f"Insufficient stock for '{batch.medicine.name}' "
                    f"(batch {batch.batch_number}). "
                    f"Available: {MedicineBatch.objects.filter(pk=batch.pk).values_list('quantity', flat=True).first() or 0}, "
                    f"required: {item.quantity}. "
                    "Payment rolled back — please review the bill items."
                )
            batch.refresh_from_db()

            if batch.quantity == 0 and batch.status == 'ACTIVE':
                MedicineBatch.objects.filter(pk=batch.pk).update(status='DEPLETED')
                batch.status = 'DEPLETED'

            MedicineStockLog.objects.create(
                batch=batch,
                change_type='OUT',
                quantity_changed=-item.quantity,
                remarks=f"Dispensed — bill {self.bill_number}",
            )

            PharmacyBillMedicineItem.objects.filter(pk=item.pk).update(is_dispensed=True)
            _check_stock_alerts(batch)

        # General/FMCG items — no allocation step exists for these (stock is
        # only checked, not reserved, when added to the bill), so deduction
        # happens the same moment as medicines: when the bill is marked PAID.
        pending_general_items = list(self.general_items.filter(is_dispensed=False).select_related('batch__general_item').order_by('pk'))
        gen_need = {}
        for gi in pending_general_items:
            gen_need[gi.batch_id] = gen_need.get(gi.batch_id, 0) + gi.quantity
        locked_gen = {}
        if gen_need:
            locked_gen = {b.pk: b.quantity for b in GeneralItemBatch.objects.select_for_update()
                          .filter(pk__in=list(gen_need))
                          .order_by(models.F('expiry_date').asc(nulls_last=True), 'pk')}
        for gi in pending_general_items:
            if is_expired(gi.batch.expiry_date):
                raise ValidationError(expired_message(gi.batch.batch_number, gi.batch.general_item.name, gi.batch.expiry_date)
                                      + " Payment rolled back.")
        for bid, need in gen_need.items():
            if locked_gen.get(bid) is None or locked_gen[bid] < need:
                b0 = next(i.batch for i in pending_general_items if i.batch_id == bid)
                raise ValidationError(
                    f"Insufficient stock for '{b0.general_item.name}' "
                    f"(batch {b0.batch_number}). "
                    f"Available: {locked_gen.get(bid) or 0}, required: {need}. "
                    "Payment rolled back — please review the bill items."
                )

        for gi in pending_general_items:
            batch = gi.batch

            if GeneralItemBatch.objects.filter(pk=batch.pk, quantity__gte=gi.quantity).update(
                    quantity=models.F('quantity') - gi.quantity) != 1:
                raise ValidationError(
                    f"Insufficient stock for '{batch.general_item.name}' "
                    f"(batch {batch.batch_number}). "
                    f"Available: {GeneralItemBatch.objects.filter(pk=batch.pk).values_list('quantity', flat=True).first() or 0}, "
                    f"required: {gi.quantity}. "
                    "Payment rolled back — please review the bill items."
                )
            batch.refresh_from_db()

            if batch.quantity == 0 and batch.status == 'ACTIVE':
                GeneralItemBatch.objects.filter(pk=batch.pk).update(status='DEPLETED')
                batch.status = 'DEPLETED'

            GeneralItemStockLog.objects.create(
                batch=batch,
                change_type='OUT',
                quantity_changed=-gi.quantity,
                remarks=f"Dispensed — bill {self.bill_number}",
            )

            PharmacyBillGeneralItem.objects.filter(pk=gi.pk).update(is_dispensed=True)
            _check_general_item_alerts(batch)

    def cancel_bill(self):
        """Cancel a DRAFT, OPEN, READY, or COMPLETED bill."""
        if self.is_dispensed:
            raise ValidationError(
                "Cannot cancel a PAID bill — medicines have already been physically dispensed."
            )
        if self.bill_status not in ('DRAFT', 'OPEN', 'READY', 'COMPLETED'):
            raise ValidationError(
                f"Only DRAFT/OPEN/READY/COMPLETED bills can be cancelled. "
                f"Current status: '{self.bill_status}'."
            )
        
        # Deallocate stock if in READY status
        if self.bill_status == 'READY':
            self.deallocate_all_stock()
        
        self.bill_status = 'CANCELLED'
        self.save(update_fields=['bill_status'])

    def __str__(self):
        return f"PharmacyBill {self.bill_number} [{self.bill_status}]"

    class Meta:
        ordering = ['-bill_id']
        unique_together = [('branch', 'bill_number')]
        # Stage 9: manager reports filter a branch's bills by a created_at range (was a full table scan).
        indexes = [models.Index(fields=['branch', 'created_at'], name='bill_branch_created_idx')]


# ─────────────────────────────────────────────────────────
# Pharmacy Bill Batch Assignment - NEW MODEL
# ─────────────────────────────────────────────────────────
class PharmacyBillBatchAssignment(models.Model):
    """
    Tracks which batch a medicine will be dispensed from for a bill item.
    Created when pharmacist reviews a bill and assigns batches.
    This bridges the gap between a prescription and actual stock batches.
    """
    assignment_id = models.AutoField(primary_key=True)
    
    bill = models.ForeignKey(
        PharmacyBill,
        on_delete=models.CASCADE,
        related_name='batch_assignments',
        help_text='The PharmacyBill this assignment belongs to'
    )
    
    medicine_item = models.OneToOneField(
        'PharmacyBillMedicineItem',
        on_delete=models.CASCADE,
        related_name='batch_assignment',
        help_text='The medicine item in the bill'
    )
    
    batch = models.ForeignKey(
        MedicineBatch,
        on_delete=models.PROTECT,
        related_name='bill_assignments',
        help_text='The batch from which this item will be dispensed'
    )
    
    selected_quantity = models.PositiveIntegerField(
        help_text='Quantity from this specific batch to use for this bill item'
    )
    
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('bill', 'medicine_item')]
        ordering = ['assignment_id']
        indexes = [
            models.Index(fields=['bill']),
            models.Index(fields=['batch']),
        ]

    def __str__(self):
        return (
            f"Bill {self.bill.bill_id} - "
            f"{self.batch.medicine.name} "
            f"({self.selected_quantity} from batch {self.batch.batch_number})"
        )


# ─────────────────────────────────────────────────────────
# Pharmacy Bill — Medicine Item
# ─────────────────────────────────────────────────────────
class PharmacyBillMedicineItem(models.Model):
    item_id = models.AutoField(primary_key=True)
    bill    = models.ForeignKey(PharmacyBill,   on_delete=models.CASCADE,  related_name='medicine_items')
    batch   = models.ForeignKey(MedicineBatch,  on_delete=models.PROTECT,  related_name='bill_items')

    prescription_item = models.ForeignKey(
        'doctor.PrescriptionItem',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='pharmacy_bill_items',
        help_text='Original prescription item this was dispensed from',
    )

    quantity       = models.PositiveIntegerField()
    unit_mrp       = models.DecimalField(max_digits=10,  decimal_places=2)
    gst_percentage = models.DecimalField(max_digits=5,   decimal_places=2, default=0)
    item_total     = models.DecimalField(max_digits=12,  decimal_places=2, default=0)
    is_dispensed   = models.BooleanField(default=False)
    cancelled      = models.BooleanField(default=False, help_text='Stage 6B: cancelled through the refund flow (excluded from totals).')

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.unit_mrp       = self.batch.mrp
        self.gst_percentage = self.batch.gst_percentage
        self.item_total     = self.unit_mrp * self.quantity
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.batch.medicine.name} x{self.quantity}"

    class Meta:
        ordering = ['item_id']


# ─────────────────────────────────────────────────────────
# Pharmacy Bill — Procedure Item
# ─────────────────────────────────────────────────────────
class PharmacyBillProcedureItem(models.Model):
    item_id   = models.AutoField(primary_key=True)
    bill      = models.ForeignKey(PharmacyBill,            on_delete=models.CASCADE,  related_name='procedure_items')
    # Nullable: a bill line can either reference a real admin-managed catalog
    # Procedure, or be a one-off manual entry (see manual_description below).
    # Manual entries are typed by the pharmacist at billing time and are NOT
    # persisted as a new catalog Procedure — they're just a line on this
    # specific bill, so they never "leak" into the admin procedure picker
    # and never randomly reappear/stay fixed across other bills.
    procedure = models.ForeignKey(
        'administration.Procedure', on_delete=models.PROTECT,
        related_name='pharmacy_bill_items', null=True, blank=True,
    )
    manual_description = models.CharField(max_length=200, blank=True, null=True)
    quantity   = models.PositiveIntegerField(default=1)
    unit_charge = models.DecimalField(max_digits=10, decimal_places=2)
    item_total  = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    # Stage 4 (D46): GST % snapshot taken when the line is created. Default 0 => every existing line/bill is unchanged.
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    # Stage 4: nurse-recorded procedures (NULL on every legacy line).
    task_completion = models.OneToOneField('clinical.TaskCompletion', on_delete=models.PROTECT, null=True, blank=True,
                                           related_name='procedure_line')
    source = models.CharField(max_length=20, blank=True, default='')       # '', 'NURSE_ORDERED', 'NURSE_ADDED'
    given_at = models.DateTimeField(null=True, blank=True)
    # R9: corrections are voids, never deletes.
    voided = models.BooleanField(default=False, db_index=True)
    void_reason = models.CharField(max_length=300, blank=True, default='')
    void_action = models.CharField(max_length=20, blank=True, default='')
    voided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='procedure_lines_voided')
    voided_at = models.DateTimeField(null=True, blank=True)
    # Stage 6A (D11): the nurse set a time on a day whose bill was already issued -> line sits on the next bill, tagged.
    is_late_entry = models.BooleanField(default=False)
    late_for_date = models.DateField(null=True, blank=True)

    @property
    def display_name(self):
        return self.procedure.name if self.procedure_id else (self.manual_description or "Procedure")

    def save(self, *args, **kwargs):
        # unit_charge normally mirrors the catalog Procedure's charge, but
        # callers (e.g. the manual add-procedure flow) may set unit_charge
        # explicitly beforehand — required for manual entries since there's
        # no catalog Procedure to fall back to.
        if self.unit_charge is None:
            if not self.procedure_id:
                raise ValueError("unit_charge is required for manual procedure entries.")
            self.unit_charge = self.procedure.charge
        self.item_total = self.unit_charge * self.quantity
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.display_name} x{self.quantity}"

    class Meta:
        ordering = ['item_id']


# ─────────────────────────────────────────────────────────
# Helper: recalculate bill totals
# ─────────────────────────────────────────────────────────
def _recalculate_bill_totals(bill):
    """Recompute subtotal, gst_amount, total_amount, and bill_type for a PharmacyBill.

    Stage 4: also counts the nurse-recorded lines (administered medicines, supplies) and the GST snapshot on
    procedure lines. VOIDED lines (R9) are excluded. Every legacy line has voided=False and gst_percentage=0 on
    procedures, so legacy bills compute exactly as before (golden-bill tests).
    """
    from django.db.models import Sum

    med_items  = PharmacyBillMedicineItem.objects.filter(bill=bill, cancelled=False)
    proc_items = PharmacyBillProcedureItem.objects.filter(bill=bill, voided=False)
    gen_items  = PharmacyBillGeneralItem.objects.filter(bill=bill, cancelled=False)
    adm_items  = PharmacyBillAdministeredItem.objects.filter(bill=bill, voided=False)
    sup_items  = PharmacyBillSupplyItem.objects.filter(bill=bill, voided=False)
    svc_items  = StayBillServiceLine.objects.filter(bill=bill)         # Stage 6A: empty on every legacy bill

    def _gst_sum(qs):
        return qs.aggregate(
            g=Sum(models.ExpressionWrapper(
                models.F('item_total') * models.F('gst_percentage') / 100,
                output_field=models.DecimalField(),
            ))
        )['g'] or 0

    med_subtotal  = med_items.aggregate(s=Sum('item_total'))['s'] or 0
    gen_subtotal  = gen_items.aggregate(s=Sum('item_total'))['s'] or 0
    adm_subtotal  = adm_items.aggregate(s=Sum('item_total'))['s'] or 0
    sup_subtotal  = sup_items.aggregate(s=Sum('item_total'))['s'] or 0
    svc_subtotal  = svc_items.aggregate(s=Sum('item_total'))['s'] or 0
    gst           = (_gst_sum(med_items) + _gst_sum(gen_items) + _gst_sum(proc_items)
                     + _gst_sum(adm_items) + _gst_sum(sup_items) + _gst_sum(svc_items))
    proc_subtotal = proc_items.aggregate(s=Sum('item_total'))['s'] or 0

    subtotal = med_subtotal + gen_subtotal + proc_subtotal + adm_subtotal + sup_subtotal + svc_subtotal

    # Items on the bill can change after a discount was applied, so the
    # discount is re-clamped against the freshly computed subtotal here
    # rather than trusted as-is — never below 0, never more than subtotal.
    discount = bill.discount_amount or 0
    if discount < 0:
        discount = 0
    if discount > subtotal:
        discount = subtotal

    total = max(subtotal + gst + bill.margin_adjustment - discount, 0)

    has_med  = med_items.exists()
    has_gen  = gen_items.exists()
    has_proc = proc_items.exists()
    has_adm  = adm_items.exists()
    has_sup  = sup_items.exists()
    has_svc  = svc_items.exists()
    category_count = sum([has_med, has_gen, has_proc, has_adm, has_sup, has_svc])

    if category_count >= 2:
        bill_type = 'MIXED'
    elif has_proc:
        bill_type = 'PROCEDURE'
    elif has_gen:
        bill_type = 'GENERAL'
    elif has_adm:
        bill_type = 'BEDSIDE'
    elif has_sup:
        bill_type = 'SUPPLY'
    elif has_svc:
        bill_type = 'SERVICE'
    else:
        bill_type = 'MEDICINE'

    PharmacyBill.objects.filter(pk=bill.pk).update(
        subtotal=subtotal,
        gst_amount=gst,
        discount_amount=discount,
        total_amount=total,
        bill_type=bill_type,
    )

# pharmacist/models.py - FIXED VERSION (Return to Provider section)
# ═════════════════════════════════════════════════════════════════════════════
# This file shows the FIXED MedicineReturnToProvider model with proper fields
# ═════════════════════════════════════════════════════════════════════════════

from django.db import models, transaction
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.contrib.auth.models import User


# ─────────────────────────────────────────────────────────
# Medicine Return to Provider (expired / damaged / recall)
# ─────────────────────────────────────────────────────────
class MedicineReturnToProvider(models.Model):
    """
    ✅ FIXED MODEL - For returning medicines to provider
    
    Fields for selection:
    - medicine (via batch.medicine) - READ-ONLY (computed from batch)
    - batch - ForeignKey to MedicineBatch (USER SELECTS THIS)
    - quantity - PositiveIntegerField (USER ENTERS THIS)
    - reason - Choices field (USER SELECTS THIS)
    - reason_details - Additional notes (USER CAN ENTER)
    
    Workflow status:
    - REQUESTED: Initial state when pharmacist requests return
    - APPROVED: Manager approves the return request
    - REJECTED: Manager rejects the return request
    - COMPLETED: Return has been physically completed
    """
    
    RETURN_STATUS_CHOICES = [
        ('REQUESTED', 'Return Requested'),
        ('APPROVED',  'Approved'),
        ('REJECTED',  'Rejected'),
        ('COMPLETED', 'Completed'),
    ]
    
    REASON_CHOICES = [
        ('EXPIRED',   'Expired'),
        ('DAMAGED',   'Damaged'),
        ('DEFECTIVE', 'Defective'),
        ('RECALL',    'Recall'),
        ('OTHER',     'Other'),
    ]

    # Primary Key
    return_id = models.AutoField(primary_key=True)
    
    # ✅ MEDICINE SELECTION - User selects batch, medicine is derived
    batch = models.ForeignKey(
        'MedicineBatch',
        on_delete=models.PROTECT,
        related_name='provider_returns',
        help_text="Medicine batch to return to provider"
    )
    
    # ✅ QUANTITY SELECTION - User enters quantity to return
    quantity = models.PositiveIntegerField(
        help_text="Quantity to return to provider"
    )
    
    # ✅ REASON SELECTION - User selects reason for return
    reason = models.CharField(
        max_length=50,
        choices=REASON_CHOICES,
        default='EXPIRED',
        help_text="Reason for returning to provider"
    )
    
    # Additional reason details
    reason_details = models.TextField(
        blank=True,
        null=True,
        help_text="Additional details about the return reason"
    )

    # OPTIONAL — dealer this return is going back to, and how the
    # pharmacist expects it to be settled. Both optional: leaving dealer
    # blank keeps this exactly like a plain return with no ledger impact.
    # When dealer is set, a manager.DealerTransaction (CREDIT_NOTE,
    # PENDING) is auto-created for the manager to review/finalize.
    dealer = models.ForeignKey(
        'manager.Dealer', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='medicine_returns',
        help_text='Dealer this return is going back to (optional).',
    )
    SETTLEMENT_CHOICES = [
        ('CREDIT',   'Credit — carried forward against future orders'),
        ('REFUND',   'Cash refund'),
        ('EXCHANGE', 'Exchanged for other product(s)'),
    ]
    settlement_method = models.CharField(
        max_length=10, choices=SETTLEMENT_CHOICES, blank=True, null=True,
        help_text='How the pharmacist expects this return to be settled by the dealer (optional).',
    )

    # Refund owed by the supplier — quantity × the batch's purchase (cost)
    # price, NOT the MRP/selling price. Snapshotted at return time so later
    # edits to the medicine's price never change historical figures.
    # NOTE: matches migration 0014_supplyreturn_refund_amount_and_more,
    # which already added this column to the database — this field was
    # missing from the model source, which made every return-to-provider
    # request crash with "refund_amount is an invalid keyword argument".
    refund_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text="Refund due from the supplier — quantity × purchase (cost) price, not MRP."
    )

    # Status tracking
    status = models.CharField(
        max_length=15,
        choices=RETURN_STATUS_CHOICES,
        default='REQUESTED',
        help_text="Current status of the return request"
    )
    
    # User tracking
    requested_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='medicine_provider_returns_requested',
        help_text="Pharmacist who requested the return"
    )
    
    approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='medicine_provider_returns_approved',
        help_text="Manager who approved/rejected the return"
    )
    
    # Timestamps
    created_at = models.DateTimeField(
        default=timezone.now,
        editable=False,
        help_text="When the return request was created"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="When the return request was last updated"
    )
    
    def clean(self):
        """
        Validate the return request.

        Note: stock availability is checked and deducted BEFORE this
        record is created (see MedicineReturnToProviderCreateSerializer
        .save()). By the time this runs, the batch's quantity already
        reflects the deduction for *this* return, so we must not
        re-check quantity against the batch here - doing so would
        compare this return's own quantity against already-reduced
        stock and raise a false "insufficient quantity" error.
        """
        errors = {}
        
        if self.quantity <= 0:
            errors['quantity'] = 'Quantity must be greater than zero.'
        
        if self.batch_id and not MedicineBatch.objects.filter(pk=self.batch_id).exists():
            errors['batch'] = 'Batch not found.'
        
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        """
        Save the return request.

        Stock deduction happens once, at creation time, inside
        MedicineReturnToProviderCreateSerializer.save() (via an atomic
        F() .update() on MedicineBatch). It is intentionally NOT
        repeated here on a status change to 'COMPLETED' - the frontend
        has no separate approve/complete step, and doing it in both
        places would double-deduct stock.
        """
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"Provider Return {self.return_id} — "
            f"{self.batch.medicine.name} x{self.quantity} [{self.status}]"
        )

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = "Medicine Returns to Provider"
        indexes = [
            models.Index(fields=['status', '-created_at']),
            models.Index(fields=['batch', 'status']),
        ]


# ═════════════════════════════════════════════════════════════════════════
# SUPPLIES & CONSUMABLES
# ═════════════════════════════════════════════════════════════════════════
# Hospital consumable supplies that are NOT dispensable medicines — items
# purchased in bulk, tracked by stock level, consumed internally by wards/
# departments, and restocked from suppliers (syringes, gloves, IV sets,
# dressings, PPE, etc). Lives inside the pharmacist app (same module the
# pharmacist team already works in) rather than as a separate Django app,
# and is intentionally NOT wired into Medicine / MedicineBatch / PharmacyBill
# — it is a completely separate stock system.
# ═════════════════════════════════════════════════════════════════════════

class SupplyCategoryChoices(models.TextChoices):
    INJECTION    = 'INJECTION',    'Injection & Infusion'
    WOUND_CARE   = 'WOUND_CARE',   'Wound Care & Dressings'
    RESPIRATORY  = 'RESPIRATORY',  'Respiratory & Oxygen'
    PPE          = 'PPE',          'Personal Protective Equipment'
    URINARY      = 'URINARY',      'Urinary & Drainage'
    COLLECTION   = 'COLLECTION',   'Collection & Diagnostic'
    SURGICAL     = 'SURGICAL',     'Surgical & Procedure'
    HOUSEKEEPING = 'HOUSEKEEPING', 'Housekeeping & Safety'
    OTHER        = 'OTHER',        'Other'


class SupplyUnitChoices(models.TextChoices):
    PIECES  = 'PIECES',  'Pieces'
    BOXES   = 'BOXES',   'Boxes'
    PACKETS = 'PACKETS', 'Packets'
    ROLLS   = 'ROLLS',   'Rolls'
    PAIRS   = 'PAIRS',   'Pairs'
    LITRES  = 'LITRES',  'Litres'
    ML      = 'ML',      'Millilitres'
    CYLINDERS = 'CYLINDERS', 'Cylinders'
    VIALS   = 'VIALS',   'Vials'
    SETS    = 'SETS',    'Sets'
    STRIPS  = 'STRIPS',  'Strips'
    METRES  = 'METRES',  'Metres'
    KG      = 'KG',      'Kilograms'
    GRAMS   = 'GRAMS',   'Grams'


class SupplyItem(models.Model):
    """Catalogue entry — one row per product type (e.g. 'Syringe 5ml')."""
    item_id  = models.AutoField(primary_key=True)

    # ✅ FIX: no branch field — same gap as Medicine. branch FK +
    # branch-scoped unique_together on name.
    branch = models.ForeignKey(
        "administration.Branch",
        on_delete=models.PROTECT,
        related_name="supply_items",
    )

    name     = models.CharField(max_length=200)
    category = models.CharField(max_length=20, choices=SupplyCategoryChoices.choices, default=SupplyCategoryChoices.OTHER)
    unit     = models.CharField(max_length=10, choices=SupplyUnitChoices.choices, default=SupplyUnitChoices.PIECES)

    description = models.TextField(blank=True, null=True, help_text='Spec, size, brand notes')

    low_stock_threshold = models.PositiveIntegerField(default=10)
    is_active = models.BooleanField(default=True)

    # Stage 3 (D8, D22): housekeeping / PPE-type items are marked non-billable by the pharmacist or admin.
    # A non-billable item can be used without a price and never produces a bill line.
    is_billable = models.BooleanField(default=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def total_stock(self):
        # ✅ FIX: excludes PENDING_APPROVAL/REJECTED batches — a dealer-linked
        # batch awaiting manager sign-off (or one the manager rejected) must
        # not count as available stock. See SupplyBatch.BATCH_STATUS_CHOICES.
        agg = self.batches.filter(status='ACTIVE').aggregate(total=Sum('quantity'))
        return agg['total'] or 0

    @property
    def total_stock_value(self):
        """Current value of remaining stock across all ACTIVE batches (qty * unit_cost)."""
        agg = self.batches.filter(status='ACTIVE').aggregate(
            value=Sum(F('quantity') * F('unit_cost'), output_field=DecimalField())
        )
        return agg['value'] or 0

    @property
    def total_stock_mrp_value(self):
        """Stage 3: remaining stock at SELLING price (qty * MRP) across priced ACTIVE batches. Separate from the cost value."""
        agg = self.batches.filter(status='ACTIVE', mrp__isnull=False).aggregate(
            value=Sum(F('quantity') * F('mrp'), output_field=DecimalField())
        )
        return agg['value'] or 0

    @property
    def is_low_stock(self):
        return self.total_stock < self.low_stock_threshold

    def __str__(self):
        return self.name

    class Meta:
        ordering = ['category', 'name']
        unique_together = [('branch', 'name')]
        indexes = [
            models.Index(fields=['category']),
            models.Index(fields=['is_active']),
        ]


class SupplyBatch(models.Model):
    """A single purchase/receipt of a SupplyItem."""
    # ✅ NEW: same approval-gate concept as MedicineBatch/GeneralItemBatch
    # (see MedicineBatch.BATCH_STATUS_CHOICES for the full explanation).
    # SupplyBatch had no status field at all before — availability was
    # purely `quantity`-based — so ACTIVE is the new default and behaves
    # exactly like "no status field existed" for every batch with no
    # dealer link. Dealer-linked batches start PENDING_APPROVAL instead.
    BATCH_STATUS_CHOICES = [
        ('ACTIVE',           'Active'),
        ('DEPLETED',         'Depleted'),
        ('PENDING_APPROVAL', 'Pending manager approval'),
        ('REJECTED',         'Rejected — returned to dealer'),
    ]

    batch_id     = models.AutoField(primary_key=True)
    supply_item  = models.ForeignKey(SupplyItem, on_delete=models.CASCADE, related_name='batches')
    batch_number = models.CharField(max_length=100, blank=True, null=True, help_text='Supplier/invoice batch or lot number (required)')

    quantity          = models.PositiveIntegerField(help_text='Current remaining stock')
    original_quantity = models.PositiveIntegerField(help_text='Quantity at time of receipt, never changes')
    status = models.CharField(max_length=17, choices=BATCH_STATUS_CHOICES, default='ACTIVE')

    # unit_cost is the COST price (MOP) — what the hospital pays the supplier. Supplier returns use it. Never shown to nurses.
    unit_cost  = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='COST price (MOP) per unit — what the hospital paid.')
    total_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    # Stage 3 (D8, D22): SELLING price. Existing batches are backfilled price_pending=True and are blocked from
    # nurse use and billing until priced. A bill line stores a SNAPSHOT of these, so repricing never alters a bill.
    mrp = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, help_text='MRP — selling price per unit.')
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    price_pending = models.BooleanField(default=False, db_index=True, help_text='True until MRP (and a valid cost) are set.')

    supplier_name    = models.CharField(max_length=200, blank=True, null=True)
    supplier_contact = models.CharField(max_length=100, blank=True, null=True)
    invoice_number   = models.CharField(max_length=100, blank=True, null=True)

    # OPTIONAL — link to a manager.Dealer master record, distinct from the
    # free-text supplier_name/supplier_contact above (kept for backward
    # compatibility with existing batches). When set, a
    # manager.DealerTransaction (PURCHASE, PENDING) is auto-created.
    dealer = models.ForeignKey(
        'manager.Dealer', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='supply_batches',
        help_text='Dealer this stock was purchased from (optional).',
    )
    PURCHASE_SETTLEMENT_CHOICES = [
        ('CREDIT', 'Credit — to be paid later'),
        ('PAID',   'Paid in full on receipt'),
    ]
    settlement_method = models.CharField(
        max_length=10, choices=PURCHASE_SETTLEMENT_CHOICES, blank=True, null=True,
        help_text='How this purchase was/will be settled with the dealer (optional).',
    )

    purchase_date = models.DateField(default=timezone.localdate)
    expiry_date   = models.DateField(null=True, blank=True)

    notes = models.TextField(blank=True, null=True)

    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_batches_received')

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        # Only enforce "batch number required" when this batch is being
        # created, or when the caller is explicitly writing batch_number
        # itself. A plain quantity/notes update on an existing batch — e.g.
        # deducting stock on use, or a supplier return — must never be
        # blocked just because the batch pre-dates this field being made
        # mandatory (see the "legacy #<id>" batches shown in the UI).
        needs_check = self.pk is None or update_fields is None or 'batch_number' in update_fields
        if needs_check:
            if self.batch_number:
                self.batch_number = str(self.batch_number).strip()
            if not self.batch_number:
                raise ValidationError("Batch number is required and must be entered manually.")

        # ✅ FIX: original_quantity/unit_cost can arrive here as plain strings
        # (e.g. any call site that builds/updates this model without going
        # through a DRF DecimalField, or a Python attribute that was never
        # cast). `int * str` does NOT raise — it silently repeats the string
        # (e.g. 100 * "2.50" -> "2.502.502.50..."), which then fails deep in
        # the DB layer with a cryptic "not a valid decimal" error, or worse,
        # gets truncated/corrupted on write. Coerce explicitly and fail loudly
        # with a clean validation error instead.
        from decimal import Decimal, InvalidOperation
        try:
            qty = Decimal(str(self.original_quantity)) if self.original_quantity not in (None, '') else Decimal('0')
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("original_quantity must be a valid whole number.")
        try:
            cost = Decimal(str(self.unit_cost)) if self.unit_cost not in (None, '') else Decimal('0')
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("unit_cost must be a valid decimal number.")

        # Stage 3: MRP sanity (mirrors GeneralItemBatch). Legacy batches have no MRP, so they are never affected.
        if self.mrp is not None:
            try:
                mrp = Decimal(str(self.mrp))
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError("mrp must be a valid decimal number.")
            if mrp <= 0:
                raise ValidationError("MRP must be greater than zero.")
            if cost > mrp:
                raise ValidationError(f"Cost price (₹{cost}) cannot be greater than MRP (₹{mrp}).")
        try:
            gst = Decimal(str(self.gst_percentage if self.gst_percentage is not None else 0))
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("gst_percentage must be a valid decimal number.")
        if not (Decimal('0') <= gst <= Decimal('100')):
            raise ValidationError("GST percentage must be between 0 and 100.")

        self.total_cost = qty * cost
        super().save(*args, **kwargs)

    @property
    def is_priced(self):
        """Both prices present and consistent: cost > 0, MRP > 0, cost <= MRP."""
        from decimal import Decimal, InvalidOperation
        try:
            mrp = Decimal(str(self.mrp)) if self.mrp not in (None, '') else Decimal('0')
            cost = Decimal(str(self.unit_cost)) if self.unit_cost not in (None, '') else Decimal('0')
        except (InvalidOperation, TypeError, ValueError):
            return False
        return mrp > 0 and cost > 0 and cost <= mrp

    @property
    def remaining_percentage(self):
        if not self.original_quantity:
            return 0
        return round((self.quantity / self.original_quantity) * 100, 1)

    @property
    def is_expiring_soon(self):
        if not self.expiry_date:
            return False
        return self.expiry_date <= timezone.localdate() + timedelta(days=30)

    def __str__(self):
        return f"{self.supply_item.name} — {self.purchase_date}"

    class Meta:
        ordering = ['-purchase_date', '-batch_id']
        indexes = [
            models.Index(fields=['supply_item']),
            models.Index(fields=['expiry_date']),
            models.Index(fields=['batch_number'], name='pharmacist__batch_n_a1f3c2_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['supply_item', 'batch_number'],
                name='unique_batch_number_per_supply_item',
            ),
        ]


class SupplyUsageLog(models.Model):
    """Every deduction from supply stock (issued to a ward/department)."""
    log_id       = models.AutoField(primary_key=True)
    supply_item  = models.ForeignKey(SupplyItem, on_delete=models.CASCADE, related_name='usage_logs')
    batch        = models.ForeignKey(SupplyBatch, on_delete=models.CASCADE, null=True, blank=True, related_name='usage_logs')

    quantity_used = models.PositiveIntegerField()
    department    = models.CharField(max_length=100, blank=True, null=True)
    used_by       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_usage_logs')
    notes         = models.CharField(max_length=300, blank=True, null=True)
    balance_after = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Item's total remaining stock (across all batches) immediately after this issue"
    )

    used_at = models.DateTimeField(auto_now_add=True)

    # ── Stage 4 (additive, all nullable / defaulted): patient-wise bedside usage ──
    patient = models.ForeignKey('reception.Patient', on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_usage_logs')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_usage_logs')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_usage_logs')
    order = models.ForeignKey('clinical.Order', on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_usage_logs',
                              help_text='Optional procedure order this item was used for.')
    source = models.CharField(max_length=10, blank=True, default='')            # '' (legacy) | NURSE | PHARMACIST
    effective_at = models.DateTimeField(null=True, blank=True, help_text='Nurse-set time the item was actually used (D11).')
    mrp_snapshot = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    gst_snapshot = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    billable = models.BooleanField(default=False, help_text='True when this use produced a bill line.')
    # Stage 5: set when the item was posted as part of a procedure kit, so a nurse undo of the procedure can find it.
    task_completion = models.ForeignKey('clinical.TaskCompletion', on_delete=models.SET_NULL, null=True, blank=True, related_name='kit_usage_logs')
    voided = models.BooleanField(default=False, db_index=True)
    void_reason = models.CharField(max_length=300, blank=True, default='')
    void_action = models.CharField(max_length=20, blank=True, default='')       # RETURN_TO_STOCK | WRITE_OFF
    voided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_usage_voided')
    voided_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.supply_item.name} x{self.quantity_used} — {self.department or 'N/A'}"

    class Meta:
        ordering = ['-used_at']
        indexes = [
            models.Index(fields=['supply_item']),
            models.Index(fields=['department']),
            models.Index(fields=['-used_at']),
        ]


class SupplyReturnReasonChoices(models.TextChoices):
    EXPIRED   = 'EXPIRED', 'Expired'
    DAMAGED   = 'DAMAGED', 'Damaged'
    DEFECTIVE = 'DEFECTIVE', 'Defective'
    RECALL    = 'RECALL', 'Recall'
    EXCESS    = 'EXCESS', 'Excess / Over-ordered'
    OTHER     = 'OTHER', 'Other'


class SupplyReturn(models.Model):
    """A record of stock returned from a SupplyBatch back to the supplier."""
    return_id   = models.AutoField(primary_key=True)
    supply_item = models.ForeignKey(SupplyItem, on_delete=models.CASCADE, related_name='returns')
    batch       = models.ForeignKey(SupplyBatch, on_delete=models.CASCADE, related_name='returns')

    quantity_returned = models.PositiveIntegerField()
    reason = models.CharField(
        max_length=20,
        choices=SupplyReturnReasonChoices.choices,
        default=SupplyReturnReasonChoices.OTHER,
        help_text='Why this stock is being returned',
    )
    reason_details = models.CharField(
        max_length=300, blank=True, null=True,
        help_text='Extra detail about the reason',
    )
    reference_number = models.CharField(
        max_length=100, blank=True, null=True,
        help_text='Supplier credit note / RMA number',
    )

    # OPTIONAL — see MedicineReturnToProvider.dealer/settlement_method above
    # for the full explanation; identical pattern here for supplies.
    dealer = models.ForeignKey(
        'manager.Dealer', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='supply_returns',
        help_text='Dealer this return is going back to (optional).',
    )
    SETTLEMENT_CHOICES = [
        ('CREDIT',   'Credit — carried forward against future orders'),
        ('REFUND',   'Cash refund'),
        ('EXCHANGE', 'Exchanged for other product(s)'),
    ]
    settlement_method = models.CharField(
        max_length=10, choices=SETTLEMENT_CHOICES, blank=True, null=True,
        help_text='How the pharmacist expects this return to be settled by the dealer (optional).',
    )

    # Refund owed by the supplier — quantity returned × the batch's purchase
    # (unit) cost, NOT an MRP/selling price. Snapshotted at return time.
    # NOTE: matches migration 0014_supplyreturn_refund_amount_and_more,
    # which already added this column to the database — this field was
    # missing from the model source, which made every return-to-provider
    # request crash with "refund_amount is an invalid keyword argument".
    refund_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text=(
            "Refund owed by the supplier — quantity returned × the batch's purchase "
            "(unit) cost, NOT the MRP/selling price. Snapshotted at return time."
        ),
    )

    returned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_returns')
    returned_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.supply_item.name} x{self.quantity_returned} returned — {self.get_reason_display()}"

    class Meta:
        ordering = ['-returned_at']
        indexes = [
            models.Index(fields=['supply_item'], name='pharm_ret_item_idx'),
            models.Index(fields=['batch'], name='pharm_ret_batch_idx'),
        ]


class SupplyStockAlert(models.Model):
    """Auto-generated low-stock flag for a SupplyItem — one row per item,
    reused across its whole open→resolved→reopened lifecycle (see
    ``supply_item`` uniqueness below)."""
    alert_id    = models.AutoField(primary_key=True)
    # ✅ FIX: unique=True (was a non-unique FK backed only by the flawed
    # ('supply_item', 'is_resolved') unique_together below). One alert row
    # per item is created once and updated in place forever after; there is
    # nothing left to collide with, so resolving it a second/third/Nth time
    # can never raise an IntegrityError the way the old design could.
    supply_item = models.OneToOneField(SupplyItem, on_delete=models.CASCADE, related_name='alerts')

    current_stock = models.PositiveIntegerField()
    threshold     = models.PositiveIntegerField()
    is_resolved   = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    resolved_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Low stock — {self.supply_item.name}"

    class Meta:
        ordering = ['-created_at']


# ─────────────────────────────────────────────────────────
# General / Retail (FMCG) Items — diapers, tissues, soap,
# shampoo, toothpaste, chocolates, etc.
#
# These are NOT prescription medicines (no generic_name/route/strength)
# and NOT internal ward consumables (no "issue to department" concept —
# see SupplyItem above). They are ordinary retail products sold straight
# to a walk-in/registered patient through a PharmacyBill, exactly like a
# medicine line, which is why this mirrors Medicine/MedicineBatch/
# PharmacyBillMedicineItem field-for-field.
# ─────────────────────────────────────────────────────────
class GeneralItemCategoryChoices(models.TextChoices):
    BABY_CARE     = 'BABY_CARE',     'Baby Care'
    PERSONAL_CARE = 'PERSONAL_CARE', 'Personal Care & Toiletries'
    FOOD_BEVERAGE = 'FOOD_BEVERAGE', 'Food & Beverages'
    HOUSEHOLD     = 'HOUSEHOLD',     'Household & Cleaning'
    STATIONERY    = 'STATIONERY',    'Stationery & Sundries'
    OTHER         = 'OTHER',         'Other'


class GeneralItem(models.Model):
    """Catalogue entry for a sellable non-medicine retail product."""
    item_id     = models.AutoField(primary_key=True)

    # ✅ FIX: no branch field — same gap as Medicine/SupplyItem. branch FK +
    # branch-scoped unique_together on name.
    branch = models.ForeignKey(
        "administration.Branch",
        on_delete=models.PROTECT,
        related_name="general_items",
    )

    name        = models.CharField(max_length=255)
    brand       = models.CharField(max_length=150, blank=True, null=True)
    category    = models.CharField(
        max_length=20,
        choices=GeneralItemCategoryChoices.choices,
        default=GeneralItemCategoryChoices.OTHER,
    )
    unit        = models.CharField(max_length=50, blank=True, null=True, help_text="e.g. 'pack', 'piece', 'bottle'")
    description = models.TextField(blank=True, null=True)
    is_active   = models.BooleanField(default=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def total_stock(self):
        total = 0
        for batch in self.batches.filter(status='ACTIVE'):
            total += max(0, batch.quantity - batch.allocated_quantity)
        return total

    def __str__(self):
        return f"{self.name} ({self.brand})" if self.brand else self.name

    class Meta:
        ordering = ['category', 'name']
        unique_together = [('branch', 'name')]
        indexes = [
            models.Index(fields=['category']),
            models.Index(fields=['is_active']),
        ]


class GeneralItemBatch(models.Model):
    """Stock batch for a GeneralItem — same purchase/pricing/reorder shape as MedicineBatch."""
    # ✅ NEW: PENDING_APPROVAL / REJECTED — same approval gate as
    # MedicineBatch.BATCH_STATUS_CHOICES above; see that comment for the
    # full explanation.
    BATCH_STATUS_CHOICES = [
        ('ACTIVE',            'Active'),
        ('EXPIRED',           'Expired'),
        ('DEPLETED',          'Depleted'),
        ('PENDING_APPROVAL',  'Pending manager approval'),
        ('REJECTED',          'Rejected — returned to dealer'),
    ]

    batch_id     = models.AutoField(primary_key=True)
    general_item = models.ForeignKey(GeneralItem, on_delete=models.CASCADE, related_name='batches')
    batch_number = models.CharField(max_length=100)

    dealer = models.ForeignKey(
        'manager.Dealer', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='general_item_batches',
        help_text='Dealer this stock was purchased from (optional).',
    )
    settlement_method = models.CharField(
        max_length=10,
        choices=[('CREDIT', 'Credit — to be paid later'), ('PAID', 'Paid in full on receipt')],
        blank=True, null=True,
    )

    quantity           = models.PositiveIntegerField(default=0)
    allocated_quantity = models.PositiveIntegerField(default=0)

    cost_price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    mrp        = models.DecimalField(max_digits=10, decimal_places=2)

    gst_percentage      = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    low_stock_threshold = models.PositiveIntegerField(default=10)

    # Optional — unlike medicines, many FMCG items (soap, tissues) never expire.
    expiry_date = models.DateField(null=True, blank=True)
    status      = models.CharField(max_length=17, choices=BATCH_STATUS_CHOICES, default='ACTIVE')

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def get_available_quantity(self):
        return max(0, self.quantity - self.allocated_quantity)

    @property
    def is_expiring_soon(self):
        if not self.expiry_date:
            return False
        return self.expiry_date <= timezone.localdate() + timedelta(days=30)

    def clean(self):
        if self.cost_price and self.mrp and self.cost_price > self.mrp:
            raise ValidationError({'cost_price': f'Cost price (₹{self.cost_price}) cannot be greater than MRP (₹{self.mrp})'})

    def __str__(self):
        return f"{self.general_item.name} — batch {self.batch_number}"

    class Meta:
        ordering = ['general_item__name', 'expiry_date']
        indexes = [
            models.Index(fields=['general_item']),
            models.Index(fields=['status']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['general_item', 'batch_number'], name='unique_batch_number_per_general_item'),
        ]


class GeneralItemStockLog(models.Model):
    CHANGE_TYPE_CHOICES = [
        ('IN',     'Stock In'),
        ('OUT',    'Dispensed'),
        ('RETURN', 'Return'),
        ('ADJUST', 'Adjustment'),
    ]
    log_id           = models.AutoField(primary_key=True)
    batch            = models.ForeignKey(GeneralItemBatch, on_delete=models.CASCADE, related_name='stock_logs')
    change_type      = models.CharField(max_length=10, choices=CHANGE_TYPE_CHOICES)
    quantity_changed = models.IntegerField()
    remarks          = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self):
        return f"{self.batch} | {self.change_type} {self.quantity_changed}"

    class Meta:
        ordering = ['-created_at']


class GeneralItemStockAlert(models.Model):
    ALERT_TYPE_CHOICES = [
        ('LOW_STOCK', 'Low Stock'),
        ('EXPIRY',    'Near Expiry / Expired'),
    ]
    alert_id    = models.AutoField(primary_key=True)
    batch       = models.ForeignKey(GeneralItemBatch, on_delete=models.CASCADE, related_name='alerts')
    alert_type  = models.CharField(max_length=15, choices=ALERT_TYPE_CHOICES)
    is_resolved = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self):
        return f"{self.alert_type} — {self.batch}"

    class Meta:
        ordering = ['-created_at']
        unique_together = [('batch', 'alert_type')]


def _check_general_item_alerts(batch):
    """Mirrors _check_stock_alerts() but for GeneralItemBatch."""
    today = timezone.localdate()

    if batch.quantity <= batch.low_stock_threshold and batch.status == 'ACTIVE':
        GeneralItemStockAlert.objects.update_or_create(
            batch=batch, alert_type='LOW_STOCK', defaults={'is_resolved': False},
        )
    else:
        GeneralItemStockAlert.objects.filter(
            batch=batch, alert_type='LOW_STOCK', is_resolved=False
        ).update(is_resolved=True)

    # Expiry alert — see the matching comment in _check_stock_alerts()
    # above: excludes DEPLETED batches (e.g. fully returned stock) so a
    # batch with zero remaining quantity stops being flagged as
    # "expiring soon" just because its date happens to be near/past.
    if batch.expiry_date and batch.status != 'DEPLETED' and batch.expiry_date <= today + timedelta(days=30):
        GeneralItemStockAlert.objects.update_or_create(
            batch=batch, alert_type='EXPIRY', defaults={'is_resolved': False},
        )
    else:
        GeneralItemStockAlert.objects.filter(
            batch=batch, alert_type='EXPIRY', is_resolved=False
        ).update(is_resolved=True)


class PharmacyBillGeneralItem(models.Model):
    """A general/FMCG retail line item on a PharmacyBill — same shape as PharmacyBillMedicineItem."""
    item_id = models.AutoField(primary_key=True)
    bill    = models.ForeignKey(PharmacyBill,       on_delete=models.CASCADE, related_name='general_items')
    batch   = models.ForeignKey(GeneralItemBatch,   on_delete=models.PROTECT, related_name='bill_items')

    quantity       = models.PositiveIntegerField()
    unit_mrp       = models.DecimalField(max_digits=10, decimal_places=2)
    gst_percentage = models.DecimalField(max_digits=5,  decimal_places=2, default=0)
    item_total     = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    is_dispensed   = models.BooleanField(default=False)
    cancelled      = models.BooleanField(default=False, help_text='Stage 6B: cancelled through the refund flow (excluded from totals).')

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.unit_mrp       = self.batch.mrp
        self.gst_percentage = self.batch.gst_percentage
        self.item_total     = self.unit_mrp * self.quantity
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.batch.general_item.name} x{self.quantity}"

    class Meta:
        ordering = ['item_id']


class GeneralItemReturnReasonChoices(models.TextChoices):
    EXPIRED   = 'EXPIRED', 'Expired'
    DAMAGED   = 'DAMAGED', 'Damaged'
    DEFECTIVE = 'DEFECTIVE', 'Defective'
    RECALL    = 'RECALL', 'Recall'
    EXCESS    = 'EXCESS', 'Excess / Over-ordered'
    OTHER     = 'OTHER', 'Other'


class GeneralItemReturn(models.Model):
    """A record of general/FMCG stock returned from a GeneralItemBatch back
    to the dealer/provider it was purchased from. Mirrors SupplyReturn."""
    return_id    = models.AutoField(primary_key=True)
    general_item = models.ForeignKey(GeneralItem, on_delete=models.CASCADE, related_name='returns')
    batch        = models.ForeignKey(GeneralItemBatch, on_delete=models.CASCADE, related_name='returns')

    quantity_returned = models.PositiveIntegerField()
    reason = models.CharField(
        max_length=20,
        choices=GeneralItemReturnReasonChoices.choices,
        default=GeneralItemReturnReasonChoices.OTHER,
        help_text='Why this stock is being returned',
    )
    reason_details = models.CharField(max_length=300, blank=True, null=True)
    reference_number = models.CharField(
        max_length=100, blank=True, null=True,
        help_text='Supplier credit note / RMA number',
    )

    dealer = models.ForeignKey(
        'manager.Dealer', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='general_item_returns',
        help_text='Dealer this return is going back to (optional).',
    )
    SETTLEMENT_CHOICES = [
        ('CREDIT',   'Credit — carried forward against future orders'),
        ('REFUND',   'Cash refund'),
        ('EXCHANGE', 'Exchanged for other product(s)'),
    ]
    settlement_method = models.CharField(
        max_length=10, choices=SETTLEMENT_CHOICES, blank=True, null=True,
        help_text='How the pharmacist expects this return to be settled by the dealer (optional).',
    )

    # Refund owed by the dealer — quantity returned × the batch's purchase
    # (cost) price, NOT the MRP/selling price. Snapshotted at return time.
    refund_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text="Refund owed by the dealer — quantity returned × the batch's cost price.",
    )

    returned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='general_item_returns')
    returned_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.general_item.name} x{self.quantity_returned} returned — {self.get_reason_display()}"

    class Meta:
        ordering = ['-returned_at']
        indexes = [
            models.Index(fields=['general_item'], name='pharm_gi_ret_item_idx'),
            models.Index(fields=['batch'], name='pharm_gi_ret_batch_idx'),
        ]


def _check_supply_alerts(supply_item):
    """
    Open/reopen or auto-resolve the single low-stock alert row for a
    SupplyItem, called after any stock deduction/addition/adjustment.
    """
    total_stock = supply_item.total_stock
    threshold = supply_item.low_stock_threshold

    if total_stock < threshold:
        SupplyStockAlert.objects.update_or_create(
            supply_item=supply_item,
            defaults={
                'current_stock': total_stock,
                'threshold': threshold,
                'is_resolved': False,
                'resolved_at': None,
            },
        )
    else:
        SupplyStockAlert.objects.filter(supply_item=supply_item, is_resolved=False).update(
            is_resolved=True, resolved_at=timezone.now(),
        )


# ═════════════════════════════════════════════════════════════════════════════
# Stage 4 — bedside (nurse-recorded) billing lines
# ═════════════════════════════════════════════════════════════════════════════
# These are SEPARATE from PharmacyBillMedicineItem / PharmacyBillGeneralItem on purpose: finalize_dispense() deducts
# every medicine/general line that is not yet dispensed when a bill is paid, and bedside medicines are ALREADY GIVEN
# (stock was deducted when the nurse recorded the dose, D5/D34). Using separate tables makes a second deduction at
# payment impossible.

class VoidAction(models.TextChoices):
    RETURN_TO_STOCK = 'RETURN_TO_STOCK', 'Return to stock'
    WRITE_OFF = 'WRITE_OFF', 'Write off'


class IdempotencyKey(models.Model):
    """Safe retry (H11) for actions that have no natural unique column. The first request stores its response."""
    key = models.CharField(max_length=64, unique=True)
    scope = models.CharField(max_length=30)
    response = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)


class PatientContainer(models.Model):
    """D52 — a bottle/tube opened for ONE patient. The first dose deducts and bills it; later doses bill nothing."""
    STATUS_CHOICES = [('OPEN', 'Open'), ('FINISHED', 'Finished'), ('VOIDED', 'Voided')]

    container_id = models.AutoField(primary_key=True)
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='patient_containers')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.SET_NULL, null=True, blank=True, related_name='patient_containers')
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT, related_name='patient_containers')
    batch = models.ForeignKey(MedicineBatch, on_delete=models.PROTECT, related_name='patient_containers')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='OPEN', db_index=True)
    # MySQL ignores conditional unique constraints: open_key is set only while OPEN, so at most ONE open container
    # per (consultation, medicine); NULLs are unlimited.
    open_key = models.CharField(max_length=60, null=True, blank=True, unique=True, editable=False)
    opened_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='containers_opened')
    opened_at = models.DateTimeField(default=timezone.now)
    finished_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='containers_finished')
    finished_at = models.DateTimeField(null=True, blank=True)
    close_reason = models.CharField(max_length=20, blank=True, default='')   # NURSE | ORDER_STOPPED | DISCHARGE | VOIDED

    class Meta:
        ordering = ['-container_id']
        indexes = [models.Index(fields=['consultation', 'status'])]

    def save(self, *args, **kwargs):
        self.open_key = f"{self.consultation_id}:{self.medicine_id}" if self.status == 'OPEN' else None
        uf = kwargs.get('update_fields')
        if uf is not None and 'status' in uf and 'open_key' not in uf:
            kwargs['update_fields'] = list(uf) + ['open_key']
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Container #{self.container_id} {self.medicine_id} [{self.status}]"


class PharmacyBillAdministeredItem(models.Model):
    """A medicine GIVEN at the bedside (D5). Stock was already deducted; nothing is dispensed at payment (D34)."""
    item_id = models.AutoField(primary_key=True)
    bill = models.ForeignKey(PharmacyBill, on_delete=models.CASCADE, related_name='administered_items')
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT, related_name='administered_items')
    batch = models.ForeignKey(MedicineBatch, on_delete=models.PROTECT, related_name='administered_items')
    # One dose can span two batches (oldest expiry first), so a completion may own one line PER batch.
    task_completion = models.ForeignKey('clinical.TaskCompletion', on_delete=models.PROTECT, related_name='administered_lines')
    container = models.ForeignKey(PatientContainer, on_delete=models.PROTECT, null=True, blank=True, related_name='lines')

    quantity = models.PositiveIntegerField()
    unit_mrp = models.DecimalField(max_digits=10, decimal_places=2)            # snapshot
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)   # snapshot
    item_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)      # EXCLUDES GST (R5)
    source = models.CharField(max_length=20, default='NURSE_TASK')              # NURSE_TASK | NURSE_PRN
    given_at = models.DateTimeField()
    stock_log = models.ForeignKey(MedicineStockLog, on_delete=models.PROTECT, null=True, blank=True, related_name='administered_lines')
    return_stock_log = models.ForeignKey(MedicineStockLog, on_delete=models.PROTECT, null=True, blank=True, related_name='returned_administered_lines')

    voided = models.BooleanField(default=False, db_index=True)
    void_reason = models.CharField(max_length=300, blank=True, default='')
    void_action = models.CharField(max_length=20, choices=VoidAction.choices, blank=True, default='')
    voided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='administered_lines_voided')
    voided_at = models.DateTimeField(null=True, blank=True)
    # Stage 6A (D11): the nurse set a time on a day whose bill was already issued -> line sits on the next bill, tagged.
    is_late_entry = models.BooleanField(default=False)
    late_for_date = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['item_id']
        unique_together = [('task_completion', 'batch')]

    def save(self, *args, **kwargs):
        if kwargs.get('update_fields') is None:
            self.item_total = money_total(self.unit_mrp, self.quantity)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.medicine_id} x{self.quantity} (given)"


class PharmacyBillSupplyItem(models.Model):
    """A supply / surgical item used on a patient (D8/D9). Billed in its own section, separate from procedures."""
    item_id = models.AutoField(primary_key=True)
    bill = models.ForeignKey(PharmacyBill, on_delete=models.CASCADE, related_name='supply_items')
    supply_item = models.ForeignKey(SupplyItem, on_delete=models.PROTECT, related_name='bill_lines')
    batch = models.ForeignKey(SupplyBatch, on_delete=models.PROTECT, related_name='bill_lines')
    usage_log = models.OneToOneField(SupplyUsageLog, on_delete=models.PROTECT, related_name='bill_line')

    quantity = models.PositiveIntegerField()
    unit_mrp = models.DecimalField(max_digits=10, decimal_places=2)
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    item_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    used_at = models.DateTimeField()

    voided = models.BooleanField(default=False, db_index=True)
    void_reason = models.CharField(max_length=300, blank=True, default='')
    void_action = models.CharField(max_length=20, choices=VoidAction.choices, blank=True, default='')
    voided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='supply_lines_voided')
    voided_at = models.DateTimeField(null=True, blank=True)
    # Stage 6A (D11): the nurse set a time on a day whose bill was already issued -> line sits on the next bill, tagged.
    is_late_entry = models.BooleanField(default=False)
    late_for_date = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['item_id']

    def save(self, *args, **kwargs):
        if kwargs.get('update_fields') is None:
            self.item_total = money_total(self.unit_mrp, self.quantity)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.supply_item_id} x{self.quantity} (supply)"


class PatientContainerDose(models.Model):
    """A later dose taken from an already-open container: no stock, no bill — recorded so reconciliation can see it."""
    container = models.ForeignKey(PatientContainer, on_delete=models.PROTECT, related_name='doses')
    completion = models.OneToOneField('clinical.TaskCompletion', on_delete=models.PROTECT, related_name='container_dose')
    voided = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)


def money_total(unit, qty):
    """item_total = unit price x quantity, 2 dp half-up (R5). GST is NOT included."""
    from decimal import Decimal, ROUND_HALF_UP
    return (Decimal(str(unit)) * int(qty)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


# ═════════════════════════════════════════════════════════════════════════════
# Stage 6A — stay account and discharge-bill service lines
# ═════════════════════════════════════════════════════════════════════════════
# Kinds that can carry nurse-recorded LINES, and every kind that must stay out of the prescribed-medicines screens.
NURSE_LINE_KINDS = ('TREATMENT', 'OP_TREATMENT', 'INTERIM', 'TOPUP')
NURSE_BILL_KINDS = NURSE_LINE_KINDS + ('FINAL',)
STAY_ACCOUNT_KINDS = ('INTERIM', 'TOPUP', 'FINAL')


class StayAccount(models.Model):
    """
    The running account of ONE consultation's Observation / IP stay (D2: it continues when Observation becomes IP, so
    it is keyed on the consultation and `stay` always points to the latest stay of the chain).

    Totals are NEVER stored: they are computed from the bills (pharmacist.stay_billing.account_summary), so they
    cannot drift. Status only records where the account is in its life.
    """
    STATUS_CHOICES = [('OPEN', 'Open'), ('FINAL_ISSUED', 'Discharge bill issued'), ('CLOSED', 'Closed (discharged)')]   # CLOSED: Stage 8

    account_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='stay_accounts')
    consultation = models.OneToOneField('doctor.Consultation', on_delete=models.PROTECT, related_name='stay_account')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.PROTECT, related_name='accounts')
    status = models.CharField(max_length=14, choices=STATUS_CHOICES, default='OPEN', db_index=True)
    final_bill = models.ForeignKey(PharmacyBill, on_delete=models.SET_NULL, null=True, blank=True, related_name='final_of_accounts')
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-account_id']

    @classmethod
    def ensure(cls, consultation, stay):
        """The account of this consultation (created on first use). `stay` follows an Observation -> IP conversion."""
        acc, created = cls.objects.get_or_create(
            consultation=consultation, defaults={'branch_id': stay.branch_id, 'stay': stay})
        if not created and acc.stay_id != stay.pk:
            acc.stay = stay
            acc.save(update_fields=['stay', 'updated_at'])
        return acc

    def __str__(self):
        return f"StayAccount #{self.account_id} (consultation {self.consultation_id}) [{self.status}]"


class StayBillServiceLine(models.Model):
    """
    A doctor-visit / nursing / lab charge that lives ONLY on the discharge (FINAL) bill (D54, D56). Snapshot of the held
    line at the moment the discharge bill was issued; the source row (DoctorVisitLog / NursingChargeLog / lab bill)
    is then locked by `mark_billed`. item_total EXCLUDES GST (R5).
    """
    SECTION_CHOICES = [('VISITS', 'Doctor visits'), ('NURSING', 'Nursing charges'), ('LAB', 'Lab')]

    line_id = models.AutoField(primary_key=True)
    bill = models.ForeignKey(PharmacyBill, on_delete=models.CASCADE, related_name='service_lines')
    section = models.CharField(max_length=8, choices=SECTION_CHOICES)
    description = models.CharField(max_length=300)
    quantity = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    item_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    line_date = models.DateField()
    source_kind = models.CharField(max_length=12, blank=True, default='')       # VISIT / NURSING / LAB
    source_id = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['section', 'line_date', 'line_id']

    def save(self, *args, **kwargs):
        if kwargs.get('update_fields') is None:
            from decimal import Decimal, ROUND_HALF_UP
            self.item_total = (Decimal(str(self.unit_price)) * Decimal(str(self.quantity))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.section}: {self.description}"



# ═══════════════════════════════════════════════════════════════════
# Stage 6B — payment ledger, settlements, deposits, refunds
# ═══════════════════════════════════════════════════════════════════
class SettlementGroup(models.Model):
    """One cashier collection that may span the medicines bill and the treatment / discharge bill (D31)."""
    group_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='settlement_groups')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.SET_NULL, null=True, blank=True, related_name='settlement_groups')
    total = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=6)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['-group_id']


class Payment(models.Model):
    """
    ONE money movement. Payments and refunds are never edited or deleted (R10): a mistake is a new REFUND row.
    amount is always positive; kind says which way the money went.
    """
    KIND_CHOICES = [('PAYMENT', 'Payment'), ('ADVANCE_DEPOSIT', 'Advance deposit'), ('REFUND', 'Refund')]
    METHOD_CHOICES = [('CASH', 'Cash'), ('CARD', 'Card'), ('UPI', 'UPI')]
    POINT_CHOICES = [('RECEPTION', 'Reception'), ('PHARMACY', 'Pharmacy')]
    PREFIX = {'PAYMENT': 'REC', 'ADVANCE_DEPOSIT': 'DEP', 'REFUND': 'RFD'}

    payment_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='payments')
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=6, choices=METHOD_CHOICES)
    upi_reference = models.CharField(max_length=100, blank=True, default='')
    collection_point = models.CharField(max_length=10, choices=POINT_CHOICES)
    collected_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='payments_collected')
    collected_at = models.DateTimeField(default=timezone.now, editable=False)
    receipt_number = models.CharField(max_length=30)
    bill = models.ForeignKey(PharmacyBill, on_delete=models.PROTECT, null=True, blank=True, related_name='payments')
    account = models.ForeignKey('pharmacist.StayAccount', on_delete=models.PROTECT, null=True, blank=True, related_name='payments')
    settlement = models.ForeignKey(SettlementGroup, on_delete=models.PROTECT, null=True, blank=True, related_name='payments')
    client_key = models.CharField(max_length=64, null=True, blank=True, unique=True, help_text='Retry key: the same key never records twice.')
    notes = models.CharField(max_length=300, blank=True, default='')
    source = models.CharField(max_length=24, blank=True, default='', help_text="'' = money taken at a counter; 'CHANGE_DUE_ADJUSTMENT' = earlier excess cash "
                              "used here (Stage 6C): counts toward the bill but no cash moves.")
    credit_account = models.ForeignKey('pharmacist.CreditAccount', on_delete=models.PROTECT, null=True, blank=True, related_name='payments',
                                       help_text='Stage 6D: set when this payment settles an approved credit.')

    class Meta:
        ordering = ['payment_id']
        unique_together = [('branch', 'receipt_number')]
        # Stage 9: collections / exception reports filter by branch and a day's range of collected_at (was a full table scan).
        indexes = [models.Index(fields=['branch', 'collected_at'], name='pay_branch_collected_idx')]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name='payment_amount_positive')]

    def clean(self):
        if self.bill_id is None and self.account_id is None:
            raise ValidationError('A payment belongs to a bill or a stay account.')
        if self.method == 'UPI' and not (self.upi_reference or '').strip():
            raise ValidationError({'upi_reference': 'UPI reference is required.'})


class ReceiptCounter(models.Model):
    """
    Stage 10: the last receipt number handed out for one branch and one kind (PAYMENT / ADVANCE_DEPOSIT / REFUND).
    The row is locked (SELECT ... FOR UPDATE) inside the payment's own transaction, so two simultaneous payments at a branch can
    never be given the same number. The number belongs to the branch and kind, NOT to the prefix: changing a branch's code changes
    the text in front ('NEWCODE-REC-') but the count carries on. It never restarts. There is deliberately no endpoint, screen, admin
    page or management command that resets it: a reset is a manual, deliberate change made in code / the database by an administrator
    (procedure in docs/OPERATIONS.md). Receipts themselves are unchanged; this only says what comes next.
    """
    counter_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='receipt_counters')
    kind = models.CharField(max_length=16)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['branch', 'kind'], name='receipt_counter_branch_kind_uniq')]

    def __str__(self):
        return f"{self.branch_id}/{self.kind}: {self.last_number:04d}"


class DepositApplication(models.Model):
    """Part of an advance deposit used to pay a pharmacy bill (no cash moves)."""
    application_id = models.AutoField(primary_key=True)
    deposit = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name='applications')
    bill = models.ForeignKey(PharmacyBill, on_delete=models.PROTECT, related_name='deposit_applications')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    applied_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    applied_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['application_id']


class Cancellation(models.Model):
    """The record of a cancelled bill / item(s): who asked, who approved, what was refunded, what happened to stock."""
    cancellation_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='cancellations')
    bill = models.ForeignKey(PharmacyBill, on_delete=models.PROTECT, related_name='cancellations')
    scope = models.CharField(max_length=5, choices=[('BILL', 'Whole bill'), ('ITEMS', 'Items')])
    reason = models.CharField(max_length=500)
    amount_cancelled = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    amount_refunded = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    within_window = models.BooleanField(default=False)
    refund_payment = models.ForeignKey(Payment, on_delete=models.PROTECT, null=True, blank=True, related_name='cancellations')
    detail = models.JSONField(default=list, help_text='Per line: what was cancelled and what happened to the stock.')
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['-cancellation_id']


class RefundRequest(models.Model):
    """A cancel-and-refund asked for after the refund window — waits for a manager (D44)."""
    STATUS_CHOICES = [('PENDING', 'Pending'), ('APPROVED', 'Approved'), ('REJECTED', 'Rejected')]
    request_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='refund_requests')
    bill = models.ForeignKey(PharmacyBill, on_delete=models.PROTECT, related_name='refund_requests')
    scope = models.CharField(max_length=5, choices=[('BILL', 'Whole bill'), ('ITEMS', 'Items')])
    items = models.JSONField(default=list)
    reason = models.CharField(max_length=500)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    method = models.CharField(max_length=6, blank=True, default='')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING', db_index=True)
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    requested_at = models.DateTimeField(default=timezone.now, editable=False)
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True, default='')
    cancellation = models.ForeignKey(Cancellation, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-request_id']


# ═══════════════════════════════════════════════════════════════════
# Stage 6D — manager-approved patient credit (D48)
# ═══════════════════════════════════════════════════════════════════

class CreditAccount(models.Model):
    """Money a patient still owes after a manager approved credit. One account per approval. Paid down through the Payment ledger."""
    STATUS_CHOICES = [('OPEN', 'Open'), ('CLOSED', 'Closed')]
    account_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='credit_accounts')
    patient = models.ForeignKey('reception.Patient', on_delete=models.PROTECT, related_name='credit_accounts')
    approved_amount = models.DecimalField(max_digits=12, decimal_places=2)
    balance = models.DecimalField(max_digits=12, decimal_places=2)
    due_date = models.DateField(null=True, blank=True)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    approved_at = models.DateTimeField(default=timezone.now, editable=False)
    status = models.CharField(max_length=6, choices=STATUS_CHOICES, default='OPEN', db_index=True)

    class Meta:
        ordering = ['-account_id']
        constraints = [models.CheckConstraint(condition=models.Q(balance__gte=0), name='credit_balance_not_negative')]


class CreditRequest(models.Model):
    """A pharmacist's or receptionist's ask to put a patient's unpaid balance on credit. Only a manager decides (D48)."""
    STATUS_CHOICES = [('REQUESTED', 'Requested'), ('APPROVED', 'Approved'), ('REJECTED', 'Rejected')]
    request_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='credit_requests')
    patient = models.ForeignKey('reception.Patient', on_delete=models.PROTECT, related_name='credit_requests')
    bills = models.ManyToManyField(PharmacyBill, related_name='credit_requests')
    amount = models.DecimalField(max_digits=12, decimal_places=2, help_text='Balance of the chosen bills when asked.')
    reason = models.CharField(max_length=500)
    responsible_name = models.CharField(max_length=150)
    responsible_phone = models.CharField(max_length=30)
    responsible_relation = models.CharField(max_length=60)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='REQUESTED', db_index=True)
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    requested_at = models.DateTimeField(default=timezone.now, editable=False)
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True, default='')
    account = models.OneToOneField(CreditAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name='request')

    class Meta:
        ordering = ['-request_id']


class CreditBill(models.Model):
    """One bill moved onto a credit account, and the amount that was put on credit."""
    id = models.AutoField(primary_key=True)
    account = models.ForeignKey(CreditAccount, on_delete=models.PROTECT, related_name='credit_bills')
    bill = models.OneToOneField(PharmacyBill, on_delete=models.PROTECT, related_name='credit_link')
    amount = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering = ['id']



# ═══════════════════════════════════════════════════════════════════
# Stage 8 — manager waiver of a pending amount (D14/D21) and lab charges billed to a stay (D53)
# ═══════════════════════════════════════════════════════════════════

class WaiverRequest(models.Model):
    """
    A DOCTOR, PHARMACIST or RECEPTION user asks a manager to CANCEL (not defer) a pending amount so a discharge can proceed.
    Only a manager decides, never the requester. Differs from credit (D48): credit is still owed, a waiver is forgiven.
    """
    STATUS_CHOICES = [('REQUESTED', 'Requested'), ('APPROVED', 'Approved'), ('REJECTED', 'Rejected')]
    CATEGORY_CHOICES = [
        ('PATIENT_UNABLE', 'Patient unable to pay'), ('BILLING_ERROR', 'Billing error'),
        ('GOODWILL', 'Goodwill / complaint'), ('EMERGENCY', 'Emergency'), ('OTHER', 'Other'),
    ]
    request_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='waiver_requests')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='waiver_requests')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.PROTECT, null=True, blank=True, related_name='waiver_requests')
    patient = models.ForeignKey('reception.Patient', on_delete=models.PROTECT, related_name='waiver_requests')
    amount = models.DecimalField(max_digits=12, decimal_places=2, help_text='Pending amount asked to be cancelled.')
    category = models.CharField(max_length=16, choices=CATEGORY_CHOICES)
    reason = models.CharField(max_length=500)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='REQUESTED', db_index=True)
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    requested_role = models.CharField(max_length=20, blank=True, default='')
    requested_at = models.DateTimeField(default=timezone.now, editable=False)
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True, default='')
    release_medicines = models.BooleanField(default=False, help_text='Manager ticked: a waived prescribed-medicines bill is dispensed.')
    amount_waived = models.DecimalField(max_digits=12, decimal_places=2, default=0, help_text='What was actually cancelled on approval.')

    class Meta:
        ordering = ['-request_id']


class WaiverBill(models.Model):
    """How much of an approved waiver was applied to one bill. The bill and all its items stay on record ("Cancelled by manager")."""
    id = models.AutoField(primary_key=True)
    waiver = models.ForeignKey(WaiverRequest, on_delete=models.PROTECT, related_name='waiver_bills')
    bill = models.ForeignKey(PharmacyBill, on_delete=models.PROTECT, related_name='waiver_links')
    amount = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering = ['id']


class LabStayLink(models.Model):
    """
    A lab bill that is billed to a stay (hospital-run lab, D53) instead of being paid at the lab counter.
      LINKED   created with the lab bill; not on a discharge bill yet.   ON_BILL  copied to the issued discharge bill.
      SETTLED  the discharge bill covered it (LabBill marked PAID by the controlled service).   RELEASED  unlinked (stay never discharged / cancelled).
    The lab module's own fields stay the only source of the lab amount; this table only records the stay link.
    """
    STATUS_CHOICES = [('LINKED', 'Linked'), ('ON_BILL', 'On discharge bill'), ('SETTLED', 'Settled'), ('RELEASED', 'Released')]
    link_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='lab_stay_links')
    stay = models.ForeignKey('doctor.Stay', on_delete=models.PROTECT, related_name='lab_links')
    consultation = models.ForeignKey('doctor.Consultation', on_delete=models.PROTECT, related_name='lab_links')
    lab_bill = models.OneToOneField('lab.LabBill', on_delete=models.PROTECT, related_name='stay_link')
    final_bill = models.ForeignKey(PharmacyBill, on_delete=models.SET_NULL, null=True, blank=True, related_name='lab_links')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='LINKED', db_index=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['link_id']



# ───────────────────────── Stage 9: reconciliation runs ─────────────────────────

class ReconciliationRun(models.Model):
    """
    One execution of a reconciliation (nightly or by hand). Append-only: a run is never edited or deleted.
    `details` holds the problems found (capped, see pharmacist/reconciliation.py) so the page can show them without re-running.
    """
    KIND_CHOICES = [('STOCK', 'Stock'), ('PAYMENTS', 'Payments'), ('DATA', 'Data checks')]
    STATUS_CHOICES = [('CLEAN', 'Clean'), ('MISMATCH', 'Mismatch'), ('FAILED', 'Failed to run')]
    TRIGGER_CHOICES = [('SCHEDULED', 'Scheduled'), ('MANUAL', 'Run now')]

    run_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='reconciliation_runs')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES)
    problem_count = models.PositiveIntegerField(default=0)
    details = models.JSONField(default=list, blank=True)
    trigger = models.CharField(max_length=10, choices=TRIGGER_CHOICES, default='SCHEDULED')
    run_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reconciliation_runs')
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at', '-run_id']
        indexes = [models.Index(fields=['branch', 'kind', 'started_at'], name='recon_branch_kind_started_idx')]

    def __str__(self):
        return f"{self.kind} {self.status} ({self.problem_count}) {self.started_at:%Y-%m-%d %H:%M}"


# Bill-based stock entry / returns (Purchase Bills) — defined in their own module, registered here so
# Django discovers them. Must stay at the bottom: they reference Medicine/MedicineBatch above.
from .purchase_models import (  # noqa: E402,F401
    BillStatus, PurchaseBill, PurchaseBillItem, PurchaseReturnBill, PurchaseReturnItem,
)
