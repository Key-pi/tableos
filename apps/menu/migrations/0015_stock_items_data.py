"""Warehouse step 1 (PQ-064): what is left moves from items and variants to
their stock items; the movements get theirs and keep the history."""

from django.db import migrations
from django.db.models import OuterRef, Q, Subquery


def to_stock_items(apps, schema_editor):
    StockItem = apps.get_model("menu", "StockItem")
    MenuItem = apps.get_model("menu", "MenuItem")
    MenuItemVariant = apps.get_model("menu", "MenuItemVariant")
    StockMovement = apps.get_model("menu", "StockMovement")

    moved_items = StockMovement.objects.filter(variant__isnull=True).values("item_id")
    moved_variants = StockMovement.objects.filter(variant__isnull=False).values("variant_id")
    items = MenuItem.objects.filter(
        Q(track_stock=True) | ~Q(stock_quantity=0) | Q(id__in=moved_items)
    )
    for item in items.order_by("id"):
        item.stock_item = StockItem.objects.create(
            partner_id=item.partner_id, name=item.name[:255], quantity=item.stock_quantity,
        )
        item.save(update_fields=["stock_item"])
    variants = MenuItemVariant.objects.filter(
        Q(item__track_stock=True) | ~Q(stock_quantity=0) | Q(id__in=moved_variants)
    ).select_related("item")
    for variant in variants.order_by("id"):
        variant.stock_item = StockItem.objects.create(
            partner_id=variant.partner_id, name=f"{variant.item.name}, {variant.name}"[:255],
            quantity=variant.stock_quantity,
        )
        variant.save(update_fields=["stock_item"])

    StockMovement.objects.filter(variant__isnull=True).update(stock_item_id=Subquery(
        MenuItem.objects.filter(id=OuterRef("item_id")).values("stock_item_id")[:1]
    ))
    StockMovement.objects.filter(variant__isnull=False).update(stock_item_id=Subquery(
        MenuItemVariant.objects.filter(id=OuterRef("variant_id")).values("stock_item_id")[:1]
    ))


def to_menu_rows(apps, schema_editor):
    MenuItem = apps.get_model("menu", "MenuItem")
    MenuItemVariant = apps.get_model("menu", "MenuItemVariant")
    StockMovement = apps.get_model("menu", "StockMovement")

    # Movements of goods with no menu row cannot go back to the old table.
    StockMovement.objects.filter(item__isnull=True).delete()
    for model in (MenuItem, MenuItemVariant):
        for row in model.objects.filter(stock_item__isnull=False).select_related("stock_item"):
            row.stock_quantity = int(row.stock_item.quantity)
            row.save(update_fields=["stock_quantity"])


class Migration(migrations.Migration):

    dependencies = [
        ("menu", "0014_stock_items"),
    ]

    operations = [
        migrations.RunPython(to_stock_items, to_menu_rows),
    ]
