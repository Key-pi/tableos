"""The table through Poster, step v3.2 (owner 2026-12-09): how a table's order
comes to the register and which waiter Poster gets — who connected Poster
until the owner chooses one of the employees with the register. Poster is
replaced by mocks; the employees copy the trial account (one owner with
every right) and the shape of ``access.getEmployees`` in Poster's docs."""

import threading
from unittest import mock, skipUnless

from django.db import connection as db_connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.integrations.poster import services
from apps.integrations.poster.client import PosterError
from apps.integrations.poster.models import PosterConnection
from apps.integrations.poster.selectors import table_waiter
from apps.integrations.poster.services import (
    PosterConnectError,
    choose_waiter,
    fetch_waiters,
    refresh_waiters,
    set_table_accept,
)
from apps.partners.models import Partner, PartnerBotSettings
from tests.apps.integrations.poster.test_connection import (
    POSTER_SETTINGS,
    _answer,
    _manager,
    _owner,
)
from tests.apps.integrations.poster.test_menu_sync import connect

TOKEN = "100200:token-placeholder"
Accept = PosterConnection.TableAccept
EMPLOYEES = [
    {"user_id": 4, "name": "Власник Тест", "role_id": 5, "role_name": "Власник",
     "access_mask": 2147483647, "user_type": 90},
    {"user_id": 7, "name": "Офіціант Тест", "role_id": 4, "role_name": "Офіціант",
     "access_mask": 1, "user_type": 0},
    {"user_id": 9, "name": "Маркетолог Тест", "role_id": 2, "role_name": "Маркетолог",
     "access_mask": 34, "user_type": 2},
]
WAITERS = [{"user_id": 4, "name": "Власник Тест", "role": "Власник"},
           {"user_id": 7, "name": "Офіціант Тест", "role": "Офіціант"}]


class FakeClient:
    def __init__(self, answer):
        self.answer = answer

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def call(self, method, **kwargs):
        assert method == "access.getEmployees"
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def venue(slug, *, tables=True):
    partner = Partner.objects.create(name=slug, slug=slug, status=Partner.Status.ACTIVE)
    PartnerBotSettings.objects.create(partner=partner, module_tables_enabled=tables)
    return partner


class WaitersFromPosterTests(TestCase):
    def test_only_employees_with_the_register(self):
        with mock.patch.object(services, "PosterClient", return_value=FakeClient(EMPLOYEES)):
            self.assertEqual(fetch_waiters(TOKEN), WAITERS)

    def test_odd_rows_are_skipped(self):
        rows = [{"name": "без id", "access_mask": 1}, "?", {"user_id": "x", "access_mask": 1},
                {"user_id": 0, "access_mask": 1}, EMPLOYEES[1]]
        with mock.patch.object(services, "PosterClient", return_value=FakeClient(rows)):
            self.assertEqual(fetch_waiters(TOKEN), [WAITERS[1]])


class SettingsFixture(TestCase):
    def setUp(self):
        self.partner = venue("poster-table-kava")
        self.owner = _owner(self.partner, "poster_table_owner")
        self.connection = connect(self.partner)

    def fresh(self):
        return PosterConnection.objects.get(pk=self.connection.pk)

    def poster_answers(self, answer):
        patcher = mock.patch.object(services, "PosterClient", return_value=FakeClient(answer))
        patcher.start()
        self.addCleanup(patcher.stop)


class TableAcceptTests(SettingsFixture):
    def test_waits_for_the_register_by_default(self):
        self.assertEqual(self.fresh().table_accept, Accept.WAIT)

    def test_the_owner_switches_it(self):
        set_table_accept(connection_id=self.connection.pk, user=self.owner, mode=Accept.AUTO)
        self.assertEqual(self.fresh().table_accept, Accept.AUTO)

    def test_not_the_owner_may_not(self):
        manager = _manager(self.partner, "poster_table_manager")
        with self.assertRaises(PosterConnectError):
            set_table_accept(connection_id=self.connection.pk, user=manager, mode=Accept.AUTO)
        self.assertEqual(self.fresh().table_accept, Accept.WAIT)

    def test_an_unknown_mode_is_refused(self):
        with self.assertRaises(PosterConnectError):
            set_table_accept(connection_id=self.connection.pk, user=self.owner, mode="soon")


