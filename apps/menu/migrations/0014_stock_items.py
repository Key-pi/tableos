"""Warehouse step 1 (PQ-064): stock items, linked from items, variants and
movements; the data moves in 0015, each step in its own transaction
(PostgreSQL does not alter a table with pending foreign-key checks)."""

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("menu", "0013_translations"),
        ("partners", "0028_stock"),
    ]

    operations = [
        migrations.CreateModel(
            name="StockItem",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Создано")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="Изменено")),
                ("name", models.CharField(max_length=255, verbose_name="Название")),
                (
                    "unit",
                    models.CharField(
                        choices=[
                            ("pcs", "шт"), ("g", "г"), ("kg", "кг"), ("ml", "мл"), ("l", "л"),
                        ],
                        default="pcs",
                        max_length=8,
                        verbose_name="Единица",
                    ),
                ),
                (
                    "quantity",
                    models.DecimalField(
                        decimal_places=3,
                        default=0,
                        editable=False,
                        help_text=(
                            "Меньше нуля — продано на кассе больше, чем по учёту: поправьте."
                        ),
                        max_digits=14,
                        verbose_name="Остаток",
                    ),
                ),
                (
                    "partner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="%(app_label)s_%(class)ss",
                        to="partners.partner",
                        verbose_name="Заведение",
                    ),
                ),
            ],
            options={
                "verbose_name": "товар склада",
                "verbose_name_plural": "Товары склада",
                "ordering": ["name"],
            },
        ),
        migrations.AddField(
            model_name="menuitem",
            name="stock_item",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="menu_items",
                to="menu.stockitem",
                verbose_name="Товар склада",
            ),
        ),
        migrations.AddField(
            model_name="menuitemvariant",
            name="stock_item",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="menu_variants",
                to="menu.stockitem",
                verbose_name="Товар склада",
            ),
        ),
        migrations.AddField(
            model_name="stockmovement",
            name="stock_item",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="movements",
                to="menu.stockitem",
                verbose_name="Товар склада",
            ),
        ),
        migrations.AlterField(
            model_name="stockmovement",
            name="item",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="stock_movements",
                to="menu.menuitem",
                verbose_name="Позиция",
            ),
        ),
        migrations.AlterField(
            model_name="stockmovement",
            name="variant",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="stock_movements",
                to="menu.menuitemvariant",
                verbose_name="Вариант",
            ),
        ),
        migrations.AlterField(
            model_name="stockmovement",
            name="delta",
            field=models.DecimalField(decimal_places=3, max_digits=14, verbose_name="Изменение"),
        ),
        migrations.AlterField(
            model_name="stockmovement",
            name="balance_after",
            field=models.DecimalField(
                decimal_places=3, max_digits=14, verbose_name="Остаток после",
            ),
        ),
    ]
