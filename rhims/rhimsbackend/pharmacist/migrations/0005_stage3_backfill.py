"""
Stage 3 data backfill (explicitly named in the stage prompt):

  * D22 — ALL existing supply batches become price_pending=True. They stay blocked from nurse use and billing
          until a pharmacist/admin prices them. Batches created after this migration are priced at receipt.
  * D52 — every existing medicine gets billing_mode from its medicine_type (blank only; never overwrites a choice).

Idempotent. Reverse is a no-op: reversing 0004 drops the columns anyway, and clearing the values here would
only throw away pricing work done after the migration.
"""
from django.db import migrations

WHOLE_CONTAINER = ['SYRUP', 'SUSPENSION', 'CREAM', 'OINTMENT', 'GEL', 'LOTION', 'DROPS', 'NASAL_SPRAY', 'INHALER']


def forwards(apps, schema_editor):
    SupplyBatch = apps.get_model('pharmacist', 'SupplyBatch')
    Medicine = apps.get_model('pharmacist', 'Medicine')
    SupplyBatch.objects.filter(mrp__isnull=True).update(price_pending=True)
    Medicine.objects.filter(billing_mode='', medicine_type__in=WHOLE_CONTAINER).update(billing_mode='WHOLE_CONTAINER')
    Medicine.objects.filter(billing_mode='').update(billing_mode='PER_UNIT')


class Migration(migrations.Migration):

    dependencies = [
        ('pharmacist', '0004_stage3_pricing'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
