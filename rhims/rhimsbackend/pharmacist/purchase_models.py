"""
Bill-based stock entry (Purchase Bills) and bill-based returns to provider.

OLD workflow : pharmacist adds stock one batch at a time -> each batch is its own
               "purchase" (optionally PENDING_APPROVAL if a dealer was picked).
NEW workflow : 1. pharmacist opens ONE bill  (bill no, agent name, provider/dealer, date, settlement)
               2. adds every medicine line (batch no, qty, cost, MRP, GST, expiry) into that bill
               3. submits the bill                         -> status SUBMITTED, NO stock is touched yet
               4. manager reviews the whole bill           -> APPROVE : batches are created ACTIVE (sellable),
                                                                        stock log written, ONE dealer-ledger entry
                                                           -> REJECT  : nothing enters stock, pharmacist may
                                                                        reopen/correct/resubmit

A bill may mix Medicines, Supply items and General items (each line has an item_type).
Returns follow the same shape (PurchaseReturnBill): header + lines -> submit -> manager approves.
On submit the returned quantity is RESERVED (batch.allocated_quantity) so it cannot be sold meanwhile;
on approve it physically leaves stock; on reject the reservation is released.
"""
from decimal import Decimal

from django.conf import settings

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class BillStatus(models.TextChoices):
    DRAFT = 'DRAFT', 'Draft — pharmacist still adding items'
    SUBMITTED = 'SUBMITTED', 'Submitted — waiting for manager'
    APPROVED = 'APPROVED', 'Approved — stock updated'
    REJECTED = 'REJECTED', 'Rejected by manager'


ITEM_TYPES = [('MEDICINE', 'Medicine'), ('SUPPLY', 'Supply item'), ('GENERAL', 'General item')]
ITEM_TYPE_KEYS = [k for k, _ in ITEM_TYPES]
_Q2 = Decimal('0.01')


def _gst(amount, pct):
    return ((amount or Decimal('0')) * Decimal(pct or 0) / Decimal('100')).quantize(_Q2)


def ledger_includes_gst():
    """The dealer ledger records the invoice total INCLUDING GST (what is actually owed / credited).
    Set settings.PURCHASE_LEDGER_INCLUDES_GST = False to post the ex-GST amount instead."""
    return getattr(settings, 'PURCHASE_LEDGER_INCLUDES_GST', True)


# ─────────────────────────────────────────────────────────
# PURCHASE BILL  (stock IN)
# ─────────────────────────────────────────────────────────
class PurchaseBill(models.Model):
    SETTLEMENT_CHOICES = [
        ('CREDIT', 'Credit — to be paid later'),
        ('PAID', 'Paid in full on receipt'),
    ]

    purchase_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='purchase_bills')

    # Header — what the pharmacist enters FIRST
    bill_number = models.CharField(max_length=100, help_text="Provider's invoice / bill number.")
    dealer = models.ForeignKey('manager.Dealer', on_delete=models.PROTECT, related_name='purchase_bills',
                               help_text='Provider / supplier this bill is from.')
    agent_name = models.CharField(max_length=150, help_text='Agent / delivery person who brought the stock.')
    agent_phone = models.CharField(max_length=20, blank=True, default='')
    bill_date = models.DateField(default=timezone.localdate)
    settlement_method = models.CharField(max_length=10, choices=SETTLEMENT_CHOICES, default='CREDIT')
    notes = models.TextField(blank=True, default='')

    # Workflow
    status = models.CharField(max_length=10, choices=BillStatus.choices, default=BillStatus.DRAFT, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='purchase_bills_created')
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='purchase_bills_reviewed')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True, default='')
    # loose pointer to the manager.DealerTransaction written on approval (no FK: apps stay decoupled)
    dealer_transaction_id = models.PositiveIntegerField(null=True, blank=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        errors = {}
        if self.bill_number is not None:
            self.bill_number = self.bill_number.strip()
        if not self.bill_number:
            errors['bill_number'] = 'Bill number is required.'
        if self.agent_name is not None:
            self.agent_name = self.agent_name.strip()
        if not self.agent_name:
            errors['agent_name'] = 'Agent name is required.'
        if self.dealer_id and self.branch_id and self.dealer.branch_id != self.branch_id:
            errors['dealer'] = 'Provider does not belong to this branch.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def total_amount(self):
        """Taxable value: sum of paid qty x cost (ex-GST)."""
        return sum((i.line_total for i in self.items.all()), Decimal('0.00'))

    @property
    def gst_total(self):
        return sum((i.gst_amount for i in self.items.all()), Decimal('0.00'))

    @property
    def grand_total(self):
        return self.total_amount + self.gst_total

    @property
    def ledger_amount(self):
        return self.grand_total if ledger_includes_gst() else self.total_amount

    @property
    def is_editable(self):
        return self.status == BillStatus.DRAFT

    def __str__(self):
        return f'Purchase bill {self.bill_number} — {self.dealer.name} [{self.status}]'

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['branch', 'status', '-created_at'])]
        constraints = [
            models.UniqueConstraint(fields=['dealer', 'bill_number'], name='unique_purchase_bill_no_per_dealer'),
        ]


