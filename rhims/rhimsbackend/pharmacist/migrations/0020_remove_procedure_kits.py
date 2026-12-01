# Procedure kits are removed: the nurse now records the equipment she actually used (no preset list).
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('pharmacist', '0019_purchase_pack_size'),
    ]

    operations = [
        migrations.DeleteModel(name='ProcedureKitItem'),
        migrations.DeleteModel(name='ProcedureKit'),
    ]
