"""What orders tell other parts after a commit (table through Poster, v3.3).

``table_order_placed`` — an order at a table was made (a guest from the bot
or the Mini App, or the staff from the tablet;
``apps/orders/services.py:create_order``); sent once the order is committed,
with ``order_id``. The Poster integration listens
(``apps/integrations/poster/apps.py``) to send the order to the register.
Orders know nothing of who listens, and a listener that fails never fails
the order: ``send_robust`` catches it and Django logs it (``django.dispatch``).
"""

from django.dispatch import Signal

table_order_placed = Signal()


def announce_table_order(order_id) -> None:
    from apps.orders.models import Order

    table_order_placed.send_robust(sender=Order, order_id=order_id)
