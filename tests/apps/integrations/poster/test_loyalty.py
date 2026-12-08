"""The guest's Poster discount for the bot (PQ-061, owner 2026-12-08): found
by the guest's phone, the same the register gives, kept for when Poster
does not answer. Poster is ``FakePoster``; the cards copy the trial account
of the discount check (docs/architecture/POSTER.md, «Итоги проверки скидки
клиента»): ``loyalty_type`` 2 — a discount group, 1 — bonuses,
``discount_per`` — the personal discount."""

import threading
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from unittest import mock, skipUnless

from django.db import connection as db_connection
from django.test import TestCase, TransactionTestCase

from apps.integrations.poster import loyalty
from apps.integrations.poster.client import PosterError
from apps.integrations.poster.models import PosterConnection, PosterGuestDiscount
from apps.partners.models import Partner
from apps.users.services import get_or_create_guest_profile
from tests.apps.integrations.poster.test_menu_sync import TOKEN, connect
from tests.apps.integrations.poster.test_orders import FakePoster, OrderSetup

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=dt_timezone.utc)
PHONE = "+380 50 111 2233"  # the guest's phone of OrderSetup, as a Poster card keeps it


def card(client_id=1, *, group="10", personal="0", loyalty_type="2", phone=PHONE, delete="0"):
    return {
        "client_id": str(client_id), "firstname": "Тест", "lastname": "Botera",
        "phone": phone, "phone_number": "".join(ch for ch in phone if ch.isdigit()),
        "client_groups_id": "2", "client_groups_name": "Знижка",
        "client_groups_discount": group, "loyalty_type": loyalty_type, "discount_per": personal,
        "bonus": "0", "delete": delete,
    }


class DiscountFixture(OrderSetup, TestCase):
    """A pickup venue on Poster; the guest's phone is +380 50 111-22-33."""

    def setUp(self):
        super().setUp()
        self.guest.refresh_from_db()
        self.cards = [card()]
        self.lookup = FakePoster(**{"clients.getClients": lambda params, body: self.cards})
        self.client_class = mock.Mock(side_effect=self.lookup)
        patcher = mock.patch.object(loyalty, "PosterClient", self.client_class)
        patcher.start()
        self.addCleanup(patcher.stop)

    def discount(self, now=NOW):
        return loyalty.guest_discount(partner_id=self.partner.id, guest=self.guest, now=now)

    def requests(self):
        return [call for call in self.lookup.calls if call[0] == "clients.getClients"]

    def kept(self):
        return PosterGuestDiscount.objects.get(partner=self.partner, guest=self.guest)


class WhatTheRegisterGivesTests(DiscountFixture):
    def test_the_groups_discount(self):
        self.assertEqual(self.discount(), loyalty.GuestDiscount(Decimal("10.00")))
        self.assertEqual(self.requests(), [
            ("clients.getClients", {"phone": "+380501112233", "num": loyalty.LOOKUP_LIMIT}, None),
        ])
        self.assertEqual(self.client_class.call_args.args, (TOKEN,))
        self.assertEqual(self.client_class.call_args.kwargs["timeout"], loyalty.LOOKUP_TIMEOUT)
        kept = self.kept()
        self.assertEqual(
            (kept.account, kept.phone, kept.poster_client_id, kept.percent, kept.checked_at),
            ("kava", "380501112233", 1, Decimal("10.00"), NOW),
        )

    def test_the_bigger_of_the_group_and_the_personal_one(self):
        # K7 of the check: personal 15 % in a 10 % group → 15 %; personal 5 % → 10 %.
        for personal, expected in (("15", "15.00"), ("5", "10.00"), ("7.5", "10.00")):
            with self.subTest(personal=personal):
                PosterGuestDiscount.objects.all().delete()
                self.cards = [card(personal=personal)]
                self.assertEqual(self.discount().percent, Decimal(expected))

    def test_a_personal_discount_in_a_group_without_one(self):
        self.cards = [card(group="0", personal="15")]
        self.assertEqual(self.discount().percent, Decimal("15.00"))

    def test_a_bonus_group_gives_nothing_in_the_bot(self):
        # Bonuses are paid at the register (owner 2026-12-08); its discount_per is a bonus rate.
        self.cards = [card(group="5", personal="3", loyalty_type="1")]
        self.assertEqual(self.discount(), loyalty.GuestDiscount(Decimal("0.00")))
        self.assertEqual(self.kept().poster_client_id, 1)

    def test_no_card(self):
        self.cards = []
        self.assertEqual(self.discount(), loyalty.GuestDiscount(Decimal("0.00")))
        kept = self.kept()
        self.assertEqual((kept.poster_client_id, kept.percent), (None, Decimal("0.00")))

    def test_only_cards_with_the_guests_phone(self):
        # Poster searches by a part of the number: a longer number with these digits inside.
        self.cards = [card(2, group="20", phone="+380 50 111 2233 7"),
                      card(3, phone="+380 67 000 0000")]
        self.assertEqual(self.discount().percent, Decimal("0.00"))

    def test_the_same_number_written_another_way(self):
        self.cards = [card(phone="050 111 22 33")]
        self.assertEqual(self.discount().percent, Decimal("10.00"))

    def test_a_deleted_card_is_not_the_guest(self):
        self.cards = [card(delete="1")]
        self.assertEqual(self.discount().percent, Decimal("0.00"))

    def test_several_cards_the_smallest(self):
        # Never promise more than the register may give.
        self.cards = [card(4, group="15"), card(2, group="10"), card(3, group="15")]
        self.assertEqual(self.discount().percent, Decimal("10.00"))
        self.assertEqual(self.kept().poster_client_id, 2)

    def test_odd_numbers_from_poster(self):
        for group, expected in (("", "0.00"), ("abc", "0.00"), ("-5", "0.00"), ("150", "100.00")):
            with self.subTest(group=group):
                PosterGuestDiscount.objects.all().delete()
                self.cards = [card(group=group)]
                self.assertEqual(self.discount().percent, Decimal(expected))