class PurchaseBillItem(models.Model):
    item_id = models.AutoField(primary_key=True)
    bill = models.ForeignKey(PurchaseBill, on_delete=models.CASCADE, related_name='items')

    item_type = models.CharField(max_length=10, choices=ITEM_TYPES, default='MEDICINE')
    # exactly ONE of these is set, according to item_type
    medicine = models.ForeignKey('pharmacist.Medicine', on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='purchase_lines')
    supply_item = models.ForeignKey('pharmacist.SupplyItem', on_delete=models.PROTECT, null=True, blank=True,
                                    related_name='purchase_lines')
    general_item = models.ForeignKey('pharmacist.GeneralItem', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='purchase_lines')

    batch_number = models.CharField(max_length=100)
    # Everything below is entered the way it is printed on the provider's invoice: per STRIP / PACK.
    # pack_size converts packs into the units the system stocks and bills (tablets, pieces...). 1 = count in units.
    pack_size = models.PositiveIntegerField(default=1, help_text='Units in one strip / pack (e.g. 10 tablets per strip).')
    quantity = models.PositiveIntegerField(help_text='Paid (billed) strips / packs.')
    free_quantity = models.PositiveIntegerField(default=0, help_text='Free / scheme strips / packs, e.g. the "+1" in 10+1.')
    cost_price = models.DecimalField(max_digits=10, decimal_places=2, help_text='Invoice cost per PAID strip / pack (ex-GST).')
    mrp = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                              help_text='MRP per strip / pack. Optional only for a NON-billable supply item.')
    gst_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    expiry_date = models.DateField(null=True, blank=True, help_text='Optional only for general items.')
    low_stock_threshold = models.PositiveIntegerField(default=10)

    # filled in when the manager approves the bill (the one matching item_type)
    batch = models.ForeignKey('pharmacist.MedicineBatch', on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='purchase_lines')
    supply_batch = models.ForeignKey('pharmacist.SupplyBatch', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='purchase_lines')
    general_batch = models.ForeignKey('pharmacist.GeneralItemBatch', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='purchase_lines')

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    # ── what this line is about ──
    _FK = {'MEDICINE': 'medicine', 'SUPPLY': 'supply_item', 'GENERAL': 'general_item'}

    @property
    def item(self):
        return getattr(self, self._FK.get(self.item_type, 'medicine'), None)

    @property
    def item_name(self):
        return self.item.name if self.item else ''

    @property
    def strength(self):
        return (self.medicine.strength or '') if self.item_type == 'MEDICINE' and self.medicine_id else ''

    @property
    def created_batch(self):
        return {'MEDICINE': self.batch, 'SUPPLY': self.supply_batch, 'GENERAL': self.general_batch}.get(self.item_type)

    # ── money ──
    @property
    def line_total(self):
        return (Decimal(self.quantity or 0) * (self.cost_price or Decimal('0'))).quantize(_Q2)

    @property
    def gst_amount(self):
        return _gst(self.line_total, self.gst_percentage)

    @property
    def total_units(self):
        """Units (tablets, pieces...) that actually go into stock: (paid + free packs) x units per pack."""
        return (int(self.quantity or 0) + int(self.free_quantity or 0)) * int(self.pack_size or 1)

    @property
    def effective_unit_cost(self):
        """What each unit in stock really cost: the invoice amount spread over every unit received
        (10 strips x 10 @ ₹20 + 1 free strip -> 110 tablets @ ₹1.82). The invoice total itself never changes."""
        units = self.total_units
        if not units:
            return Decimal('0.00')
        return (self.line_total / Decimal(units)).quantize(_Q2)

    @property
    def unit_mrp(self):
        """MRP per unit (strip MRP / units per strip), or None when no MRP was given."""
        if self.mrp is None:
            return None
        return (self.mrp / Decimal(int(self.pack_size or 1))).quantize(_Q2)

    def clean(self):
        errors = {}
        t = self.item_type
        if t not in self._FK:
            raise ValidationError({'item_type': 'Choose Medicine, Supply item or General item.'})
        chosen = {k: getattr(self, f'{f}_id') for k, f in self._FK.items()}
        if not chosen[t]:
            errors[self._FK[t]] = 'Choose the item.'
        if any(v for k, v in chosen.items() if k != t):
            errors['item_type'] = 'A line can hold only one item.'

        if self.batch_number is not None:
            self.batch_number = self.batch_number.strip()
        if not self.batch_number:
            errors['batch_number'] = 'Batch number is required.'
        if self.quantity is not None and self.quantity < 1:
            errors['quantity'] = 'Quantity must be at least 1.'
        if not self.pack_size or self.pack_size < 1:
            errors['pack_size'] = 'Units per strip / pack must be at least 1 (use 1 to count single units).'
        if self.cost_price is not None and self.cost_price < 0:
            errors['cost_price'] = 'Cost price cannot be negative.'
        if self.gst_percentage is not None and not (0 <= self.gst_percentage <= 100):
            errors['gst_percentage'] = 'GST percentage must be between 0 and 100.'

        # MRP rules follow the old add-stock screens: medicines / general items always need it; a supply item needs
        # it (and a cost) only when it is billable to patients.
        mrp_required = t != 'SUPPLY' or bool(self.supply_item_id and self.supply_item.is_billable)
        if mrp_required and (self.mrp is None or self.mrp <= 0):
            errors['mrp'] = 'MRP is required and must be greater than zero.'
        if t == 'SUPPLY' and mrp_required and self.cost_price is not None and self.cost_price <= 0:
            errors['cost_price'] = 'Cost price is required for a billable supply item.'
        if self.cost_price is not None and self.mrp is not None and self.cost_price > self.mrp:
            errors['cost_price'] = f'Cost price (₹{self.cost_price}) cannot exceed MRP (₹{self.mrp}).'

        if t in ('MEDICINE', 'SUPPLY') and not self.expiry_date:
            errors['expiry_date'] = 'Expiry date is required.'
        if self.expiry_date and self.expiry_date <= timezone.localdate():
            errors['expiry_date'] = 'Expiry date must be in the future.'

        if self.bill_id and self.item and self.item.branch_id != self.bill.branch_id:
            errors[self._FK[t]] = 'This item does not belong to this branch.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    class Meta:
        ordering = ['item_id']
        constraints = [
            models.UniqueConstraint(fields=['bill', 'medicine', 'batch_number'],
                                    name='unique_purchase_line_batch_per_bill'),
            models.UniqueConstraint(fields=['bill', 'supply_item', 'batch_number'],
                                    name='unique_purchase_line_supply_batch_per_bill'),
            models.UniqueConstraint(fields=['bill', 'general_item', 'batch_number'],
                                    name='unique_purchase_line_general_batch_per_bill'),
        ]


