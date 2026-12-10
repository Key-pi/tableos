"""What is left, for tests (warehouse step 1, PQ-064): it lives in the stock
item of an item or variant."""

from apps.menu.models import StockItem
from apps.menu.stock import left


def set_stock(row, quantity):
    """Give an item or variant ``quantity`` left, creating its stock item."""

    stock = row.stock_item if row.stock_item_id else StockItem(
        partner_id=row.partner_id, name=str(row)[:255], menu_named=True
    )
    stock.quantity = quantity
    stock.save()
    if row.stock_item_id != stock.id:
        type(row).objects.filter(pk=row.pk).update(stock_item=stock)
        row.stock_item = stock
    return row


def stock_of(row):
    """What is left of an item or variant now, from the database."""

    return left(type(row).objects.select_related("stock_item").get(pk=row.pk))
