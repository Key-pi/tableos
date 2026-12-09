"""The register holds an order at a table, step v3.4 (owner 2026-12-09: the
money of a table is taken only at the register): staff only say «Готово»,
the order is left out of the visit's bills; «Прийняти» makes it «Принят»,
a rejection cancels it, the closed check gives it its own bill of source
«Касса (POS)» paid the register's way, a deleted check gives the money back
«На кассе». Poster is ``FakePoster``; the checks copy the table check of
2026-12-09 (docs/architecture/POSTER.md, «Итоги проверки стола»): check 1
open / 2 closed / 3 removed, sums in kopecks, «Прийняти» in the history as
``changeorderstatus`` 1."""

import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock, skipUnless

from django.db import connection as db_connection
from django.test import TransactionTestCase
from django.utils import timezone

from apps.billing.models import Bill, BillAdjustment, BillingRequest, Payment, Refund
from apps.billing.services import (
    BillingServiceError,
    attach_orders_to_bill,
    create_bill_from_lines,
    create_bill_from_orders,
    refund_bill_lines,
)
from apps.billing.table_bills import (
    create_billing_request_for_telegram_user,
    get_table_billable_orders,
)
from apps.billing.visit_settlement import visit_settlement
from apps.integrations.poster import statuses
from apps.integrations.poster.models import PosterConnection, PosterOrderPush
from apps.integrations.poster.selectors import register_holds
from apps.notifications.models import StaffNotification
from apps.orders.models import Order, OrderItem, OrderStatusHistory
from apps.orders.services import OrderFlowError, staff_statuses_for, transition_order_status
from apps.tables.models import Table, TableSession
from tests.apps.billing.test_remote_orders import TG
from tests.apps.integrations.poster.test_orders import FakePoster, OrderSetup
from tests.apps.integrations.poster.test_table_orders import IN_CHECK, TableFixture

Push = PosterOrderPush.Status
Accept = PosterConnection.TableAccept
CHECK = 66


def table_check(status, pay_type=0, total="40000", paid="0", reason="", rounding=None):
    answer = {
        "transaction_id": str(CHECK), "status": str(status), "pay_type": str(pay_type),
        "sum": total, "payed_sum": paid, "reason": reason, "table_id": "10",
        "service_mode": "1",
    }
    if rounding is not None:
        answer["round_sum"] = rounding
    return lambda params, body: [answer]


def history(*decisions):
    """The check's history, newest first, as Poster gives it."""

    rows = [{"transaction_id": str(CHECK), "type_history": "open", "time": "1000",
             "value": "4", "value2": "0", "value3": "2", "spot_tablet_id": "1"}]
    for index, value in enumerate(decisions, start=1):
        rows.append({"transaction_id": str(CHECK), "type_history": "changeorderstatus",
                     "time": str(1000 + index), "value": str(value), "value2": "4",
                     "value3": "0", "spot_tablet_id": "1"})
    return lambda params, body: list(reversed(rows))