# ─────────────────────────────────────────────────────────
# PURCHASE RETURN BILL  (stock OUT, back to the provider)
# ─────────────────────────────────────────────────────────
class PurchaseReturnBill(models.Model):
    SETTLEMENT_CHOICES = [
        ('CREDIT', 'Credit — carried forward against future orders'),
        ('REFUND', 'Cash refund'),
        ('EXCHANGE', 'Exchanged for other product(s)'),
    ]

    return_id = models.AutoField(primary_key=True)
    branch = models.ForeignKey('administration.Branch', on_delete=models.PROTECT, related_name='purchase_return_bills')

    # Header
    return_number = models.CharField(max_length=40, blank=True, default='', db_index=True,
                                     help_text='Auto-generated on creation (PRB-<id>).')
    dealer = models.ForeignKey('manager.Dealer', on_delete=models.PROTECT, related_name='purchase_return_bills')
    agent_name = models.CharField(max_length=150, help_text='Agent collecting the returned stock.')
    agent_phone = models.CharField(max_length=20, blank=True, default='')
    credit_note_number = models.CharField(max_length=100, blank=True, default='',
                                          help_text="Provider's credit-note / RMA number (optional).")
    return_date = models.DateField(default=timezone.localdate)
    settlement_method = models.CharField(max_length=10, choices=SETTLEMENT_CHOICES, default='CREDIT')
    notes = models.TextField(blank=True, default='')

    # Workflow
    status = models.CharField(max_length=10, choices=BillStatus.choices, default=BillStatus.DRAFT, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='purchase_returns_created')
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='purchase_returns_reviewed')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True, default='')
    dealer_transaction_id = models.PositiveIntegerField(null=True, blank=True)

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        errors = {}
        if self.agent_name is not None:
            self.agent_name = self.agent_name.strip()
        if not self.agent_name:
            errors['agent_name'] = 'Agent name is required.'
        if self.dealer_id and self.branch_id and self.dealer.branch_id != self.branch_id:
            errors['dealer'] = 'Provider does not belong to this branch.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)
        if not self.return_number:
            self.return_number = f'PRB-{self.pk:06d}'
            super().save(update_fields=['return_number'])

    @property
    def total_amount(self):
        """Taxable value of the goods going back (ex-GST)."""
        return sum((i.refund_amount for i in self.items.all()), Decimal('0.00'))

    @property
    def gst_total(self):
        return sum((i.gst_amount for i in self.items.all()), Decimal('0.00'))

    @property
    def grand_total(self):
        return self.total_amount + self.gst_total

    @property
    def ledger_amount(self):
        """Credit note amount: mirrors the original invoice, GST included (see ledger_includes_gst)."""
        return self.grand_total if ledger_includes_gst() else self.total_amount

    @property
    def is_editable(self):
        return self.status == BillStatus.DRAFT

    def __str__(self):
        return f'Return bill {self.return_number} — {self.dealer.name} [{self.status}]'

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['branch', 'status', '-created_at'])]


