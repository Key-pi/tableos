"""A business signs up itself in the platform bot (PQ-045; owner 2026-12-12:
«Бот платформы в Shop, потом переедет в Hub», «Создаёт в @BotFather и
присылает токен, мы ведём по шагам»).

One business a person creates alone (``SELF_SIGNUP_BUSINESSES``); the next
one is a request the platform owner allows or refuses in Telegram — its
token is kept encrypted only until the decision.
"""

import threading
import time
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings

from apps.employees.models import EmployeeProfile
from apps.partners import onboarding
from apps.partners.models import BotInstance, BusinessRequest, Partner
from apps.partners.onboarding import (
    BusinessError,
    decide_business_request,
    owned_businesses,
    sign_up_business,
)
from apps.users.models import TelegramAccount, User
from tests.apps.tables.test_reservation_guest import Sent

TOKEN = "444444444:AAEkavakavakavakavakavakavakavaka"
SECOND_TOKEN = "555555555:AAEsecondsecondsecondsecondsecond"
THIRD_TOKEN = "777777777:AAEthirdthirdthirdthirdthirdthirdt"
APPLICANT_TG = 7710001
PLATFORM_TG = 7719999
PLATFORM_TOKEN = "666666666:AAEplatformplatformplatformplatfo"


def telegram_knows(*usernames):
    names = iter(usernames)
    return patch.object(onboarding, "fetch_bot_username", side_effect=lambda token: next(names))


@override_settings(PLATFORM_BOT_TOKEN=PLATFORM_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=PLATFORM_TG,
                   SELF_SIGNUP_BUSINESSES=1)
