"""Warehouse step 1 (PQ-064), after the data moved (its own transaction:
PostgreSQL does not alter a table with pending foreign-key checks)."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("menu", "0015_stock_items_data"),
    ]

    operations = [
        migrations.AlterField(
            model_name="stockmovement",
            name="stock_item",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="movements",
                to="menu.stockitem",
                verbose_name="Товар склада",
            ),
        ),
        migrations.RemoveField(model_name="menuitem", name="stock_quantity"),
        migrations.RemoveField(model_name="menuitemvariant", name="stock_quantity"),
    ]