class WaiterTests(SettingsFixture):
    def test_who_connected_poster_is_the_waiter_until_one_is_chosen(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            poster_user_id=4, poster_user_name="Власник Тест")
        self.assertEqual(table_waiter(self.fresh()), (4, "Власник Тест"))

    def test_no_waiter_known(self):
        self.assertIsNone(table_waiter(self.fresh()))

    def test_the_owner_reads_the_employees_and_chooses(self):
        self.poster_answers(EMPLOYEES)
        refresh_waiters(connection_id=self.connection.pk, user=self.owner)
        self.assertEqual(self.fresh().available_waiters, WAITERS)

        choose_waiter(connection_id=self.connection.pk, user=self.owner, waiter_id="7")
        connection = self.fresh()
        self.assertEqual((connection.table_waiter_id, connection.table_waiter_name),
                         (7, "Офіціант Тест"))
        PosterConnection.objects.filter(pk=self.connection.pk).update(poster_user_id=4)
        self.assertEqual(table_waiter(self.fresh()), (7, "Офіціант Тест"))

    def test_someone_not_read_from_poster_is_not_chosen(self):
        self.poster_answers(EMPLOYEES)
        refresh_waiters(connection_id=self.connection.pk, user=self.owner)
        for waiter_id in ("9", "x", 100):  # no register, not a number, not there
            with self.assertRaises(PosterConnectError):
                choose_waiter(connection_id=self.connection.pk, user=self.owner,
                              waiter_id=waiter_id)
        self.assertIsNone(self.fresh().table_waiter_id)

    def test_a_waiter_gone_from_poster_is_no_longer_the_waiter(self):
        self.poster_answers(EMPLOYEES)
        refresh_waiters(connection_id=self.connection.pk, user=self.owner)
        choose_waiter(connection_id=self.connection.pk, user=self.owner, waiter_id=7)
        with mock.patch.object(services, "PosterClient",
                               return_value=FakeClient(EMPLOYEES[:1])):
            refresh_waiters(connection_id=self.connection.pk, user=self.owner)
        connection = self.fresh()
        self.assertIsNone(connection.table_waiter_id)
        self.assertEqual(connection.available_waiters, WAITERS[:1])

    def test_no_rights_says_what_to_do(self):
        self.poster_answers(PosterError("Application doesn't have rights", code=20))
        with self.assertRaises(PosterConnectError) as caught:
            refresh_waiters(connection_id=self.connection.pk, user=self.owner)
        self.assertIn("«Доступ»", str(caught.exception))

    def test_not_the_owner_may_not_choose(self):
        self.poster_answers(EMPLOYEES)
        refresh_waiters(connection_id=self.connection.pk, user=self.owner)
        manager = _manager(self.partner, "poster_waiter_manager")
        with self.assertRaises(PosterConnectError):
            choose_waiter(connection_id=self.connection.pk, user=manager, waiter_id=7)
        with self.assertRaises(PosterConnectError):
            refresh_waiters(connection_id=self.connection.pk, user=manager)