class AskedAgainTests(DiscountFixture):
    def test_not_asked_again_while_fresh(self):
        self.discount()
        self.cards = [card(group="20")]
        self.assertEqual(self.discount(NOW + loyalty.FRESH - timedelta(seconds=1)).percent,
                         Decimal("10.00"))
        self.assertEqual(len(self.requests()), 1)

    def test_asked_again_later(self):
        self.discount()
        self.cards = [card(group="20")]
        later = NOW + loyalty.FRESH
        self.assertEqual(self.discount(later).percent, Decimal("20.00"))
        self.assertEqual(len(self.requests()), 2)
        self.assertEqual(self.kept().checked_at, later)

    def test_a_new_phone_is_asked_at_once(self):
        self.discount()
        self.guest.phone = "+380 67 555 4433"
        self.guest.save(update_fields=["phone"])
        self.cards = [card(group="20", phone="+380 67 555 4433")]
        self.assertEqual(self.discount(NOW + timedelta(minutes=1)).percent, Decimal("20.00"))
        self.assertEqual(self.kept().phone, "380675554433")

    def test_another_poster_account_is_asked_at_once(self):
        self.discount()
        PosterConnection.objects.filter(pk=self.connection.pk).update(account="other")
        self.cards = [card(group="20")]
        self.assertEqual(self.discount(NOW + timedelta(minutes=1)).percent, Decimal("20.00"))
        self.assertEqual(self.kept().account, "other")


class PosterDidNotAnswerTests(DiscountFixture):
    """Owner 2026-12-08: the last discount found, if not older than a day;
    otherwise none, and the bot says it could not check."""

    def fail(self, error=None):
        self.lookup.answers["clients.getClients"] = error or PosterError(
            "Poster did not answer in time", temporary=True)

    def test_the_last_one_found_within_a_day(self):
        self.discount()
        self.fail()
        later = NOW + loyalty.LAST_KNOWN - timedelta(seconds=1)
        self.assertEqual(self.discount(later), loyalty.GuestDiscount(Decimal("10.00")))
        self.assertEqual(self.kept().checked_at, NOW)  # not taken for a new answer

    def test_older_than_a_day_is_not_checked(self):
        self.discount()
        self.fail()
        self.assertEqual(self.discount(NOW + loyalty.LAST_KNOWN),
                         loyalty.GuestDiscount(Decimal("0.00"), checked=False))
        self.assertEqual(self.kept().percent, Decimal("10.00"))

    def test_never_found(self):
        self.fail(PosterError("Poster error 10", code=10))
        self.assertEqual(self.discount(), loyalty.GuestDiscount(Decimal("0.00"), checked=False))
        self.assertFalse(PosterGuestDiscount.objects.exists())

    def test_known_for_another_phone_is_not_used(self):
        self.discount()
        self.guest.phone = "+380 67 555 4433"
        self.guest.save(update_fields=["phone"])
        self.fail()
        self.assertEqual(self.discount(NOW + timedelta(minutes=10)).checked, False)

    def test_an_answer_without_a_list(self):
        self.lookup.answers["clients.getClients"] = {"error": "?"}
        self.assertEqual(self.discount(), loyalty.GuestDiscount(Decimal("0.00"), checked=False))