class SignUpTests(TestCase):
    def setUp(self):
        self.sent = Sent()
        patcher = patch("apps.notifications.services._send_telegram_messages", new=self.sent)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sign_up(self, name="Kava & Co", token=TOKEN, telegram_id=APPLICANT_TG):
        with self.captureOnCommitCallbacks(execute=True):
            return sign_up_business(name=name, bot_token=token, telegram_id=telegram_id,
                                    first_name="Оля", last_name="Коваль")

    def test_the_first_business_works_at_once(self):
        with telegram_knows("kava_shop_bot"):
            result = self.sign_up()
        self.assertIsNone(result.request)
        partner = result.business.partner
        self.assertEqual((partner.name, partner.status), ("Kava & Co", Partner.Status.ACTIVE))
        self.assertEqual(BotInstance.objects.get(partner=partner).username, "kava_shop_bot")
        owner = EmployeeProfile.objects.get(partner=partner)
        self.assertEqual((owner.telegram_account.telegram_id, owner.user.role,
                          owner.user.first_name), (APPLICANT_TG, "owner", "Оля"))
        self.assertEqual([business.pk for business in owned_businesses(APPLICANT_TG)],
                         [partner.pk])
        # The platform owner hears about it, as with the command.
        self.assertEqual([chat for chat, _text in self.sent.messages], [PLATFORM_TG])

    def test_the_next_one_waits_for_the_platform_owner(self):
        with telegram_knows("kava_shop_bot", "kava_two_bot"):
            self.sign_up()
            result = self.sign_up(name="Kava Two", token=SECOND_TOKEN)
        self.assertIsNone(result.business)
        request = result.request
        self.assertEqual((request.name, request.bot_username, request.status,
                          request.telegram_account.telegram_id),
                         ("Kava Two", "kava_two_bot", BusinessRequest.Status.PENDING,
                          APPLICANT_TG))
        self.assertNotIn(SECOND_TOKEN, request.token_encrypted)  # kept encrypted
        self.assertEqual(request.token, SECOND_TOKEN)
        self.assertEqual(Partner.objects.count(), 1)
        self.assertFalse(BotInstance.objects.filter(username="kava_two_bot").exists())

    def test_a_pending_request_is_not_asked_again(self):
        with telegram_knows("kava_shop_bot", "kava_two_bot", "kava_two_bot"):
            self.sign_up()
            self.sign_up(name="Kava Two", token=SECOND_TOKEN)
            with self.assertRaises(BusinessError) as caught:
                self.sign_up(name="Kava Two", token=SECOND_TOKEN)
        self.assertIn("уже ждёт", str(caught.exception))
        self.assertEqual(BusinessRequest.objects.count(), 1)

    def test_what_is_refused_before_anything_is_written(self):
        cases = [
            dict(name="", token=TOKEN),
            dict(name="Kava", token="not a token"),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(BusinessError):
                self.sign_up(**case)
        with patch.object(onboarding, "fetch_bot_username",
                          side_effect=BusinessError("Telegram не принял токен")), \
                self.assertRaises(BusinessError):
            self.sign_up()
        with telegram_knows("kava_shop_bot", "kava_shop_bot"):
            self.sign_up()
            with self.assertRaises(BusinessError) as caught:
                self.sign_up(name="Чужое", token=TOKEN, telegram_id=APPLICANT_TG + 1)
        self.assertIn("уже подключён", str(caught.exception))
        self.assertFalse(TelegramAccount.objects.filter(telegram_id=APPLICANT_TG + 1).exists())
        self.assertEqual(Partner.objects.count(), 1)

    def test_a_bot_already_connected_is_no_request_either(self):
        with telegram_knows("kava_shop_bot", "other_bot", "other_bot"):
            self.sign_up()
            self.sign_up(name="Other", token=SECOND_TOKEN, telegram_id=APPLICANT_TG + 1)
            with self.assertRaises(BusinessError) as caught:
                self.sign_up(name="Kava Two", token=SECOND_TOKEN)
        self.assertIn("уже подключён", str(caught.exception))
        self.assertFalse(BusinessRequest.objects.exists())

    def test_working_somewhere_is_not_owning_it(self):
        with telegram_knows("other_bot", "kava_shop_bot"):
            other = self.sign_up(name="Other", token=SECOND_TOKEN,
                                 telegram_id=APPLICANT_TG + 1).business.partner
            user = User.objects.create_user(username="waiter-other", password="x",
                                            partner=other, role=User.Role.WAITER)
            EmployeeProfile.objects.create(
                partner=other, user=user,
                telegram_account=TelegramAccount.objects.get_or_create(
                    telegram_id=APPLICANT_TG)[0])
            result = self.sign_up()
        self.assertIsNotNone(result.business)
        self.assertEqual([business.name for business in owned_businesses(APPLICANT_TG)],
                         ["Kava & Co"])

    @override_settings(SELF_SIGNUP_BUSINESSES=2)
    def test_a_network_copy_is_not_a_business_of_ones_own(self):
        with telegram_knows("kava_shop_bot", "other_bot", "kava_two_bot"):
            own = EmployeeProfile.objects.get(partner=self.sign_up().business.partner)
            other = self.sign_up(name="Other", token=SECOND_TOKEN,
                                 telegram_id=APPLICANT_TG + 1).business.partner
            user = User.objects.create_user(username="owner-copy", password="x",
                                            partner=other, role=User.Role.OWNER)
            EmployeeProfile.objects.create(partner=other, user=user,
                                           telegram_account=own.telegram_account,
                                           mirrored_from=own)
            self.assertEqual([business.name for business in owned_businesses(APPLICANT_TG)],
                             ["Kava & Co"])
            result = self.sign_up(name="Kava Two", token=THIRD_TOKEN)
        self.assertIsNotNone(result.business)

    @override_settings(SELF_SIGNUP_BUSINESSES=0)
    def test_every_business_by_request_when_the_limit_is_zero(self):
        with telegram_knows("kava_shop_bot"):
            result = self.sign_up()
        self.assertIsNotNone(result.request)
        self.assertFalse(Partner.objects.exists())


@override_settings(PLATFORM_BOT_TOKEN=PLATFORM_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=PLATFORM_TG,
                   SELF_SIGNUP_BUSINESSES=1)
class DecisionTests(TestCase):
    def setUp(self):
        self.sent = Sent()
        patcher = patch("apps.notifications.services._send_telegram_messages", new=self.sent)
        patcher.start()
        self.addCleanup(patcher.stop)
        with telegram_knows("kava_shop_bot", "kava_two_bot"), \
                self.captureOnCommitCallbacks(execute=True):
            sign_up_business(name="Kava", bot_token=TOKEN, telegram_id=APPLICANT_TG,
                             first_name="Оля")
            self.request = sign_up_business(name="Kava Two", bot_token=SECOND_TOKEN,
                                            telegram_id=APPLICANT_TG, first_name="Оля").request

    def decide(self, approve, by=PLATFORM_TG, username="kava_two_bot"):
        with telegram_knows(username), self.captureOnCommitCallbacks(execute=True):
            return decide_business_request(request_id=self.request.pk, approve=approve,
                                           decided_by=by)

    def test_allowed(self):
        decision = self.decide(True)
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, BusinessRequest.Status.APPROVED)
        self.assertEqual(self.request.token_encrypted, "")  # not kept any longer
        partner = decision.business.partner
        self.assertEqual(self.request.partner, partner)
        self.assertEqual(partner.name, "Kava Two")
        self.assertEqual(BotInstance.objects.get(partner=partner).token, SECOND_TOKEN)
        self.assertEqual(len(owned_businesses(APPLICANT_TG)), 2)

    def test_refused(self):
        decision = self.decide(False)
        self.assertIsNone(decision.business)
        self.request.refresh_from_db()
        self.assertEqual((self.request.status, self.request.token_encrypted),
                         (BusinessRequest.Status.REJECTED, ""))
        self.assertEqual(Partner.objects.count(), 1)

    def test_only_the_platform_owner_decides_and_once(self):
        with self.assertRaises(BusinessError):
            self.decide(True, by=APPLICANT_TG)
        self.decide(False)
        with self.assertRaises(BusinessError) as caught:
            self.decide(True)
        self.assertIn("уже", str(caught.exception))
        self.assertEqual(Partner.objects.count(), 1)

    def test_a_token_changed_meanwhile(self):
        # The bot behind the token is not the one asked for any longer.
        with self.assertRaises(BusinessError):
            self.decide(True, username="something_else_bot")
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, BusinessRequest.Status.PENDING)


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
@override_settings(PLATFORM_BOT_TOKEN="", SELF_SIGNUP_BUSINESSES=1)
class SignUpRaceTests(TransactionTestCase):
    """Two sign-ups of one person at once: one business, one request — the
    person's ``TelegramAccount`` is locked while the businesses are counted."""

    def test_one_business_one_request(self):
        TelegramAccount.objects.create(telegram_id=APPLICANT_TG)
        names = {TOKEN: "first_bot", SECOND_TOKEN: "second_bot"}
        real_count = onboarding._count_owned

        def slow_count(account):
            found = real_count(account)
            time.sleep(0.5)  # both have counted, unless the second one waits
            return found

        results, errors = [], []

        def sign(token):
            close_old_connections()
            try:
                results.append(sign_up_business(name=names[token], bot_token=token,
                                                telegram_id=APPLICANT_TG))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                close_old_connections()

        with patch.object(onboarding, "fetch_bot_username", side_effect=lambda t: names[t]), \
                patch.object(onboarding, "_count_owned", side_effect=slow_count):
            threads = [threading.Thread(target=sign, args=(token,))
                       for token in (TOKEN, SECOND_TOKEN)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(result.request is None for result in results), [False, True])
        self.assertEqual(Partner.objects.count(), 1)
        self.assertEqual(BusinessRequest.objects.count(), 1)