@override_settings(**POSTER_SETTINGS)
class ConnectingRemembersTests(TestCase):
    """The OAuth answer says who connected; the employees are read at once
    (without «Доступ» rights — later, by the button)."""

    def setUp(self):
        self.partner = venue("poster-connect-waiter", tables=False)
        self.owner = _owner(self.partner, "poster_connect_waiter_owner")
        patches = [
            mock.patch.object(services, "exchange_code", return_value=_answer(
                user={"id": 4, "name": "Власник Тест", "email": "owner@example.com",
                      "role_id": 3})),
            mock.patch.object(services, "fetch_spots", return_value=[
                {"spot_id": 1, "name": "Головна", "address": ""}]),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def connect(self):
        return services.finish_connection(user=self.owner, partner_id=self.partner.pk,
                                          account="venue", code="code-placeholder")

    def test_who_connected_and_the_employees(self):
        with mock.patch.object(services, "fetch_waiters", return_value=WAITERS):
            connection = self.connect()
        self.assertEqual((connection.poster_user_id, connection.poster_user_name),
                         (4, "Власник Тест"))
        self.assertEqual(connection.available_waiters, WAITERS)

    def test_without_rights_the_connection_still_works(self):
        with mock.patch.object(services, "fetch_waiters",
                               side_effect=PosterError("no rights", code=20)):
            connection = self.connect()
        self.assertEqual(connection.status, PosterConnection.Status.ACTIVE)
        self.assertEqual(connection.available_waiters, [])
        self.assertEqual(table_waiter(connection), (4, "Власник Тест"))


class AdminTests(SettingsFixture):
    def setUp(self):
        super().setUp()
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            poster_user_id=4, poster_user_name="Власник Тест", available_waiters=WAITERS)
        self.client.force_login(self.owner)
        self.url = reverse("admin:poster_posterconnection_change", args=[self.connection.pk])
        self.act = reverse("admin:poster_posterconnection_act", args=[self.connection.pk])

    def codes(self, response):
        return [action.code for action in response.context["object_actions"]]

    def test_the_table_buttons(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        codes = self.codes(response)
        self.assertIn(f"accept:{Accept.AUTO}", codes)
        self.assertIn("waiters", codes)
        self.assertIn("waiter:7", codes)
        self.assertContains(response, "Власник Тест — подключил Poster")

    def test_no_table_buttons_without_tables(self):
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_tables_enabled=False)
        codes = self.codes(self.client.get(self.url))
        self.assertFalse([code for code in codes
                          if code.startswith(("accept:", "waiter")) or code == "waiters"])

    def test_pressing_switches_and_chooses(self):
        self.client.post(self.act, {"object_action": f"accept:{Accept.AUTO}"})
        self.assertEqual(self.fresh().table_accept, Accept.AUTO)
        self.client.post(self.act, {"object_action": "waiter:7"})
        self.assertEqual(self.fresh().table_waiter_id, 7)
        response = self.client.get(self.url)
        self.assertNotIn("waiter:7", self.codes(response))
        self.assertIn(f"accept:{Accept.WAIT}", self.codes(response))
        self.assertContains(response, "Офіціант Тест")


@skipUnless(db_connection.vendor == "postgresql", "нужны построчные блокировки")
class ChoosingWhileReadingTests(TransactionTestCase):
    """The owner chooses a waiter while the list is read again without him:
    the choice waits for the connection row, the waiter who left is not
    kept."""

    def test_a_waiter_who_left_is_not_kept(self):
        partner = venue("poster-waiter-race")
        owner = _owner(partner, "poster_waiter_race_owner")
        connection = connect(partner)
        PosterConnection.objects.filter(pk=connection.pk).update(available_waiters=WAITERS)
        started, go = threading.Event(), threading.Event()
        find = services._find_waiter

        def find_and_wait(row, waiter_id):
            found = find(row, waiter_id)
            started.set()
            go.wait(timeout=3)
            return found

        errors = []

        def choose():
            try:
                choose_waiter(connection_id=connection.pk, user=owner, waiter_id=7)
            except Exception as exc:  # noqa: BLE001 — the test reports it
                errors.append(exc)
            finally:
                db_connection.close()

        def refresh():
            try:
                refresh_waiters(connection_id=connection.pk, user=owner)
            except Exception as exc:  # noqa: BLE001 — the test reports it
                errors.append(exc)
            finally:
                db_connection.close()

        with mock.patch.object(services, "_find_waiter", side_effect=find_and_wait), \
                mock.patch.object(services, "PosterClient",
                                  return_value=FakeClient(EMPLOYEES[:1])):
            first = threading.Thread(target=choose)
            first.start()
            started.wait(timeout=3)
            second = threading.Thread(target=refresh)
            second.start()
            second.join(timeout=0.5)  # waits for the row while the choice holds it
            go.set()
            first.join()
            second.join()
        self.assertEqual(errors, [])
        connection.refresh_from_db()
        self.assertIsNone(connection.table_waiter_id)
        self.assertEqual(connection.available_waiters, WAITERS[:1])