class RegisterFixture(TableFixture):
    """The guest ordered 2 × «Бургер» (400 грн) at table 3: check 66 waits
    for «Прийняти»."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(statuses, "PosterClient", self.poster)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.guest_told = mock.patch("apps.orders.services.send_guest_order_status_update").start()
        self.refund_notice = mock.patch(
            "apps.notifications.services.send_guest_refund_notice").start()
        self.addCleanup(mock.patch.stopall)
        self.order_ = self.checkout()
        self.push_ = PosterOrderPush.objects.get(order=self.order_)

    def register(self, check_status=1, decisions=(), **check_fields):
        self.poster.answers["dash.getTransaction"] = table_check(check_status, **check_fields)
        self.poster.answers["dash.getTransactionHistory"] = history(*decisions)

    def sync(self):
        with self.captureOnCommitCallbacks(execute=True):
            return statuses.sync_order_state(self.push_.pk)

    def fresh(self):
        self.order_.refresh_from_db()
        self.push_.refresh_from_db()
        return self.order_

    def visit(self):
        return self.order_.table_session.visit_id

    def billable(self):
        return get_table_billable_orders(partner_id=self.partner.id, table_id=self.table.pk,
                                         visit_id=self.visit())

    def pos_bill(self):
        return Bill.objects.get(bill_orders__order=self.order_, source=Bill.Source.POS)

    def reads(self, method):
        return [params for name, params, _body in self.poster.calls if name == method]


class HeldTests(RegisterFixture):
    def test_the_register_holds_an_order_at_a_table(self):
        order = Order.objects.get(pk=self.order_.pk)
        self.assertTrue(register_holds(order))
        self.assertEqual(staff_statuses_for(order), [])  # «Новый»: the register accepts
        with self.assertRaises(OrderFlowError):
            transition_order_status(order=order, to_status=Order.Status.ACCEPTED,
                                    actor_user=self.cashier)

    def test_staff_only_say_ready_once_accepted(self):
        self.register(decisions=(1,))
        self.sync()
        order = self.fresh()
        self.assertNotIn(Order.Status.CANCELED, staff_statuses_for(order))
        self.assertNotIn(Order.Status.COMPLETED, staff_statuses_for(order))
        transition_order_status(order=order, to_status=Order.Status.READY,
                                actor_user=self.cashier)
        self.assertEqual(self.fresh().status, Order.Status.READY)

    def test_left_out_of_the_visits_bills(self):
        self.assertEqual(self.billable(), [])
        settlement = visit_settlement(partner_id=self.partner.id, visit_id=self.visit())
        self.assertEqual(settlement.lines, [])
        ids = [str(self.order_.pk)]
        with self.assertRaises(BillingServiceError):
            create_bill_from_orders(partner_id=self.partner.id, order_ids=ids)
        lines = list(OrderItem.objects.filter(order=self.order_).values_list("pk", flat=True))
        with self.assertRaises(BillingServiceError):
            create_bill_from_lines(partner_id=self.partner.id, order_item_ids=lines)
        self.assertFalse(Bill.objects.filter(bill_orders__order=self.order_).exists())

    def test_nor_added_to_a_bill_of_botera(self):
        other = self.order(channel=Order.Channel.TABLE, payment="", table=self.table,
                           table_session=self.order_.table_session)
        bill = create_bill_from_orders(partner_id=self.partner.id, order_ids=[str(other.pk)])
        with self.assertRaises(BillingServiceError):
            attach_orders_to_bill(bill=bill, order_ids=[str(self.order_.pk)])

    def test_an_order_the_register_lost_is_billed_in_botera(self):
        PosterOrderPush.objects.filter(pk=self.push_.pk).update(status=Push.FAILED)
        self.assertEqual(self.billable(), [self.order_])

    def test_and_once_poster_is_off(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.DISCONNECTED)
        self.assertEqual(self.billable(), [self.order_])

    def test_the_guests_bill_request_calls_the_staff_without_a_bill(self):
        for request_type in (BillingRequest.RequestType.PERSONAL,
                             BillingRequest.RequestType.SHARED):
            BillingRequest.objects.all().delete()
            result = create_billing_request_for_telegram_user(
                partner_id=self.partner.id, telegram_id=TG, request_type=request_type)
            self.assertIsNone(result.bill)
            self.assertEqual(result.request.status, BillingRequest.Status.OPEN)
            self.assertIn("Poster", result.request.note)
        self.assertTrue(StaffNotification.objects.filter(title__contains="просит счёт").exists())

    def test_a_bill_request_without_anything_to_pay_still_says_so(self):
        Order.objects.filter(pk=self.order_.pk).update(status=Order.Status.CANCELED)
        with self.assertRaises(BillingServiceError):
            create_billing_request_for_telegram_user(
                partner_id=self.partner.id, telegram_id=TG,
                request_type=BillingRequest.RequestType.SHARED)


class AcceptTests(RegisterFixture):
    def test_accepted_at_the_register(self):
        self.register(decisions=(1,))
        self.assertEqual(self.sync(), "accepted")
        self.assertEqual(self.fresh().status, Order.Status.ACCEPTED)
        record = OrderStatusHistory.objects.get(order=self.order_,
                                                to_status=Order.Status.ACCEPTED)
        self.assertIsNone(record.changed_by)
        self.assertIn("Poster", record.note)
        self.guest_told.assert_called_once()
        self.assertEqual(self.push_.poster_status, 1)
        self.assertEqual(self.reads("dash.getTransactionHistory"),
                         [{"transaction_id": CHECK}])
        self.assertEqual(self.reads("incomingOrders.getIncomingOrder"), [])

    def test_accepted_once_and_not_read_again(self):
        self.register(decisions=(1,))
        self.sync()
        self.sync()
        self.assertEqual(OrderStatusHistory.objects.filter(
            order=self.order_, to_status=Order.Status.ACCEPTED).count(), 1)
        self.assertEqual(len(self.reads("dash.getTransactionHistory")), 1)

    def test_waiting_changes_nothing(self):
        self.register()
        self.assertEqual(self.sync(), "")
        self.assertEqual(self.fresh().status, Order.Status.NEW)
        self.assertEqual(self.push_.poster_status, 0)

    def test_straight_into_the_check_is_accepted_at_once(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(table_accept=Accept.AUTO)
        self.poster.answers["orders"] = dict(IN_CHECK)
        add_more = self.checkout(items="PICK0001x1")
        add_more.refresh_from_db()
        self.assertEqual(add_more.status, Order.Status.ACCEPTED)
        self.assertEqual(PosterOrderPush.objects.get(order=add_more).poster_status, 1)

    def test_rejected_at_the_register(self):
        self.register(decisions=(4,))
        self.assertEqual(self.sync(), "canceled")
        order = self.fresh()
        self.assertEqual(order.status, Order.Status.CANCELED)
        self.assertIsNone(OrderStatusHistory.objects.get(
            order=order, to_status=Order.Status.CANCELED).changed_by)
        self.assertFalse(register_holds(order))  # the register is done with it

    def test_rejected_with_a_bill_of_botera_is_left_to_staff(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.DISCONNECTED)
        create_bill_from_orders(partner_id=self.partner.id, order_ids=[str(self.order_.pk)])
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.ACTIVE)
        self.register(decisions=(4,))
        self.assertEqual(self.sync(), "attention")
        self.assertEqual(self.fresh().status, Order.Status.NEW)

    def test_the_latest_decision_counts_whatever_the_order_of_rows(self):
        self.register(decisions=(1, 4))  # accepted, then turned down
        newest_first = self.poster.answers["dash.getTransactionHistory"]
        self.poster.answers["dash.getTransactionHistory"] = (
            lambda params, body: list(reversed(newest_first(params, body))))
        self.assertEqual(self.sync(), "canceled")

    def test_rejected_check_status(self):
        self.register(check_status=4)
        self.assertEqual(self.sync(), "canceled")
        self.assertEqual(self.fresh().status, Order.Status.CANCELED)


class PaidTests(RegisterFixture):
    def test_a_closed_check_pays_the_orders_own_bill(self):
        self.register(check_status=2, pay_type=1, paid="40000")
        self.assertEqual(self.sync(), "paid")
        order = self.fresh()
        self.assertEqual(order.status, Order.Status.COMPLETED)
        self.assertIsNotNone(order.paid_at)
        bill = self.pos_bill()
        self.assertEqual((bill.status, bill.kind, bill.total_amount),
                         (Bill.Status.PAID, Bill.Kind.PERSONAL, Decimal("400.00")))
        self.assertEqual(bill.label, f"Касса Poster, чек №{CHECK}")
        payment = Payment.objects.get(bill=bill)
        self.assertEqual((payment.method, payment.amount, payment.provider_code,
                          payment.external_payment_id, payment.created_by),
                         (Payment.Method.CASH, Decimal("400.00"), "poster", str(CHECK), None))
        self.assertEqual(self.push_.attention, "")

    def test_the_settled_guest_leaves_the_table(self):
        session = self.order_.table_session
        self.register(check_status=2, pay_type=2, paid="40000")
        self.sync()
        session.refresh_from_db()
        self.assertEqual(session.status, TableSession.Status.CLOSED)

    def test_the_guests_waiting_request_is_done(self):
        result = create_billing_request_for_telegram_user(
            partner_id=self.partner.id, telegram_id=TG,
            request_type=BillingRequest.RequestType.PERSONAL)
        self.register(check_status=2, pay_type=1, paid="40000")
        self.sync()
        result.request.refresh_from_db()
        self.assertEqual(result.request.status, BillingRequest.Status.PROCESSED)

    def test_paid_once(self):
        self.register(check_status=2, pay_type=1, paid="40000")
        self.sync()
        self.assertEqual(self.sync(), "paid")
        self.assertEqual(Payment.objects.filter(bill__bill_orders__order=self.order_).count(), 1)
        self.assertEqual(Bill.objects.filter(bill_orders__order=self.order_).count(), 1)

    def test_less_money_keeps_the_difference(self):
        # The client's 10 % at the register (S6 of the check).
        self.register(check_status=2, pay_type=1, paid="36000", rounding="0")
        self.sync()
        bill = self.pos_bill()
        self.assertEqual((bill.total_amount, bill.status), (Decimal("360.00"), Bill.Status.PAID))
        difference = BillAdjustment.objects.get(bill=bill)
        self.assertEqual(difference.kind, BillAdjustment.Kind.REGISTER_DIFFERENCE)
        self.assertEqual(difference.payload["difference"], "40.00")

    def test_cash_rounding_is_not_a_difference(self):
        self.register(check_status=2, pay_type=1, total="39990", paid="40000", rounding="-10")
        Order.objects.filter(pk=self.order_.pk).update(total_amount="399.90")
        OrderItem.objects.filter(order=self.order_).update(unit_price="199.95")
        self.sync()
        payment = Payment.objects.get(bill=self.pos_bill())
        self.assertEqual(payment.amount, Decimal("399.90"))
        self.assertFalse(BillAdjustment.objects.exists())
        self.fresh()
        self.assertEqual(self.push_.attention, "")

    def test_more_money_is_marked_quietly(self):
        self.register(check_status=2, pay_type=1, total="50000", paid="50000")
        self.assertEqual(self.sync(), "attention")
        self.fresh()
        self.assertIn("500", self.push_.attention)
        self.assertEqual(self.pos_bill().status, Bill.Status.PAID)
        self.assertFalse(StaffNotification.objects.filter(title__contains="Poster").exists())

    def test_closed_without_money_is_left_to_staff(self):
        self.register(check_status=2, pay_type=0, paid="0", reason="1")
        self.assertEqual(self.sync(), "attention")
        self.assertEqual(self.fresh().status, Order.Status.NEW)
        self.assertFalse(Bill.objects.filter(bill_orders__order=self.order_).exists())
        self.assertTrue(StaffNotification.objects.filter(title__contains="Poster").exists())

    def test_an_order_in_a_bill_of_botera_is_left_to_staff(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.DISCONNECTED)
        create_bill_from_orders(partner_id=self.partner.id, order_ids=[str(self.order_.pk)])
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.ACTIVE)
        self.register(check_status=2, pay_type=1, paid="40000")
        self.assertEqual(self.sync(), "attention")
        self.assertFalse(Bill.objects.filter(source=Bill.Source.POS).exists())
        self.assertFalse(Payment.objects.exists())
        self.assertIn("Botera", self.fresh() and self.push_.attention)

    def test_a_canceled_order_is_left_to_staff(self):
        Order.objects.filter(pk=self.order_.pk).update(status=Order.Status.CANCELED)
        self.register(check_status=2, pay_type=1, paid="40000")
        self.assertEqual(self.sync(), "attention")
        self.assertFalse(Payment.objects.exists())

    def test_staff_cannot_refund_the_registers_money(self):
        self.register(check_status=2, pay_type=1, paid="40000")
        self.sync()
        bill = self.pos_bill()
        lines = list(bill.items.values_list("pk", flat=True))
        with self.assertRaises(BillingServiceError):
            refund_bill_lines(bill=bill, bill_item_ids=lines, actor=self.cashier,
                              reason_code=Refund.ReasonCode.OTHER, method=Refund.Method.CASH)


class RemovedTests(RegisterFixture):
    def test_removed_before_paid_cancels(self):
        self.register(check_status=3)
        self.assertEqual(self.sync(), "canceled")
        self.assertEqual(self.fresh().status, Order.Status.CANCELED)
        self.assertFalse(register_holds(self.order_))

    def test_removed_after_paid_gives_the_money_back_at_the_register(self):
        self.register(check_status=2, pay_type=1, paid="40000")
        self.sync()
        self.register(check_status=3, pay_type=1, paid="40000")
        self.assertEqual(self.sync(), "refunded")
        refund = Refund.objects.get(bill=self.pos_bill())
        self.assertEqual((refund.method, refund.money_amount, refund.actor, refund.is_full),
                         (Refund.Method.REGISTER, Decimal("400.00"), None, True))
        self.assertEqual(self.fresh().status, Order.Status.COMPLETED)
        self.assertEqual(self.sync(), "")  # once

    def test_removed_after_completed_in_botera_is_left_to_staff(self):
        Order.objects.filter(pk=self.order_.pk).update(status=Order.Status.COMPLETED)
        self.register(check_status=3)
        self.assertEqual(self.sync(), "attention")


class RecheckTests(RegisterFixture):
    def test_a_lost_table_webhook_is_read_again(self):
        now = timezone.now()
        PosterOrderPush.objects.filter(pk=self.push_.pk).update(
            updated_at=now - timedelta(minutes=15), sent_at=now - timedelta(minutes=15))
        self.register(check_status=2, pay_type=1, paid="40000")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(statuses.recheck_open_orders(), 1)
        self.assertEqual(self.fresh().status, Order.Status.COMPLETED)


@skipUnless(db_connection.vendor == "postgresql", "нужны построчные блокировки")
class TwoClosesAtOnceTests(OrderSetup, TransactionTestCase):
    """Poster sends a check's webhooks a second apart: two syncs at once make
    one bill of the register and pay it once, or give the money back once."""

    def setUp(self):
        super().setUp()
        self.poster = FakePoster()
        patcher = mock.patch.object(statuses, "PosterClient", self.poster)
        patcher.start()
        self.addCleanup(patcher.stop)
        mock.patch("apps.orders.services.send_guest_order_status_update").start()
        self.addCleanup(mock.patch.stopall)

    def test_one_bill_paid_once(self):
        order, push = self.sent_order()
        self.poster.answers["dash.getTransaction"] = table_check(
            2, pay_type=1, total="20000", paid="20000")
        self.two_at_once(push)
        self.assertEqual(Bill.objects.filter(bill_orders__order=order).count(), 1)
        self.assertEqual(Payment.objects.filter(bill__bill_orders__order=order).count(), 1)
        push.refresh_from_db()
        self.assertEqual(push.attention, "")

    def test_a_removed_check_refunded_once(self):
        mock.patch("apps.notifications.services.send_guest_refund_notice").start()
        order, push = self.sent_order()
        self.poster.answers["dash.getTransaction"] = table_check(
            2, pay_type=1, total="20000", paid="20000")
        statuses.sync_order_state(push.pk)
        self.poster.answers["dash.getTransaction"] = table_check(
            3, pay_type=1, total="20000", paid="20000")
        self.two_at_once(push)
        self.assertEqual(Refund.objects.filter(bill__bill_orders__order=order).count(), 1)
        push.refresh_from_db()
        self.assertEqual(push.attention, "")  # the second saw the first under the lock

    def sent_order(self):
        table = Table.objects.create(partner=self.partner, number=3, qr_token="poster-race")
        order = self.order(channel=Order.Channel.TABLE, payment="", table=table)
        push = PosterOrderPush.objects.create(partner=self.partner, order=order,
                                              status=Push.SENT, transaction_id=CHECK,
                                              poster_status=1, sent_at=timezone.now())
        return order, push

    def two_at_once(self, push):
        barrier = threading.Barrier(2)
        read = statuses._read_state

        def read_and_wait(*args, **kwargs):
            state = read(*args, **kwargs)
            barrier.wait(timeout=5)
            return state

        errors = []

        def run():
            try:
                statuses.sync_order_state(push.pk)
            except Exception as exc:  # noqa: BLE001 — the test reports it
                errors.append(exc)
            finally:
                db_connection.close()

        with mock.patch.object(statuses, "_read_state", side_effect=read_and_wait):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