class NotAskedTests(DiscountFixture):
    def test_poster_not_working(self):
        for status in (PosterConnection.Status.DISCONNECTED, PosterConnection.Status.PENDING_SPOT):
            with self.subTest(status=status):
                PosterConnection.objects.filter(pk=self.connection.pk).update(status=status)
                self.assertIsNone(self.discount())
        self.assertEqual(self.requests(), [])

    def test_no_phone(self):
        for phone in ("", "123"):
            with self.subTest(phone=phone):
                self.guest.phone = phone
                self.assertIsNone(self.discount())
        self.assertEqual(self.requests(), [])

    def test_a_channel_the_register_does_not_take(self):
        for channel in ("table", "shipping", "counter"):
            with self.subTest(channel=channel):
                self.assertIsNone(loyalty.guest_discount(
                    partner_id=self.partner.id, guest=self.guest, channel=channel, now=NOW))
        self.assertEqual(loyalty.guest_discount(
            partner_id=self.partner.id, guest=self.guest, channel="pickup", now=NOW).percent,
            Decimal("10.00"))
        self.assertEqual(len(self.requests()), 1)

    def test_a_guest_of_another_venue(self):
        other = Partner.objects.create(name="Other", slug="poster-discount-other",
                                       status=Partner.Status.ACTIVE)
        connect(other, spot_id=2)
        self.assertIsNone(loyalty.guest_discount(partner_id=other.id, guest=self.guest, now=NOW))
        self.assertEqual(self.requests(), [])
        self.assertFalse(PosterGuestDiscount.objects.exists())


class InPartsTests(DiscountFixture):
    """The bot asks Poster off the thread its database calls share: the
    parts, as it runs them."""

    def test_prepare_ask_keep(self):
        lookup = loyalty.prepare(partner_id=self.partner.id, guest=self.guest, now=NOW)
        self.assertIsInstance(lookup, loyalty.Lookup)
        self.assertNotIn(TOKEN, repr(lookup))
        self.assertEqual(self.requests(), [])  # prepare does not ask
        answer = loyalty.ask(lookup)
        self.assertEqual(answer, (1, Decimal("10.00")))
        self.assertFalse(PosterGuestDiscount.objects.exists())  # ask writes nothing
        self.assertEqual(loyalty.keep(lookup, answer, now=NOW),
                         loyalty.GuestDiscount(Decimal("10.00")))
        self.assertEqual(self.kept().percent, Decimal("10.00"))
        # Fresh now: nothing to ask.
        self.assertEqual(loyalty.prepare(partner_id=self.partner.id, guest=self.guest, now=NOW),
                         loyalty.GuestDiscount(Decimal("10.00")))

    def test_no_answer_in_parts(self):
        self.discount()
        lookup = loyalty.prepare(partner_id=self.partner.id, guest=self.guest,
                                 now=NOW + timedelta(hours=1))
        self.assertEqual(lookup.known, Decimal("10.00"))
        self.assertEqual(loyalty.keep(lookup, None), loyalty.GuestDiscount(Decimal("10.00")))


@skipUnless(db_connection.vendor == "postgresql", "нужна уникальность под конкуренцией")
class TwoLookupsAtOnceTests(TransactionTestCase):
    """The guest opens the summary twice at once: one kept row, no error."""

    def test_kept_once(self):
        partner = Partner.objects.create(name="Kava", slug="poster-discount-race",
                                         status=Partner.Status.ACTIVE)
        connect(partner)
        guest = get_or_create_guest_profile(partner_id=partner.id, telegram_id=7300777)
        guest.phone = PHONE
        guest.save(update_fields=["phone"])
        barrier = threading.Barrier(2)

        def lookup_and_wait(token, phone):
            try:
                barrier.wait(timeout=1.5)
            except threading.BrokenBarrierError:
                pass
            return 1, Decimal("10.00")

        errors = []

        def run():
            try:
                loyalty.guest_discount(partner_id=partner.id, guest=guest, now=NOW)
            except Exception as exc:  # noqa: BLE001 — the test reports it
                errors.append(exc)
            finally:
                db_connection.close()

        with mock.patch.object(loyalty, "_lookup", side_effect=lookup_and_wait):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        kept = PosterGuestDiscount.objects.filter(partner=partner, guest=guest)
        self.assertEqual(kept.count(), 1)