class PurchaseReturnItem(models.Model):
    REASON_CHOICES = [
        ('EXPIRED', 'Expired'), ('DAMAGED', 'Damaged'), ('DEFECTIVE', 'Defective'),
        ('RECALL', 'Recall'), ('EXCESS', 'Excess / Over-ordered'), ('OTHER', 'Other'),
    ]

    item_id = models.AutoField(primary_key=True)
    return_bill = models.ForeignKey(PurchaseReturnBill, on_delete=models.CASCADE, related_name='items')
    item_type = models.CharField(max_length=10, choices=ITEM_TYPES, default='MEDICINE')
    # exactly ONE of these is set, according to item_type
    batch = models.ForeignKey('pharmacist.MedicineBatch', on_delete=models.PROTECT, null=True, blank=True,
                              related_name='purchase_return_lines')
    supply_batch = models.ForeignKey('pharmacist.SupplyBatch', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='purchase_return_lines')
    general_batch = models.ForeignKey('pharmacist.GeneralItemBatch', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='purchase_return_lines')
    quantity = models.PositiveIntegerField()
    reason = models.CharField(max_length=20, choices=REASON_CHOICES, default='EXPIRED')
    reason_details = models.TextField(blank=True, default='')
    # snapshot of the batch's cost price when the line was added — later price edits never move history
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    # True while this line's quantity is held in batch.allocated_quantity (medicines / general items only —
    # supply batches have no reservation concept, they are re-checked when the manager approves)
    reserved = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    _FK = {'MEDICINE': 'batch', 'SUPPLY': 'supply_batch', 'GENERAL': 'general_batch'}

    # ── uniform view over the three batch kinds ──
    @property
    def batch_obj(self):
        return getattr(self, self._FK.get(self.item_type, 'batch'), None)

    @property
    def supports_reservation(self):
        return self.item_type in ('MEDICINE', 'GENERAL')

    @property
    def item_obj(self):
        b = self.batch_obj
        if b is None:
            return None
        return {'MEDICINE': lambda: b.medicine, 'SUPPLY': lambda: b.supply_item, 'GENERAL': lambda: b.general_item}[self.item_type]()

    @property
    def item_name(self):
        i = self.item_obj
        return i.name if i else ''

    @property
    def strength(self):
        return (self.item_obj.strength or '') if self.item_type == 'MEDICINE' and self.item_obj else ''

    @property
    def batch_number(self):
        b = self.batch_obj
        return b.batch_number if b else ''

    @property
    def expiry_date(self):
        b = self.batch_obj
        return b.expiry_date if b else None

    @property
    def batch_cost(self):
        b = self.batch_obj
        return (b.unit_cost if self.item_type == 'SUPPLY' else b.cost_price) if b else Decimal('0')

    @property
    def available_quantity(self):
        b = self.batch_obj
        if not b:
            return 0
        return b.quantity if self.item_type == 'SUPPLY' else b.get_available_quantity()

    @property
    def gst_percentage(self):
        b = self.batch_obj
        return (b.gst_percentage or Decimal('0')) if b else Decimal('0')

    @property
    def refund_amount(self):
        return (Decimal(self.quantity or 0) * (self.unit_cost or Decimal('0'))).quantize(_Q2)

    @property
    def gst_amount(self):
        return _gst(self.refund_amount, self.gst_percentage)

    def clean(self):
        errors = {}
        t = self.item_type
        if t not in self._FK:
            raise ValidationError({'item_type': 'Choose Medicine, Supply item or General item.'})
        chosen = {k: getattr(self, f'{f}_id') for k, f in self._FK.items()}
        if not chosen[t]:
            errors[self._FK[t]] = 'Choose the batch.'
        if any(v for k, v in chosen.items() if k != t):
            errors['item_type'] = 'A line can hold only one batch.'
        if self.quantity is not None and self.quantity < 1:
            errors['quantity'] = 'Quantity must be at least 1.'
        b = self.batch_obj
        if b is not None and self.return_bill_id:
            item_branch = self.item_obj.branch_id
            if item_branch != self.return_bill.branch_id:
                errors[self._FK[t]] = 'Batch does not belong to this branch.'
            elif b.dealer_id and b.dealer_id != self.return_bill.dealer_id:
                errors[self._FK[t]] = (f'This batch was bought from a different provider '
                                       f'({b.dealer.name}), not {self.return_bill.dealer.name}.')
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.pk and self.batch_obj is not None and not self.unit_cost:
            self.unit_cost = self.batch_cost
        self.full_clean()
        super().save(*args, **kwargs)

    class Meta:
        ordering = ['item_id']
        constraints = [
            models.UniqueConstraint(fields=['return_bill', 'batch'], name='unique_return_line_batch_per_bill'),
            models.UniqueConstraint(fields=['return_bill', 'supply_batch'], name='unique_return_line_supply_batch_per_bill'),
            models.UniqueConstraint(fields=['return_bill', 'general_batch'], name='unique_return_line_general_batch_per_bill'),
        ]
